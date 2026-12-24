from __future__ import annotations

import fcntl
import json
import logging
import os
import re
import shutil
import sqlite3
import sys
import tempfile
import time
from collections.abc import Callable, Iterator
from contextlib import closing, contextmanager
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

KST = ZoneInfo("Asia/Seoul")
PT = ZoneInfo("America/Los_Angeles")
REQUIRED_V2_TABLES = frozenset({"people", "posts", "mail", "receipts", "cursor_state"})
MIN_V2_SCHEMA_VERSION = 200
BOARD_DOWN_SEC = 86400
UNREAD_IN_A_ROW = 5  # 모든 게시판을 통틀어 이어서 이만큼이면 학교가 공지 페이지를 바꾼 것이다.
UNREAD_PAGES = 3  # 한 게시판에서 이어서 이만큼 본문을 못 읽으면 글 하나의 문제가 아니다.
DEFAULT_MAX_STALE_SEC = 2400
ALERT_AGAIN_SEC = 86400
DEFAULT_BACKUP_KEEP = 7

_BOT_TOKEN_RE = re.compile(r"bot\d+:[A-Za-z0-9_-]+")
_API_KEY_HEADER_RE = re.compile(r"(?i)(x-goog-api-key['\"]?\s*[:=]\s*['\"]?)([^\s'\",;}]+)")

_STANDARD_RECORD_ATTRS = frozenset(
    {
        "args",
        "asctime",
        "created",
        "exc_info",
        "exc_text",
        "filename",
        "funcName",
        "levelname",
        "levelno",
        "lineno",
        "module",
        "msecs",
        "message",
        "msg",
        "name",
        "pathname",
        "process",
        "processName",
        "relativeCreated",
        "stack_info",
        "taskName",
        "thread",
        "threadName",
    }
)


def _secret_env_values() -> tuple[str, ...]:
    values: list[str] = []
    for name in ("TELEGRAM_BOT_TOKEN", "GEMINI_API_KEY"):
        raw = (os.getenv(name) or "").strip()
        if len(raw) >= 4:
            values.append(raw)
    values.sort(key=len, reverse=True)
    return tuple(values)


def redact_secrets(text: str) -> str:
    cleaned = _BOT_TOKEN_RE.sub("bot[REDACTED]", text)
    cleaned = _API_KEY_HEADER_RE.sub(r"\1[REDACTED]", cleaned)
    for secret in _secret_env_values():
        if secret in cleaned:
            cleaned = cleaned.replace(secret, "[REDACTED]")
    return cleaned


def _redact_value(value: Any) -> Any:
    if isinstance(value, str):
        return redact_secrets(value)
    if isinstance(value, dict):
        return {str(k): _redact_value(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_redact_value(v) for v in value]
    if isinstance(value, tuple):
        return [_redact_value(v) for v in value]
    return value


def _extract_extras(record: logging.LogRecord) -> dict[str, Any]:
    return {
        key: value
        for key, value in record.__dict__.items()
        if key not in _STANDARD_RECORD_ATTRS and not key.startswith("_")
    }


class SecretRedactingFilter(logging.Filter):
    """Filter that strips bot tokens and API keys from log records."""

    def filter(self, record: logging.LogRecord) -> bool:
        try:
            message = record.getMessage()
        except Exception:
            message = str(record.msg)
        record.msg = redact_secrets(message)
        record.args = ()
        if isinstance(record.exc_text, str):
            record.exc_text = redact_secrets(record.exc_text)
        for key in list(record.__dict__):
            if key in _STANDARD_RECORD_ATTRS or key.startswith("_"):
                continue
            val = record.__dict__[key]
            if isinstance(val, (str, dict, list, tuple)):
                record.__dict__[key] = _redact_value(val)
        return True


class _TextFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        ts = datetime.fromtimestamp(record.created, KST).isoformat(timespec="seconds")
        msg = redact_secrets(record.getMessage())
        extras = _extract_extras(record)
        suffix = ""
        if extras:
            parts = [f"{k}={_redact_value(v)}" for k, v in extras.items()]
            suffix = " " + " ".join(parts)
        line = f"{ts} {record.levelname} {record.name}: {msg}{suffix}"
        if record.exc_info:
            line += "\n" + redact_secrets(self.formatException(record.exc_info))
        if record.stack_info:
            line += "\n" + redact_secrets(self.formatStack(record.stack_info))
        return line


class _JsonFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        payload: dict[str, Any] = {
            "ts": datetime.fromtimestamp(record.created, KST).isoformat(timespec="seconds"),
            "level": record.levelname,
            "logger": record.name,
            "message": redact_secrets(record.getMessage()),
        }
        extras = _extract_extras(record)
        if extras:
            payload.update({k: _redact_value(v) for k, v in extras.items()})
        if record.exc_info:
            payload["exc"] = redact_secrets(self.formatException(record.exc_info))
        if record.stack_info:
            payload["stack"] = redact_secrets(self.formatStack(record.stack_info))
        return json.dumps(payload, ensure_ascii=False, default=str)


def setup_logging(level: str | None = None, fmt: str | None = None) -> logging.Logger:
    """Configure structured KST logging with secret redaction."""
    raw_level = (level if level is not None else os.getenv("LOG_LEVEL", "INFO")).strip().upper()
    resolved_level = getattr(logging, raw_level, logging.INFO)
    if not isinstance(resolved_level, int):
        resolved_level = logging.INFO

    raw_fmt = (fmt if fmt is not None else os.getenv("LOG_FORMAT", "text")).strip().lower()
    formatter: logging.Formatter = _JsonFormatter() if raw_fmt == "json" else _TextFormatter()

    logger = logging.getLogger("ku_notice_monitor")
    logger.setLevel(resolved_level)
    logger.propagate = False
    for existing in list(logger.handlers):
        logger.removeHandler(existing)

    handler = logging.StreamHandler(sys.stderr)
    handler.setLevel(resolved_level)
    handler.setFormatter(formatter)
    handler.addFilter(SecretRedactingFilter())
    logger.addHandler(handler)
    return logger


def _remove_sidecars(path: Path) -> None:
    for suffix in ("-wal", "-shm"):
        Path(str(path) + suffix).unlink(missing_ok=True)


def _open_readonly(path: Path) -> sqlite3.Connection:
    resolved = path.resolve()
    try:
        conn = sqlite3.connect(resolved.as_uri() + "?mode=ro", uri=True)
    except sqlite3.OperationalError:
        conn = sqlite3.connect(resolved)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA busy_timeout=5000")
    return conn


def _table_names(db: sqlite3.Connection) -> set[str]:
    return {str(row[0]) for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}


def _backup_sort_key(path: Path, stem: str) -> tuple[int, str, int]:
    """Sort backup files chronologically, handling same-second collision suffixes."""
    mtime_ns = path.stat().st_mtime_ns
    name = path.name
    prefix = f"{stem}-"
    rest = name[len(prefix) : -len(".sqlite3")] if name.startswith(prefix) and name.endswith(".sqlite3") else name
    match = re.fullmatch(r"(\d{8}-\d{6})(?:-(\d+))?", rest)
    if match:
        stamp = match.group(1)
        seq = int(match.group(2)) if match.group(2) is not None else 0
        return (mtime_ns, stamp, seq)
    return (mtime_ns, rest, 0)


def _unique_timestamp_path(folder: Path, prefix: str, suffix: str = ".sqlite3") -> Path:
    stamp = datetime.now(KST).strftime("%Y%m%d-%H%M%S")
    candidate = folder / f"{prefix}-{stamp}{suffix}"
    if not candidate.exists():
        return candidate
    idx = 1
    while True:
        candidate = folder / f"{prefix}-{stamp}-{idx:02d}{suffix}"
        if not candidate.exists():
            return candidate
        idx += 1


def _write_verified_backup(source_db: sqlite3.Connection, target: Path) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(dir=target.parent, prefix=f".{target.stem}.", suffix=".tmp")
    os.close(fd)
    tmp_path = Path(tmp_name)
    try:
        os.chmod(tmp_path, 0o600)
        with closing(sqlite3.connect(tmp_path)) as dst:
            source_db.backup(dst)
            check = dst.execute("PRAGMA integrity_check").fetchone()
            if not check or str(check[0]).lower() != "ok":
                raise ValueError(f"백업 무결성 검사 실패: {check[0] if check else 'unknown'}")
        os.chmod(tmp_path, 0o600)
        _remove_sidecars(tmp_path)
        os.replace(tmp_path, target)
    except Exception:
        tmp_path.unlink(missing_ok=True)
        _remove_sidecars(tmp_path)
        raise


def backup_db(
    source: Path,
    dest: Path | None = None,
    *,
    backup_dir: Path | None = None,
    keep: int = DEFAULT_BACKUP_KEEP,
) -> Path:
    """Safely back up a live WAL-mode SQLite DB using SQLite's online backup API."""
    source_path = Path(source)
    if not source_path.exists():
        raise FileNotFoundError(f"원본 DB 파일이 없습니다: {source_path}")

    if dest is not None:
        target = Path(dest)
        target.parent.mkdir(parents=True, exist_ok=True)
        folder: Path | None = None
    else:
        folder = Path(backup_dir) if backup_dir is not None else source_path.parent / "backups"
        folder.mkdir(parents=True, exist_ok=True)
        target = _unique_timestamp_path(folder, source_path.stem)

    with closing(_open_readonly(source_path)) as src:
        _write_verified_backup(src, target)

    if dest is None and folder is not None and keep > 0:
        # Rotate only our own timestamped files. Pre-restore and pre-migrate copies are kept.
        own = re.compile(re.escape(source_path.stem) + r"-\d{8}-\d{6}(?:-\d+)?\.sqlite3")
        matches = [p for p in folder.iterdir() if own.fullmatch(p.name) and p.is_file()]
        matches.sort(key=lambda p: _backup_sort_key(p, source_path.stem))
        excess = len(matches) - keep
        for old in matches[: max(0, excess)]:
            old.unlink(missing_ok=True)

    return target


def _validate_v2_backup(backup_path: Path) -> None:
    if not backup_path.exists() or not backup_path.is_file():
        raise ValueError(f"백업 파일이 없습니다: {backup_path}")
    try:
        with closing(sqlite3.connect(backup_path.resolve().as_uri() + "?mode=ro", uri=True)) as conn:
            check = conn.execute("PRAGMA integrity_check").fetchone()
            if not check or str(check[0]).lower() != "ok":
                raise ValueError(f"백업 무결성 검사 실패: {check[0] if check else 'unknown'}")
            ver_row = conn.execute("PRAGMA user_version").fetchone()
            version = int(ver_row[0]) if ver_row else 0
            if version < MIN_V2_SCHEMA_VERSION:
                raise ValueError(f"지원하지 않는 스키마 버전: {version}")
            tables = _table_names(conn)
            missing = REQUIRED_V2_TABLES - tables
            if missing:
                raise ValueError(f"필수 v2 테이블 누락: {', '.join(sorted(missing))}")
    except sqlite3.Error as exc:
        raise ValueError(f"유효하지 않은 SQLite 백업 파일: {exc}") from exc


@contextmanager
def _exclusive(db_path: Path) -> Iterator[None]:
    """Hold the lock that the bot holds while it runs."""
    fd = os.open(str(db_path) + ".lockfile", os.O_RDWR | os.O_CREAT, 0o600)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            raise ValueError("봇이 실행 중입니다. 먼저 중지한 뒤 복구하세요.") from exc
        yield
    finally:
        os.close(fd)


def _copy_damaged(path: Path, target: Path) -> Path:
    """The online backup API cannot read a damaged DB. Keep its raw files for later recovery."""
    kept = target.with_suffix(".damaged")
    for suffix in ("", "-wal"):
        source = Path(str(path) + suffix)
        if source.exists():
            copy = Path(str(kept) + suffix)
            copy.touch(mode=0o600)
            shutil.copyfile(source, copy)
    return kept


def restore_db(backup_path: Path, target: Path, *, safety_backup: bool = True) -> Path | None:
    """Validate a v2 backup and atomically restore it to target. The bot must be stopped."""
    _validate_v2_backup(Path(backup_path))
    Path(target).parent.mkdir(parents=True, exist_ok=True)
    with _exclusive(Path(target)):
        return _restore_locked(backup_path, target, safety_backup=safety_backup)


def _restore_locked(backup_path: Path, target: Path, *, safety_backup: bool) -> Path | None:
    src_path = Path(backup_path)
    dst_path = Path(target)
    safety_path: Path | None = None
    if dst_path.exists() and safety_backup:
        safety_dir = dst_path.parent / "backups"
        safety_dir.mkdir(parents=True, exist_ok=True)
        safety_target = _unique_timestamp_path(safety_dir, f"{dst_path.stem}-pre-restore")
        try:
            safety_path = backup_db(dst_path, dest=safety_target)
        except (ValueError, sqlite3.DatabaseError):
            safety_path = _copy_damaged(dst_path, safety_target)

    fd, tmp_name = tempfile.mkstemp(dir=dst_path.parent, prefix=f".{dst_path.stem}.", suffix=".tmp")
    os.close(fd)
    tmp_path = Path(tmp_name)
    try:
        os.chmod(tmp_path, 0o600)
        with (
            closing(sqlite3.connect(src_path.resolve().as_uri() + "?mode=ro", uri=True)) as src,
            closing(sqlite3.connect(tmp_path)) as dst,
        ):
            src.backup(dst)
        os.chmod(tmp_path, 0o600)
        _remove_sidecars(tmp_path)
        # SQLite would replay a leftover WAL into the restored file. Fold it into the old DB first
        # so that a crash right before or after the swap leaves no such pair behind.
        if dst_path.exists():
            try:
                with closing(sqlite3.connect(dst_path)) as old:
                    old.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            except sqlite3.DatabaseError:
                pass
        os.replace(tmp_path, dst_path)
        _remove_sidecars(dst_path)
    except Exception:
        tmp_path.unlink(missing_ok=True)
        _remove_sidecars(tmp_path)
        raise

    return safety_path


def write_heartbeat(path: Path, payload: dict[str, object]) -> None:
    """Atomically write a JSON heartbeat file with 0o600 permissions."""
    hb_path = Path(path)
    hb_path.parent.mkdir(parents=True, exist_ok=True)
    now = time.time()
    data: dict[str, object] = {
        **payload,
        "ts": now,
        "kst": datetime.fromtimestamp(now, KST).isoformat(timespec="seconds"),
    }
    encoded = json.dumps(data, ensure_ascii=False, indent=2) + "\n"
    fd, tmp_name = tempfile.mkstemp(dir=hb_path.parent, prefix=f".{hb_path.stem}.", suffix=".tmp")
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(encoded)
        os.chmod(tmp_path, 0o600)
        os.replace(tmp_path, hb_path)
    except Exception:
        tmp_path.unlink(missing_ok=True)
        raise


def starting_since(path: Path | None) -> float:
    """켜지다가 거듭 죽는 봇도 기록은 늘 새것이다. 처음 켜기 시작한 때를 이어받아 헤매는 시간을 잰다."""
    now = time.time()
    try:
        before = json.loads(path.read_text(encoding="utf-8")) if path else {}
    except (OSError, ValueError):
        return now
    since = before.get("since") if isinstance(before, dict) and before.get("status") == "starting" else None
    return float(since) if isinstance(since, (int, float)) and not isinstance(since, bool) else now


def collect_stats(db: sqlite3.Connection) -> dict[str, object]:
    """Collect read-only operational metrics from a v2 database connection."""
    tables = _table_names(db)
    ver_row = db.execute("PRAGMA user_version").fetchone()
    schema_version = int(ver_row[0]) if ver_row else 0

    user_counts: dict[str, int] = {"active": 0, "paused": 0, "blocked": 0, "total": 0}
    if "people" in tables:
        for state, cnt in db.execute("SELECT state, COUNT(*) FROM people GROUP BY state"):
            key = str(state or "")
            count = int(cnt)
            user_counts["total"] += count
            if key in ("active", "paused", "blocked"):
                user_counts[key] += count

    posts = int(db.execute("SELECT COUNT(*) FROM posts").fetchone()[0]) if "posts" in tables else 0
    receipts = int(db.execute("SELECT COUNT(*) FROM receipts").fetchone()[0]) if "receipts" in tables else 0
    cache = int(db.execute("SELECT COUNT(*) FROM cache").fetchone()[0]) if "cache" in tables else 0
    judgments = int(db.execute("SELECT COUNT(*) FROM judgments").fetchone()[0]) if "judgments" in tables else 0

    mail_pending = 0
    mail_sent = 0
    mail_failed = 0
    if "mail" in tables:
        cols = {row[1] for row in db.execute("PRAGMA table_info(mail)")}
        pending_filter = " AND coalesce(bundled,0)=0" if "bundled" in cols else ""
        mail_pending = int(
            db.execute("SELECT COUNT(*) FROM mail WHERE sent IS NULL AND attempts < 8" + pending_filter).fetchone()[0]
        )
        mail_sent = int(db.execute("SELECT COUNT(*) FROM mail WHERE sent IS NOT NULL").fetchone()[0])
        mail_failed = int(
            db.execute("SELECT COUNT(*) FROM mail WHERE sent IS NULL AND attempts >= 8").fetchone()[0]
        )

    pt_day = datetime.now(PT).date().isoformat()
    pt_month = pt_day[:7]
    today_summary = 0
    today_decision = 0
    month_usd = 0.0
    if "reservations" in tables:
        today_summary = int(
            db.execute(
                "SELECT COUNT(*) FROM reservations WHERE day=? AND key NOT LIKE 'dec:%'", (pt_day,)
            ).fetchone()[0]
        )
        today_decision = int(
            db.execute(
                "SELECT COUNT(*) FROM reservations WHERE day=? AND key LIKE 'dec:%'", (pt_day,)
            ).fetchone()[0]
        )
        micros = db.execute(
            "SELECT COALESCE(SUM(micros), 0) FROM reservations WHERE day LIKE ?", (pt_month + "%",)
        ).fetchone()[0]
        month_usd = round(int(micros or 0) / 1_000_000, 6)

    return {
        "schema_version": schema_version,
        "users": user_counts,
        "posts": posts,
        "receipts": receipts,
        "mail_pending": mail_pending,
        "mail_sent": mail_sent,
        "mail_failed": mail_failed,
        "judgments": judgments,
        "cache": cache,
        "gemini": {
            "day": pt_day,
            "month": pt_month,
            "today_summary_calls": today_summary,
            "today_decision_calls": today_decision,
            "month_estimated_usd": month_usd,
        },
    }


_FIREWALL = (
    "학교 웹 방화벽이 봇을 막고 있습니다. 봇은 요청을 줄이며 다시 시도합니다. "
    "하루가 지나도 그대로면 학교 정보인프라팀(infra@konkuk.ac.kr)에 봇의 서버 주소를 알리고 풀어 달라고 하세요"
)


def _crawl_issues(heartbeat: dict[str, object], max_stale: int) -> list[str]:
    """A fresh heartbeat only means that the process ran. Also check that it reads the boards."""
    if heartbeat.get("status") == "stopped":
        return ["봇이 멈춰 있습니다. 직접 멈춘 것이 아니라면 로그에서 까닭을 보고 다시 시작하세요"]
    issues = []
    began = heartbeat.get("since")
    if heartbeat.get("status") == "starting" and isinstance(began, (int, float)) and time.time() - began > max_stale:
        issues.append("봇이 켜지다가 거듭 멈추는 것 같습니다. 아직 게시판을 한 바퀴도 읽지 못했습니다. 로그를 보세요")
    ok, failed = heartbeat.get("boards_ok"), heartbeat.get("boards_failed")
    listed = heartbeat.get("failing_boards")
    failing = [board for board in listed if isinstance(board, dict)] if isinstance(listed, list) else []
    if isinstance(ok, int) and isinstance(failed, int) and 0 < failed >= ok:
        why = "네트워크와 학교 사이트를 보세요"
        if 2 * sum(bool(board.get("blocked")) for board in failing) >= failed:
            why = _FIREWALL
        issues.append(f"게시판 {ok + failed}개 가운데 {failed}개를 읽지 못했습니다. {why}")
    walled = 0
    for board in failing if not issues else []:
        since = board.get("since")
        if isinstance(since, (int, float)) and time.time() - since >= BOARD_DOWN_SEC:
            if board.get("blocked"):
                walled += 1
                continue
            hours = int((time.time() - since) // 3600)
            issues.append(f"‘{board.get('name')}’ 게시판을 {hours}시간째 읽지 못했습니다. 주소가 바뀌었는지 확인하세요")
    unread = heartbeat.get("unread_pages")
    blind = [name for name, count in unread.items() if count >= UNREAD_PAGES] if isinstance(unread, dict) else []
    in_a_row = heartbeat.get("unread_in_a_row")
    everywhere = isinstance(in_a_row, int) and in_a_row >= UNREAD_IN_A_ROW
    if (blind or everywhere) and not issues:
        named = ", ".join(f"‘{name}’" for name in blind) if len(blind) <= 3 else ""
        others = not named or (everywhere and isinstance(unread, dict) and len(unread) > len(blind))
        where = f"{named}{' 등 ' if named and others else ' ' if named else ''}{'여러 ' if others else ''}게시판"
        issues.append(
            f"{where}에서 공지 본문을 이어서 읽지 못해 마감과 대상 없이 보내고 있습니다. "
            "학교가 공지 페이지를 바꿨거나 막았는지 브라우저와 견줘 보세요"
        )
    if walled:
        issues.append(f"게시판 {walled}개를 하루 넘게 읽지 못했습니다. {_FIREWALL}")
    return issues


def _chat_issues(heartbeat: dict[str, object]) -> list[str]:
    """Reading the boards says nothing about students: their messages arrive on another path."""
    chat = heartbeat.get("chat")
    if not isinstance(chat, dict):
        return []
    ok, failed = chat.get("ok"), chat.get("failed")
    if not isinstance(ok, int) or not isinstance(failed, int) or not 0 < failed >= ok:
        return []
    why = "네트워크와 로그를 보세요"
    if chat.get("code") == 409:
        why = "같은 토큰을 쓰는 다른 봇이 켜져 있거나 예전 웹훅이 남아 있습니다"
    return [f"학생이 보낸 메시지를 받지 못하고 있습니다. {why}"]


def health_check(
    db_path: Path,
    *,
    heartbeat_path: Path | None = None,
    max_stale_sec: int = DEFAULT_MAX_STALE_SEC,
) -> dict[str, object]:
    """Run a read-only health check against the DB and optional heartbeat file."""
    path = Path(db_path)
    issues: list[str] = []
    stats: dict[str, object] = {}
    heartbeat: dict[str, object] | None = None
    heartbeat_age_sec: float | None = None

    if not path.exists() or not path.is_file():
        issues.append(f"DB 파일이 없습니다: {path}")
    else:
        try:
            uri = path.resolve().as_uri() + "?mode=ro"
            with closing(sqlite3.connect(uri, uri=True)) as conn:
                conn.row_factory = sqlite3.Row
                conn.execute("PRAGMA busy_timeout=5000")
                quick = conn.execute("PRAGMA quick_check").fetchone()
                if not quick or str(quick[0]).lower() != "ok":
                    issues.append(f"DB 무결성 검사 실패: {quick[0] if quick else 'unknown'}")
                ver_row = conn.execute("PRAGMA user_version").fetchone()
                version = int(ver_row[0]) if ver_row else 0
                if version < MIN_V2_SCHEMA_VERSION:
                    issues.append(f"지원하지 않는 스키마 버전: {version}")
                tables = _table_names(conn)
                missing = REQUIRED_V2_TABLES - tables
                if missing:
                    issues.append(f"필수 v2 테이블 누락: {', '.join(sorted(missing))}")
                if not missing:
                    stats = collect_stats(conn)
        except sqlite3.Error as exc:
            issues.append(f"DB 검사 실패: {exc}")

    if heartbeat_path is not None:
        hb_path = Path(heartbeat_path)
        if hb_path.exists() and hb_path.is_file():
            try:
                parsed = json.loads(hb_path.read_text(encoding="utf-8"))
                if not isinstance(parsed, dict):
                    issues.append("하트비트 파일 형식이 올바르지 않습니다")
                else:
                    heartbeat = parsed
                    issues.extend(_crawl_issues(parsed, max_stale_sec) + _chat_issues(parsed))
                    raw_ts = parsed.get("ts")
                    if isinstance(raw_ts, bool) or not isinstance(raw_ts, (int, float)):
                        issues.append("하트비트 ts 필드가 누락되었거나 올바르지 않습니다")
                    else:
                        age = max(0.0, time.time() - float(raw_ts))
                        heartbeat_age_sec = round(age, 2)
                        # 멈춘 봇의 기록이 오래되는 것은 당연하다. 새 문제로 다시 알리지 않는다.
                        if age > max_stale_sec and parsed.get("status") != "stopped":
                            issues.append(
                                f"하트비트가 오래되었습니다 ({heartbeat_age_sec:.0f}초 > {max_stale_sec}초)"
                            )
            except (OSError, ValueError) as exc:
                issues.append(f"하트비트 읽기 실패: {exc}")
        else:
            # 봇이 한 번도 켜지지 않았거나, 다른 경로에 쓰는 기록을 찾고 있다. 어느 쪽이든 봇이 살아 있는지 알 수 없다.
            issues.append(f"봇이 실행된 기록이 없습니다: {hb_path}. 봇을 켰는지, HEARTBEAT_PATH가 같은지 확인하세요")

    return {
        "ok": len(issues) == 0,
        "issues": issues,
        "stats": stats,
        "heartbeat": heartbeat,
        "heartbeat_age_sec": heartbeat_age_sec,
    }


def _alert_message(issues: list[str], told: dict[str, object]) -> str:
    """운영자에게 보낼 말. 이미 알린 문제만 있으면 하루에 한 번만 다시 알린다."""
    known = told.get("issues")
    if not issues:
        return "✅ 건대봇이 다시 정상이에요." if known else ""
    sent = told.get("told_at")
    quiet = isinstance(sent, (int, float)) and time.time() - sent < ALERT_AGAIN_SEC
    if isinstance(known, list) and set(_issue_kinds(issues)) <= set(known) and quiet:
        return ""
    return "🚨 건대봇에 문제가 있어요.\n\n" + "\n".join(f"· {issue}" for issue in issues)


def _issue_kinds(issues: list[str]) -> list[str]:
    """"3시간째"가 "4시간째"로 바뀌었다고 새 문제는 아니다."""
    return sorted({re.sub(r"\d+", "", issue) for issue in issues})


def alert_operator(result: dict[str, object], state_path: Path, send: Callable[[str], None]) -> bool:
    """점검 결과가 나빠졌거나 나아졌을 때만 send로 알린다. 보내지 못하면 다음 점검 때 다시 알린다."""
    found = result.get("issues")
    issues = [str(issue) for issue in found] if isinstance(found, list) else []
    told: dict[str, object] = {}
    try:
        parsed = json.loads(state_path.read_text(encoding="utf-8"))
        told = parsed if isinstance(parsed, dict) else {}
    except (OSError, ValueError):
        pass
    heartbeat = result.get("heartbeat")
    if not issues and isinstance(heartbeat, dict) and heartbeat.get("status") == "starting":
        # 막 켜졌을 뿐이다. 게시판을 한 바퀴 읽어 봐야 나았는지 안다.
        return False
    message = _alert_message(issues, told)
    if message:
        send(redact_secrets(message))
        told["told_at"] = time.time()
    kinds = _issue_kinds(issues)
    if message or kinds != (told.get("issues") or []):
        # 풀린 문제는 잊어야 다시 생겼을 때 알린다.
        write_heartbeat(state_path, {"issues": kinds, "told_at": told.get("told_at")})
    return bool(message)


def prune_runtime_tables(
    db: sqlite3.Connection,
    *,
    judgment_days: int = 30,
    quota_days: int = 14,
) -> dict[str, int]:
    """Delete only expired cache rows from judgments and user_quota."""
    tables = _table_names(db)
    cutoff_ts = time.time() - max(0, judgment_days) * 86400
    cutoff_day = (datetime.now(KST).date() - timedelta(days=max(0, quota_days))).isoformat()

    judgments_deleted = 0
    quota_deleted = 0
    with db:
        if "judgments" in tables:
            cur = db.execute("DELETE FROM judgments WHERE created < ?", (cutoff_ts,))
            judgments_deleted = max(0, int(cur.rowcount))
        if "user_quota" in tables:
            cur = db.execute("DELETE FROM user_quota WHERE day < ?", (cutoff_day,))
            quota_deleted = max(0, int(cur.rowcount))

    return {"judgments": judgments_deleted, "user_quota": quota_deleted}
