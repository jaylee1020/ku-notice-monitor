import asyncio
import fcntl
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
        if method != "getUpdates":
            async with self.lock:
                await asyncio.sleep(max(0, self.after - time.monotonic()))
                self.after = time.monotonic() + 0.06
        url = "https://api.telegram.org/bot" + os.environ["TELEGRAM_BOT_TOKEN"] + "/" + method
        try:
            async with self.http.post(url, json=payload, allow_redirects=False) as response:
                data = await response.json()
                if not data["ok"]:
                    retry = data.get("parameters", {}).get("retry_after", 0)
                    self.after = max(self.after, time.monotonic() + retry)
                    raise Failure(data["error_code"], retry)
                return data["result"]
        except (aiohttp.ClientError, TimeoutError, ValueError, KeyError, TypeError):
            raise Failure(503) from None


async def poll(db: sqlite3.Connection, api: Telegram) -> None:
    offset = db.execute("select offset from cursor_state").fetchone()[0]
    for update in await api.call(
        "getUpdates", offset=offset, timeout=10, allowed_updates=["message", "callback_query"]
    ):
        answer = handle(db, update)
        with db:
            db.execute("update cursor_state set offset=?", (update["update_id"] + 1,))
        if "callback_query" in update:
            try:
                await api.call("answerCallbackQuery", callback_query_id=update["callback_query"]["id"])
            except Failure:
                pass
        if answer:
            await api.call("sendMessage", chat_id=answer[0], **answer[1])


async def drain(db: sqlite3.Connection, api: Telegram) -> bool:
    now = time.time()
    hour = datetime.fromtimestamp(now, ZoneInfo("Asia/Seoul")).hour
    row = db.execute(
        """select m.*,p.* from mail m join people u using(chat) join posts p on p.id=m.post
 where sent is null and due<=? and state='active' and attempts<8
 and (start is null or (? - start +24)%24 >= (end-start+24)%24)
 order by due,m.rowid limit 1""",
        (now, hour),
    ).fetchone()
    if not row:
        return False
    chat = row["chat"]
    sent = None
    delay = 1
    try:
        await api.call(
            "sendMessage",
            chat_id=chat,
            **card(*(row[k] for k in ("post", "title", "board", "published", "url", "summary", "deadline", "reason"))),
        )
        sent = time.time()
    except Failure as e:
        if e.code == 401:
            raise
        if e.code == 403:
            with db:
                db.execute("update people set state='blocked' where chat=?", (chat,))
        delay = max(e.retry, 2 ** (row["attempts"] + 1))
    with db:
        db.execute(
            "update mail set sent=?, attempts=attempts+1,due=? where chat=? and post=?",
            (sent, time.time() + delay, chat, row["post"]),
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
        await api.call("setMyCommands", commands=[dict(command=k, description=v) for k, v in COMMANDS.items()])
        await api.call(
            "setMyDescription", description="건국대학교 맞춤 공지 알림입니다. /start 로 학과와 관심사를 등록해 보세요."
        )

        async def crawl():
            while True:
                for board in boards:
                    try:
                        await collect(db, reader, board)
                    except (aiohttp.ClientError, OSError, ValueError):
                        print("수집 보류", board["id"])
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

        await asyncio.gather(crawl(), serve(poll), serve(drain))


def main():
    os.umask(0o077)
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
