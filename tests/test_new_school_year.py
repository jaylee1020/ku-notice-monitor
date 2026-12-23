"""3월이 지나면 가입할 때 적은 학년이 틀린다. 한 번 묻고, 답하기 전에는 두 학년의 공지를 모두 보낸다."""

import json
import time
from datetime import date, datetime

import pytest
from test_scenarios import Phone

from ku_notice_monitor import grade
from ku_notice_monitor.catchup import CatchupSession
from ku_notice_monitor.dialog import handle
from ku_notice_monitor.search import personal_recent
from ku_notice_monitor.select import Facts, Notice, candidate, match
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
        (4, 2026, "2027-03-05", {4, 5}),
        (6, 2026, "2027-03-05", {6}),
        # 새 학년도에 가입한 사람은 지난 학년도 공지에서도 지금 학년으로 본다.
        (2, 2027, "2027-02-20", {2}),
    ],
)
def test_every_grade_a_student_may_be_in(year, year_of, published, wanted):
    p = person(year=f"{year}학년", year_of=year_of)
    assert {y for y in range(1, 7) if match(p, notice(y, published), Facts(""))} == wanted
    assert {y for y in range(1, 7) if candidate(p, notice(y, published), Facts(""))} == wanted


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
    for data in ("grade:up:2027", "grade:up:20270", "grade:down:2027"):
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
