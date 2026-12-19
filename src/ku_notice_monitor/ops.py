"""Aggregate service events only. Never serialize exceptions or message payloads."""

import asyncio
import json
import time
from typing import Any
from weakref import WeakKeyDictionary

from .notifier import TelegramDeliveryError
from .storage import Storage
from .transport import Transport

STAGES = {"crawl": "크롤링", "ai": "AI 분석", "delivery": "전송"}
INCIDENT_THRESHOLD = 3
MAX_PENDING_ALERTS = 10
MAX_SENDS_PER_RUN = 6
CLAIM_TTL_SECONDS = 60.0

_notify_locks: WeakKeyDictionary[Any, asyncio.Lock] = WeakKeyDictionary()


def _notify_lock(db: Storage) -> asyncio.Lock:
    lock = _notify_locks.get(db)
    if lock is None:
        lock = asyncio.Lock()
        _notify_locks[db] = lock
    return lock


def _non_negative_int(value: Any) -> int:
    return value if isinstance(value, int) and not isinstance(value, bool) and value > 0 else 0


def _trim_queue(queue: list[dict[str, Any]]) -> list[dict[str, Any]]:
    if len(queue) <= MAX_PENDING_ALERTS:
        return queue
    trimmed = queue[-MAX_PENDING_ALERTS:]
    if trimmed and trimmed[0]["kind"] == "recovery" and not trimmed[0]["done"]:
        trimmed = trimmed[1:]
    return trimmed


def _load_queue(raw: Any) -> list[dict[str, Any]]:
    if not raw:
        return []
    if raw is True:
        return [{"id": 1, "kind": "incident", "done": []}]
    if isinstance(raw, list) and all(isinstance(item, int) and not isinstance(item, bool) for item in raw):
        return [{"id": 1, "kind": "incident", "remaining": sorted(set(raw)), "done": []}]
    if not isinstance(raw, list):
        return []
    queue: list[dict[str, Any]] = []
    for index, item in enumerate(raw, 1):
        if not isinstance(item, dict):
            continue
        kind = item.get("kind")
        if kind not in {"incident", "recovery"}:
            continue
        alert_id = _non_negative_int(item.get("id")) or index
        raw_done = item.get("done")
        done = (
            sorted({cid for cid in raw_done if isinstance(cid, int) and not isinstance(cid, bool)})
            if isinstance(raw_done, list)
            else []
        )
        entry: dict[str, Any] = {"id": alert_id, "kind": kind, "done": done}
        remaining = item.get("remaining")
        if isinstance(remaining, list):
            entry["remaining"] = sorted(
                {cid for cid in remaining if isinstance(cid, int) and not isinstance(cid, bool)}
            )
        raw_inflight = item.get("inflight")
        if isinstance(raw_inflight, dict):
            inflight = {
                str(k): float(v)
                for k, v in raw_inflight.items()
                if isinstance(k, str) and isinstance(v, (int, float)) and not isinstance(v, bool)
            }
            if inflight:
                entry["inflight"] = inflight
        queue.append(entry)
    return _trim_queue(queue)


def _pending_admins(alert: dict[str, Any], admins: set[int]) -> list[int]:
    done = set(alert["done"])
    allowed = set(alert["remaining"]) if "remaining" in alert else admins
    return [cid for cid in sorted(admins) if cid in allowed and cid not in done]


def _alert_text(label: str, kind: str) -> str:
    if kind == "recovery":
        return f"✅ {label} 상태가 정상화되었습니다."
    return f"⚠️ {label} {INCIDENT_THRESHOLD}회 연속 실패 또는 일부 실패. 운영 로그를 확인하세요."


def _is_claimed(alert: dict[str, Any], cid: int, now: float) -> bool:
    inflight = alert.get("inflight")
    if not isinstance(inflight, dict):
        return False
    return float(inflight.get(str(cid), 0)) > now


def _claim_admin(db: Storage, key: str, alert_id: int, cid: int, admins: set[int], now: float) -> bool:
    queue = _load_queue(db.get(key))
    if not queue or queue[0]["id"] != alert_id:
        return False
    entry = queue[0]
    if cid not in _pending_admins(entry, admins) or _is_claimed(entry, cid, now):
        return False
    inflight = {k: v for k, v in entry.get("inflight", {}).items() if v > now}
    inflight[str(cid)] = now + CLAIM_TTL_SECONDS
    entry["inflight"] = inflight
    db.put(key, queue)
    return True


def _release_claim(db: Storage, key: str, alert_id: int, cid: int) -> None:
    queue = _load_queue(db.get(key))
    for entry in queue:
        if entry["id"] != alert_id:
            continue
        inflight = entry.get("inflight")
        if isinstance(inflight, dict):
            inflight.pop(str(cid), None)
            if not inflight:
                entry.pop("inflight", None)
        break
    db.put(key, queue)


def _mark_done(db: Storage, key: str, alert_id: int, admins: set[int], cid: int | None = None) -> None:
    queue = _load_queue(db.get(key))
    for index, entry in enumerate(queue):
        if entry["id"] != alert_id:
            continue
        if cid is not None:
            inflight = entry.get("inflight")
            if isinstance(inflight, dict):
                inflight.pop(str(cid), None)
                if not inflight:
                    entry.pop("inflight", None)
            if cid not in entry["done"]:
                entry["done"] = sorted([*entry["done"], cid])
        if not _pending_admins(entry, admins):
            queue.pop(index)
        break
    db.put(key, queue)


def observe(db: Storage, stage: str, status: str, **counts: int) -> None:
    key = f"ops:{stage}"
    pending_key = key + ":pending"
    event = {"stage": stage, "at": time.time(), "status": status, **counts}
    with db.transaction():
        raw_previous = db.get(key)
        previous = raw_previous if isinstance(raw_previous, dict) else {}
        prev_streak = _non_negative_int(previous.get("streak", 0))
        prev_seq = _non_negative_int(previous.get("seq", 0))
        streak = 0 if status == "ok" else prev_streak + 1

        alert_kind: str | None = None
        if streak == INCIDENT_THRESHOLD:
            alert_kind = "incident"
        elif status == "ok" and prev_streak >= INCIDENT_THRESHOLD:
            alert_kind = "recovery"

        seq = prev_seq
        if alert_kind is not None:
            queue = _load_queue(db.get(pending_key))
            seq = max(prev_seq, max((item["id"] for item in queue), default=0)) + 1
            queue.append({"id": seq, "kind": alert_kind, "done": []})
            db.put(pending_key, _trim_queue(queue))

        db.put(key, {**event, "streak": streak, "seq": seq})
    print(json.dumps({**event, "streak": streak}), flush=True)


async def notify(transport: Transport, admins: set[int], *, max_sends: int = MAX_SENDS_PER_RUN) -> None:
    if not admins or max_sends <= 0:
        return
    db = transport.db
    async with _notify_lock(db):
        await _notify_locked(transport, admins, max_sends=max_sends)


async def _notify_locked(transport: Transport, admins: set[int], *, max_sends: int) -> None:
    db = transport.db
    if time.time() < float(db.get("retry_after", 0) or 0):
        return
    sends = 0
    for stage, label in STAGES.items():
        key = f"ops:{stage}:pending"
        while sends < max_sends:
            now = time.time()
            if now < float(db.get("retry_after", 0) or 0):
                return
            queue = _load_queue(db.get(key))
            if not queue:
                break
            alert = queue[0]
            alert_id = alert["id"]
            targets = _pending_admins(alert, admins)
            if not targets:
                with db.transaction():
                    _mark_done(db, key, alert_id, admins)
                continue
            cid = targets[0]
            if _is_claimed(alert, cid, now):
                break
            if not await transport.slot(cid):
                return
            with db.transaction():
                now = time.time()
                if now < float(db.get("retry_after", 0) or 0):
                    return
                if not _claim_admin(db, key, alert_id, cid, admins, now):
                    break
            sends += 1
            try:
                await transport.send(cid, {"text": _alert_text(label, alert["kind"])})
            except TelegramDeliveryError as error:
                if error.retry_after:
                    with db.transaction():
                        until = max(float(db.get("retry_after", 0) or 0), time.time() + error.retry_after)
                        db.put("retry_after", until)
                        transport.cooldown(cid)
                        _release_claim(db, key, alert_id, cid)
                    return
                if not (error.blocked or error.permanent):
                    with db.transaction():
                        transport.cooldown(cid)
                        _release_claim(db, key, alert_id, cid)
                    return
            except BaseException:
                with db.transaction():
                    transport.cooldown(cid)
                    _release_claim(db, key, alert_id, cid)
                raise
            with db.transaction():
                transport.cooldown(cid)
                _mark_done(db, key, alert_id, admins, cid)
