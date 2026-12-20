from __future__ import annotations

import json
import math
import os
import sqlite3
import time
from datetime import date, datetime
from typing import Any
from uuid import uuid4

from .select import Notice
from .store import KST, _normalize_receipt_key, _table_names

DEFAULT_CATCHUP_WINDOW_HOURS = 24.0
MAX_SUMMARY_PREVIEW = 10
MAX_SUMMARY_TEXT_LEN = 3800


def _parse_pos_float(name: str, default: float) -> float:
    raw = os.getenv(name)
    if raw is None or not raw.strip():
        return default
    try:
        value = float(raw.strip())
    except ValueError:
        return default
    return value if math.isfinite(value) and value > 0 else default


def catchup_enabled() -> bool:
    """First-run flood protection is ON by default."""
    raw = (os.getenv("CATCHUP_GUARD") or "1").strip().lower()
    return raw not in ("0", "false", "off", "no")


def catchup_window_hours() -> float:
    return _parse_pos_float("CATCHUP_WINDOW_HOURS", DEFAULT_CATCHUP_WINDOW_HOURS)


def catchup_stale_hours() -> float:
    raw = os.getenv("CATCHUP_STALE_HOURS")
    if raw is None or not raw.strip():
        return catchup_window_hours()
    return _parse_pos_float("CATCHUP_STALE_HOURS", catchup_window_hours())


def get_last_crawl_at(db: sqlite3.Connection) -> float | None:
    cols = {str(r[1]) for r in db.execute("PRAGMA table_info(cursor_state)")}
    if "last_crawl_at" not in cols:
        return None
    row = db.execute("SELECT last_crawl_at FROM cursor_state WHERE id=1").fetchone()
    if row is None or row[0] is None:
        return None
    val = float(row[0])
    return val if math.isfinite(val) and val > 0 else None


def touch_crawl_cursor(db: sqlite3.Connection, now: float | None = None) -> float:
    ts = time.time() if now is None else float(now)
    cols = {str(r[1]) for r in db.execute("PRAGMA table_info(cursor_state)")}
    if "last_crawl_at" not in cols:
        return ts
    with db:
        db.execute("UPDATE cursor_state SET last_crawl_at=? WHERE id=1", (ts,))
    return ts


def is_cursor_stale(
    db: sqlite3.Connection,
    *,
    now: float | None = None,
    stale_hours: float | None = None,
) -> bool:
    """Return True when the DB already has crawl cache and the crawl cursor is stale or missing."""
    cache_count = int(db.execute("SELECT COUNT(*) FROM cache").fetchone()[0])
    if not cache_count and not db.execute("SELECT 1 FROM mail WHERE sent IS NULL LIMIT 1").fetchone():
        return False
    last_crawl = get_last_crawl_at(db)
    if last_crawl is None:
        return True
    current = time.time() if now is None else float(now)
    threshold_hours = catchup_stale_hours() if stale_hours is None else float(stale_hours)
    return last_crawl > current or (current - last_crawl) >= threshold_hours * 3600.0


def notice_timestamp(notice: Notice) -> float | None:
    """Resolve notice timestamp: exact published_at if present, else KST start-of-day for date-only notices."""
    if notice.published_at is not None and math.isfinite(notice.published_at):
        return float(notice.published_at)
    raw = (notice.published or "").strip()
    if len(raw) < 10:
        return None
    try:
        d = date.fromisoformat(raw[:10])
    except ValueError:
        return None
    return datetime(d.year, d.month, d.day, tzinfo=KST).timestamp()


def _format_hours_label(hours: float) -> str:
    if hours.is_integer():
        return str(int(hours))
    return f"{hours:.1f}".rstrip("0").rstrip(".")


def format_missed_summary(notices: list[Notice], window_hours: float) -> dict[str, Any]:
    total = len(notices)
    hours_label = _format_hours_label(window_hours)
    ordered = sorted(notices, key=lambda n: (n.published or "", n.key), reverse=True)

    header = (
        f"📦 놓친 공지 {total}건 요약\n\n최근 {hours_label}시간보다 오래됐거나 시각을 확인하기 어려운 공지를 모았어요."
    )
    footer_template = "\n\n… 외 {rest}건은 /search 로 확인하실 수 있어요."
    max_footer_len = len(footer_template.format(rest=total))

    lines: list[str] = []
    used = len(header)
    shown = 0
    for n in ordered[:MAX_SUMMARY_PREVIEW]:
        title = " ".join(n.title.split())[:100]
        pub = n.published or "날짜 미상"
        entry = f"{shown + 1}. [{n.board}] {title} ({pub})"
        if n.url.startswith("https://"):
            entry += f"\n{n.url}"
        sep = 2
        if used + sep + len(entry) + max_footer_len > MAX_SUMMARY_TEXT_LEN:
            break
        lines.append(entry)
        used += sep + len(entry)
        shown += 1

    text = header
    if lines:
        text += "\n\n" + "\n\n".join(lines)
    rest = total - shown
    if rest > 0:
        text += footer_template.format(rest=rest)
    elif total > 0:
        text += "\n\n전체 공지는 /search 로 언제든 다시 찾아보실 수 있어요."

    return {"text": text, "link_preview_options": {"is_disabled": True}}


class CatchupSession:
    """Bundles older missed notices into a single per-user summary during a stale restart crawl."""

    def __init__(self, *, now: float | None = None, window_hours: float | None = None) -> None:
        self.now = time.time() if now is None else float(now)
        self.window_hours = catchup_window_hours() if window_hours is None else float(window_hours)
        self.cutoff_ts = self.now - self.window_hours * 3600.0

    def is_recent(self, notice: Notice) -> bool:
        ts = notice_timestamp(notice)
        return ts is not None and self.cutoff_ts <= ts <= self.now

    def hold_backlog(self, db: sqlite3.Connection) -> None:
        """Reserve overdue cards before the sender starts. Keep original payloads for audit."""
        legacy = "deliveries" in _table_names(db)
        with db:
            for row in db.execute(
                """SELECT m.chat, m.post, p.key, p.published FROM mail m JOIN posts p ON p.id=m.post
                WHERE m.sent IS NULL AND m.attempts<8 AND m.bundled IS NULL
                AND ((m.payload IS NULL AND m.due<=?) OR p.key LIKE 'legacy:delivery:%')""",
                (self.now,),
            ).fetchall():
                if legacy and row["key"].startswith("legacy:delivery:"):
                    delivery = db.execute(
                        "SELECT kind FROM deliveries WHERE id=?", (row["key"].split(":")[-1],)
                    ).fetchone()
                    if delivery and not delivery[0].startswith(("notice:", "digest:")):
                        continue
                notice = Notice(row["key"], "", "", row["published"] or "", "")
                if not self.is_recent(notice):
                    db.execute("UPDATE mail SET bundled=0 WHERE chat=? AND post=?", (row["chat"], row["post"]))

    def flush(self, db: sqlite3.Connection) -> int:
        # Publish, grouping and receipt writes survive separate process restarts.
        # A crash before commit leaves the original rows reserved for the next cycle.
        groups: dict[int, dict[str, Notice]] = {}
        due: dict[int, float] = {}
        legacy = "deliveries" in _table_names(db)
        with db:
            for row in db.execute(
                """SELECT m.chat,m.due,m.payload,p.key,p.title,p.board,p.published,p.url FROM mail m
                JOIN posts p ON p.id=m.post WHERE m.bundled=0 AND m.sent IS NULL"""
            ):
                key = row["key"]
                title = row["title"]
                if key.startswith("legacy:delivery:"):
                    due[row["chat"]] = max(due.get(row["chat"], 0.0), row["due"] or 0.0)
                    try:
                        body = json.loads(row["payload"] or "{}")
                        if isinstance(body, dict):
                            title = str(body.get("text") or "")[:100]
                    except ValueError:
                        pass
                if legacy and key.startswith("legacy:delivery:"):
                    delivery = db.execute(
                        "SELECT notice FROM deliveries WHERE id=? AND chat_id=?", (key.split(":")[-1], row["chat"])
                    ).fetchone()
                    if delivery:
                        key = _normalize_receipt_key(str(delivery[0]))
                groups.setdefault(row["chat"], {})[key] = Notice(
                    key, title or "이전 알림", row["board"] or "공지", row["published"] or "", row["url"] or ""
                )
            for chat, notices in groups.items():
                payload = json.dumps(
                    format_missed_summary(list(notices.values()), self.window_hours), ensure_ascii=False
                )
                db.executemany("INSERT OR IGNORE INTO receipts(chat,key) VALUES(?,?)", [(chat, k) for k in notices])
                post = db.execute(
                    "INSERT INTO posts(key,title,board,published) VALUES(?,'','재가동 요약',?)",
                    (f"catchup:{uuid4().hex}", datetime.fromtimestamp(self.now, KST).date().isoformat()),
                ).lastrowid
                db.execute(
                    "INSERT INTO mail(chat,post,reason,payload,due) VALUES(?,?,'',?,?)",
                    (chat, post, payload, due.get(chat, 0.0)),
                )
                db.execute("UPDATE mail SET bundled=? WHERE chat=? AND bundled=0", (post, chat))
        return len(groups)
