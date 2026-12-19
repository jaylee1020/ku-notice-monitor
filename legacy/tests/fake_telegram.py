"""Reusable fake Telegram Bot API client for UX unit tests and load tests."""

from collections import deque
from dataclasses import dataclass, field
from typing import Any

from ku_notice_monitor.notifier import _error_from_response


@dataclass
class RecordedCall:
    method: str
    payload: dict[str, Any]
    at: float


class FakeTelegramClient:
    """In-memory Telegram Bot API simulator supporting keyboards, errors, and rate limits."""

    def __init__(
        self,
        *,
        clock: Any = None,
        enforce_rate_limits: bool = False,
        global_rate_per_sec: float = 30.0,
        per_chat_min_interval: float = 1.0,
        scripted_429_at: dict[int, int] | None = None,
    ) -> None:
        self._clock = clock or (lambda: 0.0)
        self.enforce_rate_limits = enforce_rate_limits
        self.global_rate_per_sec = global_rate_per_sec
        self.per_chat_min_interval = per_chat_min_interval
        self.scripted_429_at = dict(scripted_429_at or {})

        self._next_update_id = 1
        self._next_message_id = 100
        self._pending_updates: deque[dict[str, Any]] = deque()
        self.messages: dict[tuple[int, int], dict[str, Any]] = {}
        self.sent: list[RecordedCall] = []
        self.edited: list[RecordedCall] = []
        self.callback_answers: list[str] = []
        self.calls: list[RecordedCall] = []

        self.blocked_chats: set[int] = set()
        self.deleted_chats: dict[int, tuple[int, str]] = {}
        self._chat_last_sent: dict[int, float] = {}
        self._global_window: deque[float] = deque()
        self.rate_limit_violations: list[str] = []
        self.send_attempts = 0

    def push_message(self, chat_id: int, text: str, *, sender_id: int | None = None) -> int:
        uid = self._next_update_id
        self._next_update_id += 1
        mid = self._next_message_id
        self._next_message_id += 1
        self._pending_updates.append(
            {
                "update_id": uid,
                "message": {
                    "message_id": mid,
                    "chat": {"id": chat_id, "type": "private"},
                    "from": {"id": chat_id if sender_id is None else sender_id},
                    "text": text,
                },
            }
        )
        return uid

    def push_callback(
        self,
        chat_id: int,
        data: str,
        *,
        message_id: int | None = None,
        callback_id: str | None = None,
    ) -> int:
        uid = self._next_update_id
        self._next_update_id += 1
        mid = message_id if message_id is not None else self.last_message_id(chat_id) or 100
        self._pending_updates.append(
            {
                "update_id": uid,
                "callback_query": {
                    "id": callback_id or f"cb-{uid}",
                    "data": data,
                    "from": {"id": chat_id},
                    "message": {
                        "message_id": mid,
                        "chat": {"id": chat_id, "type": "private"},
                    },
                },
            }
        )
        return uid

    def last_message(self, chat_id: int) -> dict[str, Any] | None:
        for call in reversed(self.calls):
            if call.method in {"sendMessage", "editMessageText", "editMessageReplyMarkup"}:
                if call.payload.get("chat_id") == chat_id:
                    return call.payload
        return None

    def last_message_id(self, chat_id: int) -> int | None:
        ids = [mid for cid, mid in self.messages if cid == chat_id]
        return max(ids) if ids else None

    def mark_blocked(self, chat_id: int) -> None:
        self.blocked_chats.add(chat_id)

    def mark_deleted(self, chat_id: int, *, code: int = 400, description: str = "Bad Request: chat not found") -> None:
        self.deleted_chats[chat_id] = (code, description)

    def _check_recipient(self, chat_id: int) -> None:
        if chat_id in self.blocked_chats:
            raise _error_from_response(403, {"description": "Forbidden: bot was blocked by the user"})
        if chat_id in self.deleted_chats:
            code, desc = self.deleted_chats[chat_id]
            raise _error_from_response(code, {"description": desc})

    def _check_rate_limits(self, chat_id: int, now: float) -> None:
        if not self.enforce_rate_limits:
            return
        prev = self._chat_last_sent.get(chat_id)
        if prev is not None and now - prev < self.per_chat_min_interval - 1e-6:
            self.rate_limit_violations.append(
                f"per-chat limit violated for {chat_id}: delta={now - prev:.4f}s"
            )
            raise _error_from_response(429, {"description": "Too Many Requests", "parameters": {"retry_after": 1}})
        while self._global_window and now - self._global_window[0] >= 1.0 - 1e-6:
            self._global_window.popleft()
        if len(self._global_window) >= self.global_rate_per_sec:
            self.rate_limit_violations.append(
                f"global rate limit violated: {len(self._global_window) + 1} msgs/sec"
            )
            raise _error_from_response(429, {"description": "Too Many Requests", "parameters": {"retry_after": 1}})
        self._chat_last_sent[chat_id] = now
        self._global_window.append(now)

    async def call(self, method: str, payload: dict[str, Any]) -> Any:
        now = float(self._clock())
        record = RecordedCall(method, dict(payload), now)
        self.calls.append(record)

        if method == "getUpdates":
            offset = int(payload.get("offset", 0))
            limit = int(payload.get("limit", 100))
            out: list[dict[str, Any]] = []
            while self._pending_updates and len(out) < limit:
                item = self._pending_updates.popleft()
                if item["update_id"] >= offset:
                    out.append(item)
            return out

        if method == "answerCallbackQuery":
            cb_id = str(payload.get("callback_query_id", ""))
            self.callback_answers.append(cb_id)
            return True

        chat_id = int(payload["chat_id"])
        self.send_attempts += 1
        if self.send_attempts in self.scripted_429_at:
            retry_after = self.scripted_429_at.pop(self.send_attempts)
            raise _error_from_response(
                429,
                {"description": "Too Many Requests", "parameters": {"retry_after": retry_after}},
            )

        self._check_recipient(chat_id)
        self._check_rate_limits(chat_id, now)

        if method == "sendMessage":
            mid = self._next_message_id
            self._next_message_id += 1
            stored = {"message_id": mid, **payload}
            self.messages[(chat_id, mid)] = stored
            self.sent.append(record)
            return stored

        if method in {"editMessageText", "editMessageReplyMarkup"}:
            mid = int(payload["message_id"])
            stored = dict(self.messages.get((chat_id, mid), {"message_id": mid, "chat_id": chat_id}))
            stored.update(payload)
            self.messages[(chat_id, mid)] = stored
            self.edited.append(record)
            return stored

        raise AssertionError(f"Unsupported Telegram method in fake client: {method}")


@dataclass
class VirtualClock:
    """Deterministic virtual clock for fast rate-limit simulation."""

    now: float = 1_700_000_000.0
    sleeps: list[float] = field(default_factory=list)

    def time(self) -> float:
        return self.now

    def monotonic(self) -> float:
        return self.now

    async def sleep(self, seconds: float) -> None:
        if seconds > 0:
            self.sleeps.append(seconds)
            self.now += seconds
