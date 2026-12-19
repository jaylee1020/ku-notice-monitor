"""Single-process Telegram webhook and periodic collection worker."""

import asyncio
import hmac
import json
import logging
import os
import re
import time
from collections.abc import Awaitable, Callable

from aiohttp import web

from .bot import Bot
from .transport import Transport


def application(secret: str, dispatch: Callable[[dict], Awaitable[None]]) -> web.Application:
    if not re.fullmatch(r"[A-Za-z0-9_-]{1,256}", secret):
        raise ValueError("Invalid or missing TELEGRAM_WEBHOOK_SECRET")

    async def receive(request: web.Request) -> web.Response:
        tokens = request.headers.getall("X-Telegram-Bot-Api-Secret-Token", [])
        if len(tokens) != 1 or not hmac.compare_digest(tokens[0].encode(), secret.encode()):
            raise web.HTTPForbidden()
        if request.content_type != "application/json":
            raise web.HTTPUnsupportedMediaType()
        try:
            update = json.loads(await request.read())
        except (ValueError, RecursionError):
            raise web.HTTPBadRequest() from None
        if not isinstance(update, dict) or type(update.get("update_id")) is not int:
            raise web.HTTPBadRequest()
        if not 0 <= update["update_id"] < 2**63 - 1:
            raise web.HTTPBadRequest()
        try:
            await dispatch(update)
        except Exception as exc:
            logging.error("Webhook dispatch failed (%s)", type(exc).__name__)
            raise web.HTTPServiceUnavailable() from None
        return web.Response(status=200)

    app = web.Application(client_max_size=1024**2)
    app.router.add_post("/telegram", receive)
    return app


async def serve(transport: Transport, bot: Bot, cycle: Callable[[], Awaitable[None]], budget: int) -> None:
    # SQLite transactions span awaits. Keep request and worker transactions disjoint.
    lock = asyncio.Lock()

    async def dispatch(update: dict) -> None:
        async with asyncio.timeout(budget):
            async with lock:
                if time.time() < transport.db.get("retry_after", 0):
                    raise TimeoutError
                transport.deadline = time.monotonic() + budget
                await transport.process_update(bot, update, webhook=True)

    app = application(os.getenv("TELEGRAM_WEBHOOK_SECRET", ""), dispatch)
    runner = web.AppRunner(app, access_log=None)
    await runner.setup()
    try:
        await web.TCPSite(runner, "127.0.0.1", int(os.getenv("WEBHOOK_PORT", "8080"))).start()
        while True:
            delay = 1
            async with lock:
                try:
                    await cycle()
                except Exception as exc:
                    delay = 30
                    logging.error("Webhook worker failed (%s)", type(exc).__name__)
            await asyncio.sleep(delay)
    finally:
        await runner.cleanup()
