from __future__ import annotations

import argparse
import asyncio
import json
import os
import re
import sqlite3
import ssl
from collections.abc import Mapping
from pathlib import Path
from typing import Any

import aiohttp
import certifi

from ku_notice_monitor.crawl import Reader, catalog, listing, parse
from ku_notice_monitor.ops import MIN_V2_SCHEMA_VERSION, REQUIRED_V2_TABLES, collect_stats, redact_secrets
from ku_notice_monitor.store import SCHEMA_VERSION, open_readonly

STATUS_PASS = "PASS"
STATUS_WARN = "WARN"
STATUS_FAIL = "FAIL"
_STATUS_TAG = {STATUS_PASS: "[통과]", STATUS_WARN: "[경고]", STATUS_FAIL: "[실패]"}

EXPECTED_BOARD_COUNT = 44
DEFAULT_SAMPLE_SIZE = EXPECTED_BOARD_COUNT
_TOKEN_FORMAT_RE = re.compile(r"^\d+:[A-Za-z0-9_-]{20,}$")


def _result(name: str, status: str, detail: str, **extra: Any) -> dict[str, Any]:
    item: dict[str, Any] = {"name": name, "status": status, "detail": redact_secrets(detail)}
    if extra:
        item["meta"] = extra
    return item


def is_valid_bot_token(token: str) -> bool:
    return bool(_TOKEN_FORMAT_RE.fullmatch(token.strip()))


def select_sample_boards(boards: list[dict[str, Any]], sample_size: int) -> list[dict[str, Any]]:
    """Select a deterministic sample covering every parser type present in boards."""
    if sample_size <= 0 or sample_size >= len(boards):
        return list(boards)

    selected: list[dict[str, Any]] = []
    seen_ids: set[int] = set()
    seen_parsers: set[str] = set()

    # Guarantee at least one representative board per parser type (k2web_rss, k2web_list, itsp_list).
    for board in boards:
        parser = str(board.get("parser") or "")
        if parser not in seen_parsers:
            selected.append(board)
            seen_ids.add(int(board["id"]))
            seen_parsers.add(parser)
            if len(selected) >= sample_size:
                return selected

    remaining = [b for b in boards if int(b["id"]) not in seen_ids]
    need = sample_size - len(selected)
    if need > 0 and remaining:
        step = max(1, len(remaining) // need)
        for board in remaining[::step]:
            if len(selected) >= sample_size:
                break
            selected.append(board)
            seen_ids.add(int(board["id"]))
        for board in remaining:
            if len(selected) >= sample_size:
                break
            if int(board["id"]) not in seen_ids:
                selected.append(board)
                seen_ids.add(int(board["id"]))

    return selected


def check_env(env: Mapping[str, str], db_override: Path | None = None) -> tuple[list[dict[str, Any]], Path, str]:
    checks: list[dict[str, Any]] = []

    raw_db = (env.get("DATABASE_PATH") or "").strip()
    if db_override is None and "DATABASE_PATH" in env and (not raw_db or raw_db != env["DATABASE_PATH"]):
        db_path = Path(raw_db)
        checks.append(_result("환경변수 DATABASE_PATH", STATUS_FAIL, "빈 경로나 앞뒤 공백을 확인하세요"))
    elif db_override is not None:
        db_path = db_override
        detail = f"{db_path} (--db 지정" + (f", DATABASE_PATH={raw_db})" if raw_db else ", DATABASE_PATH 미설정)")
        checks.append(_result("환경변수 DATABASE_PATH", STATUS_PASS if raw_db else STATUS_WARN, detail))
    elif raw_db:
        db_path = Path(raw_db)
        checks.append(_result("환경변수 DATABASE_PATH", STATUS_PASS, f"{db_path}"))
    else:
        db_path = Path("ku-v2.sqlite3")
        checks.append(
            _result("환경변수 DATABASE_PATH", STATUS_WARN, f"미설정 — 기본 경로({db_path}) 사용 예정, 명시 설정 권장")
        )

    token = (env.get("TELEGRAM_BOT_TOKEN") or "").strip()
    if not token:
        checks.append(_result("환경변수 TELEGRAM_BOT_TOKEN", STATUS_FAIL, "미설정 — 봇 실행에 필수입니다"))
    elif not is_valid_bot_token(token):
        checks.append(
            _result(
                "환경변수 TELEGRAM_BOT_TOKEN",
                STATUS_FAIL,
                "형식 오류 — '<숫자>:<토큰>' 형식이어야 합니다 (값 마스킹)",
            )
        )
    else:
        checks.append(_result("환경변수 TELEGRAM_BOT_TOKEN", STATUS_PASS, "형식 정상 (값 마스킹)"))

    gemini = (env.get("GEMINI_API_KEY") or "").strip()
    if not gemini:
        checks.append(
            _result(
                "환경변수 GEMINI_API_KEY",
                STATUS_WARN,
                "미설정 (선택) — 로컬 규칙 모드로 동작합니다 (API 비용 0원)",
            )
        )
    elif len(gemini) < 10 or any(ch.isspace() for ch in gemini):
        checks.append(
            _result(
                "환경변수 GEMINI_API_KEY",
                STATUS_WARN,
                "설정되었으나 길이나 공백을 확인하세요 (값 마스킹)",
            )
        )
    else:
        checks.append(_result("환경변수 GEMINI_API_KEY", STATUS_PASS, "설정됨 (값 마스킹)"))

    return checks, db_path, token


def check_database(db_path: Path, *, new: bool = False) -> list[dict[str, Any]]:
    checks: list[dict[str, Any]] = []
    if new and not db_path.exists():
        folder = db_path.resolve().parent
        if not folder.is_dir() or not os.access(folder, os.W_OK):
            return [_result("DB 폴더", STATUS_FAIL, f"폴더가 없거나 쓸 수 없습니다: {folder}")]
        return [_result("DB 폴더", STATUS_PASS, f"처음 켤 때 새 DB를 만듭니다: {db_path}")]
    if not db_path.exists() or not db_path.is_file():
        checks.append(
            _result(
                "DB 파일 · 버전 · 무결성",
                STATUS_FAIL,
                f"DB 파일이 없습니다: {db_path} (처음 설치라면 --new, 이관 전이라면 scripts/migrate.py 먼저 실행)",
            )
        )
        return checks

    try:
        mode = db_path.stat().st_mode & 0o777
        if mode & 0o077:
            checks.append(
                _result(
                    "DB 파일 권한",
                    STATUS_WARN,
                    f"권한 0{mode:03o} — 평문 프로필 보호를 위해 chmod 600 권장",
                )
            )
        else:
            checks.append(_result("DB 파일 권한", STATUS_PASS, f"권한 0{mode:03o}"))
    except OSError as exc:
        checks.append(_result("DB 파일 권한", STATUS_WARN, f"권한 확인 실패: {exc}"))

    try:
        with open_readonly(db_path) as conn:
            ic_row = conn.execute("PRAGMA integrity_check").fetchone()
            ic = str(ic_row[0]) if ic_row else "unknown"
            if ic.lower() == "ok":
                checks.append(_result("DB 무결성 (integrity_check)", STATUS_PASS, "ok"))
            else:
                checks.append(_result("DB 무결성 (integrity_check)", STATUS_FAIL, f"실패: {ic}"))

            ver_row = conn.execute("PRAGMA user_version").fetchone()
            version = int(ver_row[0]) if ver_row else 0
            tables = {str(r[0]) for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}

            if version == SCHEMA_VERSION:
                missing = (REQUIRED_V2_TABLES | {"cache", "reservations", "judgments", "user_quota"}) - tables
                if missing:
                    checks.append(
                        _result(
                            "DB 스키마 버전",
                            STATUS_FAIL,
                            f"v{version}이나 필수 테이블 누락: {', '.join(sorted(missing))}",
                        )
                    )
                else:
                    stats = collect_stats(conn)
                    users = stats.get("users")
                    total_users = users.get("total", 0) if isinstance(users, dict) else 0
                    active_users = users.get("active", 0) if isinstance(users, dict) else 0
                    offset_row = conn.execute("SELECT offset FROM cursor_state WHERE id=1").fetchone()
                    if not offset_row or not isinstance(offset_row[0], int) or offset_row[0] < 0:
                        checks.append(_result("텔레그램 커서", STATUS_FAIL, "커서가 없거나 잘못되었습니다"))
                        return checks
                    offset = offset_row[0]
                    checks.append(
                        _result(
                            "DB 스키마 버전",
                            STATUS_PASS,
                            f"v{version} (최신) · 사용자 {total_users}명(활성 {active_users}) · "
                            f"공지 {stats.get('posts', 0)}건 · 대기 {stats.get('mail_pending', 0)}건 · 커서 {offset}",
                            schema_version=version,
                            stats=stats,
                            offset=offset,
                        )
                    )
            elif version == MIN_V2_SCHEMA_VERSION:
                missing = REQUIRED_V2_TABLES - tables
                if missing:
                    checks.append(
                        _result(
                            "DB 스키마 버전",
                            STATUS_FAIL,
                            f"v{version}이나 필수 테이블 누락: {', '.join(sorted(missing))}",
                        )
                    )
                else:
                    checks.append(
                        _result(
                            "DB 스키마 버전",
                            STATUS_WARN,
                            f"v{version} — 재가동 시 v{SCHEMA_VERSION}으로 자동 무손실 업그레이드됩니다",
                            schema_version=version,
                        )
                    )
            elif 1 <= version <= 5:
                checks.append(
                    _result(
                        "DB 스키마 버전",
                        STATUS_FAIL,
                        f"v1 구버전 스키마(v{version}) — 먼저 scripts/migrate.py로 v{SCHEMA_VERSION} 이관 필요",
                        schema_version=version,
                    )
                )
            else:
                checks.append(
                    _result(
                        "DB 스키마 버전",
                        STATUS_FAIL,
                        f"지원하지 않는 스키마 버전: v{version}",
                        schema_version=version,
                    )
                )
    except (sqlite3.Error, OSError, ValueError) as exc:
        checks.append(_result("DB 읽기 점검", STATUS_FAIL, f"DB 열기 실패: {exc}"))

    return checks


async def check_feeds_sample(
    boards: list[dict[str, Any]],
    *,
    sample_size: int,
    reader: Reader | None,
    skip_network: bool,
) -> dict[str, Any]:
    total_catalog = len(boards)
    if skip_network:
        status = STATUS_WARN
        return _result(
            "게시판 피드 응답 샘플",
            status,
            f"네트워크 점검 생략 (--skip-network) · 활성 카탈로그 {total_catalog}개",
            catalog_count=total_catalog,
            sampled=0,
        )

    targets = select_sample_boards(boards, sample_size)
    if reader is None:
        return _result("게시판 피드 응답 샘플", STATUS_FAIL, "HTTP 세션 초기화 실패")

    ok_items: list[dict[str, Any]] = []
    failed_items: list[dict[str, Any]] = []
    for board in targets:
        url = listing(board)
        try:
            data, _, _ = await reader.fetch(url, {})
            parsed = parse(board, data or b"")
            ok_items.append({"id": board["id"], "name": board["name"], "parser": board["parser"], "count": len(parsed)})
        except (aiohttp.ClientError, OSError, ValueError, PermissionError, TimeoutError) as exc:
            reason = str(exc).strip() or type(exc).__name__
            failed_items.append({"id": board["id"], "name": board["name"], "parser": board["parser"], "error": reason})

    ok_count = len(ok_items)
    fail_count = len(failed_items)
    sampled = len(targets)
    catalog_note = f"카탈로그 {total_catalog}개" + (
        "" if total_catalog == EXPECTED_BOARD_COUNT else f"(기대 {EXPECTED_BOARD_COUNT}개)"
    )

    if fail_count == 0 and total_catalog == EXPECTED_BOARD_COUNT:
        return _result(
            "게시판 피드 응답 샘플",
            STATUS_PASS,
            f"{catalog_note} 중 샘플 {ok_count}/{sampled}개 정상",
            catalog_count=total_catalog,
            ok=ok_count,
            failed=fail_count,
            sample_results=ok_items,
        )
    if ok_count == 0:
        err_preview = ", ".join(f"{f['name']}({f['error']})" for f in failed_items[:3])
        return _result(
            "게시판 피드 응답 샘플",
            STATUS_FAIL,
            f"{catalog_note} 중 샘플 0/{sampled}개 응답 실패: {err_preview}",
            catalog_count=total_catalog,
            ok=ok_count,
            failed=fail_count,
            failures=failed_items,
        )
    err_preview = ", ".join(f"{f['name']}({f['error']})" for f in failed_items[:3])
    detail = f"{catalog_note} 중 샘플 {ok_count}/{sampled}개 정상"
    if fail_count:
        detail += f", 실패 {fail_count}개: {err_preview}"
    return _result(
        "게시판 피드 응답 샘플",
        STATUS_WARN,
        detail,
        catalog_count=total_catalog,
        ok=ok_count,
        failed=fail_count,
        failures=failed_items,
    )


async def check_telegram_get_me(
    token: str,
    *,
    http: aiohttp.ClientSession | None,
    skip_network: bool,
) -> dict[str, Any]:
    if not token or not is_valid_bot_token(token):
        return _result("텔레그램 getMe", STATUS_WARN, "유효한 토큰이 없어 getMe 점검을 생략합니다")
    if skip_network:
        return _result("텔레그램 getMe", STATUS_WARN, "네트워크 점검 생략 (--skip-network)")
    if http is None:
        return _result("텔레그램 getMe", STATUS_FAIL, "HTTP 세션 초기화 실패")

    url = f"https://api.telegram.org/bot{token}/getMe"
    try:
        async with http.get(url, allow_redirects=False) as resp:
            data = await resp.json()
            if not isinstance(data, dict) or not data.get("ok"):
                code = data.get("error_code", resp.status) if isinstance(data, dict) else resp.status

                return _result(
                    "텔레그램 getMe", STATUS_FAIL, f"API 오류 (code={code if isinstance(code, int) else resp.status})"
                )
            me = data.get("result")
            if not isinstance(me, dict):
                return _result("텔레그램 getMe", STATUS_FAIL, "응답 형식이 올바르지 않습니다")
            username = str(me.get("username") or "(없음)")
            bot_id = me.get("id", "?")
        async with http.get(url.removesuffix("getMe") + "getWebhookInfo", allow_redirects=False) as resp:
            data = await resp.json()
            hook = data.get("result") if isinstance(data, dict) else None
            if not isinstance(hook, dict) or not data.get("ok"):
                return _result(
                    "텔레그램 getMe", STATUS_WARN, f"@{username} 연결 정상 · 남은 웹훅이 있는지는 확인하지 못했습니다"
                )
            if hook.get("url"):
                # The address itself may hold a secret, so do not show it.
                return _result(
                    "텔레그램 getMe",
                    STATUS_FAIL,
                    f"@{username}에 예전 웹훅이 남아 있어 학생이 보낸 메시지를 받지 못합니다 — "
                    "docs/self-hosting.md의 `409 Conflict` 항목대로 해제하세요",
                )
            return _result(
                "텔레그램 getMe",
                STATUS_PASS,
                f"@{username} (id={bot_id}) 연결 정상 · 메시지 발송 없음",
                bot_id=bot_id,
                username=username,
            )
    except (aiohttp.ClientError, TimeoutError, ValueError, OSError) as exc:
        msg = f"연결 실패: {type(exc).__name__}"
        return _result("텔레그램 getMe", STATUS_FAIL, msg)


async def run_preflight(
    *,
    db_path: Path | None = None,
    env: Mapping[str, str] | None = None,
    sample_size: int = DEFAULT_SAMPLE_SIZE,
    all_boards: bool = False,
    skip_network: bool = False,
    new: bool = False,
    boards: list[dict[str, Any]] | None = None,
    http: aiohttp.ClientSession | None = None,
    reader: Reader | None = None,
) -> dict[str, Any]:
    resolved_env = os.environ if env is None else env
    checks, resolved_db, token = check_env(resolved_env, db_override=db_path)
    checks.extend(check_database(resolved_db, new=new))

    board_catalog = catalog() if boards is None else boards
    effective_sample = len(board_catalog) if all_boards else sample_size

    if skip_network or (http is not None and reader is not None):
        checks.append(
            await check_feeds_sample(
                board_catalog, sample_size=effective_sample, reader=reader, skip_network=skip_network
            )
        )
        checks.append(await check_telegram_get_me(token, http=http, skip_network=skip_network))
    else:
        owns_http = http is None
        if http is None:
            session = aiohttp.ClientSession(
                timeout=aiohttp.ClientTimeout(total=15),
                connector=aiohttp.TCPConnector(ssl=ssl.create_default_context(cafile=certifi.where())),
            )
        else:
            session = http
        try:
            active_reader = reader if reader is not None else Reader(session)
            checks.append(
                await check_feeds_sample(
                    board_catalog, sample_size=effective_sample, reader=active_reader, skip_network=False
                )
            )
            checks.append(await check_telegram_get_me(token, http=session, skip_network=False))
        finally:
            if owns_http:
                await session.close()

    pass_count = sum(1 for c in checks if c["status"] == STATUS_PASS)
    warn_count = sum(1 for c in checks if c["status"] == STATUS_WARN)
    fail_count = sum(1 for c in checks if c["status"] == STATUS_FAIL)
    return {
        "ok": fail_count == 0,
        "summary": {"pass": pass_count, "warn": warn_count, "fail": fail_count},
        "checks": checks,
    }


def format_report(report: dict[str, Any], *, as_json: bool = False) -> str:
    if as_json:
        return json.dumps(report, ensure_ascii=False, indent=2)
    lines = ["건대봇 v2 재가동 사전 점검 (Preflight)", ""]
    for item in report["checks"]:
        tag = _STATUS_TAG.get(item["status"], f"[{item['status']}]")
        lines.append(f"{tag} {item['name']}: {item['detail']}")
    s = report["summary"]
    lines.append("")
    lines.append(f"요약: 통과 {s['pass']} / 경고 {s['warn']} / 실패 {s['fail']}")
    return "\n".join(lines)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="건대봇 v2 재가동 사전 점검 CLI")
    parser.add_argument("--db", type=Path, default=None, help="점검할 SQLite DB 경로 (기본: DATABASE_PATH)")
    parser.add_argument("--new", action="store_true", help="처음 설치: DB 파일이 아직 없어도 됨")
    parser.add_argument(
        "--sample",
        type=int,
        default=DEFAULT_SAMPLE_SIZE,
        help=f"피드 응답 샘플링 개수 (기본: {DEFAULT_SAMPLE_SIZE}, 파서 유형별 포함)",
    )
    parser.add_argument("--all-boards", action="store_true", help="44개 전체 게시판 피드 점검")
    parser.add_argument("--skip-network", action="store_true", help="피드·텔레그램 네트워크 점검 생략")
    parser.add_argument("--strict", action="store_true", help="경고(WARN)가 있어도 종료 코드 1 반환")
    parser.add_argument("--json", action="store_true", help="JSON 형식으로 출력")
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    report = asyncio.run(
        run_preflight(
            db_path=args.db,
            sample_size=args.sample,
            all_boards=args.all_boards,
            skip_network=args.skip_network,
            new=args.new,
        )
    )
    print(format_report(report, as_json=args.json))
    if not report["ok"]:
        return 1
    if args.strict and report["summary"]["warn"] > 0:
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
