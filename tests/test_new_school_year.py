"""3월이 지나면 가입할 때 적은 학년이 틀린다. 한 번 묻고, 답하기 전에는 두 학년의 공지를 모두 보낸다."""

import asyncio
import json
import time
from datetime import date, datetime
from unittest.mock import MagicMock

import pytest
from test_scenarios import Phone

from ku_notice_monitor import grade, onboarding
from ku_notice_monitor.catchup import CatchupSession
from ku_notice_monitor.dialog import handle
from ku_notice_monitor.search import personal_recent
from ku_notice_monitor.select import Facts, Notice, candidate, judge_notice, match, publish
from ku_notice_monitor.store import KST, connect

MARCH = datetime(2027, 3, 2, 12, tzinfo=KST).timestamp()


@pytest.fixture
def db(monkeypatch):
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    conn = connect(":memory:")
    yield conn
    conn.close()


def person(**changes) -> dict:
    base = dict(major="", college="", year="1학년", status="재학", interests=["장학"], bio="", year_of=2026)
    return {**base, **changes}


def add(db, p, chat: int = 7, **columns) -> Phone:
    names = "".join(f",{k}" for k in columns)
    with db:
        db.execute(
            f"insert into people(chat,profile{names}) values(?,?{',?' * len(columns)})",
            (chat, p if isinstance(p, str) else json.dumps(p), *columns.values()),
        )
    return Phone(db, uid=chat)


def notice(year: int, published: str) -> Notice:
    return Notice("235:1", "장학생 모집", "장학공지", published, "", f"지원대상: {year}학년 재학생")


@pytest.mark.parametrize(
    "year,year_of,published,wanted",
    [
        (1, 2026, "2026-12-20", {1}),
        (1, 2026, "2027-02-28", {1}),
        (1, 2026, "2027-03-01", {1, 2}),
        (1, 2027, "2027-03-01", {1}),
        (3, 2026, "2027-09-01", {3, 4}),
        (1, 2026, "2028-03-05", {1, 2, 3}),
        (4, 2026, "2027-03-05", {4}),
        (6, 2026, "2027-03-05", {6}),
        # 새 학년도에 가입한 사람은 지난 학년도 공지에서도 지금 학년으로 본다.
        (2, 2027, "2027-02-20", {2}),
    ],
)
def test_every_grade_a_student_may_be_in(year, year_of, published, wanted):
    p = person(year=f"{year}학년", year_of=year_of)
    assert {y for y in range(1, 7) if match(p, notice(y, published), Facts(""))} == wanted
    assert {y for y in range(1, 7) if candidate(p, notice(y, published), Facts(""))} == wanted


def test_college_length_and_graduation_limit_the_grades():
    architect, vet = person(year="4학년", college="건축대학"), person(year="5학년", college="수의과대학")
    assert match(architect, notice(5, "2027-03-05"), Facts(""))
    assert match(vet, notice(6, "2027-03-05"), Facts(""))
    graduate_only = Notice("235:1", "장학생 모집", "장학공지", "2027-03-05", "", "지원대상: 대학원생")
    for p in (person(year="4학년"), person(year="4학년", status="졸업"), person(year="3학년")):
        assert not match(p, graduate_only, Facts(""))


def test_the_reason_says_that_the_grade_is_a_guess():
    n = Notice("234:1", "2027학년도 1학기 수강신청 안내", "학사공지", "2027-03-05", "", "대상: 2학년")
    assert match(person(interests=[]), n, Facts("")) == "올해 2학년이 됐다면 해당하는 공지예요."
    assert "올해" not in match(person(interests=[], year="2학년"), n, Facts(""))


def test_gemini_is_not_asked_about_a_grade_nobody_knows(db, monkeypatch):
    monkeypatch.setenv("GEMINI_API_KEY", "dummy")
    add(db, person())
    http = MagicMock()
    n = notice(2, "2027-03-05")
    assert asyncio.run(judge_notice(db, http, n, Facts(""))) == {}
    http.post.assert_not_called()
    assert publish(db, n, Facts(""), verdicts={}) == 1


def test_no_grade_and_no_date_change_nothing():
    for p in (person(year="해당 없음"), person(year=""), person(year=None)):
        assert match(p, notice(3, "2027-03-05"), Facts(""))
    assert not match(person(), notice(2, ""), Facts(""))


def test_people_from_before_this_question_are_asked_too(db):
    """이 기능이 생기기 전에 가입했거나 옛 DB에서 옮겨 온 사람에게는 year_of가 없다."""
    old = person()
    del old["year_of"]
    phone = add(db, old)
    assert grade.ask(db, MARCH) == 1
    assert "지금 1학년 · 재학으로" in phone.receive()[0]


@pytest.mark.parametrize(
    "changes,labels",
    [
        ({}, ["2학년이 됐어요", "그대로 1학년이에요", "학적 바꾸기"]),
        ({"year": "4학년"}, ["그대로 4학년이에요", "졸업했어요", "학적 바꾸기"]),
        (
            {"year": "4학년", "college": "건축대학"},
            ["5학년이 됐어요", "그대로 4학년이에요", "졸업했어요", "학적 바꾸기"],
        ),
        ({"year": "6학년", "college": "수의과대학"}, ["그대로 6학년이에요", "졸업했어요", "학적 바꾸기"]),
        (
            {"year": "3학년", "status": "졸업예정"},
            ["4학년이 됐어요", "그대로 3학년이에요", "졸업했어요", "학적 바꾸기"],
        ),
        ({"year": "해당 없음"}, None),
        ({"status": "졸업"}, None),
        ({"year_of": 2027}, None),
    ],
)
def test_the_question_fits_the_student(db, changes, labels):
    phone = add(db, person(**changes))
    assert grade.ask(db, MARCH) == (labels is not None)
    phone.receive()
    if labels:
        phone.screen = phone.inbox[-1]
        assert list(phone.buttons()) == labels


@pytest.mark.parametrize(
    "button,year,status",
    [("그대로", "3학년", "졸업예정"), ("4학년", "4학년", "졸업예정"), ("졸업했어요", "3학년", "졸업")],
)
def test_one_tap_saves_the_answer_and_keeps_everything_else(db, button, year, status):
    before = person(year="3학년", status="졸업예정", excludes=["홍보"], boards=[234, 235])
    phone = add(db, before)
    grade.ask(db, MARCH)
    phone.receive()
    phone.screen = phone.inbox[-1]
    phone.tap(button)
    after = json.loads(db.execute("select profile from people").fetchone()[0])
    assert after == {**before, "year": year, "status": status, "year_of": 2027}


@pytest.fixture
def march(monkeypatch):
    """대화 화면의 오늘을 2027년 3월 2일로 바꾼다."""

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return datetime.fromtimestamp(MARCH, tz)

    monkeypatch.setattr(onboarding, "datetime", Clock)


def test_changing_the_status_first_keeps_the_grade_buttons(db, march):
    phone = add(db, person())
    grade.ask(db, MARCH)
    phone.receive()
    phone.screen = phone.inbox[-1]
    phone.tap("학적 바꾸기", "휴학")
    assert "학적 저장 완료" in phone.text and "1학년 · 휴학" in phone.text
    phone.tap("그대로 1학년")
    after = json.loads(db.execute("select profile from people").fetchone()[0])
    assert (after["year"], after["status"], after["year_of"]) == ("1학년", "휴학", 2027)
    # 이미 답한 뒤에는 학적만 바꿔도 다시 묻지 않는다.
    phone.say("/profile")
    phone.tap("한 항목 수정", "학적", "재학")
    assert "몇 학년" not in phone.text


def test_an_answer_beats_an_edit_that_was_started_earlier(db, march):
    phone = add(db, person())
    phone.say("/profile")
    phone.tap("전체 수정", "유지", "유지")
    with db:  # 2월에 학년까지 답하고 멈췄다.
        draft = json.loads(db.execute("select draft from people").fetchone()[0])
        assert draft["_year_of"] == 2027
        db.execute("update people set draft=?", (json.dumps({**draft, "_year_of": 2026}),))
    grade.ask(db, MARCH)
    phone.receive()
    phone.screen = phone.inbox[-1]
    phone.tap("2학년이 됐어요")
    # 수정 중이던 칸에 다음 글이 저장되지 않는다.
    assert "저장하지 않았어요" in phone.say("국가근로")
    phone.tap("설정 이어하기", "유지", "유지", "유지")
    after = json.loads(db.execute("select profile from people").fetchone()[0])
    assert (after["year"], after["year_of"], after["bio"]) == ("2학년", 2027, "")


def test_two_years_away_offers_every_grade(db):
    phone = add(db, person())
    grade.ask(db, datetime(2028, 3, 2, 12, tzinfo=KST).timestamp())
    assert "1·2·3학년 공지를 모두" in phone.receive()[0]
    phone.screen = phone.inbox[-1]
    assert list(phone.buttons())[:3] == ["2학년이 됐어요", "3학년이 됐어요", "그대로 1학년이에요"]
    phone.tap("2학년이 됐어요")
    after = json.loads(db.execute("select profile from people").fetchone()[0])
    assert (after["year"], after["year_of"]) == ("2학년", 2028)


def test_a_question_lost_to_a_block_is_sent_after_coming_back(db):
    phone = add(db, person())
    grade.ask(db, MARCH)
    with db:
        db.execute("update mail set attempts=8")
        db.execute("update people set state='blocked'")
    assert grade.ask(db, MARCH) == 0
    phone.say("/start")
    assert grade.ask(db, MARCH) == 1
    assert len(phone.receive()) == 1
    assert grade.ask(db, MARCH) == 0


def test_an_old_button_does_not_move_the_grade_again(db):
    phone = add(db, person())
    grade.ask(db, MARCH)
    phone.receive()
    asked = phone.inbox[-1]
    for _ in range(3):
        phone.screen = asked
        phone.tap("2학년이 됐어요")
    assert json.loads(db.execute("select profile from people").fetchone()[0])["year"] == "2학년"
    assert "이미 확인" in phone.text


def test_buttons_from_strangers_and_odd_values_are_safe(db):
    phone = add(db, "{깨진 값")
    assert grade.ask(db, MARCH) == 0
    chat = {"id": 99, "type": "private"}
    for data in ("grade:2:2027", "grade:2:20270", "grade:9:2027", "grade:left:2027"):
        for sender in (chat, {"id": 7, "type": "private"}):
            message = {"chat": sender, "message_id": 1, "text": "x"}
            handle(db, {"callback_query": {"id": "1", "from": sender, "data": data, "message": message}})
    assert phone.db.execute("select count(*) from people where profile='{깨진 값'").fetchone()[0] == 1


@pytest.mark.parametrize("hour,day,due_hour", [(3, 2, 10), (12, 2, None), (23, 3, 10)])
def test_nobody_is_woken_up_at_night(db, hour, day, due_hour):
    add(db, person())
    grade.ask(db, datetime(2027, 3, 2, hour, tzinfo=KST).timestamp())
    due = db.execute("select due from mail").fetchone()[0]
    expected = datetime(2027, 3, day, due_hour, tzinfo=KST).timestamp() if due_hour else 0
    assert due == expected


def test_paused_students_are_asked_after_they_come_back(db):
    add(db, person(), state="paused")
    assert grade.ask(db, MARCH) == 0
    with db:
        db.execute("update people set state='active'")
    assert grade.ask(db, MARCH + 86400 * 30) == 1


def test_the_question_survives_restarts_and_stays_out_of_notices(db):
    phone = add(db, person(), mode="weekly")
    grade.ask(db, MARCH)
    session = CatchupSession(now=MARCH + 86400 * 5)
    session.hold_backlog(db)
    session.flush(db)
    assert grade.ask(db, MARCH + 86400 * 5) == 0
    assert len(phone.receive()) == 1
    found = personal_recent(db, person(), [], date(2027, 3, 5))
    assert "학년 확인" not in found["text"] + phone.say("/search 학년")


def test_asking_ten_thousand_people_is_quick(db):
    with db:
        db.executemany(
            "insert into people(chat,profile) values(?,?)", [(i, json.dumps(person())) for i in range(1, 10001)]
        )
    started = time.monotonic()
    assert grade.ask(db, MARCH) == 10000
    assert grade.ask(db, MARCH) == 0
    assert time.monotonic() - started < 5
