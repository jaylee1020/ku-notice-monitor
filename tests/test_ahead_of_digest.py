"""하루·주간 요약으로 받는 학생에게 마감이 지난 뒤에 공지가 가면 안 된다."""

import asyncio
import json
from dataclasses import replace
from datetime import date, datetime

import pytest

from ku_notice_monitor import __main__ as runtime
from ku_notice_monitor.dialog import handle
from ku_notice_monitor.select import Notice, local_facts, publish
from ku_notice_monitor.store import AHEAD_OF_DIGEST, KST, connect, delivery_due, hurry, next_digest_due

TUESDAY = datetime(2026, 12, 8, 14, tzinfo=KST)
PROFILE = dict(major="컴퓨터공학부", college="공과대학", year="3학년", status="재학", interests=["장학"], bio="")


class Student:
    def __init__(self, mode: str, hour: int, day: int = 0):
        self.db = connect(":memory:")
        self.inbox: list[dict] = []
        with self.db:
            self.db.execute(
                "insert into people(chat,state,profile,mode,digest_hour,digest_day) values(1,'active',?,?,?,?)",
                (json.dumps(PROFILE, ensure_ascii=False), mode, hour, day),
            )

    async def call(self, method: str, **payload):
        self.inbox.append(payload)
        return True

    def post(self, number: int, title: str, body: str, published: str = "2026-12-08") -> None:
        n = Notice(f"235:{number}", title, "장학공지", published, "https://www.konkuk.ac.kr/1", body)
        with self.db:
            publish(self.db, n, local_facts(n))

    def receive(self) -> list[dict]:
        before = len(self.inbox)
        while asyncio.run(runtime.drain(self.db, self)):  # type: ignore[arg-type]
            pass
        return self.inbox[before:]

    def queued(self) -> int:
        return self.db.execute("select count(*) from mail").fetchone()[0]

    def say(self, text: str) -> None:
        chat = {"id": 1, "type": "private"}
        handle(self.db, {"message": {"chat": chat, "from": chat, "text": text}})


@pytest.fixture
def clock(monkeypatch):
    """지금 시각을 정한다."""

    def at(moment: datetime) -> None:
        monkeypatch.setattr("time.time", lambda: moment.timestamp())

    at(TUESDAY)
    return at


@pytest.mark.parametrize(
    ("mode", "hour", "day", "deadline", "ahead"),
    [
        ("weekly", 9, 0, "12월 11일(금)", True),
        ("weekly", 9, 0, "12월 14일(월) 18:00", True),  # 요약이 가는 날 마감
        ("weekly", 9, 0, "12월 15일(화)", False),
        ("daily", 21, 0, "12월 8일(화) 18:00", True),
        ("daily", 21, 0, "12월 9일(수)", False),
        ("daily", 9, 0, "12월 9일(수)", True),
        ("weekly", 9, 0, "12월 7일(월)", False),  # 이미 지난 마감은 서두를 까닭이 없다.
        ("weekly", 9, 0, "", False),
        ("weekly", 9, 0, "학년마다 달라요", False),
        ("weekly", 9, 0, "예산 소진 시까지", False),
    ],
)
def test_send_time(mode, hour, day, deadline, ahead):
    now = TUESDAY.timestamp()
    user = dict(mode=mode, digest_hour=hour, digest_day=day, start=None, end=None)
    due = delivery_due(now, user, deadline, "2026-12-08")  # type: ignore[arg-type]
    assert due == (AHEAD_OF_DIGEST if ahead else next_digest_due(now, mode, hour, day))
    assert delivery_due(now, user | {"mode": "immediate"}, deadline, "2026-12-08") == 0  # type: ignore[arg-type]


def test_digest_held_by_quiet_hours_counts_from_when_it_arrives():
    """매일 23시 요약에 22시~8시 방해 금지면 요약은 다음 날 8시에 온다."""
    now = TUESDAY.timestamp()
    user = dict(mode="daily", digest_hour=23, digest_day=0, start=22, end=8)
    assert delivery_due(now, user, "12월 9일(수) 09:00", "2026-12-08") == AHEAD_OF_DIGEST  # type: ignore[arg-type]
    assert delivery_due(now, user, "12월 10일(목)", "2026-12-08") > 0  # type: ignore[arg-type]
    user["start"] = 0
    assert delivery_due(now, user, "12월 9일(수) 09:00", "2026-12-08") > 0  # type: ignore[arg-type]


def test_weekly_student_gets_a_closing_notice_now_and_the_rest_on_monday(clock):
    student = Student("weekly", 9)
    student.post(1, "동계 재단 장학생 모집", "신청기간: 2026. 12. 11. 18:00까지")
    student.post(2, "봄학기 재단 장학생 모집", "신청기간: 2027. 1. 20.까지")
    first = student.receive()
    assert len(first) == 1 and "동계" in first[0]["text"] and "먼저 보내요" in first[0]["text"]
    assert "up:" in str(first[0]["reply_markup"])
    clock(datetime(2026, 12, 14, 9, 0, 1, tzinfo=KST))
    monday = student.receive()
    assert len(monday) == 1 and monday[0]["text"].startswith("📬") and "봄학기" in monday[0]["text"]
    assert "동계" not in monday[0]["text"] and "먼저 보내요" not in monday[0]["text"]


@pytest.mark.parametrize(
    ("title", "body", "ahead"),
    [
        ("동계 재단 장학생 모집", "모집기간: 12/11(금) 오전 10시 구글폼 오픈!!", True),
        ("동계 재단 장학생 모집", "신청기간: 12. 11.(금) 10:00부터 선착순", True),
        ("동계 재단 장학생 모집", "신청 시작: 12. 11.(금) 10:00", True),
        ("동계 재단 장학생 모집", "12월 11일(금) 10시부터 신청을 받습니다. 선착순입니다.", True),
        ("동계 재단 장학생 모집(12/11 10시 신청 오픈)", "", True),
        ("동계 장학생 모집", "1차 신청: 12. 7.(월) 10:00부터 선착순\n2차 신청: 12. 11.(금) 10:00부터 선착순", True),
        ("동계 재단 장학생 모집", "신청일시: 12. 11.(금) 10:00 (선착순 30명)", True),
        ("동계 재단 장학생 모집", "신청 개시: 12. 11.(금) 10:00", True),
        ("동계 재단 장학생 모집", "상담 예약 시작: 12. 11.(금) 10:00", True),
        ("동계 재단 장학생 모집", "신청기간: 12. 7.(월) 10:00부터 선착순", False),
        ("동계 재단 장학생 모집", "선착순 신청 시작: 12. 11.(금) 10:00\n신청 마감: 12. 31.(목)", True),
        ("동계 재단 장학생 모집", "신청 시작: 12. 11.(금) 10:00\n신청 마감: 12. 31.(목)", False),
        ("동계 재단 장학생 모집", "12. 11.(금)부터 장학금을 신청할 수 없습니다", False),
        ("동계 재단 장학생 모집", "근무기간: 12. 11.(금)부터\n신청방법: 이메일", False),
        ("동계 재단 장학생 모집", "교육기간: 12. 11.(금)부터 (신청자에 한함)", False),
        ("동계 재단 장학생 모집", "12. 11.(금)부터 장학금 신청 화면이 바뀝니다", False),
        ("동계 재단 장학생 모집", "신청기간: 12. 18.(금) 10:00부터 선착순", False),
        ("동계 재단 장학생 모집", "교육은 12. 11.(금)부터 시작합니다", False),
        ("동계 재단 장학생 모집", "신청기간: 12. 11.(금) 10:00 ~ 12. 31.(목)", False),
    ],
)
def test_weekly_student_hears_before_first_come_sign_up_opens(clock, title, body, ahead):
    student = Student("weekly", 9)
    student.post(1, title, body)
    got = student.receive()
    assert ["신청이 열리는 날에 맞춰 요약보다 먼저 보내요." in m["text"] for m in got] == [True] * ahead


def test_a_copy_that_opens_at_another_time_is_sent_too(clock):
    student = Student("weekly", 9)
    text = " 선착순\n재단에서 동계 장학생을 모집합니다. 지원 대상은 재학생이며 성적과 소득을 함께 봅니다." * 3
    student.post(1, "동계 재단 장학생 모집 안내", "신청기간: 12. 11.(금) 10:00부터" + text)
    for number, hour in ((2, 10), (3, 14)):
        n = Notice(
            f"23{number + 6}:{number}",
            "동계 재단 장학생 모집 안내",
            "학생생활",
            "2026-12-08",
            "https://www.konkuk.ac.kr/2",
            f"신청기간: 12. 11.(금) {hour}:00부터{text}",
        )
        with student.db:
            assert publish(student.db, n, local_facts(n)) == (hour == 14)


REST = " 재단에서 동계 장학생을 모집합니다. 지원 대상은 재학생이며 성적과 소득을 함께 봅니다." * 4


@pytest.mark.parametrize(
    ("first", "second"),
    [
        ("신청기간: 12. 11.(금) 10:00 ~ 12. 31.(목)", "신청기간: 12. 11.(금) 10:00부터"),
        ("신청기간: 12. 11.(금) 10:00부터", "신청기간: 12. 11.(금) 10:00 ~ 12. 31.(목)"),
        ("1차 신청: 12. 8.(화) 10:00부터, 2차 신청: 12. 11.(금) 10:00부터",) * 2,
    ],
)
def test_the_same_notice_is_sent_once_whichever_date_was_read(clock, first, second):
    student = Student("immediate", 9)
    student.post(1, "동계 재단 장학생 모집 안내", first + REST)
    student.post(2, "동계 재단 장학생 모집 안내", second + REST, "2026-12-09")
    assert student.queued() == 1


def test_days_that_differ_by_grade_are_told_before_the_first_one(clock):
    student = Student("weekly", 9)
    days = "가. 4학년: 12. {}. 09:30 ~ 17:00\n나. 3학년: 12. {}. 09:30 ~ 17:00"
    student.post(1, "동계 재단 장학생 신청 안내", "1. 신청 일정\n" + days.format(10, 11))
    student.post(2, "하계 재단 장학생 신청 안내", "1. 신청 일정\n" + days.format(21, 22))
    got = student.receive()
    assert ["동계" in m["text"] and "마감이 가까워" in m["text"] for m in got] == [True]


def test_card_says_when_sign_up_opens(clock):
    student = Student("weekly", 9)
    student.post(1, "동계 재단 장학생 모집", "12월 11일(금) 10시부터 신청을 받습니다. 선착순입니다.")
    assert "🗓 신청 시작 · 12월 11일(금) 10시\n신청이 열리는 날에 맞춰" in student.receive()[0]["text"]
    student.post(2, "하계 재단 장학생 모집", "신청 시작: 12. 11.(금) 10:00")
    assert student.receive()[0]["text"].count("신청 시작") == 1


def test_card_names_the_round_that_is_still_to_open(clock):
    student = Student("weekly", 9)
    text = "신청기간: 12. 7.(월) 10:00부터 선착순\n대상: 재학생\n2차 신청: 12. 11.(금) 10:00부터 선착순"
    student.post(1, "동계 재단 장학생 모집", text)
    got = student.receive()[0]["text"]
    assert "신청 시작: 12. 7." in got and "🗓 신청 시작 · 12월 11일(금) 10:00" in got


def test_copies_without_a_readable_deadline_are_told_apart_by_opening_time(clock):
    student = Student("immediate", 9)
    for number, hour in ((1, 10), (2, 14)):
        n = Notice(
            f"23{number + 4}:1",
            "동계 재단 장학생 모집 안내",
            "장학공지",
            "2026-12-08",
            "https://www.konkuk.ac.kr/1",
            f"신청기간: 12. 11.(금) {hour}:00부터 선착순 마감 시까지" + REST,
        )
        with student.db:
            publish(student.db, n, replace(local_facts(n), deadline="선착순 마감 시까지"))
    assert student.queued() == 2


def test_already_open_notice_does_not_claim_to_be_in_time(clock):
    student = Student("weekly", 9)
    student.post(1, "동계 재단 장학생 모집", "신청기간: 12. 11.(금) 10:00부터 선착순")
    student.say("/pause")
    clock(datetime(2026, 12, 16, 9, tzinfo=KST))
    student.say("/resume")
    assert "먼저 보내요" not in student.receive()[0]["text"]


def test_unreadable_deadline_does_not_hide_the_date_in_the_body(clock):
    """AI가 "예산 소진 시까지"라고만 적어도 본문에 적힌 날짜에 맞춘다."""
    student = Student("weekly", 9)
    n = Notice(
        "235:1",
        "동계 재단 장학생 모집",
        "장학공지",
        "2026-12-08",
        "https://www.konkuk.ac.kr/1",
        "신청기간: 12. 11.(금) 18:00까지 (예산 소진 시 마감)",
    )
    with student.db:
        publish(student.db, n, replace(local_facts(n), deadline="예산 소진 시까지"))
    assert "마감이 가까워 요약보다 먼저 보내요." in student.receive()[0]["text"]


def test_changing_to_a_later_digest_pulls_forward_an_opening_day(clock):
    student = Student("daily", 21)
    student.post(1, "동계 재단 장학생 모집", "신청기간: 12. 11.(금) 10:00부터 선착순")
    assert student.receive() == []
    student.say("/digest weekly 월 9")
    assert ["신청이 열리는 날" in m["text"] for m in student.receive()] == [True]


def test_closing_notice_still_waits_for_quiet_hours(clock):
    student = Student("weekly", 9)
    student.db.execute("update people set start=13,end=16")
    student.post(1, "동계 재단 장학생 모집", "신청기간: 2026. 12. 11. 18:00까지")
    assert student.receive() == []
    clock(datetime(2026, 12, 8, 16, tzinfo=KST))
    assert len(student.receive()) == 1


def test_changing_to_a_later_digest_does_not_bury_a_waiting_notice(clock):
    student = Student("daily", 21)
    student.post(1, "동계 재단 장학생 모집", "신청기간: 2026. 12. 11. 18:00까지")
    student.post(2, "봄학기 재단 장학생 모집", "신청기간: 2027. 1. 20.까지")
    assert student.receive() == []
    student.say("/digest weekly 월 9")
    assert ["동계" in m["text"] for m in student.receive()] == [True]
    student.say("/digest off")
    assert ["봄학기" in m["text"] for m in student.receive()] == [True]


def test_several_closing_notices_all_come_as_single_cards(clock):
    student = Student("weekly", 9)
    for number in range(3):
        student.post(number, f"{number}호 재단 장학생 모집", "신청기간: 2026. 12. 11. 18:00까지")
    got = []
    for second in range(6):
        clock(datetime(2026, 12, 8, 14, 0, second, tzinfo=KST))
        got += student.receive()
    assert len(got) == 3
    assert all("먼저 보내요" in m["text"] and "up:" in str(m["reply_markup"]) for m in got)


def test_notices_queued_before_the_rule_or_before_a_new_setting_are_pulled_forward(clock):
    student = Student("weekly", 9)
    student.post(1, "동계 재단 장학생 모집", "신청기간: 2026. 12. 11. 18:00까지")
    student.post(2, "봄학기 재단 장학생 모집", "신청기간: 2027. 1. 20.까지")
    monday = datetime(2026, 12, 14, 9, tzinfo=KST).timestamp()
    student.db.execute("update mail set due=?", (monday,))
    assert hurry(student.db) == 1
    assert hurry(student.db) == 0
    assert ["동계" in m["text"] for m in student.receive()] == [True]
    assert student.db.execute("select due from mail where sent is null").fetchone()[0] == monday


def test_changing_the_digest_after_a_failed_attempt_keeps_the_notice_early(clock):
    student = Student("weekly", 9)
    student.post(1, "동계 재단 장학생 모집", "신청기간: 2026. 12. 11. 18:00까지")
    student.db.execute("update mail set attempts=1,due=-?", (TUESDAY.timestamp() + 4,))
    student.say("/digest weekly 월 12")
    assert ["먼저 보내요" in m["text"] for m in student.receive()] == [True]


def test_rest_of_a_long_digest_stays_in_the_digest(clock):
    student = Student("weekly", 9)
    student.db.execute("update people set mode='daily'")
    for number in range(30):
        student.post(number, f"{number}호 재단 장학생 모집 " + "가" * 100, "신청기간: 2026. 12. 18.까지\n" + "나" * 200)
    student.db.execute("update people set mode='weekly'")
    monday = datetime(2026, 12, 14, 9, 0, 1, tzinfo=KST)
    student.db.execute("update mail set due=?", (monday.timestamp() - 1,))
    got = []
    for second in range(8):
        clock(monday.replace(second=second + 1))
        hurry(student.db)
        got += student.receive()
        hurry(student.db)
    assert len(got) > 1 and all(m["text"].startswith("📬") for m in got)


def test_closed_notice_does_not_claim_to_be_early(clock):
    student = Student("weekly", 9)
    student.post(1, "동계 재단 장학생 모집", "신청기간: 2026. 12. 11. 18:00까지")
    student.say("/pause")
    assert student.receive() == []
    clock(datetime(2026, 12, 16, 9, tzinfo=KST))
    student.say("/resume")
    text = student.receive()[0]["text"]
    assert "마감 지났어요" in text and "먼저 보내요" not in text


def test_failed_early_notice_is_tried_again(clock):
    student = Student("weekly", 9)
    student.post(1, "동계 재단 장학생 모집", "신청기간: 2026. 12. 11. 18:00까지")
    working = student.call

    async def down(method: str, **payload):
        raise runtime.Failure(503)

    student.call = down  # type: ignore[method-assign]
    assert asyncio.run(runtime.drain(student.db, student))  # type: ignore[arg-type]
    student.call = working  # type: ignore[method-assign]
    assert student.receive() == []  # 바로 되풀이하지 않는다.
    clock(datetime(2026, 12, 8, 14, 1, tzinfo=KST))
    assert "먼저 보내요" in student.receive()[0]["text"]


def test_menu_says_that_closing_notices_come_first(clock):
    student = Student("weekly", 9)
    chat = {"id": 1, "type": "private"}
    answer = handle(student.db, {"message": {"chat": chat, "from": chat, "text": "/digest"}})
    assert answer and "바로 보내요" in answer[1]["text"]
    assert date(2026, 12, 14).strftime("%m/%d") in answer[1]["text"]
