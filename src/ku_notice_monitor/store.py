import json
import os
import re
import shutil
import sqlite3
import tempfile
import time
from collections.abc import Iterator
from contextlib import closing, contextmanager
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

from .deadline import act_by, days_left

KST = ZoneInfo("Asia/Seoul")
SCHEMA_VERSION = 201
DEFAULT_DIGEST_HOUR = 21
DEFAULT_DIGEST_DAY = 0

SCHEMA = """
CREATE TABLE IF NOT EXISTS people(
 chat INTEGER PRIMARY KEY, state TEXT DEFAULT 'active', profile TEXT, draft TEXT,
 start INTEGER, end INTEGER,
 mode TEXT NOT NULL DEFAULT 'immediate',
 digest_hour INTEGER NOT NULL DEFAULT 21,
 digest_day INTEGER NOT NULL DEFAULT 0,
 search_state TEXT);
CREATE TABLE IF NOT EXISTS posts(
 id INTEGER PRIMARY KEY, key TEXT UNIQUE, title TEXT, board TEXT, published TEXT,
 url TEXT, summary TEXT, deadline TEXT, fingerprint TEXT DEFAULT '',
 body TEXT NOT NULL DEFAULT '', topic TEXT NOT NULL DEFAULT '', audience TEXT NOT NULL DEFAULT '',
 cut INTEGER);
CREATE INDEX IF NOT EXISTS posts_published ON posts(published DESC, id DESC);
CREATE TABLE IF NOT EXISTS mail(
 chat INTEGER, post INTEGER, reason TEXT, due REAL DEFAULT 0, attempts INTEGER DEFAULT 0,
 sent REAL, vote TEXT, payload TEXT, bundled INTEGER, PRIMARY KEY(chat,post));
CREATE INDEX IF NOT EXISTS mail_ready ON mail(due) WHERE sent IS NULL;
CREATE TABLE IF NOT EXISTS receipts(chat INTEGER, key TEXT, PRIMARY KEY(chat,key));
CREATE TABLE IF NOT EXISTS cache(url TEXT PRIMARY KEY, etag TEXT, modified TEXT);
CREATE TABLE IF NOT EXISTS reservations(key TEXT PRIMARY KEY, day TEXT, micros INTEGER);
CREATE INDEX IF NOT EXISTS usage ON reservations(day);
CREATE TABLE IF NOT EXISTS judgments(
 post_key TEXT NOT NULL, profile_hash TEXT NOT NULL,
 send INTEGER NOT NULL, reason TEXT NOT NULL DEFAULT '', created REAL NOT NULL DEFAULT 0,
 PRIMARY KEY(post_key, profile_hash));
CREATE TABLE IF NOT EXISTS user_quota(
 chat INTEGER NOT NULL, day TEXT NOT NULL, count INTEGER NOT NULL DEFAULT 0,
 PRIMARY KEY(chat, day));
CREATE TABLE IF NOT EXISTS cursor_state(id INTEGER PRIMARY KEY, offset INTEGER, last_crawl_at REAL);
INSERT OR IGNORE INTO cursor_state(id, offset) VALUES(1, 0);
PRAGMA user_version=201;
"""

_STATUS_MAP = {
    "재학생": "재학",
    "재학": "재학",
    "휴학생": "휴학",
    "휴학": "휴학",
    "군휴학": "군휴학",
    "졸업예정자": "졸업예정",
    "졸업예정": "졸업예정",
    "졸업생": "졸업",
    "졸업자": "졸업",
    "졸업": "졸업",
    "기타": "기타",
}


def next_digest_due(now: float, mode: str, hour: int = DEFAULT_DIGEST_HOUR, day: int = DEFAULT_DIGEST_DAY) -> float:
    if mode not in ("daily", "weekly"):
        return 0.0
    local = datetime.fromtimestamp(now, KST)
    h = hour if 0 <= hour <= 23 else DEFAULT_DIGEST_HOUR
    if mode == "daily":
        target = local.replace(hour=h, minute=0, second=0, microsecond=0)
        if target <= local:
            target += timedelta(days=1)
        return target.timestamp()
    d = day if 0 <= day <= 6 else DEFAULT_DIGEST_DAY
    delta = (d - local.weekday()) % 7
    target = (local + timedelta(days=delta)).replace(hour=h, minute=0, second=0, microsecond=0)
    if target <= local:
        target += timedelta(days=7)
    return target.timestamp()


# 요약을 기다리지 않고 한 건씩 먼저 보낼 공지는 발송 시각을 음수로 적는다. 다시 시도할 시각은 그 절댓값이다.
AHEAD_OF_DIGEST = -1.0


def _digest_of(now: float, user: sqlite3.Row) -> float:
    return next_digest_due(now, str(user["mode"] or ""), int(user["digest_hour"]), int(user["digest_day"]))


def delivery_due(now: float, user: sqlite3.Row, last_day: str, published: str) -> float:
    """공지를 보낼 시각. 요약을 실제로 받는 날이나 그 전에 마감하거나 신청이 열리는 공지는 요약을 기다리지 않는다."""
    due = _digest_of(now, user)
    if not due:
        return due
    arrives = datetime.fromtimestamp(due, KST)
    start, end = user["start"], user["end"]
    if start is not None and end is not None and (arrives.hour - start) % 24 < (end - start) % 24:
        # 방해 금지 시간의 요약은 그 시간이 끝나야 간다.
        arrives += timedelta(hours=(end - arrives.hour) % 24)
    today = datetime.fromtimestamp(now, KST).date()
    left = days_left(last_day, published, today)
    return AHEAD_OF_DIGEST if left is not None and 0 <= left <= (arrives.date() - today).days else due


def hurry(db: sqlite3.Connection, chat: int | None = None) -> int:
    """요약을 기다리는 공지 가운데 그 전에 마감하거나 신청이 열리는 것을 앞당긴다.

    설정이 바뀌었거나 예전 판이 넣어 둔 공지도 살핀다."""
    now = time.time()
    waiting = db.execute(
        """select m.chat,m.post,m.due,p.title,p.body,p.deadline,p.published,
 u.mode,u.digest_hour,u.digest_day,u.start,u.end
 from mail m join people u using(chat) join posts p on p.id=m.post
 where m.sent is null and m.payload is null and m.bundled is null and m.due>?
 and u.mode in ('daily','weekly') and (? is null or m.chat=?)""",
        (now, chat, chat),
    ).fetchall()
    today = datetime.fromtimestamp(now, KST).date()
    last_days: dict[int, str] = {}
    for row in waiting:
        if row["post"] not in last_days:
            deadline, title, body, day = (str(row[name] or "") for name in ("deadline", "title", "body", "published"))
            last_days[row["post"]] = act_by(deadline, title, body, day, today)
    early = [
        (AHEAD_OF_DIGEST, row["chat"], row["post"])
        for row in waiting
        # 나눠 보내는 요약의 나머지나 다시 시도할 요약은 다음 요약을 기다리는 것이 아니다.
        if row["due"] == _digest_of(now, row)
        and delivery_due(now, row, last_days[row["post"]], row["published"] or "") == AHEAD_OF_DIGEST
    ]
    db.executemany("update mail set due=? where chat=? and post=?", early)
    return len(early)


def _migrate_v2(db: sqlite3.Connection) -> None:
    with db:
        people_cols = {row[1] for row in db.execute("PRAGMA table_info(people)")}
        if "mode" not in people_cols:
            db.execute("ALTER TABLE people ADD COLUMN mode TEXT NOT NULL DEFAULT 'immediate'")
        if "digest_hour" not in people_cols:
            db.execute("ALTER TABLE people ADD COLUMN digest_hour INTEGER NOT NULL DEFAULT 21")
        if "digest_day" not in people_cols:
            db.execute("ALTER TABLE people ADD COLUMN digest_day INTEGER NOT NULL DEFAULT 0")
        if "search_state" not in people_cols:
            db.execute("ALTER TABLE people ADD COLUMN search_state TEXT")

        post_cols = {row[1] for row in db.execute("PRAGMA table_info(posts)")}
        if "fingerprint" not in post_cols:
            db.execute("ALTER TABLE posts ADD COLUMN fingerprint TEXT DEFAULT ''")
        if "body" not in post_cols:
            db.execute("ALTER TABLE posts ADD COLUMN body TEXT NOT NULL DEFAULT ''")
        if "topic" not in post_cols:
            db.execute("ALTER TABLE posts ADD COLUMN topic TEXT NOT NULL DEFAULT ''")
        if "audience" not in post_cols:
            db.execute("ALTER TABLE posts ADD COLUMN audience TEXT NOT NULL DEFAULT ''")
        # 1 = 본문이 앞부분만 있음, NULL = 기록하기 전에 저장한 글.
        if "cut" not in post_cols:
            db.execute("ALTER TABLE posts ADD COLUMN cut INTEGER")

        mail_cols = {row[1] for row in db.execute("PRAGMA table_info(mail)")}
        if "payload" not in mail_cols:
            db.execute("ALTER TABLE mail ADD COLUMN payload TEXT")

        # NULL = normal mail, 0 = awaiting a summary, positive = summary post id.
        if "bundled" not in mail_cols:
            db.execute("ALTER TABLE mail ADD COLUMN bundled INTEGER")

        cursor_cols = {row[1] for row in db.execute("PRAGMA table_info(cursor_state)")}
        if "last_crawl_at" not in cursor_cols:
            db.execute("ALTER TABLE cursor_state ADD COLUMN last_crawl_at REAL")

        db.execute("CREATE INDEX IF NOT EXISTS posts_published ON posts(published DESC, id DESC)")
        db.execute(
            """CREATE TABLE IF NOT EXISTS judgments(
 post_key TEXT NOT NULL, profile_hash TEXT NOT NULL,
 send INTEGER NOT NULL, reason TEXT NOT NULL DEFAULT '', created REAL NOT NULL DEFAULT 0,
 PRIMARY KEY(post_key, profile_hash))"""
        )
        db.execute(
            """CREATE TABLE IF NOT EXISTS user_quota(
 chat INTEGER NOT NULL, day TEXT NOT NULL, count INTEGER NOT NULL DEFAULT 0,
 PRIMARY KEY(chat, day))"""
        )
        db.execute(f"PRAGMA user_version={SCHEMA_VERSION}")


def connect(path: str) -> sqlite3.Connection:
    db = sqlite3.connect(path)
    db.row_factory = sqlite3.Row
    db.execute("PRAGMA busy_timeout=5000")
    db.execute("PRAGMA foreign_keys=ON")
    db.execute("PRAGMA secure_delete=ON")
    version = db.execute("pragma user_version").fetchone()[0]
    if version not in (0, 200, SCHEMA_VERSION) or (
        not version and db.execute("select 1 from sqlite_master").fetchone()
    ):
        db.close()
        raise ValueError("새 DB 또는 마이그레이션 결과 파일을 지정하세요.")
    if path != ":memory:" and "mode=memory" not in path:
        db.execute("PRAGMA journal_mode=WAL")
        db.execute("PRAGMA synchronous=NORMAL")
    if version == 0:
        # One transaction: a crash halfway must not leave an unversioned file that cannot be reopened.
        try:
            db.executescript(f"BEGIN;{SCHEMA}COMMIT;")
        except sqlite3.Error:
            db.close()
            raise
    else:
        _migrate_v2(db)
    return db


def _load_json(raw: object, default: object) -> object:
    if not isinstance(raw, str) or not raw.strip():
        return default
    try:
        loaded = json.loads(raw)
    except ValueError:
        return default
    return loaded if isinstance(loaded, type(default)) else default


def _normalize_year(value: str) -> str:
    cleaned = value.strip()
    if re.fullmatch(r"[1-6]", cleaned):
        return f"{cleaned}학년"
    return cleaned


def _normalize_status(value: str) -> str:
    cleaned = value.strip()
    return _STATUS_MAP.get(cleaned, cleaned)


def _normalize_receipt_key(notice: str) -> str:
    if re.match(r"^\d+:\d+(?::|$)", notice):
        return ":".join(notice.split(":")[:2])
    return notice


def _board_maps() -> tuple[dict[str, str], dict[int, dict]]:
    from .crawl import catalog

    boards = catalog()
    colleges: dict[str, str] = {}
    by_id: dict[int, dict] = {}
    for b in boards:
        by_id[int(b["id"])] = b
        if b.get("college") and b["college"] != "대학 공통":
            colleges[b["name"]] = b["college"]
            if b.get("department"):
                colleges[b["department"]] = b["college"]
    return colleges, by_id


def convert(row: sqlite3.Row, colleges: dict[str, str] | None = None) -> dict:
    old_raw = _load_json(row["profile"], {})
    old = old_raw if isinstance(old_raw, dict) else {}
    facts = old.get("facts", []) if isinstance(old.get("facts"), list) else []
    prefs = old.get("preferences", []) if isinstance(old.get("preferences"), list) else []

    def explicit_values(name: str) -> list[str]:
        seen: list[str] = []
        for f in facts:
            if not isinstance(f, dict):
                continue
            if f.get("key") == name and f.get("certainty") == "explicit":
                val = str(f.get("value", "")).strip()
                if val and val not in seen:
                    seen.append(val)
        return seen

    majors = explicit_values("major")
    major = ", ".join(majors)
    years = explicit_values("academic_year")
    year = _normalize_year(years[0]) if len(years) == 1 else ""
    statuses = explicit_values("enrollment_status")
    status = _normalize_status(statuses[0]) if len(statuses) == 1 else ""

    college_map = colleges if colleges is not None else _board_maps()[0]
    college = next((college_map[m] for m in majors if m in college_map), "")

    raw_keywords = _load_json(row["keywords"], [])
    keywords = [str(k).strip() for k in raw_keywords if str(k).strip()] if isinstance(raw_keywords, list) else []
    priorities = [
        str(p.get("statement", "")).strip()
        for p in prefs
        if isinstance(p, dict) and p.get("kind") == "priority" and str(p.get("statement", "")).strip()
    ]
    interests = list(dict.fromkeys(keywords + priorities))
    excludes = list(
        dict.fromkeys(
            str(p.get("statement", "")).strip()
            for p in prefs
            if isinstance(p, dict) and p.get("kind") == "exclude" and str(p.get("statement", "")).strip()
        )
    )
    raw_boards = _load_json(row["boards"], [])
    boards = (
        [int(b) for b in raw_boards if isinstance(b, int) or (isinstance(b, str) and b.isdigit())]
        if isinstance(raw_boards, list)
        else []
    )

    result: dict[str, object] = dict(
        major=major,
        year=year,
        status=status,
        interests=interests,
        bio=str(row["profile_text"] or ""),
        boards=boards,
        college=college,
    )
    if excludes:
        result["excludes"] = excludes
    return result


@contextmanager
def open_readonly(path: Path) -> Iterator[sqlite3.Connection]:
    """Read a stopped DB including committed WAL frames. SQLite may create shm even in mode=ro."""
    source = path.resolve(strict=True)
    wal = Path(f"{source}-wal")
    journal = Path(f"{source}-journal")

    def signature() -> list[tuple[int, int, int, int]]:
        if journal.exists() and journal.stat().st_size:
            raise ValueError("미완료 SQLite 저널이 있습니다. 원본 상태를 확인하세요.")
        stats = [source.stat()]
        if wal.exists():
            stats.append(wal.stat())
        return [(st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns) for st in stats]

    with tempfile.TemporaryDirectory() as folder:
        copy = Path(folder) / "snapshot"
        before = signature()
        shutil.copyfile(source, copy)
        if wal.exists():
            shutil.copyfile(wal, Path(f"{copy}-wal"))
        if before != signature():
            raise ValueError("복사 중 원본 DB가 변경되었습니다. 기존 프로세스 중지 후 재시도하세요.")
        with closing(sqlite3.connect(copy.as_uri() + "?mode=ro", uri=True)) as conn:
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA query_only=ON")
            yield conn


def _snapshot_legacy(source: Path, dest: Path) -> None:
    dest.touch(mode=0o600, exist_ok=False)
    with open_readonly(source) as old, closing(sqlite3.connect(dest)) as db:
        old.backup(db)


def backup_readonly(source: Path, backup_dir: Path | None = None, *, prefix: str | None = None) -> Path:
    """Create a verified 0600 backup of a SQLite DB without ever writing to the source file."""
    src_path = Path(source)
    if not src_path.exists() or not src_path.is_file():
        raise FileNotFoundError(f"원본 DB 파일이 없습니다: {src_path}")

    dest_dir = Path(backup_dir) if backup_dir is not None else src_path.parent / "backups"
    dest_dir.mkdir(parents=True, exist_ok=True)
    stem = prefix if prefix is not None else f"{src_path.stem}-pre-migrate"
    stamp = datetime.now(KST).strftime("%Y%m%d-%H%M%S")
    target = dest_dir / f"{stem}-{stamp}.sqlite3"
    idx = 1
    while target.exists():
        target = dest_dir / f"{stem}-{stamp}-{idx:02d}.sqlite3"
        idx += 1

    with tempfile.TemporaryDirectory(dir=dest_dir) as folder:
        stage = Path(folder) / "backup.sqlite3"
        _snapshot_legacy(src_path, stage)
        with closing(sqlite3.connect(stage)) as check_db:
            check = check_db.execute("PRAGMA integrity_check").fetchone()
            if not check or str(check[0]).lower() != "ok":
                raise ValueError(f"백업 무결성 검사 실패: {check[0] if check else 'unknown'}")
        os.chmod(stage, 0o600)
        os.link(stage, target)
    return target


def _table_names(db: sqlite3.Connection) -> set[str]:
    return {row[0] for row in db.execute("select name from sqlite_master where type='table'")}


def _parse_offset(raw: object) -> int:
    if raw is None:
        return 0
    if isinstance(raw, int):
        return raw
    if isinstance(raw, str):
        try:
            parsed = json.loads(raw)
        except ValueError:
            parsed = raw
        if isinstance(parsed, int):
            return parsed
        if isinstance(parsed, str) and parsed.strip().isdigit():
            return int(parsed.strip())
    return 0


def _import_legacy(src: sqlite3.Connection, dst: sqlite3.Connection) -> tuple[int, int]:
    from .crawl import listing

    src.row_factory = sqlite3.Row
    tables = _table_names(src)
    if "users" not in tables:
        raise ValueError("지원하지 않는 원본 버전")

    colleges, boards_by_id = _board_maps()
    user_cols = {row[1] for row in src.execute("PRAGMA table_info(users)")}
    has_quiet = "quiet_start" in user_cols and "quiet_end" in user_cols
    has_digest = "delivery_mode" in user_cols and "digest_hour" in user_cols

    with dst:
        for row in src.execute("select * from users"):
            quiet = (row["quiet_start"], row["quiet_end"]) if has_quiet else (None, None)
            mode = "daily" if has_digest and row["delivery_mode"] == "digest" else "immediate"
            raw_hour = row["digest_hour"] if has_digest else None
            digest_hour = int(raw_hour) if isinstance(raw_hour, int) and 0 <= raw_hour <= 23 else DEFAULT_DIGEST_HOUR
            dst.execute(
                "insert or ignore into people(chat,state,profile,start,end,mode,digest_hour) values(?,?,?,?,?,?,?)",
                (
                    row["chat_id"],
                    row["status"],
                    json.dumps(convert(row, colleges), ensure_ascii=False),
                    *quiet,
                    mode,
                    digest_hour,
                ),
            )

        if "deliveries" in tables:
            for chat, notice in src.execute("select chat_id,notice from deliveries where status='sent'"):
                if notice is None:
                    continue
                dst.execute(
                    "insert or ignore into receipts(chat,key) values(?,?)",
                    (chat, _normalize_receipt_key(str(notice))),
                )

        # Preserve known notices/crawl baseline so cutover does not drop newly posted notices.
        seen_board_ids: set[int] = set()
        if "notices" in tables:
            for n_row in src.execute("select version,board,url,title from notices"):
                ver = str(n_row["version"] or "")
                if not re.match(r"^\d+:\d+(?::|$)", ver):
                    continue
                key = ":".join(ver.split(":")[:2])
                board_id = int(n_row["board"])
                seen_board_ids.add(board_id)
                board_name = boards_by_id.get(board_id, {}).get("name", str(board_id))
                dst.execute(
                    "insert or ignore into posts(key,title,board,published,url,summary,deadline,fingerprint) "
                    "values(?,?,?,'',?,'','','')",
                    (key, str(n_row["title"] or ""), board_name, str(n_row["url"] or "")),
                )

        if "checkpoint" in tables:
            offset_row = src.execute("select value from checkpoint where key='offset'").fetchone()
            if offset_row is not None:
                offset = _parse_offset(offset_row[0])
                dst.execute("update cursor_state set offset=max(offset,?)", (offset,))

            crawl_row = src.execute("select value from checkpoint where key='crawl'").fetchone()
            crawl_data = _load_json(crawl_row[0] if crawl_row else "", {})
            if isinstance(crawl_data, dict):
                seen_ids = crawl_data.get("seen_ids", {})
                if isinstance(seen_ids, dict):
                    for key in seen_ids:
                        if re.fullmatch(r"\d+:\d+", str(key)):
                            board_id = int(str(key).split(":")[0])
                            seen_board_ids.add(board_id)
                            board_name = boards_by_id.get(board_id, {}).get("name", str(board_id))
                            dst.execute(
                                "insert or ignore into posts"
                                "(key,title,board,published,url,summary,deadline,fingerprint) "
                                "values(?,'',?,'','','','','')",
                                (str(key), board_name),
                            )
                known = crawl_data.get("known_boards", [])
                if isinstance(known, list):
                    for bid in known:
                        if isinstance(bid, int):
                            seen_board_ids.add(bid)

            feed_row = src.execute("select value from checkpoint where key='feed_state'").fetchone()
            feed_state = _load_json(feed_row[0] if feed_row else "", {})
            feed_map = feed_state if isinstance(feed_state, dict) else {}
            for board_id in seen_board_ids:
                board = boards_by_id.get(board_id)
                if not board:
                    continue
                url = listing(board)
                entry = feed_map.get(url) or feed_map.get(str(board_id)) or {}
                etag = str(entry.get("etag") or "") if isinstance(entry, dict) else ""
                modified = str(entry.get("last_modified") or "") if isinstance(entry, dict) else ""
                dst.execute("insert or ignore into cache(url,etag,modified) values(?,?,?)", (url, etag, modified))

        # Carry over pending non-reply outbox deliveries without losing or duplicating queued items.
        if "deliveries" in tables and "outbox" in tables:
            pending_rows = src.execute(
                """select d.id, d.chat_id, d.board, d.notice, d.kind, o.payload, o.due, o.attempts
                   from outbox o join deliveries d on d.id=o.delivery_id
                   where d.status='pending' and d.kind!='reply'"""
            ).fetchall()
            for p_row in pending_rows:
                syn_key = f"legacy:delivery:{p_row['id']}"
                board_id = p_row["board"]
                board_name = boards_by_id.get(int(board_id), {}).get("name", "") if board_id is not None else ""
                dst.execute(
                    "insert or ignore into posts(key,title,board,published,url,summary,deadline,fingerprint) "
                    "values(?,'',?,'','','','','')",
                    (syn_key, board_name),
                )
                # A queued notice can outlive its crawl checkpoint. Seed the original
                # key too, while keeping each multipart delivery independently sendable.
                key = _normalize_receipt_key(str(p_row["notice"]))
                if p_row["kind"].startswith("notice:") and re.fullmatch(r"\d+:\d+", key):
                    dst.execute("insert or ignore into posts(key,board) values(?,?)", (key, board_name))
                post_id = dst.execute("select id from posts where key=?", (syn_key,)).fetchone()[0]
                dst.execute(
                    "insert or ignore into mail(chat,post,reason,due,attempts,payload) values(?,?,'',?,?,?)",
                    (
                        p_row["chat_id"],
                        post_id,
                        float(p_row["due"] or 0),
                        int(p_row["attempts"] or 0),
                        p_row["payload"],
                    ),
                )

        # Sends and batch timestamps do not prove a successful crawl. An unknown
        # crawl cursor deliberately enables protection on the first v2 cycle.
        counts = dst.execute(
            "select (select count(*) from people), (select count(*) from receipts)"
        ).fetchone()
    return int(counts[0]), int(counts[1])


def migrate(source: Path, target: Path) -> tuple[int, int]:
    # Publish only after a consistent snapshot and a successful conversion.
    if source.resolve() == target.resolve() or (target.exists() and source.samefile(target)):
        raise ValueError("원본과 대상 파일이 같습니다.")

    target.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=target.parent) as folder:
        stage = Path(folder) / "copy"
        _snapshot_legacy(source, stage)

        if target.exists():
            try:
                with (
                    closing(sqlite3.connect(stage)) as src_db,
                    closing(sqlite3.connect(target)) as dst_db,
                ):
                    if src_db.execute("pragma user_version").fetchone()[0] not in range(1, 6):
                        raise ValueError("지원하지 않는 원본 버전")
                    dst_db.row_factory = sqlite3.Row
                    dst_tables = _table_names(dst_db)
                    if "legacy_import_closed" in dst_tables:
                        raise ValueError("탈퇴 처리 후에는 기존 DB를 재이관할 수 없습니다.")
                    required = {"people", "posts", "mail", "receipts", "cursor_state"}
                    dst_ver = dst_db.execute("pragma user_version").fetchone()[0]
                    if dst_ver not in (200, SCHEMA_VERSION) or not required.issubset(dst_tables):
                        raise ValueError("기존 대상 파일이 v2 DB가 아닙니다.")
                    dst_db.execute("PRAGMA busy_timeout=5000")
                    _migrate_v2(dst_db)
                    return _import_legacy(src_db, dst_db)
            except sqlite3.DatabaseError as exc:
                raise ValueError("기존 대상 파일이 v2 DB가 아닙니다.") from exc

        with closing(sqlite3.connect(stage)) as db:
            db.row_factory = sqlite3.Row
            if db.execute("pragma user_version").fetchone()[0] not in range(1, 6):
                raise ValueError("지원하지 않는 원본 버전")
            db.executescript(SCHEMA)
            _migrate_v2(db)
            counts = _import_legacy(db, db)
        os.link(stage, target)
        return counts
