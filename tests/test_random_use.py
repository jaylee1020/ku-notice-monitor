"""장애와 엉뚱한 입력을 무작위로 섞어도 지켜야 하는 약속. 씨앗이 고정되어 있어 늘 같은 순서로 돈다."""

import asyncio
import random
import re
import time
from collections import Counter

import pytest
from test_scenarios import BOARDS, Phone, School

from ku_notice_monitor import __main__ as runtime
from ku_notice_monitor import crawl
from ku_notice_monitor.catchup import CatchupSession
from ku_notice_monitor.dialog import handle
from ku_notice_monitor.store import connect


class Crash(BaseException):
    """프로세스가 그 자리에서 죽는다."""


class ShakySchool(School):
    def __init__(self, dice: random.Random) -> None:
        super().__init__()
        self.dice, self.fail, self.crash = dice, 0.0, 0.0

    async def fetch(self, url: str, headers: dict, robots: bool = False) -> tuple[bytes, str, str]:
        roll = self.dice.random()
        if roll < self.fail:
            raise TimeoutError
        if roll < self.fail + self.crash:
            raise Crash
        return await super().fetch(url, headers, robots)


class ShakyPhone(Phone):
    dice: random.Random
    fail = 0.0

    async def call(self, method: str, **payload):
        if self.dice.random() < self.fail:
            raise runtime.Failure(self.dice.choice([429, 500, 503]))
        return await super().call(method, **payload)


@pytest.mark.parametrize("seed", range(12))
def test_every_notice_arrives_exactly_once_whatever_breaks(tmp_path, monkeypatch, seed):
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    dice = random.Random(seed)
    path = str(tmp_path / "ku.sqlite3")
    phone, school = ShakyPhone(connect(path)), ShakySchool(dice)
    phone.dice = dice
    phone.join("컴퓨터공학부", "2학년", "재학", "장학")
    phone.db.execute("update people set mode=?", (dice.choice(["immediate", "daily"]),))
    phone.db.commit()
    boards = [235, 775, 593]
    for board in boards:
        for i in range(dice.randint(1, 30)):
            school.write(board, f"옛글 {i} 장학생 모집", days_ago=20)

    def visit(after_outage: bool = False) -> None:
        session = CatchupSession()
        if after_outage:
            session.hold_backlog(phone.db)
        for board in boards:
            try:
                guard = session if after_outage else None
                asyncio.run(crawl.collect(phone.db, school, BOARDS[board], catchup=guard))  # type: ignore[arg-type]
            except TimeoutError:
                pass
        session.flush(phone.db)

    visit()
    wanted, age = set(), 15
    for _ in range(6):
        school.fail, school.crash = dice.choice([(0, 0), (0.2, 0), (0, 0.05), (0.1, 0.05)])
        phone.fail = dice.choice([0, 0.3])
        age = max(0, age - dice.randint(0, 3))
        for _ in range(dice.choice([0, 1, 3, 8, 45])):
            name = f"새글{len(wanted):04d}호"
            body = dice.choice(["", "대상: 재학생 " * 3, f"{name} 재단 안내 " * 30])
            school.write(dice.choice(boards), f"{name} 장학생 모집", body, days_ago=age)
            wanted.add(name)
        try:
            visit(after_outage=dice.random() < 0.25)
            phone.receive(at=time.time() + 8 * 86400)
        except Crash:
            phone.db.close()
            phone.db = connect(path)

    school.fail = school.crash = phone.fail = 0
    for _ in range(4):
        visit()
    phone.receive(at=time.time() + 99 * 86400)
    text = "\n".join(str(m["text"]) for m in phone.inbox)
    got = Counter(re.findall(r"새글\d{4}호(?= 장학생)", text))
    phone.db.close()
    assert "옛글" not in text
    assert got == Counter(wanted)


SPOKEN = ["알림 꺼줘", "이번 주 장학금", "컴공 공지", "해지할래요", "3학년이에요"]
INPUTS = (
    "/start /help /profile /search /exclude /digest /settings /preview /check /cancel /unsubscribe /stop /pause "
    "/resume /recent /x 컴퓨터공학부 없는학과 2학년 안녕 🙂 ' % \x00 게시판:없음 기간:7일"
).split(" ") + SPOKEN
INPUTS += ["/search 장학 기간:7일", "/exclude 외국인, 홍보", "/digest weekly 월 8", "/settings 7 7", "가" * 300]


@pytest.mark.parametrize("seed", range(8))
def test_random_taps_and_words_always_get_a_usable_screen(seed):
    dice = random.Random(seed)
    for _ in range(15):
        phone, school = Phone(connect(":memory:")), School()
        school.write(235, "장학생 모집", "대상: 재학생")
        school.visit(phone.db, 235)
        old: list[str] = []
        chat = {"id": 7, "type": "private"}
        for _ in range(40):
            buttons = list(phone.buttons().values())
            data = dice.choice(buttons) if buttons and dice.random() < 0.7 else ""
            if old and dice.random() < 0.1:
                data = dice.choice(old)  # 지난 화면의 버튼
            text = dice.choice(INPUTS)
            message = {"chat": chat, "from": chat, "message_id": 1, "text": phone.text if data else text}
            callback = {"from": chat, "data": data, "message": message}
            result = handle(phone.db, {"callback_query": callback} if data else {"message": message})
            if not result or not result[1]:
                assert data == "srch:noop" or text == "\x00"
                continue
            phone.screen = result[1]
            assert 0 < len(phone.text.encode("utf-16-le")) // 2 <= 4096
            assert phone.buttons(), phone.text
            assert all(1 <= len(value.encode()) <= 64 for value in phone.buttons().values())
            old += phone.buttons().values()
        phone.db.close()
