import asyncio
import contextlib
import fcntl
import json
import logging
import os
import signal
import sqlite3
import ssl
import time
from datetime import date, datetime
from pathlib import Path
from typing import NoReturn

import aiohttp
import certifi

from . import grade
from .brief import clip
from .catchup import CatchupSession, catchup_enabled, catchup_stale_hours, is_cursor_stale, touch_crawl_cursor
from .crawl import Blocked, Reader, catalog, collect
from .deadline import act_by, days_left, opens_first
from .dialog import COMMANDS, handle
from .messages import BOT_ABOUT, BOT_DESCRIPTION, card, time_left
from .ops import prune_runtime_tables, setup_logging, starting_since, write_heartbeat
from .revise import change_since, with_note, without_note
from .select import VERSION, last_seen, previous_version, skipped
from .store import KST, connect, hurry

logger = logging.getLogger("ku_notice_monitor")
_PRUNE_INTERVAL_SEC = 86400.0
_DEFAULT_CRAWL_INTERVAL_SEC = 900
_MIN_CRAWL_INTERVAL_SEC = 60
# Telegram holds a poll for at most 50 seconds and answers at once when a message arrives.
_MAX_POLL_SEC = 50
MAX_ATTEMPTS = 8
_RECONNECT_SEC = 1.0  # A connection refused just now is likely to be refused again at once.
_BUTTON_SEC = 2.0  # A tapped button shows a spinner until it is answered.
# Longer than the HTTP timeout of a send, shorter than TimeoutStopSec in docs/self-hosting.md.
_SEND_GRACE_SEC = 22.0


class Failure(Exception):
    """uncertain means that Telegram may have accepted the request before the connection broke.

    unsent means that there was no connection at all, so Telegram cannot have seen the request.
    """

    def __init__(self, code: int, retry: int = 0, *, uncertain: bool = False, unsent: bool = False):
        self.code, self.retry, self.uncertain, self.unsent = code, retry, uncertain, unsent


def _next_attempts(error: Failure, attempts: int) -> int:
    """Give up only when a retry cannot help or may repeat a delivered message.

    An outage must not discard queued notices: 429, 5xx and failed connections never reach the limit.
    """
    if error.code in (400, 403):
        return MAX_ATTEMPTS
    if not error.uncertain and (error.code == 429 or error.code >= 500):
        return min(attempts + 1, MAX_ATTEMPTS - 1)
    return attempts + 1


class Telegram:
    def __init__(self, http: aiohttp.ClientSession):
        self.http = http
        self.after = 0.0
        self.lock = asyncio.Lock()

    async def call(self, method: str, **payload):
        token = (os.getenv("TELEGRAM_BOT_TOKEN") or "").strip()
        if not token:
            raise Failure(401)
        # A button must be answered even while a limited screen update waits for its turn.
        if method not in ("getUpdates", "answerCallbackQuery"):
            async with self.lock:
                await asyncio.sleep(max(0, self.after - time.monotonic()))
                self.after = time.monotonic() + 0.06
        url = "https://api.telegram.org/bot" + token + "/" + method
        # Outlast a long poll, but give up on a dead connection soon after. Other calls get 20 seconds.
        limit = aiohttp.ClientTimeout(total=payload.get("timeout", 10) + 10, connect=10)
        try:
            async with self.http.post(url, json=payload, allow_redirects=False, timeout=limit) as response:
                data = await response.json()
                if not isinstance(data, dict) or "ok" not in data:
                    raise Failure(503)
                if not data["ok"]:
                    params = data.get("parameters")
                    retry = params.get("retry_after", 0) if isinstance(params, dict) else 0
                    self.after = max(self.after, time.monotonic() + retry)
                    if (
                        method == "editMessageText"
                        and data.get("error_code") == 400
                        and "message is not modified" in str(data.get("description", "")).lower()
                    ):
                        # A double tap already left the screen in the requested state.
                        return True
                    raise Failure(int(data["error_code"]), int(retry or 0))
                return data["result"]
        except (aiohttp.ClientConnectorError, aiohttp.ConnectionTimeoutError):
            raise Failure(503, unsent=True) from None
        except aiohttp.ContentTypeError as error:
            # A gateway error page. Below 500 the outcome is unknown.
            raise Failure(503, uncertain=error.status < 500) from None
        except (aiohttp.ClientError, TimeoutError, ValueError, KeyError, TypeError, AttributeError):
            raise Failure(503, uncertain=True) from None


async def _deliver_reply(api: Telegram, chat: int, payload: dict) -> None:
    method = "editMessageText" if "message_id" in payload else "sendMessage"
    try:
        await api.call(method, chat_id=chat, **payload)
    except Failure as error:
        if error.code == 400 and method == "editMessageText":
            # The original message may have been deleted or become uneditable.
            await _deliver_reply(api, chat, {k: v for k, v in payload.items() if k != "message_id"})
        elif error.unsent:
            # The update is already marked as read, so nobody else would answer it.
            await asyncio.sleep(_RECONNECT_SEC)
            await api.call(method, chat_id=chat, **payload)
        elif error.code == 429 or (method == "editMessageText" and error.code >= 500):
            # Telegram.call enforces retry_after. Retrying an edit is idempotent.
            await api.call(method, chat_id=chat, **payload)
        else:
            raise


async def _answer_button(api: Telegram, callback_id: str, shown: asyncio.Event) -> None:
    with contextlib.suppress(TimeoutError):
        await asyncio.wait_for(shown.wait(), _BUTTON_SEC)
    with contextlib.suppress(Failure):
        await api.call("answerCallbackQuery", callback_query_id=callback_id)


async def poll(db: sqlite3.Connection, api: Telegram) -> None:
    offset = db.execute("select offset from cursor_state").fetchone()[0]
    # At least about six polls per heartbeat: one failure must not read as an outage in the health check.
    wait = min(_MAX_POLL_SEC, _crawl_interval_sec() // 6)
    for update in await api.call(
        "getUpdates", offset=offset, timeout=wait, allowed_updates=["message", "callback_query"]
    ):
        if not isinstance(update, dict) or not isinstance(update.get("update_id"), int):
            continue
        if update["update_id"] < offset:
            continue
        offset = update["update_id"] + 1
        try:
            # Persist the offset and the answer together: a replay must not toggle
            # the same interest twice or interpret one answer as two form fields.
            with db:
                db.execute("update cursor_state set offset=?", (offset,))
                answer = handle(db, update)
        except (ValueError, KeyError, TypeError, IndexError, AttributeError) as error:
            # A single malformed update must not wedge the poller on the same offset forever.
            logger.warning("업데이트 처리 오류", extra={"error": type(error).__name__})
            with db:
                db.execute("update cursor_state set offset=?", (offset,))
            answer = None
        # 기다리는 화면을 먼저 보내고 버튼의 로딩 표시는 그다음에 끈다. 화면이 늦으면 먼저 끈다.
        callback = update.get("callback_query")
        shown = asyncio.Event()
        button = None
        if isinstance(callback, dict) and callback.get("id"):
            button = asyncio.create_task(_answer_button(api, callback["id"], shown))
        try:
            if answer and answer[1]:
                try:
                    await _deliver_reply(api, *answer)
                except Failure as e:
                    if e.code == 401:
                        raise
                    if e.code == 403:
                        with db:
                            db.execute("update people set state='blocked' where chat=?", (answer[0],))
                    logger.warning("응답 전송 오류", extra={"code": e.code})
            shown.set()
            if button:
                await button
        finally:
            if button:
                button.cancel()


MAX_DIGEST_LEN = 4000


def format_digest(mode: str, items: list[dict], today: date | None = None) -> tuple[dict, list[dict]]:
    today = today or datetime.now(KST).date()
    prefix = "📬 이번 주 건대 맞춤 공지" if mode == "weekly" else "📬 오늘의 건대 맞춤 공지"
    reserve_header = len(f"{prefix} ({len(items)}건 · 이어서)") + 2
    selected: list[dict] = []
    blocks: list[str] = []
    used = reserve_header
    for row in items:
        title = str(row["title"] or "")[:160]
        board = str(row["board"] or "")
        pub = str(row["published"] or "") or "날짜 미상"
        dl = str(row["deadline"] or "").strip()
        meta = f"{board} · {pub}" + (f" · 마감 {dl[:40]}{time_left(dl, pub, today)}" if dl else "")
        whole = str(row["summary"] or "")
        plain = without_note(whole)
        # 바뀐 점이 길어도 그 뒤의 요약을 밀어내지 않게 따로 줄인다.
        change = clip(whole.removesuffix(plain), 320)
        summary = clip(" / ".join(plain.splitlines()), 140)
        reason = str(row["reason"] or "").strip()[:100]
        url = str(row["url"] or "")
        lines = [f"{len(selected) + 1}. {title}", meta]
        if change:
            lines.append(change)
        if summary and summary != title:
            lines.append(summary)
        if reason:
            lines.append(f"왜 나에게? {reason}")
        if url.startswith("https://"):
            lines.append(url)
        entry = "\n".join(lines)
        sep = 2 if blocks else 0
        if selected and used + sep + len(entry) > MAX_DIGEST_LEN:
            break
        selected.append(row)
        blocks.append(entry)
        used += sep + len(entry)
    suffix = f" ({len(selected)}건 · 이어서)" if len(selected) < len(items) else f" ({len(selected)}건)"
    text = f"{prefix}{suffix}\n\n" + "\n\n".join(blocks)
    return {"text": text, "link_preview_options": {"is_disabled": True}}, selected


def _correct(db: sqlite3.Connection, chat: int, post: int) -> None:
    """보내는 사이에 학교가 글을 고쳤는데 새 글을 보내지 않기로 했다면, 방금 옛글을 본 사람에게 새 글을 마저 보낸다."""
    db.execute(
        """insert into mail(chat,post,reason,due) select m.chat,m.bundled,m.reason,0 from mail m
           where m.chat=? and m.post=? and m.bundled>0
           and not exists(select 1 from mail n where n.chat=m.chat and n.post=m.bundled)""",
        (chat, post),
    )


def _space_out(db: sqlite3.Connection, chat: int) -> None:
    """한 대화에는 1초에 한 통만 보낸다. 요약보다 먼저 보낼 공지의 음수 표시는 남긴다."""
    db.execute(
        """update mail set due=case when due<0 then min(due,-?1) else max(due,?1) end
           where chat=?2 and sent is null and bundled is null""",
        (time.time() + 1, chat),
    )


def _summary(db: sqlite3.Connection, mail: dict) -> str:
    """앞의 글을 건너뛰고 고친 글을 받는 사람에게는, 마지막으로 본 글부터 바뀐 점을 적는다."""
    summary = str(mail["summary"] or "")
    previous = previous_version(db, mail["key"], mail["post"])
    seen = last_seen(db, mail["chat"], mail["key"]) if previous else None
    if not previous or (seen["id"] == previous if seen else not skipped(db, mail["chat"], mail["key"])):
        return summary
    now = db.execute(f"select {VERSION} from posts p where id=?", (mail["post"],)).fetchone()
    change = change_since(seen, now) if seen else ""
    return with_note(change, without_note(summary)) if change else without_note(summary)


async def drain(db: sqlite3.Connection, api: Telegram) -> bool:
    now = time.time()
    local = datetime.fromtimestamp(now, KST)
    hour = local.hour
    row = db.execute(
        """select m.chat,m.post,m.reason,m.attempts,m.payload,m.due,u.mode,
 p.key,p.title,p.board,p.published,p.url,p.summary,p.deadline
 from mail m join people u using(chat) join posts p on p.id=m.post
 where m.sent is null and m.bundled is null and abs(m.due)<=? and m.due<=? and u.state='active' and m.attempts<8
 and (u.start is null or u.end is null or u.start=u.end or (? - u.start +24)%24 >= (u.end-u.start+24)%24)
 order by m.due,m.rowid limit 1""",
        (now, now, hour),
    ).fetchone()
    if not row:
        return False
    chat = row["chat"]
    sent = None
    delay = 1
    raw_payload = row["payload"]
    mode = str(row["mode"] or "immediate")

    early = row["due"] < 0
    if not raw_payload and mode in ("daily", "weekly") and not early:
        items = db.execute(
            """select m.chat,m.post,m.reason,m.attempts,
 p.key,p.title,p.board,p.published,p.url,p.summary,p.deadline
 from mail m join posts p on p.id=m.post
 where m.chat=? and m.sent is null and m.bundled is null and m.due between 0 and ? and m.attempts<8
 and m.payload is null
 order by m.rowid""",
            (chat, now),
        ).fetchall()
        waiting = [{**item, "summary": _summary(db, item)} for item in map(dict, items)]
        digest_body, batch = format_digest(mode, waiting, local.date())
        failure: Failure | None = None
        try:
            await api.call("sendMessage", chat_id=chat, **digest_body)
            sent = time.time()
        except Failure as e:
            if e.code == 401:
                raise
            failure = e
            if e.code == 403:
                with db:
                    db.execute("update people set state='blocked' where chat=?", (chat,))
            max_att = max(int(r["attempts"]) for r in batch)
            delay = max(e.retry, 2 ** (max_att + 1))
        next_due = time.time() + delay
        with db:
            for item in batch:
                attempts = int(item["attempts"])
                nxt_attempts = _next_attempts(failure, attempts) if failure else attempts + 1
                db.execute(
                    "update mail set sent=?, attempts=?, due=? where chat=? and post=?",
                    (sent, nxt_attempts, next_due, chat, item["post"]),
                )
                if sent:
                    _correct(db, chat, item["post"])
            _space_out(db, chat)
        return True

    next_attempts = row["attempts"] + 1
    if raw_payload:
        try:
            body = json.loads(raw_payload)
        except ValueError:
            body = None
        if isinstance(body, dict):
            # Legacy outbox payloads: chat comes from the row; message edits cannot be replayed.
            body.pop("chat_id", None)
            if "message_id" in body:
                body = None
    else:
        fields = ("post", "title", "board", "published", "url", "deadline", "reason")
        opening, in_time = "", False
        if early:
            stored = db.execute("select body from posts where id=?", (row["post"],)).fetchone()["body"] or ""
            told = (row["deadline"] or "", row["title"], stored, row["published"] or "", local.date())
            opening = opens_first(*told)
            left = days_left(act_by(*told), row["published"], local.date())
            in_time = left is not None and left >= 0
        body = card(
            **{k: row[k] for k in fields},
            summary=_summary(db, dict(row)),
            today=local.date(),
            early=in_time,
            opening=opening,
        )
    if not isinstance(body, dict) or not body.get("text"):
        with db:
            db.execute("update mail set attempts=8 where chat=? and post=?", (chat, row["post"]))
        return True
    try:
        await api.call("sendMessage", chat_id=chat, **body)
        sent = time.time()
    except Failure as e:
        if e.code == 401:
            raise
        if e.code == 403:
            with db:
                db.execute("update people set state='blocked' where chat=?", (chat,))
        next_attempts = _next_attempts(e, int(row["attempts"]))
        delay = max(e.retry, 2 ** (row["attempts"] + 1))
    with db:
        db.execute(
            "update mail set sent=?, attempts=?,due=? where chat=? and post=?",
            (sent, next_attempts, (time.time() + delay) * (-1 if early else 1), chat, row["post"]),
        )
        if sent:
            _correct(db, chat, row["post"])
        _space_out(db, chat)
    return True


def _crawl_interval_sec() -> int:
    raw = (os.getenv("CRAWL_INTERVAL_SEC") or "").strip()
    if not raw:
        return _DEFAULT_CRAWL_INTERVAL_SEC
    try:
        value = int(raw)
    except ValueError:
        return _DEFAULT_CRAWL_INTERVAL_SEC
    return max(_MIN_CRAWL_INTERVAL_SEC, value)


def _resolve_heartbeat_path(db: sqlite3.Connection) -> Path | None:
    raw = os.getenv("HEARTBEAT_PATH")
    if raw is not None:
        stripped = raw.strip()
        return Path(stripped) if stripped else None
    row = db.execute("PRAGMA database_list").fetchone()
    db_file = str(row[2]) if row and len(row) > 2 else ""
    if not db_file:
        return None
    return Path(db_file + ".heartbeat.json")


def _heartbeat_metrics(db: sqlite3.Connection) -> dict[str, int]:
    try:
        pending_mail = int(
            db.execute(
                "select count(*) from mail where sent is null and coalesce(bundled,0)=0 and attempts<8"
            ).fetchone()[0]
        )
        active_users = int(db.execute("select count(*) from people where state='active'").fetchone()[0])
    except sqlite3.DatabaseError:
        return {"pending_mail": 0, "active_users": 0}
    return {"pending_mail": pending_mail, "active_users": active_users}


def _emit_heartbeat(hb_path: Path | None, payload: dict[str, object]) -> None:
    if hb_path is None:
        return
    try:
        write_heartbeat(hb_path, payload)
    except OSError as error:
        logger.warning("하트비트 기록 실패", extra={"error": type(error).__name__})


async def _wait_or_stop(stop_event: asyncio.Event, timeout: float) -> bool:
    try:
        await asyncio.wait_for(stop_event.wait(), timeout=timeout)
        return True
    except TimeoutError:
        return False


async def run(db: sqlite3.Connection) -> None:
    boards = catalog()
    interval = _crawl_interval_sec()
    hb_path = _resolve_heartbeat_path(db)
    stop_event = asyncio.Event()
    loop = asyncio.get_running_loop()
    installed_signals: list[signal.Signals] = []

    def _request_stop() -> None:
        if not stop_event.is_set():
            logger.info("종료 신호 수신, 작업을 정리합니다")
            stop_event.set()

    for sig in (signal.SIGTERM, signal.SIGINT):
        try:
            loop.add_signal_handler(sig, _request_stop)
            installed_signals.append(sig)
        except (NotImplementedError, ValueError, RuntimeError):
            pass

    _emit_heartbeat(
        hb_path,
        {
            "status": "starting",
            "since": starting_since(hb_path),
            "boards_ok": 0,
            "boards_failed": 0,
            "crawl_duration_sec": 0.0,
            **_heartbeat_metrics(db),
        },
    )

    try:
        async with aiohttp.ClientSession(
            timeout=aiohttp.ClientTimeout(total=20, connect=10),
            connector=aiohttp.TCPConnector(ssl=ssl.create_default_context(cafile=certifi.where())),
        ) as http:
            api = Telegram(http)
            reader = Reader(http)
            try:
                await api.call("setMyCommands", commands=[dict(command=k, description=v) for k, v in COMMANDS.items()])
                await api.call("setMyDescription", description=BOT_DESCRIPTION)
                await api.call("setMyShortDescription", short_description=BOT_ABOUT)
            except Failure as e:
                if e.code == 401:
                    raise
                logger.warning("봇 정보 갱신 보류", extra={"code": e.code})

            last_prune = 0.0
            # How often this bot could ask Telegram for new messages since the last heartbeat.
            chat = {"ok": 0, "failed": 0, "code": 0}
            heard = dict(chat)
            failing: dict[int, float] = {}
            walled: set[int] = set()
            protected_boards: set[int] = set()
            if catchup_enabled() and is_cursor_stale(db):
                protected_boards.update(board["id"] for board in boards)
                CatchupSession().hold_backlog(db)

            async def crawl() -> None:
                nonlocal last_prune, heard
                awake = time.time()
                while not stop_event.is_set():
                    if catchup_enabled() and time.time() - awake >= catchup_stale_hours() * 3600:
                        # The computer slept for days. Treat it like a restart after an outage.
                        protected_boards.update(board["id"] for board in boards)
                        CatchupSession().hold_backlog(db)
                    started = time.monotonic()
                    boards_ok = 0
                    boards_failed = 0
                    catchup = CatchupSession()
                    for board in boards:
                        if stop_event.is_set():
                            return
                        try:
                            down = time.time() - failing.get(board["id"], time.time())
                            if catchup_enabled() and down >= catchup_stale_hours() * 3600:
                                # Only this board was away for days. Its backlog also belongs in a summary.
                                protected_boards.add(board["id"])
                            guard = catchup if board["id"] in protected_boards else None
                            await collect(db, reader, board, catchup=guard)
                            protected_boards.discard(board["id"])
                            failing.pop(board["id"], None)
                            walled.discard(board["id"])
                            boards_ok += 1
                        except Exception as error:
                            # Also an unexpected parser error: one board must not end the whole process.
                            boards_failed += 1
                            failing.setdefault(board["id"], time.time())
                            (walled.add if isinstance(error, Blocked) else walled.discard)(board["id"])
                            logger.warning(
                                "수집 보류",
                                extra={"board_id": board["id"], "error": type(error).__name__},
                            )
                    # Also recover any reserved rows left by an interrupted run.
                    try:
                        with db:
                            hurry(db)
                        asked = grade.ask(db)
                        if asked:
                            logger.info("새 학년 확인 요청", extra={"users": asked})
                        summarized = catchup.flush(db)
                        if summarized:
                            logger.info("놓친 공지 요약 생성", extra={"users": summarized})
                        if not boards_failed:
                            touch_crawl_cursor(db)
                    except sqlite3.OperationalError as error:
                        # Both steps are safe to repeat in the next cycle.
                        logger.warning("수집 마무리 보류", extra={"error": type(error).__name__})
                    duration = round(time.monotonic() - started, 3)
                    now_mono = time.monotonic()
                    if last_prune == 0.0 or now_mono - last_prune >= _PRUNE_INTERVAL_SEC:
                        try:
                            pruned = prune_runtime_tables(db)
                            last_prune = now_mono
                            logger.info("런타임 테이블 정리", extra=pruned)
                        except sqlite3.DatabaseError as error:
                            logger.warning("런타임 테이블 정리 실패", extra={"error": type(error).__name__})
                    metrics = _heartbeat_metrics(db)
                    if chat["ok"] or chat["failed"]:
                        # Otherwise it still waits out a long limit. Then the last result stands.
                        heard = dict(chat)
                    _emit_heartbeat(
                        hb_path,
                        {
                            "status": "ok" if boards_failed == 0 else "degraded",
                            "boards_ok": boards_ok,
                            "boards_failed": boards_failed,
                            "failing_boards": [
                                {
                                    "id": b["id"],
                                    "name": b.get("name", ""),
                                    "since": round(failing[b["id"]]),
                                    "blocked": b["id"] in walled,
                                }
                                for b in boards
                                if b["id"] in failing
                            ],
                            "unread_in_a_row": reader.unread_pages.get("", 0),
                            "unread_pages": {
                                b.get("name", ""): reader.unread_pages[str(b["id"])]
                                for b in boards
                                if reader.unread_pages.get(str(b["id"]))
                            },
                            "crawl_duration_sec": duration,
                            "chat": heard,
                            **metrics,
                        },
                    )
                    chat.update(ok=0, failed=0)
                    logger.info(
                        "수집 주기 완료",
                        extra={
                            "boards_ok": boards_ok,
                            "boards_failed": boards_failed,
                            "crawl_duration_sec": duration,
                            **metrics,
                        },
                    )
                    awake = time.time()
                    await _wait_or_stop(stop_event, interval)

            async def serve(action) -> None:
                while not stop_event.is_set():
                    try:
                        if await action(db, api) is False:
                            await _wait_or_stop(stop_event, 1)
                        chat["ok"] += action is poll
                    except Failure as e:
                        logger.warning("Telegram 오류", extra={"code": e.code})
                        if action is poll:
                            chat.update(failed=chat["failed"] + 1, code=e.code)
                        if e.code == 401:
                            raise
                        await _wait_or_stop(stop_event, max(3, e.retry))
                    except sqlite3.OperationalError as error:
                        # e.g. "database is locked" during a backup or migration; retry instead of exiting.
                        logger.warning("DB 일시 오류", extra={"error": type(error).__name__})
                        if action is poll:
                            chat.update(failed=chat["failed"] + 1, code=0)
                        await _wait_or_stop(stop_event, 5)

            tasks: list[asyncio.Task[None]] = [
                asyncio.create_task(crawl(), name="crawl"),
                asyncio.create_task(serve(poll), name="poll"),
                asyncio.create_task(serve(drain), name="drain"),
            ]
            stop_task = asyncio.create_task(stop_event.wait(), name="stop")
            all_tasks: list[asyncio.Task[object]] = [*tasks, stop_task]
            try:
                done, _ = await asyncio.wait(all_tasks, return_when=asyncio.FIRST_COMPLETED)
                if stop_task in done:
                    crawl_task, poll_task, drain_task = tasks
                    crawl_task.cancel()
                    poll_task.cancel()
                    # Cancelling between a send and its DB record would send the same notice again.
                    await asyncio.wait([drain_task], timeout=_SEND_GRACE_SEC)
                    drain_task.cancel()
                    await asyncio.gather(*tasks, return_exceptions=True)
                else:
                    stop_task.cancel()
                    await asyncio.gather(stop_task, return_exceptions=True)
                    for finished in done:
                        exc = finished.exception()
                        if exc is not None:
                            for other in tasks:
                                if not other.done():
                                    other.cancel()
                            await asyncio.gather(*tasks, return_exceptions=True)
                            raise exc
                    await asyncio.gather(*tasks, return_exceptions=True)
            finally:
                for pending in all_tasks:
                    if not pending.done():
                        pending.cancel()
                await asyncio.gather(*all_tasks, return_exceptions=True)
    finally:
        _emit_heartbeat(
            hb_path,
            {
                "status": "stopped",
                **_heartbeat_metrics(db),
            },
        )
        for sig in installed_signals:
            try:
                loop.remove_signal_handler(sig)
            except (NotImplementedError, ValueError, RuntimeError):
                pass


def _give_up(why: str) -> NoReturn:
    logger.error("실행 중단: " + why)
    raise SystemExit("실행 중단 · " + why) from None


def main() -> None:
    os.umask(0o077)
    setup_logging()
    if not (os.getenv("TELEGRAM_BOT_TOKEN") or "").strip():
        _give_up("TELEGRAM_BOT_TOKEN 미설정")
    path = os.getenv("DATABASE_PATH", "ku-v2.sqlite3")
    try:
        lock_file = open(path + ".lockfile", "a")
    except OSError as error:
        _give_up(f"DATABASE_PATH의 폴더가 없거나 쓸 수 없어요 · {path} · {type(error).__name__}")
    with lock_file as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            _give_up("같은 DB를 쓰는 봇이 이미 실행 중이에요")
        new = not os.path.exists(path)
        try:
            db = connect(path)
        except (sqlite3.Error, ValueError) as error:
            _give_up(f"DB를 열 수 없어요 · {path} · {error}")
        if new:
            # 경로를 잘못 적으면 구독자가 모두 사라진 것처럼 보인다.
            logger.warning("새 DB를 만들었어요. 쓰던 DB가 있다면 DATABASE_PATH를 확인하세요", extra={"db": path})
        logger.info("봇 시작", extra={"db": path, **_heartbeat_metrics(db)})
        try:
            asyncio.run(run(db))
        except KeyboardInterrupt:
            logger.info("사용자 중단으로 종료합니다")
        except Exception as error:
            if isinstance(error, Failure) and error.code == 401:
                _give_up("텔레그램이 봇 토큰을 거절했어요(401). TELEGRAM_BOT_TOKEN을 확인하세요")
            _give_up(type(error).__name__)
        finally:
            db.close()


if __name__ == "__main__":
    main()
