from __future__ import annotations

import argparse
import asyncio
import json
import os
import sqlite3
import ssl
import sys
from contextlib import closing
from pathlib import Path
from typing import Any

import aiohttp
import certifi

from ku_notice_monitor.__main__ import Failure, Telegram
from ku_notice_monitor.ops import (
    DEFAULT_BACKUP_KEEP,
    DEFAULT_MAX_STALE_SEC,
    alert_operator,
    backup_db,
    collect_stats,
    health_check,
    prune_runtime_tables,
    restore_db,
)


def _default_db_path() -> Path:
    return Path(os.getenv("DATABASE_PATH", "ku-v2.sqlite3"))


def _default_heartbeat_path(db_path: Path) -> Path | None:
    env_hb = os.getenv("HEARTBEAT_PATH")
    if env_hb is not None:
        stripped = env_hb.strip()
        return Path(stripped) if stripped else None
    return Path(str(db_path) + ".heartbeat.json")


def _print_stats(stats: dict[str, Any]) -> None:
    users = stats.get("users", {})
    gemini = stats.get("gemini", {})
    print(f"스키마 버전: {stats.get('schema_version', 0)}")
    print(
        f"사용자: 전체 {users.get('total', 0)} "
        f"(활성 {users.get('active', 0)}, 일시정지 {users.get('paused', 0)}, 차단 {users.get('blocked', 0)})"
    )
    print(f"공지: {stats.get('posts', 0)}건 / 수신기록: {stats.get('receipts', 0)}건")
    print(
        f"메일 큐: 대기 {stats.get('mail_pending', 0)}, "
        f"발송 {stats.get('mail_sent', 0)}, 실패 {stats.get('mail_failed', 0)}"
    )
    print(f"캐시: HTTP {stats.get('cache', 0)} / 판정 {stats.get('judgments', 0)}")
    print(
        f"Gemini ({gemini.get('day', '')} PT): "
        f"요약 {gemini.get('today_summary_calls', 0)}회, "
        f"판정 {gemini.get('today_decision_calls', 0)}회, "
        f"월 누적 추정 ${gemini.get('month_estimated_usd', 0.0):.6f}"
    )


def _send_to_operator(text: str) -> None:
    async def send() -> None:
        async with aiohttp.ClientSession(
            timeout=aiohttp.ClientTimeout(total=20),
            connector=aiohttp.TCPConnector(ssl=ssl.create_default_context(cafile=certifi.where())),
        ) as http:
            await Telegram(http).call("sendMessage", chat_id=int(os.environ["OPERATOR_CHAT_ID"]), text=text)

    asyncio.run(send())


def _notify(result: dict[str, Any], db_path: Path) -> None:
    """봇이 멈춰 있어도 이 점검이 직접 보내므로 운영자는 알 수 있다."""
    if not (os.getenv("OPERATOR_CHAT_ID") or "").strip().isdecimal():
        raise ValueError("OPERATOR_CHAT_ID가 없습니다. 봇에게 /id 를 보내 나온 번호를 넣으세요")
    try:
        alert_operator(result, Path(str(db_path) + ".alert.json"), _send_to_operator)
    except Failure as error:
        raise ValueError(f"운영자에게 알리지 못했습니다 (텔레그램 오류 {error.code})") from None
    except OSError as error:
        raise ValueError(f"알린 내용을 기록하지 못했습니다. 디스크를 확인하세요 ({error.strerror})") from None


def _cmd_health(args: argparse.Namespace) -> int:
    hb_path = args.heartbeat if args.heartbeat is not None else _default_heartbeat_path(args.db)
    if args.notify and hb_path is None:
        raise ValueError("HEARTBEAT_PATH가 비어 있으면 봇이 멈춰도 알 수 없습니다. 그 줄을 지우고 봇을 다시 켜세요")
    result = health_check(args.db, heartbeat_path=hb_path, max_stale_sec=args.max_stale)
    if args.json:
        print(json.dumps(result, ensure_ascii=False, indent=2))
    else:
        status = "OK" if result["ok"] else "UNHEALTHY"
        print(f"상태: {status}")
        issues = result["issues"]
        if isinstance(issues, list) and issues:
            for issue in issues:
                print(f"- {issue}")
        age = result.get("heartbeat_age_sec")
        if age is not None:
            print(f"하트비트 경과: {age}초")
        else:
            print("하트비트: 없음")
        heartbeat = result.get("heartbeat")
        failing = heartbeat.get("failing_boards") if isinstance(heartbeat, dict) else None
        if isinstance(failing, list) and failing:
            print(f"읽지 못한 게시판: {', '.join(str(b.get('name')) for b in failing if isinstance(b, dict))}")
        stats = result.get("stats")
        if isinstance(stats, dict) and stats:
            _print_stats(stats)
    if args.notify:
        _notify(result, args.db)
    return 0 if result["ok"] else 1


def _cmd_backup(args: argparse.Namespace) -> int:
    dest = backup_db(args.db, dest=args.out, backup_dir=args.dir, keep=args.keep)
    print(f"백업 완료: {dest}")
    return 0


def _cmd_restore(args: argparse.Namespace) -> int:
    safety = restore_db(args.backup, args.db, safety_backup=not args.no_safety_backup)
    if safety is not None:
        print(f"안전 백업 저장: {safety}")
    print(f"복구 완료: {args.db}")
    return 0


def _cmd_stats(args: argparse.Namespace) -> int:
    if not args.db.exists():
        print(f"DB 파일이 없습니다: {args.db}", file=sys.stderr)
        return 1
    uri = args.db.resolve().as_uri() + "?mode=ro"
    with closing(sqlite3.connect(uri, uri=True)) as conn:
        conn.row_factory = sqlite3.Row
        stats = collect_stats(conn)
    if args.json:
        print(json.dumps(stats, ensure_ascii=False, indent=2))
    else:
        _print_stats(stats)
    return 0


def _cmd_prune(args: argparse.Namespace) -> int:
    if not args.db.exists():
        print(f"DB 파일이 없습니다: {args.db}", file=sys.stderr)
        return 1
    with closing(sqlite3.connect(args.db)) as conn:
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA busy_timeout=5000")
        deleted = prune_runtime_tables(
            conn,
            judgment_days=args.judgment_days,
            quota_days=args.quota_days,
        )
    print(f"정리 완료: judgments {deleted['judgments']}건, user_quota {deleted['user_quota']}건")
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="ku-notice-monitor 운영 도구")
    sub = parser.add_subparsers(dest="command", required=True)

    p_health = sub.add_parser("health", help="DB 및 하트비트 상태 점검")
    p_health.add_argument("--db", type=Path, default=_default_db_path())
    p_health.add_argument("--heartbeat", type=Path, default=None)
    p_health.add_argument("--max-stale", type=int, default=DEFAULT_MAX_STALE_SEC)
    p_health.add_argument("--json", action="store_true")
    p_health.add_argument("--notify", action="store_true", help="문제가 생기거나 풀리면 운영자의 텔레그램으로 알림")
    p_health.set_defaults(func=_cmd_health)

    p_backup = sub.add_parser("backup", help="WAL 안전 온라인 백업")
    p_backup.add_argument("--db", type=Path, default=_default_db_path())
    out_group = p_backup.add_mutually_exclusive_group()
    out_group.add_argument("--out", type=Path, default=None)
    out_group.add_argument("--dir", type=Path, default=None)
    p_backup.add_argument("--keep", type=int, default=DEFAULT_BACKUP_KEEP)
    p_backup.set_defaults(func=_cmd_backup)

    p_restore = sub.add_parser("restore", help="백업 검증 및 원자적 복구")
    p_restore.add_argument("backup", type=Path)
    p_restore.add_argument("--db", type=Path, default=_default_db_path())
    p_restore.add_argument("--no-safety-backup", action="store_true")
    p_restore.set_defaults(func=_cmd_restore)

    p_stats = sub.add_parser("stats", help="운영 통계 조회")
    p_stats.add_argument("--db", type=Path, default=_default_db_path())
    p_stats.add_argument("--json", action="store_true")
    p_stats.set_defaults(func=_cmd_stats)

    p_prune = sub.add_parser("prune", help="만료된 런타임 캐시 행 정리")
    p_prune.add_argument("--db", type=Path, default=_default_db_path())
    p_prune.add_argument("--judgment-days", type=int, default=30)
    p_prune.add_argument("--quota-days", type=int, default=14)
    p_prune.set_defaults(func=_cmd_prune)

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return int(args.func(args))
    except (FileNotFoundError, ValueError, sqlite3.Error) as exc:
        print(f"오류: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
