from __future__ import annotations

import argparse
import json
import re
import sqlite3
import sys
import unicodedata
from itertools import zip_longest
from pathlib import Path
from typing import Any

from ku_notice_monitor.crawl import listing
from ku_notice_monitor.store import (
    DEFAULT_DIGEST_HOUR,
    SCHEMA_VERSION,
    _board_maps,
    _load_json,
    _normalize_receipt_key,
    _parse_offset,
    _table_names,
    convert,
    open_readonly,
)

STATUS_PASS = "PASS"
STATUS_WARN = "WARN"
STATUS_FAIL = "FAIL"
_STATUS_LABEL = {STATUS_PASS: "통과", STATUS_WARN: "경고", STATUS_FAIL: "실패"}


def _display_width(text: str) -> int:
    width = 0
    for ch in text:
        width += 2 if unicodedata.east_asian_width(ch) in ("W", "F") else 1
    return width


def _pad_right(text: str, target_width: int) -> str:
    return text + " " * max(0, target_width - _display_width(text))


def _norm_boards(raw: object) -> list[int]:
    loaded = _load_json(raw, [])
    if not isinstance(loaded, list):
        return []
    return [int(b) for b in loaded if isinstance(b, int) or (isinstance(b, str) and b.isdigit())]


def _expected_profile_and_settings(
    row: sqlite3.Row,
    colleges: dict[str, str],
    *,
    has_quiet: bool,
    has_digest: bool,
) -> tuple[dict[str, object], tuple[int | None, int | None], str, int]:
    profile = convert(row, colleges)
    quiet = (row["quiet_start"], row["quiet_end"]) if has_quiet else (None, None)
    mode = "daily" if has_digest and row["delivery_mode"] == "digest" else "immediate"
    raw_hour = row["digest_hour"] if has_digest else None
    digest_hour = int(raw_hour) if isinstance(raw_hour, int) and 0 <= raw_hour <= 23 else DEFAULT_DIGEST_HOUR
    return profile, quiet, mode, digest_hour


def verify_migration(old_path: Path, new_path: Path) -> dict[str, Any]:
    """Compare a legacy v1~v5 DB and a migrated v2 DB strictly read-only."""
    rows: list[dict[str, str]] = []
    details: dict[str, Any] = {}

    def add_row(item: str, old_val: str, new_val: str, diff: str, status: str) -> None:
        rows.append({"item": item, "old": old_val, "new": new_val, "diff": diff, "status": status})

    with open_readonly(old_path) as old_db, open_readonly(new_path) as new_db:
        old_ver = int(old_db.execute("PRAGMA user_version").fetchone()[0])
        new_ver = int(new_db.execute("PRAGMA user_version").fetchone()[0])
        old_tables = _table_names(old_db)
        new_tables = _table_names(new_db)

        ver_ok = old_ver in range(1, 6) and new_ver == SCHEMA_VERSION
        add_row(
            "스키마 버전",
            f"v{old_ver}",
            f"v{new_ver}",
            "-" if ver_ok else f"기대 v1~v5 → v{SCHEMA_VERSION}",
            STATUS_PASS if ver_ok else STATUS_FAIL,
        )

        old_ic_row = old_db.execute("PRAGMA integrity_check").fetchone()
        new_ic_row = new_db.execute("PRAGMA integrity_check").fetchone()
        old_ic = str(old_ic_row[0]) if old_ic_row else "unknown"
        new_ic = str(new_ic_row[0]) if new_ic_row else "unknown"
        ic_ok = old_ic.lower() == "ok" and new_ic.lower() == "ok"
        add_row(
            "DB 무결성",
            old_ic,
            new_ic,
            "-" if ic_ok else "손상 감지",
            STATUS_PASS if ic_ok else STATUS_FAIL,
        )

        if "users" not in old_tables or "people" not in new_tables:
            add_row(
                "필수 테이블",
                "users 있음" if "users" in old_tables else "users 없음",
                "people 있음" if "people" in new_tables else "people 없음",
                "필수 테이블 누락",
                STATUS_FAIL,
            )
            return _finalize_report(old_path, new_path, old_ver, new_ver, rows, details)

        # v2 retains the original tables. Check every original value, including
        # multipart sends and profile data outside the normalized v2 fields.
        for table, pk, label in (
            ("users", "chat_id", "원본 사용자·프로필"),
            ("deliveries", "id", "전체 발송 기록"),
            ("outbox", "delivery_id", "원본 발송 대기열"),
            ("checkpoint", "key", "원본 커서"),
        ):
            if table not in old_tables:
                continue
            query = f"SELECT * FROM {table} ORDER BY {pk}"
            old_rows = old_db.execute(query)
            new_rows = new_db.execute(query) if table in new_tables else iter(())
            old_count = new_count = differences = 0
            for before, after in zip_longest(old_rows, new_rows):
                old_count += before is not None
                new_count += after is not None
                differences += before != after
            add_row(
                label,
                str(old_count),
                str(new_count),
                str(differences),
                STATUS_FAIL if differences or table not in new_tables else STATUS_PASS,
            )

        colleges, boards_by_id = _board_maps()
        old_user_cols = {str(r[1]) for r in old_db.execute("PRAGMA table_info(users)")}
        has_quiet = "quiet_start" in old_user_cols and "quiet_end" in old_user_cols
        has_digest = "delivery_mode" in old_user_cols and "digest_hour" in old_user_cols

        old_users = {int(r["chat_id"]): r for r in old_db.execute("SELECT * FROM users")}
        new_people = {int(r["chat"]): r for r in new_db.execute("SELECT * FROM people")}

        missing_users = sorted(set(old_users) - set(new_people))
        extra_users = sorted(set(new_people) - set(old_users))
        state_mismatches = sorted(
            cid
            for cid, u in old_users.items()
            if cid in new_people and str(u["status"]) != str(new_people[cid]["state"])
        )
        details["missing_users"] = missing_users
        details["extra_users"] = extra_users
        details["state_mismatches"] = state_mismatches

        if missing_users or state_mismatches:
            user_status = STATUS_FAIL
            user_diff = f"누락 {len(missing_users)}, 상태불일치 {len(state_mismatches)}"
        elif extra_users:
            user_status = STATUS_WARN
            user_diff = f"대상 추가 +{len(extra_users)}명"
        else:
            user_status = STATUS_PASS
            user_diff = "0"
        add_row("사용자 수", f"{len(old_users)}명", f"{len(new_people)}명", user_diff, user_status)

        profile_mismatches: list[dict[str, Any]] = []
        board_mismatches: list[int] = []
        matched_profiles = 0
        matched_boards = 0

        for cid, u_row in old_users.items():
            if cid not in new_people:
                continue
            p_row = new_people[cid]
            expected_prof, expected_quiet, expected_mode, expected_hour = _expected_profile_and_settings(
                u_row, colleges, has_quiet=has_quiet, has_digest=has_digest
            )
            actual_prof_raw = _load_json(p_row["profile"], {})
            actual_prof = actual_prof_raw if isinstance(actual_prof_raw, dict) else {}

            # Compare core profile fields (excluding boards, checked separately below)
            diff_fields: list[str] = []
            for key in ("major", "year", "status", "interests", "bio", "college"):
                if actual_prof.get(key) != expected_prof.get(key):
                    diff_fields.append(key)
            if (actual_prof.get("excludes") or []) != (expected_prof.get("excludes") or []):
                diff_fields.append("excludes")
            actual_quiet = (p_row["start"], p_row["end"])
            if actual_quiet != expected_quiet:
                diff_fields.append("quiet_hours")
            if str(p_row["mode"]) != expected_mode:
                diff_fields.append("mode")
            if int(p_row["digest_hour"]) != expected_hour:
                diff_fields.append("digest_hour")

            if diff_fields:
                profile_mismatches.append({"chat": cid, "fields": diff_fields})
            else:
                matched_profiles += 1

            expected_boards = _norm_boards(u_row["boards"])
            actual_boards_raw = actual_prof.get("boards")
            actual_boards = (
                [int(b) for b in actual_boards_raw if isinstance(b, int)] if isinstance(actual_boards_raw, list) else []
            )
            raw_boards = _load_json(u_row["boards"], [])
            if (
                isinstance(actual_boards_raw, list)
                and isinstance(raw_boards, list)
                and len(raw_boards) == len(expected_boards)
                and actual_boards_raw == actual_boards == expected_boards
                and isinstance(json.loads(u_row["boards"]), list)
            ):
                matched_boards += 1
            else:
                board_mismatches.append(cid)

        details["profile_mismatches"] = profile_mismatches
        details["board_mismatches"] = board_mismatches

        prof_ok = not missing_users and not profile_mismatches
        add_row(
            "프로필·설정",
            f"{len(old_users)}명",
            f"{matched_profiles}명 일치",
            "0" if prof_ok else f"불일치 {len(profile_mismatches) + len(missing_users)}명",
            STATUS_PASS if prof_ok else STATUS_FAIL,
        )

        boards_ok = not missing_users and not board_mismatches
        add_row(
            "구독 게시판",
            f"{len(old_users)}명",
            f"{matched_boards}명 일치",
            "0" if boards_ok else f"불일치 {len(board_mismatches) + len(missing_users)}명",
            STATUS_PASS if boards_ok else STATUS_FAIL,
        )

        # Delivery history (deliveries + receipts)
        old_sent_count = 0
        old_receipt_keys: set[tuple[int, str]] = set()
        if "deliveries" in old_tables:
            for chat_id, notice in old_db.execute("SELECT chat_id, notice FROM deliveries WHERE status='sent'"):
                old_sent_count += 1
                if notice is not None:
                    old_receipt_keys.add((int(chat_id), _normalize_receipt_key(str(notice))))

        new_sent_count = (
            int(new_db.execute("SELECT COUNT(*) FROM deliveries WHERE status='sent'").fetchone()[0])
            if "deliveries" in new_tables
            else 0
        )
        if "deliveries" in old_tables:
            deliv_diff = new_sent_count - old_sent_count
            deliv_status = STATUS_PASS if deliv_diff == 0 else (STATUS_WARN if deliv_diff > 0 else STATUS_FAIL)
            add_row(
                "발송 기록(sent)",
                f"{old_sent_count}건",
                f"{new_sent_count}건",
                f"{deliv_diff:+d}건" if deliv_diff else "0",
                deliv_status,
            )

        new_receipt_keys = (
            {(int(r["chat"]), str(r["key"])) for r in new_db.execute("SELECT chat, key FROM receipts")}
            if "receipts" in new_tables
            else set()
        )
        missing_receipts = sorted(old_receipt_keys - new_receipt_keys)
        extra_receipts = len(new_receipt_keys - old_receipt_keys)
        details["missing_receipts_count"] = len(missing_receipts)
        if missing_receipts:
            rcpt_status = STATUS_FAIL
            rcpt_diff = f"누락 {len(missing_receipts)}건"
        elif extra_receipts:
            rcpt_status = STATUS_WARN
            rcpt_diff = f"대상 추가 +{extra_receipts}건"
        else:
            rcpt_status = STATUS_PASS
            rcpt_diff = "0"
        add_row(
            "수신 키(receipts)",
            f"{len(old_receipt_keys)}건",
            f"{len(new_receipt_keys)}건",
            rcpt_diff,
            rcpt_status,
        )

        # Pending non-reply outbox items
        expected_pending: set[tuple[int, str, str, float, int]] = set()
        if "deliveries" in old_tables and "outbox" in old_tables:
            for p_row in old_db.execute(
                """SELECT d.id, d.chat_id, o.payload, o.due, o.attempts FROM outbox o
                   JOIN deliveries d ON d.id=o.delivery_id
                   WHERE d.status='pending' AND d.kind!='reply'"""
            ):
                expected_pending.add(
                    (
                        int(p_row["chat_id"]),
                        f"legacy:delivery:{p_row['id']}",
                        p_row["payload"],
                        p_row["due"],
                        p_row["attempts"],
                    )
                )
        new_legacy_mail = (
            {
                (int(r["chat"]), str(r["key"]), r["payload"], r["due"], r["attempts"])
                for r in new_db.execute(
                    "SELECT m.chat, p.key, m.payload, m.due, m.attempts FROM mail m JOIN posts p ON p.id=m.post "
                    "WHERE p.key LIKE 'legacy:delivery:%' AND m.sent IS NULL"
                )
            }
            if "mail" in new_tables and "posts" in new_tables
            else set()
        )
        missing_pending = sorted(expected_pending - new_legacy_mail)
        details["missing_pending_outbox"] = len(missing_pending)
        add_row(
            "대기 outbox(비답장)",
            f"{len(expected_pending)}건",
            f"{len(expected_pending) - len(missing_pending)}건",
            "0" if not missing_pending else f"누락 {len(missing_pending)}건",
            STATUS_PASS if not missing_pending else STATUS_FAIL,
        )

        # Telegram update offset cursor
        old_offset = 0
        if "checkpoint" in old_tables:
            off_row = old_db.execute("SELECT value FROM checkpoint WHERE key='offset'").fetchone()
            if off_row is not None:
                old_offset = _parse_offset(off_row[0])
        new_offset = -1
        if "cursor_state" in new_tables:
            cur_row = new_db.execute("SELECT offset FROM cursor_state WHERE id=1").fetchone()
            if cur_row is not None and cur_row[0] is not None:
                new_offset = int(cur_row[0])
        off_diff = new_offset - old_offset
        if off_diff == 0:
            off_status = STATUS_PASS
            off_diff_str = "0"
        elif off_diff > 0:
            off_status = STATUS_WARN
            off_diff_str = f"+{off_diff} (이관 후 진행)"
        else:
            off_status = STATUS_FAIL
            off_diff_str = f"{off_diff} (역행)"
        add_row("텔레그램 커서", str(old_offset), str(new_offset), off_diff_str, off_status)

        # Crawl baseline (notices + checkpoint.crawl seen_ids) & feed cache
        expected_posts: set[str] = set()
        seen_board_ids: set[int] = set()
        if "notices" in old_tables:
            for n_row in old_db.execute("SELECT version, board FROM notices"):
                ver = str(n_row["version"] or "")
                if re.match(r"^\d+:\d+(?::|$)", ver):
                    expected_posts.add(":".join(ver.split(":")[:2]))
                    seen_board_ids.add(int(n_row["board"]))
        if "checkpoint" in old_tables:
            crawl_row = old_db.execute("SELECT value FROM checkpoint WHERE key='crawl'").fetchone()
            crawl_data = _load_json(crawl_row[0] if crawl_row else "", {})
            if isinstance(crawl_data, dict):
                seen_ids = crawl_data.get("seen_ids", {})
                if isinstance(seen_ids, dict):
                    for key in seen_ids:
                        if re.fullmatch(r"\d+:\d+", str(key)):
                            expected_posts.add(str(key))
                            seen_board_ids.add(int(str(key).split(":")[0]))
                known = crawl_data.get("known_boards", [])
                if isinstance(known, list):
                    for bid in known:
                        if isinstance(bid, int):
                            seen_board_ids.add(bid)

        new_posts = {str(r[0]) for r in new_db.execute("SELECT key FROM posts")} if "posts" in new_tables else set()
        missing_posts = sorted(expected_posts - new_posts)
        details["missing_baseline_posts"] = len(missing_posts)
        add_row(
            "수집 기준선(posts)",
            f"{len(expected_posts)}건",
            f"{len(expected_posts) - len(missing_posts)}건",
            "0" if not missing_posts else f"누락 {len(missing_posts)}건",
            STATUS_PASS if not missing_posts else STATUS_FAIL,
        )

        expected_cache_urls = {listing(boards_by_id[bid]) for bid in seen_board_ids if bid in boards_by_id}
        new_cache_urls = (
            {str(r[0]) for r in new_db.execute("SELECT url FROM cache")} if "cache" in new_tables else set()
        )
        missing_cache = sorted(expected_cache_urls - new_cache_urls)
        feed = (
            old_db.execute("SELECT value FROM checkpoint WHERE key='feed_state'").fetchone()
            if "checkpoint" in old_tables
            else None
        )
        validators = _load_json(feed[0], {}) if feed else {}
        if isinstance(validators, dict):
            for bid in seen_board_ids & boards_by_id.keys():
                url = listing(boards_by_id[bid])
                if url in missing_cache:
                    continue
                entry = validators.get(url) or validators.get(str(bid)) or {}
                if isinstance(entry, dict):
                    actual = new_db.execute("SELECT etag,modified FROM cache WHERE url=?", (url,)).fetchone()
                    if tuple(actual) != (entry.get("etag") or "", entry.get("last_modified") or ""):
                        missing_cache.append(url)
        details["missing_cache_urls"] = len(missing_cache)
        add_row(
            "피드 캐시(cache)",
            f"{len(expected_cache_urls)}건",
            f"{len(expected_cache_urls) - len(missing_cache)}건",
            "0" if not missing_cache else f"누락·불일치 {len(missing_cache)}건",
            STATUS_PASS if not missing_cache else STATUS_FAIL,
        )

    return _finalize_report(old_path, new_path, old_ver, new_ver, rows, details)


def _finalize_report(
    old_path: Path,
    new_path: Path,
    old_ver: int,
    new_ver: int,
    rows: list[dict[str, str]],
    details: dict[str, Any],
) -> dict[str, Any]:
    pass_count = sum(1 for r in rows if r["status"] == STATUS_PASS)
    warn_count = sum(1 for r in rows if r["status"] == STATUS_WARN)
    fail_count = sum(1 for r in rows if r["status"] == STATUS_FAIL)
    return {
        "ok": fail_count == 0,
        "old_path": str(old_path),
        "new_path": str(new_path),
        "old_version": old_ver,
        "new_version": new_ver,
        "summary": {"pass": pass_count, "warn": warn_count, "fail": fail_count},
        "rows": rows,
        "details": details,
    }


def format_report(report: dict[str, Any], *, as_json: bool = False) -> str:
    if as_json:
        return json.dumps(report, ensure_ascii=False, indent=2)

    headers = ("항목", "원본(v1)", "대상(v2)", "차이", "상태")
    table_rows = [
        (r["item"], r["old"], r["new"], r["diff"], _STATUS_LABEL.get(r["status"], r["status"])) for r in report["rows"]
    ]
    widths = [
        max(_display_width(headers[col]), *(_display_width(row[col]) for row in table_rows))
        for col in range(len(headers))
    ]

    lines = [
        "마이그레이션 검증 결과 (읽기 전용)",
        f"원본: {report['old_path']} (v{report['old_version']})",
        f"대상: {report['new_path']} (v{report['new_version']})",
        "",
        " | ".join(_pad_right(headers[i], widths[i]) for i in range(len(headers))),
        "-+-".join("-" * w for w in widths),
    ]
    for row in table_rows:
        lines.append(" | ".join(_pad_right(row[i], widths[i]) for i in range(len(headers))))

    s = report["summary"]
    lines.append("")
    lines.append(f"요약: 통과 {s['pass']} / 경고 {s['warn']} / 실패 {s['fail']}")
    return "\n".join(lines)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="옛 v1 DB와 이관된 v2 DB를 읽기 전용으로 비교 검증")
    parser.add_argument("old_db", type=Path, help="기존 v1 SQLite DB 경로 (읽기 전용)")
    parser.add_argument("new_db", type=Path, help="이관된 v2 SQLite DB 경로 (읽기 전용)")
    parser.add_argument("--json", action="store_true", help="JSON 형식으로 출력")
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        report = verify_migration(args.old_db, args.new_db)
    except (IndexError, TypeError, ValueError, sqlite3.Error, OSError) as exc:
        print(f"오류: {exc}", file=sys.stderr)
        return 1
    print(format_report(report, as_json=args.json))
    return 0 if report["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
