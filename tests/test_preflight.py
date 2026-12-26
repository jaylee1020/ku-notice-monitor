from __future__ import annotations

import asyncio
import hashlib
import json
import os
import sqlite3
import subprocess
import sys
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import aiohttp

from ku_notice_monitor.crawl import catalog
from ku_notice_monitor.store import connect
from scripts import preflight

REPO_ROOT = Path(__file__).resolve().parent.parent
PREFLIGHT_SCRIPT = REPO_ROOT / "scripts" / "preflight.py"
FIXTURES = REPO_ROOT / "tests" / "fixtures" / "boards"
VALID_TOKEN = "123456789:AAH_valid_Test_Bot_Token_1234567890"


def _make_v2_db(path: Path, *, mode: int = 0o600) -> None:
    db = connect(str(path))
    with db:
        db.execute("INSERT INTO people(chat,state,profile) VALUES(1,'active','{\"major\":\"컴퓨터공학부\"}')")
        db.execute("UPDATE cursor_state SET offset=88 WHERE id=1")
    db.close()
    os.chmod(path, mode)


def _mock_get_me_session(payload: object, *, status: int = 200, error: Exception | None = None) -> MagicMock:
    http = MagicMock()
    if error is not None:
        http.get.side_effect = error
        return http
    resp = MagicMock(status=status)
    resp.json = AsyncMock(return_value=payload)
    cm = MagicMock()
    cm.__aenter__ = AsyncMock(return_value=resp)
    cm.__aexit__ = AsyncMock(return_value=None)
    http.get.return_value = cm
    return http


def _fixture_bytes_for_board(board: dict) -> bytes:
    parser = board["parser"]
    bid = board["id"]
    if parser == "k2web_rss":
        raw = (FIXTURES / "k2web_rss.xml").read_bytes()
        return raw.replace(b"/234/", f"/{bid}/".encode())
    if parser == "itsp_list":
        return (FIXTURES / "itsp_list_startup.html").read_bytes()
    raw = (FIXTURES / "k2web_list_ee.html").read_bytes()
    return raw.replace(b"/407/", f"/{bid}/".encode())


def test_select_sample_boards_covers_all_parsers_and_44_catalog() -> None:
    boards = catalog()
    assert len(boards) == 44
    sample = preflight.select_sample_boards(boards, 6)
    assert len(sample) == 6
    assert len({b["id"] for b in sample}) == 6
    assert {b["parser"] for b in sample} == {"k2web_rss", "k2web_list", "itsp_list"}
    assert len(preflight.select_sample_boards(boards, 44)) == 44


def test_preflight_all_pass_with_mocked_feeds_and_get_me(tmp_path: Path) -> None:
    db_path = tmp_path / "ku-v2.sqlite3"
    _make_v2_db(db_path, mode=0o600)
    db_hash_before = hashlib.sha256(db_path.read_bytes()).hexdigest()

    boards = catalog()
    by_url = {preflight.listing(b): b for b in boards}
    reader = AsyncMock(body_waits={}, unread_pages={}, full_reads={})

    async def fake_fetch(url: str, _headers: dict) -> tuple[bytes, str, str]:
        return _fixture_bytes_for_board(by_url[url]), "etag1", ""

    reader.fetch.side_effect = fake_fetch
    http = _mock_get_me_session({"ok": True, "result": {"id": 123456789, "username": "ku_notice_v2_bot"}})
    env = {
        "DATABASE_PATH": str(db_path),
        "TELEGRAM_BOT_TOKEN": VALID_TOKEN,
        "GEMINI_API_KEY": "AIzaSyFakeKeyForPreflightTest12345",
    }

    report = asyncio.run(preflight.run_preflight(env=env, http=http, reader=reader))
    assert report["ok"] is True
    assert report["summary"]["fail"] == 0
    assert report["summary"]["warn"] == 0

    # Verify only read-only methods were called (zero sendMessage / getUpdates) and no secrets leak.
    assert [call.args[0].rsplit("/", 1)[1] for call in http.get.call_args_list] == ["getMe", "getWebhookInfo"]
    http.post.assert_not_called()

    rendered = preflight.format_report(report)
    rendered_json = preflight.format_report(report, as_json=True)
    assert VALID_TOKEN not in rendered
    assert VALID_TOKEN not in rendered_json
    assert "AIzaSyFakeKeyForPreflightTest12345" not in rendered
    assert "AIzaSyFakeKeyForPreflightTest12345" not in rendered_json
    assert "@ku_notice_v2_bot" in rendered
    assert "메시지 발송 없음" in rendered
    assert "샘플 44/44개 정상" in rendered

    # DB must never be modified by preflight.
    assert hashlib.sha256(db_path.read_bytes()).hexdigest() == db_hash_before


def test_preflight_env_and_db_failure_and_warning_states(tmp_path: Path) -> None:
    # 1) Legacy v1 DB + missing token + missing Gemini -> FAIL on token & v1 schema, WARN on Gemini & getMe skipped
    v1_path = tmp_path / "legacy.sqlite3"
    c = sqlite3.connect(v1_path)
    c.executescript("PRAGMA user_version=4; CREATE TABLE users(chat_id INTEGER PRIMARY KEY);")
    c.commit()
    c.close()
    os.chmod(v1_path, 0o644)

    report = asyncio.run(
        preflight.run_preflight(
            db_path=v1_path,
            env={"TELEGRAM_BOT_TOKEN": "not-a-valid-token"},
            skip_network=True,
        )
    )
    assert report["ok"] is False
    by_name = {c["name"]: c for c in report["checks"]}
    assert by_name["환경변수 TELEGRAM_BOT_TOKEN"]["status"] == "FAIL"
    assert by_name["환경변수 GEMINI_API_KEY"]["status"] == "WARN"
    assert by_name["DB 파일 권한"]["status"] == "WARN"
    assert by_name["DB 스키마 버전"]["status"] == "FAIL"
    assert "migrate.py" in by_name["DB 스키마 버전"]["detail"]
    assert by_name["텔레그램 getMe"]["status"] == "WARN"

    # 2) v200 DB -> WARN (auto-upgrades to v201)
    v200_path = tmp_path / "v200.sqlite3"
    c2 = sqlite3.connect(v200_path)
    c2.executescript("""
        CREATE TABLE people(chat INTEGER PRIMARY KEY);
        CREATE TABLE posts(id INTEGER PRIMARY KEY);
        CREATE TABLE mail(chat INTEGER, post INTEGER);
        CREATE TABLE receipts(chat INTEGER, key TEXT);
        CREATE TABLE cursor_state(id INTEGER PRIMARY KEY, offset INTEGER);
        PRAGMA user_version=200;
    """)
    c2.commit()
    c2.close()
    os.chmod(v200_path, 0o600)

    rep200 = asyncio.run(
        preflight.run_preflight(
            db_path=v200_path,
            env={"DATABASE_PATH": str(v200_path), "TELEGRAM_BOT_TOKEN": VALID_TOKEN},
            skip_network=True,
        )
    )
    assert rep200["ok"] is True
    by_name200 = {c["name"]: c for c in rep200["checks"]}
    assert by_name200["DB 스키마 버전"]["status"] == "WARN"
    assert "v201" in by_name200["DB 스키마 버전"]["detail"]

    # 3) Missing DB file -> FAIL
    rep_missing = asyncio.run(
        preflight.run_preflight(
            db_path=tmp_path / "nope.sqlite3",
            env={"DATABASE_PATH": str(tmp_path / "nope.sqlite3"), "TELEGRAM_BOT_TOKEN": VALID_TOKEN},
            skip_network=True,
        )
    )
    assert rep_missing["ok"] is False


def test_preflight_does_not_pass_when_the_webhook_is_unknown() -> None:
    http = _mock_get_me_session(None)
    http.get.return_value.__aenter__.return_value.json.side_effect = [
        {"ok": True, "result": {"id": 1, "username": "ku_bot"}},
        {"ok": False, "error_code": 429},
    ]
    check = asyncio.run(preflight.check_telegram_get_me(VALID_TOKEN, http=http, skip_network=False))
    assert check["status"] == "WARN" and "확인하지 못했습니다" in check["detail"]


def test_preflight_notices_a_webhook_left_by_the_old_bot(tmp_path: Path) -> None:
    db_path = tmp_path / "ok.sqlite3"
    _make_v2_db(db_path)
    env = {"DATABASE_PATH": str(db_path), "TELEGRAM_BOT_TOKEN": VALID_TOKEN}
    http = _mock_get_me_session(
        {"ok": True, "result": {"id": 1, "username": "ku_bot", "url": "https://old.example/hook-secret"}}
    )
    reader = AsyncMock(body_waits={}, unread_pages={}, full_reads={})
    reader.fetch.side_effect = OSError("network down")
    report = asyncio.run(preflight.run_preflight(env=env, sample_size=1, http=http, reader=reader))
    check = next(c for c in report["checks"] if c["name"] == "텔레그램 getMe")
    assert check["status"] == "FAIL" and "웹훅" in check["detail"]
    assert "hook-secret" not in preflight.format_report(report, as_json=True)


def test_preflight_partial_and_total_feed_failures_and_get_me_redaction(tmp_path: Path) -> None:
    db_path = tmp_path / "ok.sqlite3"
    _make_v2_db(db_path)
    boards = catalog()
    by_url = {preflight.listing(b): b for b in boards}

    # Partial feed failure -> WARN
    reader_partial = AsyncMock()
    calls = 0

    async def partial_fetch(url: str, _headers: dict) -> tuple[bytes, str, str]:
        nonlocal calls
        calls += 1
        if calls == 1:
            raise OSError("HTTP 503")
        return _fixture_bytes_for_board(by_url[url]), "", ""

    reader_partial.fetch.side_effect = partial_fetch
    http_fail = _mock_get_me_session(
        None, error=aiohttp.ClientError(f"failed on https://api.telegram.org/bot{VALID_TOKEN}/getMe")
    )
    env = {"DATABASE_PATH": str(db_path), "TELEGRAM_BOT_TOKEN": VALID_TOKEN}

    rep_partial = asyncio.run(preflight.run_preflight(env=env, sample_size=3, http=http_fail, reader=reader_partial))
    by_name = {c["name"]: c for c in rep_partial["checks"]}
    assert by_name["게시판 피드 응답 샘플"]["status"] == "WARN"
    assert by_name["텔레그램 getMe"]["status"] == "FAIL"
    assert VALID_TOKEN not in by_name["텔레그램 getMe"]["detail"]

    # Total feed failure -> FAIL
    reader_down = AsyncMock()
    reader_down.fetch.side_effect = OSError("network down")
    http_401 = _mock_get_me_session({"ok": False, "error_code": 401, "description": "Unauthorized"}, status=401)
    rep_down = asyncio.run(preflight.run_preflight(env=env, sample_size=3, http=http_401, reader=reader_down))
    by_name_down = {c["name"]: c for c in rep_down["checks"]}
    assert by_name_down["게시판 피드 응답 샘플"]["status"] == "FAIL"
    assert by_name_down["텔레그램 getMe"]["status"] == "FAIL"
    assert "401" in by_name_down["텔레그램 getMe"]["detail"]


def test_preflight_cli_subprocess_exit_codes(tmp_path: Path) -> None:
    db_path = tmp_path / "cli.sqlite3"
    _make_v2_db(db_path, mode=0o600)

    env = dict(os.environ)
    env["PYTHONPATH"] = str(REPO_ROOT / "src")
    env["DATABASE_PATH"] = str(db_path)
    env["TELEGRAM_BOT_TOKEN"] = VALID_TOKEN
    env.pop("GEMINI_API_KEY", None)

    # Normal run with --skip-network has WARNs (Gemini unset, network skipped) but 0 FAILs -> exit 0
    proc = subprocess.run(
        [sys.executable, str(PREFLIGHT_SCRIPT), "--skip-network", "--json"],
        capture_output=True,
        text=True,
        env=env,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    data = json.loads(proc.stdout)
    assert data["ok"] is True
    assert data["summary"]["fail"] == 0
    assert data["summary"]["warn"] >= 1

    # With --strict, WARN produces exit 1
    proc_strict = subprocess.run(
        [sys.executable, str(PREFLIGHT_SCRIPT), "--skip-network", "--strict"],
        capture_output=True,
        text=True,
        env=env,
        check=False,
    )
    assert proc_strict.returncode == 1
    assert "[통과]" in proc_strict.stdout
    assert "[경고]" in proc_strict.stdout


def test_preflight_rejects_empty_path_and_unstable_db(tmp_path):
    checks, _, _ = preflight.check_env({"DATABASE_PATH": " "})
    assert checks[0]["status"] == "FAIL"
    path = tmp_path / "v2.db"
    _make_v2_db(path)
    Path(f"{path}-journal").write_bytes(b"unfinished")
    assert any(check["status"] == "FAIL" for check in preflight.check_database(path))
