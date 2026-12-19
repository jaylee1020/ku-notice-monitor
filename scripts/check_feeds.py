import asyncio

import aiohttp

from ku_notice_monitor.crawl import Reader, catalog, listing, parse


async def check():
    failed = 0
    async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=20)) as http:
        reader = Reader(http)
        for board in catalog():
            try:
                data, _, _ = await reader.fetch(listing(board), {})
                print(board["name"], len(parse(board, data or b"")))
            except (aiohttp.ClientError, OSError, ValueError):
                failed += 1
                print(board["name"], "확인 필요")
    return int(bool(failed))


if __name__ == "__main__":
    raise SystemExit(asyncio.run(check()))
