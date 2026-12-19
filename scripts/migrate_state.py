"""Import a private copy of v1 state into an unused service DB. Never rewrite the source."""

import argparse
import asyncio
import os
from datetime import UTC, datetime
from pathlib import Path

from ku_notice_monitor.config import load_config
from ku_notice_monitor.profile import resolve_profile_snapshot
from ku_notice_monitor.service import enqueue_followup
from ku_notice_monitor.state import load_state
from ku_notice_monitor.storage import Storage, User, open_storage
from ku_notice_monitor.util import parse_kst_datetime


async def migrate_state(path: Path, db: Storage, config: dict) -> bool:
    if db.get("v1_imported"):
        return False
    if db.get("crawl") or db.get("offset") or db.stats().keys() - {"failed", "pending"}:
        raise ValueError("빈 DB에만 이관할 수 있습니다.")
    if not path.is_file():
        raise FileNotFoundError()
    state = load_state(str(path))
    cid = int(os.environ["TELEGRAM_CHAT_ID"])
    if cid <= 0:
        raise ValueError("개인 대화 ID가 필요합니다.")
    profile = await resolve_profile_snapshot(config)
    legacy_ids = {234, 235, 237, 238, 240, 247, 775, 4083}
    user = User(
        chat_id=cid,
        profile_text=config["profile_text"],
        profile=profile,
        boards={feed["id"] for feed in config["feeds"].values() if feed["enabled"] and feed["id"] in legacy_ids},
        followups={
            k: state[k]
            for k in (
                "tracked_notices",
                "weekly_report",
                "pending_digest",
                "last_digest_sent_date",
                "last_digest_enqueued_date",
            )
        },
    )
    crawl = {
        k: state[k]
        for k in ("seen_ids", "article_fingerprints", "enriched_fingerprints", "known_boards", "last_detail_refresh_at")
        if k in state
    }
    with db.transaction():
        db.save(user)
        for key in ("delivery_history", "urgent_notice_history"):
            for token, stamp in state[key].items():
                sent = parse_kst_datetime(stamp)
                db.imported(cid, token, key, sent.timestamp() if sent else 0)
        for item in state["pending_deliveries"]:
            if item["id"] in state["delivery_history"]:
                continue
            tokens = item["metadata"].get("notice_tokens", [])
            if tokens and all(t in state["urgent_notice_history"] for t in tokens):
                continue
            stamp = item["next_attempt_at"]
            when = datetime.fromisoformat(stamp) if stamp else None
            if when and when.tzinfo is None:
                when = when.replace(tzinfo=UTC)
            enqueue_followup(db, user, item, when.timestamp() if when else 0)
        db.put("crawl", crawl)
        db.put("offset", state["telegram_update_offset"] or 0)
        db.put("v1_imported", True)
    return True


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("state", type=Path, nargs="?", default=Path("state.json"))
    args = parser.parse_args()
    try:
        config = load_config().model_dump()
        with open_storage() as db:
            changed = asyncio.run(migrate_state(args.state, db, config))
    except Exception as exc:
        raise SystemExit(f"이관 실패 ({type(exc).__name__}). 원본 파일과 환경변수, DB 상태를 확인하세요.") from None
    print("이관 완료" if changed else "이미 이관한 DB입니다.")


if __name__ == "__main__":
    main()
