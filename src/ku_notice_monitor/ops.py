"""Aggregate service events only. Never serialize exceptions or message payloads."""

import json
import time

from .notifier import TelegramDeliveryError
from .storage import Storage
from .transport import Transport

STAGES = {"crawl": "크롤링", "ai": "AI 분석", "delivery": "전송"}


def observe(db: Storage, stage: str, status: str, **counts: int) -> None:
    key = f"ops:{stage}"
    event = {"stage": stage, "at": time.time(), "status": status, **counts}
    with db.transaction():
        previous = db.get(key, {})
        streak = 0 if status == "ok" else previous.get("streak", 0) + 1
        db.put(key, {**event, "streak": streak})
        if streak == 3:
            db.put(key + ":pending", True)
        elif not streak:
            db.put(key + ":pending", False)
    print(json.dumps({**event, "streak": streak}), flush=True)


async def notify(transport: Transport, admins: set[int]) -> None:
    db = transport.db
    for stage, label in STAGES.items():
        key = f"ops:{stage}:pending"
        if not admins or not db.get(key) or time.time() < db.get("retry_after", 0):
            continue
        remaining = db.get(key)
        for cid in sorted(admins):
            if isinstance(remaining, list) and cid not in remaining:
                continue
            if not await transport.slot(cid):
                return
            try:
                await transport.send(cid, {"text": f"⚠️ {label} 3회 연속 실패 또는 일부 실패. 운영 로그를 확인하세요."})
            except TelegramDeliveryError as error:
                if error.retry_after:
                    with db.transaction():
                        db.put("retry_after", time.time() + error.retry_after)
                    return
                if not (error.blocked or error.permanent):
                    return
            finally:
                with db.transaction():
                    transport.cooldown(cid)
            with db.transaction():
                db.put(key, sorted(other for other in admins if other > cid) or False)
