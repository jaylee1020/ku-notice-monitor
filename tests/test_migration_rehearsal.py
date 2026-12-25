from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import stat
import subprocess
import sys
from pathlib import Path

import pytest
from in_process import run_in_process

from ku_notice_monitor.store import SCHEMA_VERSION, connect

REPO_ROOT = Path(__file__).resolve().parent.parent
MIGRATE_SCRIPT = REPO_ROOT / "scripts" / "migrate.py"
VERIFY_SCRIPT = REPO_ROOT / "scripts" / "verify_migration.py"


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _run_script(script: Path, *args: str) -> subprocess.CompletedProcess[str]:
    env = dict(os.environ)
    existing_pp = env.get("PYTHONPATH", "")
    repo_src = str(REPO_ROOT / "src")
    env["PYTHONPATH"] = f"{repo_src}{os.pathsep}{existing_pp}" if existing_pp else repo_src
    return subprocess.run(
        [sys.executable, str(script), *args],
        capture_output=True,
        text=True,
        env=env,
        check=False,
    )


def _create_legacy_db(path: Path, version: int, *, wal: bool = False) -> None:
    """Create a realistic legacy v1~v5 SQLite DB fixture matching each schema version."""
    assert version in range(1, 6)
    conn = sqlite3.connect(path)
    if wal:
        conn.execute("PRAGMA journal_mode=WAL")

    # v1 base schema
    conn.executescript("""
        CREATE TABLE users (
          chat_id INTEGER PRIMARY KEY,
          status TEXT NOT NULL CHECK(status IN ('active','paused','blocked')),
          profile_text TEXT NOT NULL,
          profile TEXT NOT NULL,
          boards TEXT NOT NULL,
          keywords TEXT NOT NULL,
          awaiting_profile INTEGER NOT NULL,
          followups TEXT NOT NULL,
          consent_at REAL NOT NULL,
          last_batch REAL NOT NULL,
          created_at REAL NOT NULL,
          updated_at REAL NOT NULL,
          next_send REAL NOT NULL DEFAULT 0
        );
        CREATE TABLE notices (
          version TEXT PRIMARY KEY,
          board INTEGER NOT NULL,
          url TEXT,
          title TEXT,
          hash TEXT,
          analysis TEXT NOT NULL
        );
        CREATE TABLE deliveries (
          id INTEGER PRIMARY KEY,
          chat_id INTEGER NOT NULL REFERENCES users ON DELETE CASCADE,
          notice TEXT NOT NULL,
          kind TEXT NOT NULL,
          board INTEGER,
          status TEXT NOT NULL DEFAULT 'pending',
          sent_at REAL,
          UNIQUE(chat_id, notice, kind)
        );
        CREATE INDEX delivery_state ON deliveries(chat_id, status);
        CREATE TABLE outbox (
          delivery_id INTEGER PRIMARY KEY REFERENCES deliveries ON DELETE CASCADE,
          payload TEXT NOT NULL,
          due REAL NOT NULL,
          attempts INTEGER NOT NULL DEFAULT 0
        );
        CREATE INDEX ready ON outbox(due, delivery_id);
        CREATE TABLE checkpoint (key TEXT PRIMARY KEY, value TEXT NOT NULL);
        CREATE TABLE runs (at REAL NOT NULL, counts TEXT NOT NULL);
        PRAGMA user_version=1;
    """)

    if version >= 2:
        conn.executescript("""
            ALTER TABLE users ADD COLUMN quiet_start INTEGER;
            ALTER TABLE users ADD COLUMN quiet_end INTEGER;
            PRAGMA user_version=2;
        """)
    if version >= 3:
        conn.executescript("""
            CREATE INDEX IF NOT EXISTS users_active_batch ON users(status, consent_at, last_batch);
            CREATE INDEX IF NOT EXISTS notices_board ON notices(board);
            CREATE INDEX IF NOT EXISTS deliveries_sent_at ON deliveries(status, sent_at);
            PRAGMA user_version=3;
        """)
    if version >= 4:
        conn.executescript("""
            ALTER TABLE outbox ADD COLUMN original_due REAL;
            CREATE TABLE IF NOT EXISTS processed_updates (
              update_id INTEGER PRIMARY KEY,
              processed_at REAL NOT NULL
            );
            CREATE INDEX IF NOT EXISTS processed_updates_at ON processed_updates(processed_at);
            PRAGMA user_version=4;
        """)
    if version >= 5:
        conn.executescript("""
            ALTER TABLE users ADD COLUMN delivery_mode TEXT DEFAULT 'immediate';
            ALTER TABLE users ADD COLUMN digest_hour INTEGER;
            PRAGMA user_version=5;
        """)

    p1 = json.dumps(
        {
            "schema_version": 1,
            "summary": "컴공 3학년 재학",
            "facts": [
                {"key": "major", "value": "컴퓨터공학부", "certainty": "explicit"},
                {"key": "academic_year", "value": "3", "certainty": "explicit"},
                {"key": "enrollment_status", "value": "재학생", "certainty": "explicit"},
            ],
            "preferences": [
                {"kind": "priority", "statement": "장학"},
                {"kind": "exclude", "statement": "봉사"},
            ],
        },
        ensure_ascii=False,
    )
    p2 = json.dumps(
        {
            "schema_version": 1,
            "summary": "복수전공 휴학",
            "facts": [
                {"key": "major", "value": "수학과", "certainty": "explicit"},
                {"key": "major", "value": "컴퓨터공학부", "certainty": "explicit"},
                {"key": "enrollment_status", "value": "졸업예정자", "certainty": "explicit"},
            ],
            "preferences": [],
        },
        ensure_ascii=False,
    )
    p3 = json.dumps({"schema_version": 1, "summary": "", "facts": [], "preferences": []}, ensure_ascii=False)

    users_data = [
        (1001, "active", "컴공 3학년 장학 관심", p1, [234, 235, 775], ["인턴"], 23, 7, "digest", 9),
        (1002, "paused", "복수전공", p2, [234, 727], ["교환학생"], 22, 8, "immediate", None),
        (1003, "blocked", "", p3, [234], [], None, None, "immediate", None),
    ]
    for cid, st, ptext, prof, bds, kws, qs, qe, dmode, dhour in users_data:
        base_cols = [
            "chat_id",
            "status",
            "profile_text",
            "profile",
            "boards",
            "keywords",
            "awaiting_profile",
            "followups",
            "consent_at",
            "last_batch",
            "created_at",
            "updated_at",
            "next_send",
        ]
        vals: list[object] = [
            cid,
            st,
            ptext,
            prof,
            json.dumps(bds),
            json.dumps(kws, ensure_ascii=False),
            0,
            "{}",
            1700000000.0,
            1700000100.0,
            1700000000.0,
            1700000100.0,
            0.0,
        ]
        if version >= 2:
            base_cols.extend(["quiet_start", "quiet_end"])
            vals.extend([qs, qe])
        if version >= 5:
            base_cols.extend(["delivery_mode", "digest_hour"])
            vals.extend([dmode, dhour])
        placeholders = ",".join("?" for _ in vals)
        conn.execute(f"INSERT INTO users({','.join(base_cols)}) VALUES({placeholders})", vals)

    # Notices & deliveries (including multipart notice collapsing to one receipt key)
    conn.execute(
        "INSERT INTO notices VALUES(?,?,?,?,?,?)",
        ("234:100:hash1", 234, "https://www.konkuk.ac.kr/bbs/konkuk/234/100/artclView.do", "기존 학사공지", "h1", "{}"),
    )
    conn.execute(
        "INSERT INTO notices VALUES(?,?,?,?,?,?)",
        ("235:200:hash2", 235, "https://www.konkuk.ac.kr/bbs/konkuk/235/200/artclView.do", "기존 장학공지", "h2", "{}"),
    )
    conn.executemany(
        "INSERT INTO deliveries VALUES(?,?,?,?,?,?,?)",
        [
            (1, 1001, "234:100:hash1", "notice:0", 234, "sent", 1700000200.0),
            (2, 1001, "234:100:hash1", "notice:1", 234, "sent", 1700000201.0),  # same normalized receipt key
            (3, 1001, "235:200:hash2", "notice:0", 235, "sent", 1700000205.0),
            (4, 1002, "234:100:hash1", "notice:0", 234, "sent", 1700000210.0),
            (5, 1001, "234:101:hash3", "notice:0", 234, "pending", None),  # pending non-reply outbox
            (6, 1001, "update:77", "reply", None, "pending", None),  # pending reply (ignored)
        ],
    )
    if version >= 4:
        conn.execute(
            "INSERT INTO outbox(delivery_id,payload,due,attempts,original_due) VALUES(?,?,?,?,?)",
            (5, json.dumps({"text": "대기중 알림"}, ensure_ascii=False), 1700000300.0, 1, 1700000250.0),
        )
        conn.execute(
            "INSERT INTO outbox(delivery_id,payload,due,attempts,original_due) VALUES(?,?,?,?,?)",
            (6, json.dumps({"text": "답장"}), 1700000300.0, 0, 1700000300.0),
        )
        conn.execute("INSERT INTO processed_updates VALUES(77, 1700000290.0)")
    else:
        conn.execute(
            "INSERT INTO outbox(delivery_id,payload,due,attempts) VALUES(?,?,?,?)",
            (5, json.dumps({"text": "대기중 알림"}, ensure_ascii=False), 1700000300.0, 1),
        )
        conn.execute(
            "INSERT INTO outbox(delivery_id,payload,due,attempts) VALUES(?,?,?,?)",
            (6, json.dumps({"text": "답장"}), 1700000300.0, 0),
        )

    conn.execute("INSERT INTO checkpoint VALUES('offset', ?)", (str(500 + version),))
    conn.execute(
        "INSERT INTO checkpoint VALUES('crawl', ?)",
        (json.dumps({"seen_ids": {"234:100": "2026-12-01", "775:300": "2026-12-02"}, "known_boards": [234, 235]}),),
    )
    conn.execute(
        "INSERT INTO checkpoint VALUES('feed_state', ?)",
        (json.dumps({"https://www.konkuk.ac.kr/bbs/konkuk/234/rssList.do": {"etag": "e1", "last_modified": "m1"}}),),
    )
    conn.execute("INSERT INTO runs VALUES(?, ?)", (1700000500.0, json.dumps({"ok": 44})))
    conn.commit()
    conn.close()


@pytest.mark.parametrize("version", [1, 2, 3, 4, 5])
def test_rehearsal_v1_to_v5_migrate_and_verify(tmp_path: Path, version: int) -> None:
    src_dir = tmp_path / f"src_v{version}"
    dst_dir = tmp_path / f"dst_v{version}"
    src_dir.mkdir()
    dst_dir.mkdir()

    src_db = src_dir / f"legacy_v{version}.sqlite3"
    dst_db = dst_dir / "ku-v2.sqlite3"
    _create_legacy_db(src_db, version)

    src_hash_before = _sha256(src_db)
    src_files_before = sorted(p.name for p in src_dir.iterdir())

    # 1) Run scripts/migrate.py CLI -> must auto-backup first, never touch source, upgrade straight to v201.
    res = run_in_process(MIGRATE_SCRIPT, str(src_db), str(dst_db))
    assert res.returncode == 0, res.stderr
    assert "자동 백업 경로:" in res.stdout
    assert "사용자 3명, 중복 제거한 수신 키 3건 복사 완료" in res.stdout

    # Extract and verify auto-backup file
    backup_line = next(line for line in res.stdout.splitlines() if line.startswith("자동 백업 경로:"))
    backup_path = Path(backup_line.split(":", 1)[1].strip())
    assert backup_path.exists()
    assert stat.S_IMODE(backup_path.stat().st_mode) == 0o600
    bconn = sqlite3.connect(backup_path)
    assert bconn.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
    assert bconn.execute("PRAGMA user_version").fetchone()[0] == version
    bconn.close()

    # Source DB and its directory must be 100% untouched.
    assert _sha256(src_db) == src_hash_before
    assert sorted(p.name for p in src_dir.iterdir()) == src_files_before

    # Migrated DB must be at latest v201 with all expected data preserved.
    db = connect(str(dst_db))
    assert db.execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION
    assert db.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
    assert db.execute("SELECT offset, last_crawl_at FROM cursor_state WHERE id=1").fetchone()[:] == (
        500 + version,
        None,
    )
    u1001 = db.execute("SELECT * FROM people WHERE chat=1001").fetchone()
    prof1001 = json.loads(u1001["profile"])
    assert prof1001["major"] == "컴퓨터공학부"
    assert prof1001["college"] == "공과대학"
    assert prof1001["year"] == "3학년"
    assert prof1001["status"] == "재학"
    assert prof1001["interests"] == ["인턴", "장학"]
    assert prof1001["excludes"] == ["봉사"]
    assert prof1001["boards"] == [234, 235, 775]
    if version >= 2:
        assert (u1001["start"], u1001["end"]) == (23, 7)
    else:
        assert (u1001["start"], u1001["end"]) == (None, None)
    if version >= 5:
        assert (u1001["mode"], u1001["digest_hour"]) == ("daily", 9)
    else:
        assert (u1001["mode"], u1001["digest_hour"]) == ("immediate", 21)
    db.close()

    # 2) Run scripts/verify_migration.py (table & json) -> read-only, zero diff, exit 0.
    dst_hash_before = _sha256(dst_db)
    v_table = run_in_process(VERIFY_SCRIPT, str(src_db), str(dst_db))
    assert v_table.returncode == 0, v_table.stderr + "\n" + v_table.stdout
    assert "마이그레이션 검증 결과 (읽기 전용)" in v_table.stdout
    assert "실패 0" in v_table.stdout

    v_json = run_in_process(VERIFY_SCRIPT, str(src_db), str(dst_db), "--json")
    assert v_json.returncode == 0, v_json.stderr
    payload = json.loads(v_json.stdout)
    assert payload["ok"] is True
    assert payload["old_version"] == version
    assert payload["new_version"] == SCHEMA_VERSION
    assert payload["summary"]["fail"] == 0
    assert payload["summary"]["warn"] == 0

    # Both DBs remain untouched after read-only verification.
    assert _sha256(src_db) == src_hash_before
    assert _sha256(dst_db) == dst_hash_before


def test_rehearsal_wal_without_shm_never_modifies_source(tmp_path: Path) -> None:
    src_dir = tmp_path / "wal_src"
    dst_dir = tmp_path / "wal_dst"
    src_dir.mkdir()
    dst_dir.mkdir()

    src_db = src_dir / "wal_v4.sqlite3"
    dst_db = dst_dir / "ku-v2.sqlite3"
    _create_legacy_db(src_db, 4, wal=True)
    # Remove -shm if present to exercise the read-only fallback path.
    Path(str(src_db) + "-shm").unlink(missing_ok=True)
    src_hash = _sha256(src_db)

    res = run_in_process(MIGRATE_SCRIPT, str(src_db), str(dst_db))
    assert res.returncode == 0, res.stderr
    assert _sha256(src_db) == src_hash
    assert not Path(str(src_db) + "-shm").exists()

    ver = run_in_process(VERIFY_SCRIPT, str(src_db), str(dst_db), "--json")
    assert ver.returncode == 0, ver.stderr
    assert json.loads(ver.stdout)["ok"] is True
    assert _sha256(src_db) == src_hash
    assert not Path(str(src_db) + "-shm").exists()


def test_verify_migration_detects_diffs_and_warnings(tmp_path: Path) -> None:
    src_db = tmp_path / "v5.sqlite3"
    dst_db = tmp_path / "v2.sqlite3"
    _create_legacy_db(src_db, 5)
    assert run_in_process(MIGRATE_SCRIPT, str(src_db), str(dst_db)).returncode == 0

    # Progress cursor + add a new user after cutover -> WARN only, still ok=True (exit 0).
    conn = connect(str(dst_db))
    with conn:
        conn.execute("UPDATE cursor_state SET offset=600 WHERE id=1")
        conn.execute("INSERT INTO people(chat,state,profile) VALUES(9999,'active','{}')")
    conn.close()
    res_warn = run_in_process(VERIFY_SCRIPT, str(src_db), str(dst_db), "--json")
    assert res_warn.returncode == 0
    warn_data = json.loads(res_warn.stdout)
    assert warn_data["ok"] is True
    assert warn_data["summary"]["warn"] >= 2

    # Introduce data loss/corruption: drop a user, tamper boards, delete receipt, regress offset -> FAIL (exit 1).
    conn = connect(str(dst_db))
    with conn:
        conn.execute("DELETE FROM people WHERE chat=1003")
        prof = json.loads(conn.execute("SELECT profile FROM people WHERE chat=1001").fetchone()[0])
        prof["boards"] = [234]
        prof["major"] = "화학과"
        conn.execute("UPDATE people SET profile=? WHERE chat=1001", (json.dumps(prof, ensure_ascii=False),))
        conn.execute("DELETE FROM receipts WHERE chat=1001 AND key='235:200'")
        conn.execute("UPDATE cursor_state SET offset=10 WHERE id=1")
        conn.execute("DELETE FROM posts WHERE key='775:300'")
    conn.close()

    res_fail = run_in_process(VERIFY_SCRIPT, str(src_db), str(dst_db), "--json")
    assert res_fail.returncode == 1
    fail_data = json.loads(res_fail.stdout)
    assert fail_data["ok"] is False
    assert fail_data["summary"]["fail"] >= 5
    assert fail_data["details"]["missing_users"] == [1003]
    assert fail_data["details"]["board_mismatches"] == [1001]
    assert fail_data["details"]["missing_receipts_count"] == 1
    assert fail_data["details"]["missing_baseline_posts"] == 1


def test_migrate_and_verify_error_paths(tmp_path: Path) -> None:
    missing = tmp_path / "missing.sqlite3"
    out = tmp_path / "out.sqlite3"
    assert run_in_process(MIGRATE_SCRIPT, str(missing), str(out)).returncode == 1

    src = tmp_path / "same.sqlite3"
    _create_legacy_db(src, 4)
    assert run_in_process(MIGRATE_SCRIPT, str(src), str(src)).returncode == 1
    assert run_in_process(VERIFY_SCRIPT, str(missing), str(src)).returncode == 1


def test_same_count_record_changes_and_repeat_open(tmp_path: Path) -> None:
    source, target = tmp_path / "legacy.db", tmp_path / "new.db"
    _create_legacy_db(source, 5)
    for _ in range(2):
        assert run_in_process(MIGRATE_SCRIPT, str(source), str(target)).returncode == 0
        conn = connect(str(target))
        assert conn.execute("SELECT COUNT(*) FROM mail").fetchone()[0] == 1
        conn.close()
        assert run_in_process(VERIFY_SCRIPT, str(source), str(target)).returncode == 0
    conn = connect(str(target))
    with conn:
        conn.execute("UPDATE deliveries SET sent_at=42 WHERE id=2")
        conn.execute("UPDATE mail SET payload='{}'")
        conn.execute("UPDATE cache SET etag='wrong'")
    conn.close()
    result = run_in_process(VERIFY_SCRIPT, str(source), str(target), "--json")
    assert result.returncode == 1
    assert json.loads(result.stdout)["summary"]["fail"] == 3
