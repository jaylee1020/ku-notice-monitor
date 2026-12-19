import asyncio
import json
import time
from unittest.mock import patch

from ku_notice_monitor.__main__ import Telegram, drain
from ku_notice_monitor.select import Facts, Notice, publish
from ku_notice_monitor.store import connect


class Sink(Telegram):
    def __init__(self):
        self.seen: set[tuple[int, str]] = set()

    async def call(self, method: str, **payload):
        key = (payload["chat_id"], payload["text"])
        assert key not in self.seen and key[0] % 2 == 1
        self.seen.add(key)


async def run(count: int):
    db = connect(":memory:")
    with db:
        db.executemany(
            "insert into people(chat,profile) values(?,?)",
            (
                (
                    i,
                    json.dumps(
                        dict(major="", year="2학년", status="재학", interests=["인턴" if i % 2 else "예술"], bio="")
                    ),
                )
                for i in range(count)
            ),
        )
    start = time.perf_counter()
    for i in range(10):
        n = Notice(f"1:{i}", f"인턴 모집 {i}", "일반공지", "", "")
        assert publish(db, n, Facts("")) == count // 2
        assert publish(db, n, Facts("")) == 0
    assert db.execute("select count(*) from mail where chat%2=0").fetchone()[0] == 0
    elapsed = time.perf_counter() - start
    sink = Sink()
    # Advance simulated seconds instead of waiting for the per-chat limiter.
    with patch("time.time", side_effect=iter(range(1700000000, 1800000000))):
        while await drain(db, sink):
            pass
    assert len(sink.seen) == count * 5
    assert db.execute("select count(*) from mail where sent is null").fetchone()[0] == 0
    print(count, len(sink.seen), round(elapsed, 3), round(time.perf_counter() - start, 3))
    db.close()


if __name__ == "__main__":
    for count in (100, 1000, 10000):
        asyncio.run(run(count))
