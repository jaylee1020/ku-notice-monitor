"""Service persistence. The caller owns transaction boundaries and the single writer lease."""

import asyncio
import fcntl
import json
import os
import sqlite3
import time
from collections.abc import Iterator, Sequence
from contextlib import AbstractContextManager, contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal, Protocol

from pydantic import BaseModel, Field

from .models import Article
from .profile import empty_profile_snapshot
from .profile_models import ProfileSnapshot


class User(BaseModel):
    chat_id: int
    status: Literal["active", "paused", "blocked"] = "active"
    profile_text: str = ""
    profile: ProfileSnapshot = Field(default_factory=empty_profile_snapshot)
    boards: set[int]
    keywords: list[str] = Field(default_factory=list)
    awaiting_profile: bool = False
    followups: dict = Field(default_factory=dict)
    last_batch: float = 0
    consent_at: float = Field(default_factory=time.time)
    quiet_start: int | None = None
    quiet_end: int | None = None


@dataclass(frozen=True)
class Pending:
    id: int
    chat_id: int
    payload: dict
    attempts: int
    ready: float
    has_more: bool = True
    quiet_start: int | None = None
    quiet_end: int | None = None


class Storage(Protocol):
    drain_lock: asyncio.Lock

    def transaction(self) -> AbstractContextManager: ...
    def get(self, key: str, default: Any = None) -> Any: ...
    def put(self, key: str, value: Any) -> None: ...
    def user(self, chat_id: int) -> User | None: ...
    def users_batch(self, chat_ids: Sequence[int]) -> list[User]: ...
    def active_ids(self, batch: float | None = None) -> list[int]: ...
    def save(self, user: User) -> None: ...
    def save_batch_progress(self, updates: Sequence[tuple[int, float, dict]]) -> None: ...
    def delete(self, chat_id: int) -> None: ...
    def analysis(self, version: str) -> dict | None: ...
    def cache(self, version: str, article: Article, result: dict) -> None: ...
    def recent_notices(
        self, boards: set[int], board_names: dict[int, str], limit: int = 20
    ) -> list[tuple[Article, dict]]: ...
    def reschedule_quiet(self, chat_id: int, now: float, unmute_at: float) -> None: ...
    def enqueue(
        self,
        chat_id: int,
        notice: str,
        kind: str,
        payload: dict,
        due: float = 0,
        board: int | None = None,
        *,
        payload_json: str | None = None,
        quiet_until: float = 0,
    ) -> bool: ...
    def imported(self, chat_id: int, notice: str, kind: str, sent: float) -> None: ...
    def cancel_reminders(self, chat_id: int, ref: str) -> None: ...
    def next_message(self) -> Pending | None: ...
    def next_messages(self, limit: int = 50, *, ready_before: float | None = None) -> list[Pending]: ...
    def finish(
        self,
        item: Pending,
        now: float,
        retry: float | None = None,
        *,
        failed: bool = False,
        replacement: dict | None = None,
        update_remaining_due: bool = True,
    ) -> None: ...
    def stats(self) -> dict[str, int]: ...
    def admin_summary(self, *, now: float | None = None) -> dict[str, Any]: ...
    def record_run(self, counts: dict[str, int]) -> None: ...
    def is_update_processed(self, update_id: int) -> bool: ...
    def mark_update_processed(self, update_id: int, now: float | None = None) -> bool: ...


SCHEMA_VERSION = 4


def migrate(db: sqlite3.Connection) -> None:
    # Serialize version inspection and DDL. executescript would commit the lock early.
    if db.in_transaction:
        _migrate_locked(db)
    else:
        with db:
            db.execute("BEGIN IMMEDIATE")
            _migrate_locked(db)


def _migrate_locked(db: sqlite3.Connection) -> None:
    def apply(script: str) -> None:
        for statement in script.split(";"):
            if statement.strip():
                db.execute(statement)

    version = db.execute("PRAGMA user_version").fetchone()[0]
    if not 0 <= version <= SCHEMA_VERSION:
        raise ValueError("지원하지 않는 DB 버전입니다.")
    if version == 0:
        apply("""
        CREATE TABLE users (
          chat_id INTEGER PRIMARY KEY, status TEXT NOT NULL CHECK(status IN ('active','paused','blocked')),
          profile_text TEXT NOT NULL, profile TEXT NOT NULL, boards TEXT NOT NULL, keywords TEXT NOT NULL,
          awaiting_profile INTEGER NOT NULL, followups TEXT NOT NULL, consent_at REAL NOT NULL,
          last_batch REAL NOT NULL, created_at REAL NOT NULL, updated_at REAL NOT NULL,
          next_send REAL NOT NULL DEFAULT 0);
        CREATE TABLE notices (
          version TEXT PRIMARY KEY, board INTEGER NOT NULL, url TEXT, title TEXT, hash TEXT, analysis TEXT NOT NULL);
        CREATE TABLE deliveries (
          id INTEGER PRIMARY KEY, chat_id INTEGER NOT NULL REFERENCES users ON DELETE CASCADE,
          notice TEXT NOT NULL, kind TEXT NOT NULL, board INTEGER,
          status TEXT NOT NULL DEFAULT 'pending', sent_at REAL, UNIQUE(chat_id, notice, kind));
        CREATE INDEX delivery_state ON deliveries(chat_id,status);
        CREATE TABLE outbox (
          delivery_id INTEGER PRIMARY KEY REFERENCES deliveries ON DELETE CASCADE, payload TEXT NOT NULL,
          due REAL NOT NULL, attempts INTEGER NOT NULL DEFAULT 0);
        CREATE INDEX ready ON outbox(due, delivery_id);
        CREATE TABLE checkpoint (key TEXT PRIMARY KEY, value TEXT NOT NULL);
        CREATE TABLE runs (at REAL NOT NULL, counts TEXT NOT NULL);
        PRAGMA user_version=1;
        """)
        version = 1
    if version == 1:
        apply("""
        ALTER TABLE users ADD COLUMN quiet_start INTEGER;
        ALTER TABLE users ADD COLUMN quiet_end INTEGER;
        PRAGMA user_version=2;
        """)
        version = 2
    if version == 2:
        apply("""
        CREATE INDEX IF NOT EXISTS users_active_batch ON users(status, consent_at, last_batch);
        CREATE INDEX IF NOT EXISTS notices_board ON notices(board);
        CREATE INDEX IF NOT EXISTS deliveries_sent_at ON deliveries(status, sent_at);
        PRAGMA user_version=3;
        """)
        version = 3
    if version == 3:
        if "original_due" not in {row[1] for row in db.execute("PRAGMA table_info(outbox)")}:
            db.execute("ALTER TABLE outbox ADD COLUMN original_due REAL")
        apply("""
        CREATE TABLE IF NOT EXISTS processed_updates (
          update_id INTEGER PRIMARY KEY,
          processed_at REAL NOT NULL
        );
        CREATE INDEX IF NOT EXISTS processed_updates_at ON processed_updates(processed_at);
        PRAGMA user_version=4;
        """)


@contextmanager
def open_storage() -> Iterator["SQLiteStorage"]:
    path = Path(os.getenv("DATABASE_PATH") or "~/.local/share/ku-notice-monitor/service.sqlite3").expanduser()
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with path.with_name(path.name + ".lockfile").open("a") as lock:
        os.fchmod(lock.fileno(), 0o600)
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        path.touch(mode=0o600, exist_ok=True)
        path.chmod(0o600)
        db = sqlite3.connect(path)
        try:
            yield SQLiteStorage(db, cache_dir=path.with_name(path.name + ".cache"))
        finally:
            db.close()


class SQLiteStorage:
    def __init__(self, db: sqlite3.Connection, *, cache_dir: Path | None = None):
        self.db = db
        self.drain_lock = asyncio.Lock()
        self.cache_dir = cache_dir
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA busy_timeout=5000")
        db.execute("PRAGMA foreign_keys=ON")
        db.execute("PRAGMA secure_delete=ON")
        if not db.in_transaction:
            db.execute("PRAGMA journal_mode=WAL")
            db.execute("PRAGMA synchronous=NORMAL")
        migrate(db)

    @contextmanager
    def transaction(self) -> Iterator[sqlite3.Connection]:
        if self.db.in_transaction:
            yield self.db
            return
        self.db.execute("BEGIN IMMEDIATE")
        try:
            yield self.db
        except BaseException:
            if self.db.in_transaction:
                self.db.rollback()
            raise
        else:
            if self.db.in_transaction:
                self.db.commit()

    def get(self, key: str, default: Any = None) -> Any:
        row = self.db.execute("SELECT value FROM checkpoint WHERE key=?", (key,)).fetchone()
        return json.loads(row[0]) if row else default

    def put(self, key: str, value: Any) -> None:
        self.db.execute("INSERT OR REPLACE INTO checkpoint VALUES (?,?)", (key, json.dumps(value)))

    @staticmethod
    def _row_to_user(row: sqlite3.Row, profile_cache: dict[str, ProfileSnapshot] | None = None) -> User:
        profile_raw = row["profile"]
        if profile_cache is not None and profile_raw in profile_cache:
            profile = profile_cache[profile_raw]
        else:
            profile = ProfileSnapshot.model_validate_json(profile_raw)
            if profile_cache is not None and len(profile_cache) < 256:
                profile_cache[profile_raw] = profile
        return User.model_construct(
            chat_id=int(row["chat_id"]),
            status=row["status"],
            profile_text=row["profile_text"],
            profile=profile,
            boards=set(json.loads(row["boards"])),
            keywords=json.loads(row["keywords"]),
            awaiting_profile=bool(row["awaiting_profile"]),
            followups=json.loads(row["followups"]),
            last_batch=float(row["last_batch"]),
            consent_at=float(row["consent_at"]),
            quiet_start=row["quiet_start"],
            quiet_end=row["quiet_end"],
        )

    def user(self, chat_id: int) -> User | None:
        row = self.db.execute("SELECT * FROM users WHERE chat_id=?", (chat_id,)).fetchone()
        if not row:
            return None
        return self._row_to_user(row)

    def users_batch(self, chat_ids: Sequence[int]) -> list[User]:
        if not chat_ids:
            return []
        placeholders = ",".join("?" for _ in chat_ids)
        rows = self.db.execute(
            f"SELECT * FROM users WHERE chat_id IN ({placeholders})",
            tuple(chat_ids),
        ).fetchall()
        profile_cache: dict[str, ProfileSnapshot] = {}
        by_id = {int(row["chat_id"]): self._row_to_user(row, profile_cache) for row in rows}
        return [by_id[cid] for cid in chat_ids if cid in by_id]

    def save_batch_progress(self, updates: Sequence[tuple[int, float, dict]]) -> None:
        if not updates:
            return
        now = time.time()
        self.db.executemany(
            "UPDATE users SET last_batch=?, followups=?, updated_at=? WHERE chat_id=?",
            [
                (last_batch, json.dumps(followups, ensure_ascii=False, separators=(",", ":")), now, chat_id)
                for chat_id, last_batch, followups in updates
            ],
        )

    def active_ids(self, batch: float | None = None) -> list[int]:
        rows = self.db.execute(
            """
          SELECT chat_id FROM users WHERE status='active' AND (? IS NULL OR (consent_at<=? AND last_batch!=?))
        """,
            (batch, batch, batch),
        )
        return [r[0] for r in rows]

    def save(self, user: User) -> None:
        now = time.time()
        self.db.execute(
            """
            INSERT INTO users(chat_id,status,profile_text,profile,boards,keywords,awaiting_profile,
                              followups,consent_at,last_batch,created_at,updated_at,quiet_start,quiet_end)
            VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)
            ON CONFLICT(chat_id) DO UPDATE SET status=excluded.status,profile_text=excluded.profile_text,
                profile=excluded.profile,boards=excluded.boards,keywords=excluded.keywords,
                awaiting_profile=excluded.awaiting_profile,followups=excluded.followups,
                last_batch=excluded.last_batch,updated_at=excluded.updated_at,
                quiet_start=excluded.quiet_start,quiet_end=excluded.quiet_end
        """,
            (
                user.chat_id,
                user.status,
                user.profile_text,
                user.profile.model_dump_json(),
                json.dumps(sorted(user.boards)),
                json.dumps(user.keywords),
                user.awaiting_profile,
                json.dumps(user.followups, ensure_ascii=False),
                user.consent_at,
                user.last_batch,
                now,
                now,
                user.quiet_start,
                user.quiet_end,
            ),
        )
        # Cancel stale notifications on pause/block or unsubscribe. Keep the deduplication record.
        self.db.execute(
            """
            UPDATE deliveries SET status='cancelled' WHERE chat_id=? AND status='pending' AND
            (?='blocked' OR (kind!='reply' AND (?='paused' OR
              (board IS NOT NULL AND board NOT IN (SELECT value FROM json_each(?))))))
        """,
            (user.chat_id, user.status, user.status, json.dumps(list(user.boards))),
        )
        self.db.execute(
            """DELETE FROM outbox WHERE delivery_id IN
            (SELECT id FROM deliveries WHERE chat_id=? AND status='cancelled')""",
            (user.chat_id,),
        )

    def delete(self, chat_id: int) -> None:
        self.db.execute("DELETE FROM users WHERE chat_id=?", (chat_id,))

    def analysis(self, version: str) -> dict | None:
        row = self.db.execute("SELECT analysis FROM notices WHERE version=?", (version,)).fetchone()
        return json.loads(row[0]) if row else None

    def cache(self, version: str, article: Article, result: dict) -> None:
        self.db.execute(
            "INSERT OR REPLACE INTO notices VALUES(?,?,?,?,?,?)",
            (version, article.board_id, article.link, article.title, article.fingerprint, json.dumps(result)),
        )

    def recent_notices(
        self, boards: set[int], board_names: dict[int, str], limit: int = 20
    ) -> list[tuple[Article, dict]]:
        if not boards or limit <= 0:
            return []
        placeholders = ",".join("?" for _ in boards)
        rows = self.db.execute(
            f"""
            SELECT version, board, url, title, analysis
            FROM notices
            WHERE board IN ({placeholders})
            ORDER BY rowid DESC
            LIMIT ?
            """,
            (*sorted(boards), limit * 3),
        ).fetchall()
        results: list[tuple[Article, dict]] = []
        seen_keys: set[tuple[int, str]] = set()
        for row in rows:
            board_id = int(row["board"])
            version_str = str(row["version"])
            parts = version_str.split(":", 2)
            article_id = parts[1] if len(parts) >= 2 else version_str
            dedup_key = (board_id, article_id)
            if dedup_key in seen_keys:
                continue
            seen_keys.add(dedup_key)
            article = Article(
                id=article_id,
                title=str(row["title"] or ""),
                link=str(row["url"] or ""),
                pub_date="",
                author="",
                description="",
                board_name=board_names.get(board_id, f"게시판 {board_id}"),
                board_id=board_id,
                view_count=0,
                is_pinned=False,
                attachment_count=0,
            )
            results.append((article, json.loads(row["analysis"])))
            if len(results) >= limit:
                break
        return results

    def reschedule_quiet(self, chat_id: int, now: float, unmute_at: float) -> None:
        # Keep retry backoff and scheduled reminders independent of the mute window.
        self.db.execute(
            """
            UPDATE outbox SET original_due=coalesce(original_due,due),
                due=max(coalesce(original_due,due),?,(SELECT next_send FROM users WHERE chat_id=?))
            WHERE delivery_id IN (
                SELECT id FROM deliveries WHERE chat_id=? AND status='pending' AND kind!='reply'
            )
            """,
            (max(now, unmute_at), chat_id, chat_id),
        )

    def enqueue(
        self,
        chat_id: int,
        notice: str,
        kind: str,
        payload: dict,
        due: float = 0,
        board: int | None = None,
        *,
        payload_json: str | None = None,
        quiet_until: float = 0,
    ) -> bool:
        row = self.db.execute(
            """INSERT INTO deliveries(chat_id,notice,kind,board)
            VALUES(?,?,?,?) ON CONFLICT DO NOTHING""",
            (chat_id, notice, kind, board),
        )
        if not row.rowcount:
            return False
        encoded = payload_json if payload_json is not None else json.dumps(payload, ensure_ascii=False)
        self.db.execute(
            """INSERT INTO outbox(delivery_id,payload,due,original_due)
            SELECT ?,?,max(?,?,next_send),? FROM users WHERE chat_id=?""",
            (row.lastrowid, encoded, due, quiet_until, due, chat_id),
        )
        return True

    def imported(self, chat_id: int, notice: str, kind: str, sent: float) -> None:
        self.db.execute(
            """INSERT INTO deliveries(chat_id,notice,kind,status,sent_at)
            VALUES(?,?,?,'sent',?) ON CONFLICT DO NOTHING""",
            (chat_id, notice, kind, sent),
        )

    def cancel_reminders(self, chat_id: int, ref: str) -> None:
        self.db.execute(
            """
            DELETE FROM deliveries WHERE chat_id=? AND notice=? AND kind LIKE 'reminder:%' AND status='pending'
        """,
            (chat_id, ref),
        )

    def next_message(self) -> Pending | None:
        row = self.db.execute("""
            SELECT d.id,d.chat_id,o.payload,o.attempts,o.due
            FROM outbox o JOIN deliveries d ON d.id=o.delivery_id JOIN users u USING(chat_id)
            WHERE u.status='active' OR (u.status='paused' AND d.kind='reply')
            ORDER BY o.due,o.delivery_id LIMIT 1
        """).fetchone()
        return Pending(row[0], row[1], json.loads(row[2]), row[3], row[4]) if row else None

    def next_messages(self, limit: int = 50, *, ready_before: float | None = None) -> list[Pending]:
        if limit <= 0:
            return []
        if ready_before is None:
            rows = self.db.execute(
                """
                SELECT d.id,d.chat_id,o.payload,o.attempts,o.due,CASE WHEN d.kind!='reply' THEN u.quiet_start END,
                       u.quiet_end
                FROM outbox o JOIN deliveries d ON d.id=o.delivery_id JOIN users u USING(chat_id)
                WHERE u.status='active' OR (u.status='paused' AND d.kind='reply')
                ORDER BY o.due,o.delivery_id LIMIT ?
                """,
                (limit,),
            ).fetchall()
        else:
            rows = self.db.execute(
                """
                SELECT d.id,d.chat_id,o.payload,o.attempts,o.due,CASE WHEN d.kind!='reply' THEN u.quiet_start END,
                       u.quiet_end
                FROM outbox o JOIN deliveries d ON d.id=o.delivery_id JOIN users u USING(chat_id)
                WHERE o.due <= ? AND (u.status='active' OR (u.status='paused' AND d.kind='reply'))
                ORDER BY o.due,o.delivery_id LIMIT ?
                """,
                (ready_before, limit),
            ).fetchall()
        items: list[Pending] = []
        seen_chats: set[int] = set()
        for row in rows:
            cid = int(row[1])
            if cid in seen_chats:
                continue
            seen_chats.add(cid)
            items.append(Pending(row[0], cid, json.loads(row[2]), row[3], row[4], True, row[5], row[6]))
        if not items:
            return items
        placeholders = ",".join("?" for _ in seen_chats)
        counts = dict(
            self.db.execute(
                f"""
                SELECT chat_id, COUNT(*)
                FROM deliveries
                WHERE status='pending' AND chat_id IN ({placeholders})
                GROUP BY chat_id
                """,
                tuple(seen_chats),
            ).fetchall()
        )
        return [
            Pending(
                item.id,
                item.chat_id,
                item.payload,
                item.attempts,
                item.ready,
                counts.get(item.chat_id, 1) > 1,
                item.quiet_start,
                item.quiet_end,
            )
            for item in items
        ]

    def finish(
        self,
        item: Pending,
        now: float,
        retry: float | None = None,
        *,
        failed: bool = False,
        replacement: dict | None = None,
        update_remaining_due: bool = True,
    ) -> None:
        self.db.execute("UPDATE users SET next_send=? WHERE chat_id=?", (now + 1, item.chat_id))
        if retry is not None:
            self.db.execute(
                """UPDATE outbox SET attempts=attempts+1,original_due=NULL,due=?,payload=coalesce(?,payload)
                WHERE delivery_id=?""",
                (max(now + 1, retry), json.dumps(replacement) if replacement else None, item.id),
            )
        else:
            self.db.execute(
                "UPDATE deliveries SET status=?,sent_at=? WHERE id=?",
                ("failed" if failed else "sent", None if failed else now, item.id),
            )
            self.db.execute("DELETE FROM outbox WHERE delivery_id=?", (item.id,))
        if update_remaining_due and item.has_more:
            self.db.execute(
                """UPDATE outbox SET due=? WHERE due<? AND delivery_id IN
              (SELECT id FROM deliveries WHERE chat_id=? AND status='pending')""",
                (now + 1, now + 1, item.chat_id),
            )

    def stats(self) -> dict[str, int]:
        counts = dict(self.db.execute("SELECT status,count(*) FROM users GROUP BY status"))
        pending, failed = self.db.execute(
            "SELECT count(*),count(CASE WHEN attempts>0 THEN 1 END) FROM outbox"
        ).fetchone()
        return {**counts, "pending": pending, "failed": failed}

    def admin_summary(self, *, now: float | None = None) -> dict[str, Any]:
        ts = time.time() if now is None else now
        cutoff = ts - 86400
        base = self.stats()
        user_row = self.db.execute(
            """
            SELECT
                COUNT(*),
                COUNT(CASE WHEN profile_text != '' THEN 1 END),
                COUNT(CASE WHEN keywords != '[]' THEN 1 END),
                COUNT(CASE WHEN quiet_start IS NOT NULL AND quiet_end IS NOT NULL THEN 1 END)
            FROM users
            """
        ).fetchone()
        delayed = int(self.db.execute("SELECT COUNT(*) FROM outbox WHERE due > ?", (ts + 1,)).fetchone()[0])
        sent_24h = int(
            self.db.execute(
                "SELECT COUNT(*) FROM deliveries WHERE status='sent' AND sent_at >= ?",
                (cutoff,),
            ).fetchone()[0]
        )
        cached_notices = int(self.db.execute("SELECT COUNT(*) FROM notices").fetchone()[0])
        board_rows = self.db.execute(
            """
            SELECT CAST(j.value AS INTEGER) AS board_id, COUNT(*) AS cnt
            FROM users u, json_each(u.boards) j
            WHERE u.status = 'active'
            GROUP BY board_id
            ORDER BY cnt DESC, board_id ASC
            """
        ).fetchall()
        board_subscribers = {int(r[0]): int(r[1]) for r in board_rows}

        run_rows = self.db.execute("SELECT at, counts FROM runs WHERE at >= ? ORDER BY at DESC", (cutoff,)).fetchall()
        runs_sent = 0
        runs_failed = 0
        runs_blocked = 0
        runs_deferred = 0
        for row in run_rows:
            data = json.loads(row[1])
            runs_sent += int(data.get("sent", 0))
            runs_failed += int(data.get("failed", 0))
            runs_blocked += int(data.get("blocked", 0))
            runs_deferred += int(data.get("deferred", 0))
        last_run_row = self.db.execute("SELECT MAX(at) FROM runs").fetchone()
        last_run_at = float(last_run_row[0]) if last_run_row and last_run_row[0] is not None else None

        return {
            **base,
            "total_users": int(user_row[0]),
            "with_profile": int(user_row[1]),
            "with_keywords": int(user_row[2]),
            "with_quiet_hours": int(user_row[3]),
            "delayed": delayed,
            "sent_24h": sent_24h,
            "cached_notices": cached_notices,
            "board_subscribers": board_subscribers,
            "runs_24h": len(run_rows),
            "runs_sent_24h": runs_sent,
            "runs_failed_24h": runs_failed,
            "runs_blocked_24h": runs_blocked,
            "runs_deferred_24h": runs_deferred,
            "last_run_at": last_run_at,
        }

    def record_run(self, counts: dict[str, int]) -> None:
        now = time.time()
        self.db.execute("DELETE FROM runs WHERE at < ?", (now - 30 * 86400,))
        self.db.execute("INSERT INTO runs VALUES(?,?)", (now, json.dumps(counts)))

    def is_update_processed(self, update_id: int) -> bool:
        row = self.db.execute(
            "SELECT 1 FROM processed_updates WHERE update_id=?",
            (update_id,),
        ).fetchone()
        return row is not None

    def mark_update_processed(self, update_id: int, now: float | None = None) -> bool:
        ts = time.time() if now is None else now
        self.db.execute("DELETE FROM processed_updates WHERE processed_at < ?", (ts - 7 * 86400,))
        cursor = self.db.execute(
            "INSERT INTO processed_updates(update_id, processed_at) VALUES(?, ?) ON CONFLICT DO NOTHING",
            (update_id, ts),
        )
        return bool(cursor.rowcount)
