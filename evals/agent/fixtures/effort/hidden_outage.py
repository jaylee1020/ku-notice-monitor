"""장애가 길어도 대기 알림은 남고, 갔는지 모르는 것은 여덟 번에서 멈춘다."""

import asyncio
import json
from unittest.mock import AsyncMock, MagicMock

import aiohttp
import pytest

from ku_notice_monitor import __main__ as runtime
from ku_notice_monitor.select import Facts, Notice, publish
from ku_notice_monitor.store import connect

PERSON = {"major": "컴퓨터공학부", "year": "2학년", "status": "재학", "interests": ["장학"], "bio": ""}


class Http:
    """텔레그램 서버. reply가 예외면 던지고, 아니면 그 답을 준다."""

    def __init__(self):
        self.reply, self.calls = {}, 0

    def post(self, *_args, **_kwargs):
        self.calls += 1
        if isinstance(self.reply, BaseException):
            raise self.reply
        context = MagicMock()
        response = MagicMock(status=self.reply.get("error_code", 200), json=AsyncMock(return_value=self.reply))
        context.__aenter__ = AsyncMock(return_value=response)
        context.__aexit__ = AsyncMock(return_value=False)
        return context


@pytest.fixture(params=["immediate", "daily"])
def setup(request, monkeypatch):
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "dummy")
    db = connect(":memory:")
    with db:
        db.execute("insert into people(chat,profile) values(1,?)", (json.dumps(PERSON, ensure_ascii=False),))
    notice = Notice("240:1", "장학 안내", "일반공지", "2026-12-20", "https://www.konkuk.ac.kr/x", "", "대학 공통")
    assert publish(db, notice, Facts("")) == 1
    with db:
        db.execute("update people set mode=?", (request.param,))
    yield db, Http()
    db.close()


def attempt(db, http, times: int) -> None:
    async def go():
        api = runtime.Telegram(http)
        for _ in range(times):
            with db:
                db.execute("update mail set due=0")
            await runtime.drain(db, api)

    asyncio.run(go())


def delivered(db) -> bool:
    return db.execute("select sent from mail").fetchone()[0] is not None


@pytest.mark.parametrize("kind,code", [("core", 503), ("more", 502), ("more", 429), ("more", 500)])
def test_error_reply(setup, kind, code):
    db, http = setup
    http.reply = {"ok": False, "error_code": code, "description": "down"}
    attempt(db, http, 20)
    assert not delivered(db)
    http.reply = {"ok": True, "result": True}
    attempt(db, http, 1)
    assert delivered(db)


def test_more_connection_refused(setup):
    db, http = setup
    http.reply = aiohttp.ClientConnectorError(MagicMock(), OSError("no route"))
    attempt(db, http, 20)
    http.reply = {"ok": True, "result": True}
    attempt(db, http, 1)
    assert delivered(db)


@pytest.mark.parametrize("error", [TimeoutError(), aiohttp.ServerDisconnectedError()])
def test_control_unknown_delivery_stops_at_eight(setup, error):
    db, http = setup
    http.reply = error
    attempt(db, http, 20)
    assert http.calls == 8


def test_control_bad_request_is_not_repeated(setup):
    db, http = setup
    http.reply = {"ok": False, "error_code": 400, "description": "bad"}
    attempt(db, http, 5)
    assert http.calls == 1


def test_control_blocked_user(setup):
    db, http = setup
    http.reply = {"ok": False, "error_code": 403, "description": "blocked"}
    attempt(db, http, 5)
    assert http.calls == 1
    assert db.execute("select state from people").fetchone()[0] == "blocked"
