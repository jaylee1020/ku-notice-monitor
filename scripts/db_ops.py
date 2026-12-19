"""Check a service database or publish a verified snapshot at a fresh path."""

import argparse
import os
import sqlite3
import tempfile
from contextlib import closing
from pathlib import Path

from ku_notice_monitor.storage import SCHEMA_VERSION


def check(db: sqlite3.Connection) -> None:
    version = db.execute("PRAGMA user_version").fetchone()[0]
    if not 3 <= version <= SCHEMA_VERSION:
        raise ValueError("unsupported schema")
    if db.execute("PRAGMA integrity_check").fetchall() != [("ok",)]:
        raise ValueError("integrity check failed")
    if db.execute("PRAGMA foreign_key_check").fetchone():
        raise ValueError("orphaned records")
    tables = {"users", "notices", "deliveries", "outbox", "checkpoint", "runs"}
    if version >= 4:
        tables.add("processed_updates")
        db.execute("SELECT original_due FROM outbox LIMIT 0")
    if version >= 5:
        db.execute("SELECT delivery_mode, digest_hour FROM users LIMIT 0")
        db.execute("SELECT pub_date, published_at, cached_at, search_text FROM notices LIMIT 0")
        db.execute("SELECT quiet_deferred FROM outbox LIMIT 0")
    if tables - {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}:
        raise ValueError("missing tables")
    if db.execute("SELECT 1 FROM users WHERE json_type(boards) IS NOT 'array' LIMIT 1").fetchone():
        raise ValueError("invalid subscriptions")


def snapshot(source: Path, destination: Path | None = None) -> None:
    uri = source.resolve(strict=True).as_uri() + "?mode=ro"
    with closing(sqlite3.connect(uri, uri=True)) as db:
        db.execute("PRAGMA trusted_schema=OFF")
        if destination is None:
            check(db)
            return
        for suffix in ("", "-wal", "-shm", "-journal"):
            if os.path.lexists(str(destination) + suffix):
                raise FileExistsError("destination in use")
        # Same filesystem for atomic, no-overwrite publication. Includes committed WAL pages.
        with tempfile.TemporaryDirectory(dir=destination.parent) as folder:
            temp = Path(folder) / "snapshot"
            temp.touch(mode=0o600)
            with closing(sqlite3.connect(temp)) as copy:
                db.backup(copy)
                copy.execute("PRAGMA trusted_schema=OFF")
                copy.execute("PRAGMA journal_mode=DELETE")
                check(copy)
            os.link(temp, destination)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(required=True)
    for action in ("check", "backup", "restore"):
        cmd = commands.add_parser(action)
        cmd.add_argument("source", type=Path)
        if action != "check":
            cmd.add_argument("destination", type=Path)
    args = parser.parse_args()
    try:
        snapshot(args.source.expanduser(), args.destination.expanduser() if hasattr(args, "destination") else None)
    except (OSError, ValueError, sqlite3.Error) as exc:
        parser.exit(1, f"DB 작업 실패 ({type(exc).__name__}). 경로, 권한, 무결성을 확인하세요.\n")
    print("OK")


if __name__ == "__main__":
    main()
