import json
import sqlite3
from pathlib import Path

SCHEMA = """
CREATE TABLE IF NOT EXISTS people(
 chat INTEGER PRIMARY KEY, state TEXT DEFAULT 'active', profile TEXT, draft TEXT,
 start INTEGER, end INTEGER);
CREATE TABLE IF NOT EXISTS posts(
 id INTEGER PRIMARY KEY, key TEXT UNIQUE, title TEXT, board TEXT, published TEXT,
 url TEXT, summary TEXT, deadline TEXT);
CREATE TABLE IF NOT EXISTS mail(
 chat INTEGER, post INTEGER, reason TEXT, due REAL DEFAULT 0, attempts INTEGER DEFAULT 0,
 sent REAL, vote TEXT, PRIMARY KEY(chat,post));
CREATE INDEX IF NOT EXISTS mail_ready ON mail(due) WHERE sent IS NULL;
CREATE TABLE IF NOT EXISTS receipts(chat INTEGER, key TEXT, PRIMARY KEY(chat,key));
CREATE TABLE IF NOT EXISTS cache(url TEXT PRIMARY KEY, etag TEXT, modified TEXT);
CREATE TABLE IF NOT EXISTS reservations(key TEXT PRIMARY KEY, day TEXT, micros INTEGER);
CREATE INDEX IF NOT EXISTS usage ON reservations(day);
CREATE TABLE IF NOT EXISTS cursor_state(id INTEGER PRIMARY KEY, offset INTEGER);
INSERT OR IGNORE INTO cursor_state VALUES(1,0);
PRAGMA user_version=200;
"""


def connect(path: str) -> sqlite3.Connection:
    db = sqlite3.connect(path)
    db.row_factory = sqlite3.Row
    version = db.execute("pragma user_version").fetchone()[0]
    if version not in (0, 200) or (not version and db.execute("select 1 from sqlite_master").fetchone()):
        db.close()
        raise ValueError("새 DB 또는 마이그레이션 결과 파일을 지정하세요.")
    db.executescript(SCHEMA)
    return db


def convert(row: sqlite3.Row) -> dict:
    old = json.loads(row["profile"])

    def field(name):
        values = {f["value"] for f in old.get("facts", []) if f["key"] == name and f["certainty"] == "explicit"}
        return next(iter(values)) if len(values) == 1 else ""

    interests = json.loads(row["keywords"]) + [
        p["statement"] for p in old.get("preferences", []) if p["kind"] == "priority"
    ]
    return dict(
        major=field("major"),
        year=field("academic_year"),
        status=field("enrollment_status"),
        interests=interests,
        bio=row["profile_text"],
        boards=json.loads(row["boards"]),
    )


def migrate(source: Path, target: Path) -> tuple[int, int]:
    # Publish only after a consistent snapshot and a successful conversion.
    import os
    import tempfile
    from contextlib import closing

    with tempfile.TemporaryDirectory(dir=target.parent) as folder:
        stage = Path(folder) / "copy"
        stage.touch(mode=0o600)
        with (
            closing(sqlite3.connect(source.resolve().as_uri() + "?mode=ro", uri=True)) as old,
            closing(sqlite3.connect(stage)) as db,
        ):
            old.backup(db)
            db.row_factory = sqlite3.Row
            if db.execute("pragma user_version").fetchone()[0] not in range(1, 5):
                raise ValueError("지원하지 않는 원본 버전")
            db.executescript(SCHEMA)
            with db:
                for row in db.execute("select * from users"):
                    quiet = (row["quiet_start"], row["quiet_end"]) if "quiet_start" in row.keys() else (None, None)
                    db.execute(
                        "insert into people(chat,state,profile,start,end) values(?,?,?,?,?)",
                        (row["chat_id"], row["status"], json.dumps(convert(row)), *quiet),
                    )
                for chat, notice in db.execute("select chat_id,notice from deliveries where status='sent'"):
                    db.execute("insert or ignore into receipts values(?,?)", (chat, ":".join(notice.split(":")[:2])))
                db.execute(
                    "update cursor_state set offset=coalesce((select value from checkpoint where key='offset'),0)"
                )
                counts = db.execute("""select (select count(*) from people),
      (select count(*) from deliveries where status='sent')""").fetchone()
        os.link(stage, target)
        return counts[0], counts[1]
