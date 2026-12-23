"""하루·주간 요약으로 받는 학생에게 마감이 지난 뒤에 공지가 가면 안 된다."""

import asyncio
import json
from datetime import date, datetime

import pytest

from ku_notice_monitor import __main__ as runtime
from ku_notice_monitor.dialog import handle
from ku_notice_monitor.select import Notice, local_facts, publish
from ku_notice_monitor.store import AHEAD_OF_DIGEST, KST, connect, delivery_due, next_digest_due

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
    due = delivery_due(now, mode, hour, day, deadline, "2026-12-08")
    assert due == (AHEAD_OF_DIGEST if ahead else next_digest_due(now, mode, hour, day))
    assert delivery_due(now, "immediate", hour, day, deadline, "2026-12-08") == 0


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


def test_failed_early_notice_is_tried_again(clock):
    student = Student("weekly", 9)
    student.post(1, "동계 재단 장학생 모집", "신청기간: 2026. 12. 11. 18:00까지")
    working = student.call

    async def down(method: str, **payload):
        raise runtime.Failure(503)

    student.call = down  # type: ignore[method-assign]
    assert asyncio.run(runtime.drain(student.db, student))  # type: ignore[arg-type]
    student.call = working  # type: ignore[method-assign]
    clock(datetime(2026, 12, 8, 14, 1, tzinfo=KST))
    assert "동계" in student.receive()[0]["text"]


def test_menu_says_that_closing_notices_come_first(clock):
    student = Student("weekly", 9)
    chat = {"id": 1, "type": "private"}
    answer = handle(student.db, {"message": {"chat": chat, "from": chat, "text": "/digest"}})
    assert answer and "바로 보내요" in answer[1]["text"]
    assert date(2026, 12, 14).strftime("%m/%d") in answer[1]["text"]
