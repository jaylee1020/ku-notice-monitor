"""Aggregate service events only. Never serialize exceptions or message payloads."""

import json
import time
from typing import Any

from .notifier import TelegramDeliveryError
from .storage import Storage
from .transport import Transport

STAGES = {"crawl": "크롤링", "ai": "AI 분석", "delivery": "전송"}
INCIDENT_THRESHOLD = 3


def _non_negative_int(value: Any) -> int:
    return value if isinstance(value, int) and not isinstance(value, bool) and value > 0 else 0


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
        queue.append(entry)
    return queue


def _pending_admins(alert: dict[str, Any], admins: set[int]) -> list[int]:
    done = set(alert["done"])
    allowed = set(alert["remaining"]) if "remaining" in alert else admins
    return [cid for cid in sorted(admins) if cid in allowed and cid not in done]


def _alert_text(label: str, kind: str) -> str:
    if kind == "recovery":
        return f"✅ {label} 상태가 정상화되었습니다."
    return f"⚠️ {label} {INCIDENT_THRESHOLD}회 연속 실패 또는 일부 실패. 운영 로그를 확인하세요."


def _mark_done(db: Storage, key: str, alert_id: int, admins: set[int], cid: int | None = None) -> None:
    queue = _load_queue(db.get(key))
    for index, entry in enumerate(queue):
        if entry["id"] != alert_id:
            continue
        if cid is not None and cid not in entry["done"]:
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
            db.put(pending_key, queue)

        db.put(key, {**event, "streak": streak, "seq": seq})
    print(json.dumps({**event, "streak": streak}), flush=True)


async def notify(transport: Transport, admins: set[int]) -> None:
    db = transport.db
    if not admins or time.time() < float(db.get("retry_after", 0) or 0):
        return
    for stage, label in STAGES.items():
        key = f"ops:{stage}:pending"
        while True:
            if time.time() < float(db.get("retry_after", 0) or 0):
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
            if not await transport.slot(cid):
                return
            try:
                await transport.send(cid, {"text": _alert_text(label, alert["kind"])})
            except TelegramDeliveryError as error:
                if error.retry_after:
                    with db.transaction():
                        until = max(float(db.get("retry_after", 0) or 0), time.time() + error.retry_after)
                        db.put("retry_after", until)
                        transport.cooldown(cid)
                    return
                if not (error.blocked or error.permanent):
                    with db.transaction():
                        transport.cooldown(cid)
                    return
            except BaseException:
                with db.transaction():
                    transport.cooldown(cid)
                raise
            with db.transaction():
                transport.cooldown(cid)
                _mark_done(db, key, alert_id, admins, cid)
