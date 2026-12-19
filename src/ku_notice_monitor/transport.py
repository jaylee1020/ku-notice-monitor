"""Telegram adapter and single-consumer outbox pump."""

import asyncio
import time
from collections.abc import Awaitable, Callable
from typing import Any

from .bot import Bot
from .delivery import bundle_quiet_items
from .notifier import TelegramDeliveryError, html_to_plain_text
from .state import MAX_DELIVERY_ATTEMPTS
from .storage import Pending, Storage
from .util import next_unmuted_timestamp, now_kst


class Transport:
    def __init__(self, db: Storage, api: Callable[[str, dict], Awaitable[Any]], deadline: float):
        self.db = db
        self.api = api
        self.deadline = deadline
        self.next_chat: dict[int, float] = {}
        self._next_send: float | None = None
        self.counts = {"sent": 0, "failed": 0, "blocked": 0, "updates": 0}

    async def send(self, cid: int, payload: dict) -> None:
        method = "sendMessage"
        if "message_id" in payload:
            method = "editMessageText" if "text" in payload else "editMessageReplyMarkup"
        await self.api(method, {"chat_id": cid, **payload})

    async def slot(self, cid: int, ready: float = 0) -> bool:
        now = time.time()
        if self._next_send is None:
            self._next_send = float(self.db.get("next_send", 0))
        at = max(ready, self._next_send, self.next_chat.get(cid, 0), now)
        if time.monotonic() + (at - now) >= self.deadline:
            return False
        if at > now:
            await asyncio.sleep(at - now)
        return time.monotonic() < self.deadline

    def cooldown(self, cid: int, delay: int = 0, *, persist: bool = True) -> None:
        now = time.time()
        self.next_chat[cid] = now + 1
        self._next_send = now + max(0.04, delay)
        if persist:
            self.db.put("next_send", self._next_send)

    def _deactivate_recipient(self, chat_id: int, error: TelegramDeliveryError) -> None:
        user = self.db.user(chat_id)
        if user:
            user.status = "blocked"
            user.followups["deactivated_reason"] = error.deactivation_reason or "blocked"
            user.followups["deactivated_at"] = now_kst().isoformat()
            self.db.save(user)
        self.counts["blocked"] += 1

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
            if time.monotonic() >= self.deadline:
                break
            if not await self.process_update(bot, update):
                break

    async def process_update(self, bot: Bot, update: dict, *, webhook: bool = False) -> bool:
        """Dispatch one update. False tells the poller to stop after a rate limit."""
        transient = await bot.handle(update, check_offset=False) if webhook else await bot.handle(update)
        self.counts["updates"] += 1
        if not transient:
            return True
        if transient.callback:
            try:
                await self.api("answerCallbackQuery", {"callback_query_id": transient.callback})
            except TelegramDeliveryError as error:
                if error.blocked:
                    with self.db.transaction():
                        self._deactivate_recipient(transient.chat_id, error)
                    return True
                if error.retry_after:
                    with self.db.transaction():
                        self.db.put("retry_after", time.time() + error.retry_after)
                    return False
        if transient.payload and await self.slot(transient.chat_id):
            with self.db.transaction():
                try:
                    await self.send(transient.chat_id, transient.payload)
                except TelegramDeliveryError as error:
                    if error.blocked:
                        self._deactivate_recipient(transient.chat_id, error)
                    elif error.retry_after:
                        self.db.put("retry_after", time.time() + error.retry_after)
                        return False
                self.cooldown(transient.chat_id)
        return True

    async def drain(self) -> None:
        async with self.db.drain_lock:
            await self._drain_locked()

    async def _drain_locked(self) -> None:
        retry_after = float(self.db.get("retry_after", 0))
        self._next_send = float(self.db.get("next_send", 0))
        dirty_next_send = False
        try:
            while time.monotonic() < self.deadline and time.time() >= retry_after:
                items = self.db.next_messages(limit=64, ready_before=time.time() + 1.001)
                if not items:
                    return
                for item in items:
                    if time.monotonic() >= self.deadline or time.time() < retry_after:
                        return
                    if item.ready > time.time() + 1 or not await self.slot(item.chat_id, item.ready):
                        return
                    with self.db.transaction():
                        if item.quiet_start is not None:
                            local_time = now_kst()
                            until = next_unmuted_timestamp(local_time, item.quiet_start, item.quiet_end)
                            if until:
                                self.db.reschedule_quiet(item.chat_id, local_time.timestamp(), until)
                                continue
                        if item.attempts >= MAX_DELIVERY_ATTEMPTS:
                            self.db.finish(item, time.time(), failed=True)
                            self.counts["failed"] += 1
                            continue
                        bundled_items: list[Pending] = [item]
                        send_payload = item.payload
                        if item.quiet_deferred and item.attempts == 0 and item.kind != "reply":
                            candidates = self.db.ready_quiet_deferred(
                                item.chat_id,
                                ready_before=time.time() + 1.001,
                            )
                            if len(candidates) >= 2:
                                send_payload, bundled_items = bundle_quiet_items(candidates)
                        try:
                            await self.send(item.chat_id, send_payload)
                        except TelegramDeliveryError as error:
                            self.cooldown(item.chat_id, persist=False)
                            dirty_next_send = True
                            if error.blocked:
                                self._deactivate_recipient(item.chat_id, error)
                                continue
                            if error.permanent and "message is not modified" in str(error).lower():
                                self.db.finish(item, time.time())
                                continue
                            now = time.time()
                            retry = now + (error.retry_after or min(3600, 30 * 2 ** min(7, item.attempts)))
                            if error.retry_after:
                                retry_after = retry
                                self.db.put("retry_after", retry)
                            if len(bundled_items) > 1:
                                # 묶음 전송 실패 시 개별 재시도로 안전하게 폴백해 손실을 막는다.
                                fallback_due = retry if error.retry_after else (now + 1 if error.permanent else retry)
                                self.db.finish_batch(bundled_items, now, fallback_due)
                            elif item.attempts + 1 >= MAX_DELIVERY_ATTEMPTS:
                                self.db.finish(item, now, failed=True)
                            elif (
                                error.permanent
                                and "parse entities" in str(error).lower()
                                and item.payload.get("parse_mode")
                            ):
                                # Persist the plain variant before retrying, even if this run has no time left.
                                plain = dict(item.payload)
                                plain.pop("parse_mode")
                                plain["text"] = html_to_plain_text(plain["text"])
                                self.db.finish(item, now, now + 1, replacement=plain)
                                continue
                            elif error.permanent:
                                self.db.finish(item, now, failed=True)
                            else:
                                self.db.finish(item, now, retry)
                            self.counts["failed"] += 1
                            if error.retry_after or error.configuration:
                                return
                        else:
                            self.cooldown(item.chat_id, persist=False)
                            dirty_next_send = True
                            if len(bundled_items) > 1:
                                self.db.finish_batch(bundled_items, time.time())
                                self.counts["sent"] += len(bundled_items)
                            else:
                                self.db.finish(item, time.time())
                                self.counts["sent"] += 1
        finally:
            if dirty_next_send and self._next_send is not None:
                with self.db.transaction():
                    self.db.put("next_send", self._next_send)
