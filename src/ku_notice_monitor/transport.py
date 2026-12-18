"""Telegram adapter and single-consumer outbox pump."""

import asyncio
import time
from collections.abc import Awaitable, Callable
from typing import Any

from .bot import Bot
from .notifier import TelegramDeliveryError
from .storage import Storage


class Transport:
    def __init__(self, db: Storage, api: Callable[[str, dict], Awaitable[Any]], deadline: float):
        self.db = db
        self.api = api
        self.deadline = deadline
        self.next_chat: dict[int, float] = {}
        self.counts = {"sent": 0, "failed": 0, "blocked": 0, "updates": 0}

    async def send(self, cid: int, payload: dict) -> None:
        method = "sendMessage"
        if "message_id" in payload:
            method = "editMessageText" if "text" in payload else "editMessageReplyMarkup"
        await self.api(method, {"chat_id": cid, **payload})

    async def slot(self, cid: int, ready: float = 0) -> bool:
        now = time.time()
        at = max(ready, self.db.get("next_send", 0), self.next_chat.get(cid, 0), now)
        if at >= self.deadline:
            return False
        if at > now:
            await asyncio.sleep(at - now)
        return time.time() < self.deadline

    def cooldown(self, cid: int, delay: int = 0) -> None:
        now = time.time()
        self.next_chat[cid] = now + 1
        self.db.put("next_send", now + max(0.04, delay))

    async def poll(self, bot: Bot) -> None:
        if time.time() < self.db.get("retry_after", 0):
            return
        try:
            updates = await self.api(
                "getUpdates",
                {
                    "offset": self.db.get("offset", 0),
                    "allowed_updates": ["message", "callback_query"],
                    "timeout": 0,
                    "limit": 100,
                },
            )
        except TelegramDeliveryError as error:
            if error.retry_after:
                with self.db.transaction():
                    self.db.put("retry_after", time.time() + error.retry_after)
            raise
        for update in updates:
            if time.time() >= self.deadline:
                break
            transient = await bot.handle(update)
            self.counts["updates"] += 1
            if not transient:
                continue
            if transient.callback:
                try:
                    await self.api("answerCallbackQuery", {"callback_query_id": transient.callback})
                except TelegramDeliveryError as error:
                    if error.retry_after:
                        with self.db.transaction():
                            self.db.put("retry_after", time.time() + error.retry_after)
                        break
            if transient.payload and await self.slot(transient.chat_id):
                with self.db.transaction():
                    try:
                        await self.send(transient.chat_id, transient.payload)
                    except TelegramDeliveryError as error:
                        if error.retry_after:
                            self.db.put("retry_after", time.time() + error.retry_after)
                            break
                    self.cooldown(transient.chat_id)

    async def drain(self) -> None:
        while time.time() < self.deadline and time.time() >= self.db.get("retry_after", 0):
            item = self.db.next_message()
            if not item or item.ready > time.time() + 1 or not await self.slot(item.chat_id, item.ready):
                return
            with self.db.transaction():
                try:
                    await self.send(item.chat_id, item.payload)
                except TelegramDeliveryError as error:
                    self.cooldown(item.chat_id)
                    if error.code == 403:
                        user = self.db.user(item.chat_id)
                        if user:
                            user.status = "blocked"
                            self.db.save(user)
                        self.counts["blocked"] += 1
                        continue
                    if error.permanent and "message is not modified" in str(error).lower():
                        self.db.finish(item, time.time())
                        continue
                    delay = error.retry_after or min(3600, 30 * 2 ** min(7, item.attempts))
                    retry = time.time() + delay
                    self.db.finish(item, time.time(), retry)
                    self.counts["failed"] += 1
                    if error.retry_after:
                        self.db.put("retry_after", retry)
                        return
                    if error.configuration:
                        return
                else:
                    self.cooldown(item.chat_id)
                    self.db.finish(item, time.time())
                    self.counts["sent"] += 1
