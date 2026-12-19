import asyncio
import json
import secrets
import sqlite3
from unittest.mock import AsyncMock, Mock, patch

import pytest
from aiohttp import web

from ku_notice_monitor import service
from ku_notice_monitor.bot import Bot
from ku_notice_monitor.config import load_config
from ku_notice_monitor.storage import SQLiteStorage, User
from ku_notice_monitor.transport import Transport
from ku_notice_monitor.webhook import application


def test_webhook_auth_and_retry():
    dispatch = AsyncMock()
    for invalid in ("", "with space", "a" * 257):
        with pytest.raises(ValueError):
            application(invalid, dispatch)
    secret = secrets.token_urlsafe()
    app = application(secret, dispatch)
    handler = next(iter(app.router.routes())).handler
    request = Mock(content_type="application/json")
    request.read = AsyncMock(return_value=b'{"update_id":7}')
    for values in ([], ["wrong"], [secret, secret]):
        request.headers.getall.return_value = values
        with pytest.raises(web.HTTPForbidden):
            asyncio.run(handler(request))
    request.read.assert_not_awaited()
    request.headers.getall.return_value = [secret]
    for body in (b"{", b"[]", b"{}", b'{"update_id":true}', b'{"update_id":-1}'):
        request.read.return_value = body
        with pytest.raises(web.HTTPBadRequest):
            asyncio.run(handler(request))
    dispatch.assert_not_awaited()
    request.read.return_value = json.dumps({"update_id": 7}).encode()
    assert asyncio.run(handler(request)).status == 200
    dispatch.assert_awaited_once_with({"update_id": 7})
    dispatch.side_effect = RuntimeError
    with pytest.raises(web.HTTPServiceUnavailable):
        asyncio.run(handler(request))


def test_webhook_out_of_order_replay_and_polling_switch():
    with patch("ku_notice_monitor.config.load_dotenv"):
        config = load_config().model_dump()
    db = SQLiteStorage(sqlite3.connect(":memory:"))
    with db.transaction():
        db.save(User(chat_id=1, boards={234}))
        db.put("offset", 5)
    bot = Bot(db, config, set())
    api = AsyncMock()
    transport = Transport(db, api, float("inf"))

    def toggle(uid, board):
        return {
            "update_id": uid,
            "callback_query": {
                "id": str(uid),
                "from": {"id": 1},
                "data": f"board:{board}",
                "message": {"message_id": 1, "chat": {"id": 1, "type": "private"}},
            },
        }

    for update in [toggle(9, 235), toggle(7, 775), toggle(9, 235)]:
        asyncio.run(transport.process_update(bot, update, webhook=True))
    assert db.user(1).boards == {234, 235, 775}
    assert api.await_count == 2
    assert db.get("offset") == 5
    asyncio.run(bot.handle(toggle(8, 240)))
    asyncio.run(bot.handle(toggle(9, 235)))
    assert db.user(1).boards == {234, 235, 775, 240}
    assert db.get("offset") == 10
    db.db.close()


def test_webhook_mode_does_not_poll(tmp_path, monkeypatch):
    monkeypatch.setenv("DATABASE_PATH", str(tmp_path / "test.db"))
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", secrets.token_hex())
    monkeypatch.setenv("TELEGRAM_MODE", "webhook")
    with (
        patch("ku_notice_monitor.config.load_dotenv"),
        patch("ku_notice_monitor.webhook.serve") as serve,
        patch.object(Transport, "poll") as poll,
    ):
        asyncio.run(service.run_service())
        serve.assert_awaited_once()
        poll.assert_not_awaited()
