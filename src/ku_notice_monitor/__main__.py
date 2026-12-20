import asyncio
import fcntl
import json
import os
import sqlite3
import ssl
import time
from datetime import datetime
from zoneinfo import ZoneInfo

import aiohttp
import certifi

from .crawl import Reader, catalog, collect
from .dialog import COMMANDS, card, handle
from .store import connect


class Failure(Exception):
    def __init__(self, code: int, retry: int = 0):
        self.code, self.retry = code, retry


class Telegram:
    def __init__(self, http: aiohttp.ClientSession):
        self.http = http
        self.after = 0.0
        self.lock = asyncio.Lock()

    async def call(self, method: str, **payload):
        token = (os.getenv("TELEGRAM_BOT_TOKEN") or "").strip()
        if not token:
            raise Failure(401)
        if method != "getUpdates":
            async with self.lock:
                await asyncio.sleep(max(0, self.after - time.monotonic()))
                self.after = time.monotonic() + 0.06
        url = "https://api.telegram.org/bot" + token + "/" + method
        try:
            async with self.http.post(url, json=payload, allow_redirects=False) as response:
                data = await response.json()
                if not isinstance(data, dict) or "ok" not in data:
                    raise Failure(503)
                if not data["ok"]:
                    params = data.get("parameters")
                    retry = params.get("retry_after", 0) if isinstance(params, dict) else 0
                    self.after = max(self.after, time.monotonic() + retry)
                    raise Failure(int(data["error_code"]), int(retry or 0))
                return data["result"]
        except (aiohttp.ClientError, TimeoutError, ValueError, KeyError, TypeError, AttributeError):
            raise Failure(503) from None


async def poll(db: sqlite3.Connection, api: Telegram) -> None:
    offset = db.execute("select offset from cursor_state").fetchone()[0]
    for update in await api.call(
        "getUpdates", offset=offset, timeout=10, allowed_updates=["message", "callback_query"]
    ):
        try:
            answer = handle(db, update)
        except (ValueError, KeyError, TypeError, IndexError, AttributeError) as error:
            # A single malformed update must not wedge the poller on the same offset forever.
            print("업데이트 처리 오류", type(error).__name__)
            answer = None
        with db:
            db.execute("update cursor_state set offset=?", (update["update_id"] + 1,))
        callback = update.get("callback_query")
        if isinstance(callback, dict) and callback.get("id"):
            try:
                await api.call("answerCallbackQuery", callback_query_id=callback["id"])
            except Failure:
                pass
        if answer and answer[1]:
            method = "editMessageText" if "message_id" in answer[1] else "sendMessage"
            try:
                await api.call(method, chat_id=answer[0], **answer[1])
            except Failure as e:
                if e.code == 401:
                    raise
                if e.code == 403:
                    with db:
                        db.execute("update people set state='blocked' where chat=?", (answer[0],))
                print("응답 전송 오류", e.code)


MAX_DIGEST_LEN = 4000


def format_digest(mode: str, items: list[sqlite3.Row]) -> tuple[dict, list[sqlite3.Row]]:
    prefix = "📬 이번 주 건대 맞춤 공지" if mode == "weekly" else "📬 오늘의 건대 맞춤 공지"
    reserve_header = len(f"{prefix} ({len(items)}건 · 이어서)") + 2
    selected: list[sqlite3.Row] = []
    blocks: list[str] = []
    used = reserve_header
    for row in items:
        title = str(row["title"] or "")[:160]
        board = str(row["board"] or "")
        pub = str(row["published"] or "") or "날짜 미상"
        dl = str(row["deadline"] or "").strip()
        meta = f"{board} · {pub}" + (f" · 마감 {dl[:40]}" if dl else "")
        summary = " ".join(str(row["summary"] or "").split())[:140]
        reason = str(row["reason"] or "").strip()[:100]
        url = str(row["url"] or "")
        lines = [f"{len(selected) + 1}. {title}", meta]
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


async def drain(db: sqlite3.Connection, api: Telegram) -> bool:
    now = time.time()
    hour = datetime.fromtimestamp(now, ZoneInfo("Asia/Seoul")).hour
    row = db.execute(
        """select m.chat,m.post,m.reason,m.attempts,m.payload,u.mode,
 p.title,p.board,p.published,p.url,p.summary,p.deadline
 from mail m join people u using(chat) join posts p on p.id=m.post
 where m.sent is null and m.due<=? and u.state='active' and m.attempts<8
 and (u.start is null or u.end is null or u.start=u.end or (? - u.start +24)%24 >= (u.end-u.start+24)%24)
 order by m.due,m.rowid limit 1""",
        (now, hour),
    ).fetchone()
    if not row:
        return False
    chat = row["chat"]
    sent = None
    delay = 1
    raw_payload = row["payload"]
    mode = str(row["mode"] or "immediate")

    if not raw_payload and mode in ("daily", "weekly"):
        items = db.execute(
            """select m.chat,m.post,m.reason,m.attempts,
 p.title,p.board,p.published,p.url,p.summary,p.deadline
 from mail m join posts p on p.id=m.post
 where m.chat=? and m.sent is null and m.due<=? and m.attempts<8 and m.payload is null
 order by m.rowid""",
            (chat, now),
        ).fetchall()
        digest_body, batch = format_digest(mode, items)
        force_stop = False
        try:
            await api.call("sendMessage", chat_id=chat, **digest_body)
            sent = time.time()
        except Failure as e:
            if e.code == 401:
                raise
            if e.code == 403:
                with db:
                    db.execute("update people set state='blocked' where chat=?", (chat,))
                force_stop = True
            elif e.code == 400:
                force_stop = True
            max_att = max(int(r["attempts"]) for r in batch)
            delay = max(e.retry, 2 ** (max_att + 1))
        next_due = time.time() + delay
        with db:
            for item in batch:
                nxt_attempts = 8 if force_stop else int(item["attempts"]) + 1
                db.execute(
                    "update mail set sent=?, attempts=?, due=? where chat=? and post=?",
                    (sent, nxt_attempts, next_due, chat, item["post"]),
                )
            db.execute("update mail set due=max(due,?) where chat=? and sent is null", (time.time() + 1, chat))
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
        body = card(*(row[k] for k in ("post", "title", "board", "published", "url", "summary", "deadline", "reason")))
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
            next_attempts = 8
        elif e.code == 400:
            next_attempts = 8
        delay = max(e.retry, 2 ** (row["attempts"] + 1))
    with db:
        db.execute(
            "update mail set sent=?, attempts=?,due=? where chat=? and post=?",
            (sent, next_attempts, time.time() + delay, chat, row["post"]),
        )
        db.execute("update mail set due=max(due,?) where chat=? and sent is null", (time.time() + 1, chat))
    return True


async def run(db: sqlite3.Connection) -> None:
    boards = catalog()
    async with aiohttp.ClientSession(
        timeout=aiohttp.ClientTimeout(total=20),
        connector=aiohttp.TCPConnector(ssl=ssl.create_default_context(cafile=certifi.where())),
    ) as http:
        api = Telegram(http)
        reader = Reader(http)
        try:
            await api.call("setMyCommands", commands=[dict(command=k, description=v) for k, v in COMMANDS.items()])
            await api.call(
                "setMyDescription",
                description="건국대학교 맞춤 공지 알림입니다. /start 로 학과와 관심사를 등록해 보세요.",
            )
        except Failure as e:
            if e.code == 401:
                raise
            print("봇 정보 갱신 보류", e.code)

        async def crawl():
            while True:
                for board in boards:
                    try:
                        await collect(db, reader, board)
                    except (aiohttp.ClientError, OSError, ValueError, sqlite3.DatabaseError) as error:
                        print("수집 보류", board["id"], type(error).__name__)
                await asyncio.sleep(900)

        async def serve(action):
            while True:
                try:
                    if await action(db, api) is False:
                        await asyncio.sleep(1)
                except Failure as e:
                    print("Telegram 오류", e.code)
                    if e.code == 401:
                        raise
                    await asyncio.sleep(max(3, e.retry))
                except sqlite3.OperationalError as error:
                    # e.g. "database is locked" during a backup or migration; retry instead of exiting.
                    print("DB 일시 오류", type(error).__name__)
                    await asyncio.sleep(5)

        await asyncio.gather(crawl(), serve(poll), serve(drain))


def main():
    os.umask(0o077)
    if not (os.getenv("TELEGRAM_BOT_TOKEN") or "").strip():
        raise SystemExit("실행 중단 · TELEGRAM_BOT_TOKEN 미설정")
    path = os.getenv("DATABASE_PATH", "ku-v2.sqlite3")
    with open(path + ".lockfile", "a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        db = connect(path)
        try:
            asyncio.run(run(db))
        except Exception as error:
            raise SystemExit("실행 중단 · " + type(error).__name__) from None
        finally:
            db.close()


if __name__ == "__main__":
    main()
