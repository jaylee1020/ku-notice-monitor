import sqlite3
from contextlib import closing

import pytest

from ku_notice_monitor.storage import SCHEMA_VERSION, SQLiteStorage, User
from scripts.db_ops import snapshot


@pytest.mark.parametrize("version", [3, 4, SCHEMA_VERSION])
def test_live_backup_and_restore_preserve_subscriptions(tmp_path, version):
    source, backup, restored = [tmp_path / name for name in ("live", "backup", "restore")]
    with closing(sqlite3.connect(source)) as conn:
        store = SQLiteStorage(conn)
        with store.transaction():
            for cid, status in enumerate(("active", "paused", "blocked"), 1):
                store.save(User(chat_id=cid, status=status, boards={234, 900 + cid}, keywords=["test"]))
            store.enqueue(1, "notice", "broadcast", {"text": "test"})
            store.put("offset", 42)
        before = [store.user(i) for i in range(1, 4)]
        if version < SCHEMA_VERSION:
            with store.transaction():
                if version < 5:
                    conn.execute("DROP INDEX IF EXISTS notices_board_published")
                    conn.execute("DROP INDEX IF EXISTS notices_published_at")
                    for col in ("delivery_mode", "digest_hour"):
                        conn.execute(f"ALTER TABLE users DROP COLUMN {col}")
                    for col in ("pub_date", "published_at", "cached_at", "search_text"):
                        conn.execute(f"ALTER TABLE notices DROP COLUMN {col}")
                    conn.execute("ALTER TABLE outbox DROP COLUMN quiet_deferred")
                if version == 3:
                    conn.execute("DROP TABLE processed_updates")
                    conn.execute("ALTER TABLE outbox DROP COLUMN original_due")
                conn.execute(f"PRAGMA user_version={version}")
        snapshot(source, backup)
        assert conn.execute("PRAGMA user_version").fetchone()[0] == version
        assert backup.stat().st_mode & 0o777 == 0o600
        snapshot(backup)
        snapshot(backup, restored)
        with pytest.raises(FileExistsError):
            snapshot(backup, source)
        if version == SCHEMA_VERSION:
            assert [store.user(i) for i in range(1, 4)] == before
    with closing(sqlite3.connect(restored)) as copy:
        reopened = SQLiteStorage(copy)
        assert [reopened.user(i) for i in range(1, 4)] == before
        assert reopened.get("offset") == 42
        assert reopened.next_message().payload == {"text": "test"}


def test_reject_bad_snapshot(tmp_path):
    source, target = tmp_path / "broken", tmp_path / "new"
    with pytest.raises(FileNotFoundError):
        snapshot(source)
    source.write_bytes(b"invalid sqlite file")
    with pytest.raises(sqlite3.DatabaseError):
        snapshot(source, target)
    assert not target.exists()
    source.unlink()
    with closing(sqlite3.connect(source)) as db:
        SQLiteStorage(db)
        db.execute("PRAGMA foreign_keys=OFF")
        db.execute("INSERT INTO outbox(delivery_id,payload,due) VALUES(1,'{}',0)")
        db.commit()
    with pytest.raises(ValueError, match="orphaned"):
        snapshot(source, target)
    assert not target.exists()
