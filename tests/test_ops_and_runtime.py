from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import signal
import sqlite3
import stat
import subprocess
import sys
import time
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from ku_notice_monitor import __main__ as runtime
from ku_notice_monitor.ops import (
    KST,
    PT,
    SecretRedactingFilter,
    backup_db,
    collect_stats,
    health_check,
    prune_runtime_tables,
    redact_secrets,
    restore_db,
    setup_logging,
    write_heartbeat,
)
from ku_notice_monitor.store import SCHEMA_VERSION, connect

REPO_ROOT = Path(__file__).resolve().parent.parent
OPS_SCRIPT = REPO_ROOT / "scripts" / "ops.py"


def _seed_v2_db(path: Path) -> sqlite3.Connection:
    db = connect(str(path))
    with db:
        db.executemany(
            "INSERT INTO people(chat,state,profile,start,end) VALUES(?,?,?,?,?)",
            [
                (101, "active", '{"major":"컴퓨터공학부"}', 23, 7),
                (102, "paused", '{"major":"수학과"}', None, None),
                (103, "blocked", '{"major":"경영학과"}', None, None),
            ],
        )
        db.executemany(
            "INSERT INTO posts(id,key,title,board,published,url,summary,deadline) VALUES(?,?,?,?,?,?,?,?)",
            [
                (1, "234:1", "장학 안내", "장학공지", "2026-12-20", "https://www.konkuk.ac.kr/1", "요약1", "12월 31일"),
                (2, "234:2", "학사 안내", "학사공지", "2026-12-20", "https://www.konkuk.ac.kr/2", "요약2", ""),
                (3, "234:3", "취업 안내", "취업공지", "2026-12-20", "https://www.konkuk.ac.kr/3", "요약3", ""),
            ],
        )
        db.executemany(
            "INSERT INTO mail(chat,post,reason,due,attempts,sent) VALUES(?,?,?,?,?,?)",
            [
                (101, 1, "관심", 0.0, 0, None),  # pending
                (101, 2, "관심", 0.0, 1, 1700000000.0),  # sent
                (101, 3, "관심", 0.0, 8, None),  # failed
            ],
        )
        db.executemany("INSERT INTO receipts(chat,key) VALUES(?,?)", [(101, "234:2"), (102, "234:9")])
        db.execute("INSERT INTO cache(url,etag,modified) VALUES('https://www.konkuk.ac.kr/rss','e1','m1')")
        db.execute("UPDATE cursor_state SET offset=42 WHERE id=1")
    return db


def _run_cli(*args: str, env: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
    merged_env = dict(os.environ)
    existing_pp = merged_env.get("PYTHONPATH", "")
    repo_src = str(REPO_ROOT / "src")
    merged_env["PYTHONPATH"] = f"{repo_src}{os.pathsep}{existing_pp}" if existing_pp else repo_src
    if env:
        merged_env.update(env)
    return subprocess.run(
        [sys.executable, str(OPS_SCRIPT), *args],
        capture_output=True,
        text=True,
        env=merged_env,
        check=False,
    )


def test_logging_setup_formats_and_secret_redaction(monkeypatch, capsys):
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "999888777:AAHsecretTokenValue_XYZ")
    monkeypatch.setenv("GEMINI_API_KEY", "AIzaSySecretKey123456")

    raw = (
        "POST https://api.telegram.org/bot123456789:ABC-def_987654/sendMessage "
        "token=999888777:AAHsecretTokenValue_XYZ "
        "key=AIzaSySecretKey123456 "
        "x-goog-api-key: anotherHeaderSecretValue"
    )
    redacted = redact_secrets(raw)
    assert "ABC-def_987654" not in redacted
    assert "AAHsecretTokenValue_XYZ" not in redacted
    assert "AIzaSySecretKey123456" not in redacted
    assert "anotherHeaderSecretValue" not in redacted
    assert "bot[REDACTED]" in redacted
    assert "x-goog-api-key: [REDACTED]" in redacted

    # JSON format logger with KST timestamp and SecretRedactingFilter
    logger = setup_logging(level="DEBUG", fmt="json")
    assert logger.level == logging.DEBUG
    logger.info(
        "호출 실패 %s",
        "https://api.telegram.org/bot555:SecretXYZ/getUpdates",
        extra={"header": "x-goog-api-key=HeaderSecret99", "api_key": "AIzaSySecretKey123456"},
    )
    err_line = capsys.readouterr().err.strip().splitlines()[-1]
    parsed = json.loads(err_line)
    assert parsed["ts"].endswith("+09:00")
    assert parsed["level"] == "INFO"
    assert "SecretXYZ" not in err_line
    assert "HeaderSecret99" not in err_line
    assert "AIzaSySecretKey123456" not in err_line

    # Text format logger also uses KST timestamp and redacts extras/exceptions
    logger = setup_logging(level="INVALID_LEVEL", fmt="text")
    assert logger.level == logging.INFO
    try:
        raise RuntimeError("boom AIzaSySecretKey123456")
    except RuntimeError:
        logger.exception("요청 오류 bot111:TokSecret")
    text_out = capsys.readouterr().err
    assert "+09:00" in text_out
    assert "TokSecret" not in text_out
    assert "AIzaSySecretKey123456" not in text_out

    # Direct filter check
    flt = SecretRedactingFilter()
    rec = logging.LogRecord("ku_notice_monitor", logging.WARNING, __file__, 1, "bad %s", ("bot222:KeepOut",), None)
    assert flt.filter(rec) is True
    assert "KeepOut" not in rec.msg and rec.args == ()


def test_backup_db_live_wal_permissions_and_rotation(tmp_path):
    db_path = tmp_path / "ku-v2.sqlite3"
    db = _seed_v2_db(db_path)
    # Write an uncheckpointed WAL transaction while connection remains open
    with db:
        db.execute("INSERT INTO receipts(chat,key) VALUES(103,'234:wal_live')")

    backup_dir = tmp_path / "backups"
    b1 = backup_db(db_path, backup_dir=backup_dir, keep=2)
    b2 = backup_db(db_path, backup_dir=backup_dir, keep=2)
    b3 = backup_db(db_path, backup_dir=backup_dir, keep=2)

    assert re.match(r"^ku-v2-\d{8}-\d{6}(?:-\d{2})?\.sqlite3$", b1.name)
    remaining = sorted(p.name for p in backup_dir.glob("ku-v2-*.sqlite3"))
    assert len(remaining) == 2
    assert b1.name not in remaining
    assert b2.name in remaining and b3.name in remaining

    for bk in (b2, b3):
        mode = stat.S_IMODE(bk.stat().st_mode)
        assert mode == 0o600
        conn = sqlite3.connect(bk)
        assert conn.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
        assert conn.execute("SELECT COUNT(*) FROM receipts WHERE key='234:wal_live'").fetchone()[0] == 1
        conn.close()

    # Explicit destination path
    explicit = tmp_path / "custom" / "snapshot.sqlite3"
    assert backup_db(db_path, dest=explicit) == explicit
    assert explicit.exists()
    assert stat.S_IMODE(explicit.stat().st_mode) == 0o600

    # Missing source raises FileNotFoundError
    with pytest.raises(FileNotFoundError):
        backup_db(tmp_path / "does-not-exist.sqlite3")

    db.close()


def test_restore_db_happy_path_safety_backup_and_rejections(tmp_path):
    target = tmp_path / "prod.sqlite3"
    db = _seed_v2_db(target)
    db.close()

    backup_file = backup_db(target, dest=tmp_path / "good_backup.sqlite3")

    # Mutate live target after backup (including WAL/SHM sidecars)
    live = connect(str(target))
    with live:
        live.execute("DELETE FROM people WHERE chat=103")
        live.execute("INSERT INTO receipts(chat,key) VALUES(999,'post_backup')")
    live.close()

    # Create fake stale sidecars to ensure restore cleans them up
    wal = Path(str(target) + "-wal")
    shm = Path(str(target) + "-shm")
    wal.write_bytes(b"stale-wal")
    shm.write_bytes(b"stale-shm")

    safety = restore_db(backup_file, target, safety_backup=True)
    assert safety is not None and safety.exists()
    assert stat.S_IMODE(safety.stat().st_mode) == 0o600
    assert not wal.exists() and not shm.exists()

    # Safety backup captured the pre-restore state
    s_conn = sqlite3.connect(safety)
    assert s_conn.execute("SELECT COUNT(*) FROM receipts WHERE key='post_backup'").fetchone()[0] == 1
    s_conn.close()

    # Restored target contains exact backed-up data
    r_conn = connect(str(target))
    assert r_conn.execute("SELECT COUNT(*) FROM people").fetchone()[0] == 3
    assert r_conn.execute("SELECT COUNT(*) FROM posts").fetchone()[0] == 3
    assert r_conn.execute("SELECT COUNT(*) FROM mail").fetchone()[0] == 3
    assert r_conn.execute("SELECT COUNT(*) FROM receipts").fetchone()[0] == 2
    assert r_conn.execute("SELECT offset FROM cursor_state").fetchone()[0] == 42
    assert r_conn.execute("SELECT COUNT(*) FROM receipts WHERE key='post_backup'").fetchone()[0] == 0
    r_conn.close()

    # Rejections leave target untouched
    before_bytes = target.read_bytes()

    with pytest.raises(ValueError):
        restore_db(tmp_path / "missing.sqlite3", target)

    corrupt = tmp_path / "corrupt.sqlite3"
    corrupt.write_bytes(b"this is definitely not a sqlite database")
    with pytest.raises(ValueError):
        restore_db(corrupt, target)

    legacy = tmp_path / "legacy_v4.sqlite3"
    lc = sqlite3.connect(legacy)
    lc.executescript("PRAGMA user_version=4; CREATE TABLE users(id INTEGER PRIMARY KEY);")
    lc.commit()
    lc.close()
    with pytest.raises(ValueError):
        restore_db(legacy, target)

    incomplete_v2 = tmp_path / "incomplete_v2.sqlite3"
    ic = sqlite3.connect(incomplete_v2)
    ic.executescript("PRAGMA user_version=201; CREATE TABLE people(chat INTEGER PRIMARY KEY);")
    ic.commit()
    ic.close()
    with pytest.raises(ValueError):
        restore_db(incomplete_v2, target)

    assert target.read_bytes() == before_bytes

    # safety_backup=False returns None
    assert restore_db(backup_file, target, safety_backup=False) is None


def test_collect_stats_heartbeat_and_health_check(tmp_path):
    db_path = tmp_path / "service.sqlite3"
    db = _seed_v2_db(db_path)

    pt_today = datetime.now(PT).date()
    pt_day = pt_today.isoformat()
    pt_prev_month = (pt_today.replace(day=1) - timedelta(days=1)).isoformat()

    with db:
        db.executemany(
            "INSERT INTO reservations(key,day,micros) VALUES(?,?,?)",
            [
                ("234:1", pt_day, 5000),  # today summary
                ("234:2", pt_day, 3000),  # today summary
                ("dec:234:1:a", pt_day, 1500),  # today decision
                ("234:old", pt_prev_month, 999999),  # previous month (excluded from month USD)
            ],
        )
        db.execute(
            "INSERT INTO judgments(post_key,profile_hash,send,reason,created) VALUES('234:1','h1',1,'ok',?)",
            (time.time(),),
        )

    stats = collect_stats(db)
    assert stats["schema_version"] == SCHEMA_VERSION
    assert stats["users"] == {"active": 1, "paused": 1, "blocked": 1, "total": 3}
    assert stats["posts"] == 3
    assert stats["receipts"] == 2
    assert stats["mail_pending"] == 1
    assert stats["mail_sent"] == 1
    assert stats["mail_failed"] == 1
    assert stats["judgments"] == 1
    assert stats["cache"] == 1
    gemini = stats["gemini"]
    assert isinstance(gemini, dict)
    assert gemini["day"] == pt_day
    assert gemini["today_summary_calls"] == 2
    assert gemini["today_decision_calls"] == 1
    assert gemini["month_estimated_usd"] == pytest.approx(0.0095)
    db.close()

    # A bot that never ran is not healthy, even with an intact DB.
    hb_path = tmp_path / "service.sqlite3.heartbeat.json"
    res_no_hb = health_check(db_path, heartbeat_path=hb_path)
    assert res_no_hb["ok"] is False
    assert "실행된 기록이 없습니다" in str(res_no_hb["issues"])
    assert health_check(db_path)["ok"] is True
    assert res_no_hb["heartbeat"] is None
    assert res_no_hb["heartbeat_age_sec"] is None

    # Fresh heartbeat -> ok=True, 0o600 permissions, KST ISO string
    write_heartbeat(hb_path, {"status": "ok", "boards_ok": 44, "boards_failed": 0})
    assert stat.S_IMODE(hb_path.stat().st_mode) == 0o600
    hb_data = json.loads(hb_path.read_text(encoding="utf-8"))
    assert hb_data["kst"].endswith("+09:00")
    assert isinstance(hb_data["ts"], float)

    res_fresh = health_check(db_path, heartbeat_path=hb_path, max_stale_sec=60)
    assert res_fresh["ok"] is True
    assert isinstance(res_fresh["heartbeat_age_sec"], float)
    assert res_fresh["heartbeat_age_sec"] < 10

    # Stale heartbeat -> ok=False
    stale_payload = {"status": "ok", "ts": time.time() - 5000, "kst": "2026-01-01T00:00:00+09:00"}
    hb_path.write_text(json.dumps(stale_payload), encoding="utf-8")
    res_stale = health_check(db_path, heartbeat_path=hb_path, max_stale_sec=2400)
    assert res_stale["ok"] is False
    assert any("하트비트" in str(i) for i in res_stale["issues"])  # type: ignore[union-attr]

    # Malformed heartbeat -> ok=False
    hb_path.write_text("{not-json", encoding="utf-8")
    res_bad_hb = health_check(db_path, heartbeat_path=hb_path)
    assert res_bad_hb["ok"] is False

    # Missing DB -> ok=False and MUST NOT create the file
    missing_db = tmp_path / "never_created.sqlite3"
    res_missing = health_check(missing_db)
    assert res_missing["ok"] is False
    assert not missing_db.exists()

    # Corrupt DB -> ok=False
    corrupt_db = tmp_path / "bad.sqlite3"
    corrupt_db.write_bytes(b"corrupted bytes")
    assert health_check(corrupt_db)["ok"] is False


def test_prune_runtime_tables_only_deletes_expired_cache(tmp_path):
    db_path = tmp_path / "prune.sqlite3"
    db = _seed_v2_db(db_path)
    now = time.time()
    today_kst = datetime.now(KST).date()
    old_day = (today_kst - timedelta(days=20)).isoformat()
    recent_day = (today_kst - timedelta(days=2)).isoformat()

    with db:
        db.executemany(
            "INSERT INTO judgments(post_key,profile_hash,send,reason,created) VALUES(?,?,?,?,?)",
            [
                ("234:1", "old1", 1, "r", now - 40 * 86400),
                ("234:2", "old2", 0, "r", now - 31 * 86400),
                ("234:3", "new1", 1, "r", now - 5 * 86400),
            ],
        )
        db.executemany(
            "INSERT INTO user_quota(chat,day,count) VALUES(?,?,?)",
            [
                (101, old_day, 5),
                (101, recent_day, 2),
            ],
        )
        db.execute("INSERT INTO reservations(key,day,micros) VALUES('keep:1','2020-01-01',1234)")

    deleted = prune_runtime_tables(db, judgment_days=30, quota_days=14)
    assert deleted == {"judgments": 2, "user_quota": 1}

    assert db.execute("SELECT COUNT(*) FROM judgments").fetchone()[0] == 1
    assert db.execute("SELECT COUNT(*) FROM user_quota").fetchone()[0] == 1
    # Core tables untouched
    assert db.execute("SELECT COUNT(*) FROM people").fetchone()[0] == 3
    assert db.execute("SELECT COUNT(*) FROM posts").fetchone()[0] == 3
    assert db.execute("SELECT COUNT(*) FROM mail").fetchone()[0] == 3
    assert db.execute("SELECT COUNT(*) FROM receipts").fetchone()[0] == 2
    assert db.execute("SELECT COUNT(*) FROM cache").fetchone()[0] == 1
    assert db.execute("SELECT COUNT(*) FROM reservations").fetchone()[0] == 1
    assert db.execute("SELECT offset FROM cursor_state").fetchone()[0] == 42
    db.close()


def test_runtime_env_heartbeat_and_graceful_shutdown(tmp_path, monkeypatch):
    # CRAWL_INTERVAL_SEC default, clamping, invalid
    monkeypatch.delenv("CRAWL_INTERVAL_SEC", raising=False)
    assert runtime._crawl_interval_sec() == 900
    monkeypatch.setenv("CRAWL_INTERVAL_SEC", "10")
    assert runtime._crawl_interval_sec() == 60
    monkeypatch.setenv("CRAWL_INTERVAL_SEC", "1200")
    assert runtime._crawl_interval_sec() == 1200
    monkeypatch.setenv("CRAWL_INTERVAL_SEC", "bad")
    assert runtime._crawl_interval_sec() == 900

    # _resolve_heartbeat_path
    mem_db = connect(":memory:")
    monkeypatch.delenv("HEARTBEAT_PATH", raising=False)
    assert runtime._resolve_heartbeat_path(mem_db) is None
    monkeypatch.setenv("HEARTBEAT_PATH", "")
    assert runtime._resolve_heartbeat_path(mem_db) is None
    monkeypatch.setenv("HEARTBEAT_PATH", str(tmp_path / "custom.hb"))
    assert runtime._resolve_heartbeat_path(mem_db) == tmp_path / "custom.hb"
    mem_db.close()

    # Graceful shutdown on SIGTERM writes stopped heartbeat and finishes cleanly
    db_path = tmp_path / "bot.sqlite3"
    hb_path = tmp_path / "bot.sqlite3.heartbeat.json"
    db = _seed_v2_db(db_path)
    with db:
        db.execute("INSERT INTO judgments VALUES('234:1','expired',1,'r',?)", (time.time() - 40 * 86400,))
    monkeypatch.delenv("HEARTBEAT_PATH", raising=False)
    monkeypatch.setenv("CRAWL_INTERVAL_SEC", "3600")

    fake_api = MagicMock()
    fake_api.call = AsyncMock(return_value=True)

    async def fake_collect(_db, _reader, _board, *, catchup=None):
        await asyncio.sleep(0)

    async def fake_poll(_db, _api):
        await asyncio.sleep(0.05)
        return False

    async def fake_drain(_db, _api):
        await asyncio.sleep(0.05)
        return False

    async def scenario():
        task = asyncio.create_task(runtime.run(db))
        await asyncio.sleep(0.15)
        os.kill(os.getpid(), signal.SIGTERM)
        await asyncio.wait_for(task, timeout=3.0)

    with (
        patch.object(runtime, "Telegram", return_value=fake_api),
        patch.object(runtime, "catalog", return_value=[{"id": 234, "name": "학사공지"}]),
        patch.object(runtime, "collect", side_effect=fake_collect),
        patch.object(runtime, "poll", side_effect=fake_poll),
        patch.object(runtime, "drain", side_effect=fake_drain),
    ):
        asyncio.run(scenario())

    assert [call.args[0] for call in fake_api.call.await_args_list] == [
        "setMyCommands", "setMyDescription", "setMyShortDescription"
    ]
    assert hb_path.exists()
    hb = json.loads(hb_path.read_text(encoding="utf-8"))
    assert hb["status"] == "stopped"
    assert hb["active_users"] == 1
    assert hb["pending_mail"] == 1
    assert db.execute("SELECT COUNT(*) FROM judgments").fetchone()[0] == 0
    db.close()


def test_poll_logging_omits_chat_id_and_profile(caplog):
    db = connect(":memory:")
    api = AsyncMock()
    secret_chat_id = 987654321
    api.call.side_effect = [
        [
            {
                "update_id": 1,
                "message": {"chat": {"type": "private", "id": secret_chat_id}, "text": "민감한자기소개"},
            }
        ],
        runtime.Failure(403),
    ]
    with (
        caplog.at_level(logging.WARNING, logger="ku_notice_monitor"),
        patch.object(runtime, "handle", return_value=(secret_chat_id, {"text": "응답"})),
    ):
        asyncio.run(runtime.poll(db, api))
    joined = "\n".join(r.getMessage() + " " + str(r.__dict__) for r in caplog.records)
    assert "응답 전송 오류" in joined
    assert str(secret_chat_id) not in joined
    assert "민감한자기소개" not in joined
    db.close()


def test_ops_cli_subcommands(tmp_path):
    db_path = tmp_path / "cli.sqlite3"
    hb_path = tmp_path / "cli.sqlite3.heartbeat.json"
    db = _seed_v2_db(db_path)
    with db:
        db.execute("INSERT INTO judgments VALUES('234:1','h_old',1,'r',?)", (time.time() - 45 * 86400,))
        db.execute("INSERT INTO user_quota VALUES(101,'2020-01-01',3)")
    db.close()

    # health (healthy)
    write_heartbeat(hb_path, {"status": "ok", "boards_ok": 44, "boards_failed": 0})
    r_health = _run_cli("health", "--db", str(db_path), "--json")
    assert r_health.returncode == 0
    payload = json.loads(r_health.stdout)
    assert payload["ok"] is True
    assert payload["stats"]["users"]["total"] == 3

    # health (missing DB -> exit 1)
    r_missing = _run_cli("health", "--db", str(tmp_path / "nope.sqlite3"))
    assert r_missing.returncode == 1

    # stats (--json and text)
    r_stats_json = _run_cli("stats", "--db", str(db_path), "--json")
    assert r_stats_json.returncode == 0
    assert json.loads(r_stats_json.stdout)["posts"] == 3
    r_stats_txt = _run_cli("stats", "--db", str(db_path))
    assert r_stats_txt.returncode == 0
    assert "스키마 버전" in r_stats_txt.stdout

    # backup (--dir and --keep)
    bdir = tmp_path / "cli_backups"
    r_bk = _run_cli("backup", "--db", str(db_path), "--dir", str(bdir), "--keep", "2")
    assert r_bk.returncode == 0
    backups = list(bdir.glob("cli-*.sqlite3"))
    assert len(backups) == 1

    # prune
    r_prune = _run_cli("prune", "--db", str(db_path), "--judgment-days", "30", "--quota-days", "14")
    assert r_prune.returncode == 0
    assert "judgments 1건" in r_prune.stdout and "user_quota 1건" in r_prune.stdout

    # restore (happy path + safety backup)
    r_res = _run_cli("restore", str(backups[0]), "--db", str(db_path))
    assert r_res.returncode == 0
    assert "안전 백업 저장" in r_res.stdout and "복구 완료" in r_res.stdout

    # restore (no safety backup)
    r_res2 = _run_cli("restore", str(backups[0]), "--db", str(db_path), "--no-safety-backup")
    assert r_res2.returncode == 0
    assert "안전 백업" not in r_res2.stdout

    # restore (bad backup -> exit 1)
    bad_file = tmp_path / "bad.sqlite3"
    bad_file.write_text("not sqlite", encoding="utf-8")
    r_bad = _run_cli("restore", str(bad_file), "--db", str(db_path))
    assert r_bad.returncode == 1
