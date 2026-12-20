import argparse
import asyncio
import json
import re
import ssl
import sys
from urllib.parse import urlsplit

import aiohttp
import certifi

from ku_notice_monitor.crawl import Reader, catalog, listing, parse

_RANGE_RE = re.compile(r"^(\d+)-(\d+)$")
_BBS_ID_RE = re.compile(r"/bbs/[\w-]+/(\d+)/")


def parse_scan_range(spec: str) -> range:
    match = _RANGE_RE.fullmatch(spec.strip())
    if not match:
        raise ValueError(f"잘못된 범위 형식: {spec!r} (예: 230-260)")
    start, end = int(match[1]), int(match[2])
    if start > end:
        raise ValueError(f"시작 ID가 끝 ID보다 큽니다: {spec!r}")
    return range(start, end + 1)


def _board_for_konkuk_id(board_id: int) -> dict:
    return {
        "id": board_id,
        "name": f"konkuk/{board_id}",
        "college": "대학 공통",
        "parser": "k2web_rss",
        "rss_url": f"https://www.konkuk.ac.kr/bbs/konkuk/{board_id}/rssList.do",
    }


def _board_for_url(url: str) -> dict:
    found = _BBS_ID_RE.search(urlsplit(url).path)
    board_id = int(found[1]) if found else 0
    return {
        "id": board_id,
        "name": url,
        "college": "대학 공통",
        "parser": "k2web_rss",
        "rss_url": url,
    }


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="건국대학교 공지 피드/목록 점검 도구")
    parser.add_argument(
        "--board",
        action="append",
        type=int,
        default=[],
        metavar="ID",
        help="점검할 게시판 ID (여러 번 지정 가능)",
    )
    parser.add_argument(
        "--scan-konkuk",
        metavar="START-END",
        help="www.konkuk.ac.kr 게시판 RSS ID 범위 스캔 (예: 230-260)",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="결과를 JSON 형식으로 출력",
    )
    parser.add_argument(
        "urls",
        nargs="*",
        help="추가로 점검할 RSS URL 목록",
    )
    return parser


def resolve_targets(args: argparse.Namespace, boards: list[dict] | None = None) -> list[dict]:
    available = catalog() if boards is None else boards
    if not args.board and not args.scan_konkuk and not args.urls:
        return list(available)

    by_id = {int(b["id"]): b for b in available}
    targets: list[dict] = []
    for board_id in args.board:
        if board_id not in by_id:
            raise ValueError(f"알 수 없는 게시판 ID: {board_id}")
        targets.append(by_id[board_id])
    if args.scan_konkuk:
        for board_id in parse_scan_range(args.scan_konkuk):
            targets.append(_board_for_konkuk_id(board_id))
    for url in args.urls:
        targets.append(_board_for_url(url))
    return targets


async def check_targets(targets: list[dict], reader: Reader) -> list[dict]:
    results: list[dict] = []
    for board in targets:
        url = listing(board)
        parser_name = board.get("parser", "")
        try:
            data, _, _ = await reader.fetch(url, {})
            items = parse(board, data or b"")
            results.append(
                {
                    "id": board["id"],
                    "name": board["name"],
                    "parser": parser_name,
                    "url": url,
                    "ok": True,
                    "count": len(items),
                    "error": "",
                }
            )
        except (aiohttp.ClientError, OSError, ValueError, PermissionError, TimeoutError) as exc:
            reason = str(exc).strip() or type(exc).__name__
            results.append(
                {
                    "id": board["id"],
                    "name": board["name"],
                    "parser": parser_name,
                    "url": url,
                    "ok": False,
                    "count": 0,
                    "error": reason,
                }
            )
    return results


def format_report(results: list[dict], *, as_json: bool = False) -> str:
    ok_count = sum(1 for r in results if r["ok"])
    failed_count = len(results) - ok_count
    if as_json:
        return json.dumps(
            {"ok": ok_count, "failed": failed_count, "total": len(results), "results": results},
            ensure_ascii=False,
            indent=2,
        )
    lines: list[str] = []
    for r in results:
        if r["ok"]:
            lines.append(f"OK   {r['name']} [{r['parser']}] {r['count']}건")
        else:
            lines.append(f"FAIL {r['name']} [{r['parser']}] {r['error']}")
    lines.append(f"요약: 성공 {ok_count} / 실패 {failed_count} (전체 {len(results)})")
    return "\n".join(lines)


async def check(
    targets: list[dict] | None = None,
    *,
    reader: Reader | None = None,
    as_json: bool = False,
) -> int:
    selected = catalog() if targets is None else targets
    if reader is not None:
        results = await check_targets(selected, reader)
    else:
        async with aiohttp.ClientSession(
            timeout=aiohttp.ClientTimeout(total=20),
            connector=aiohttp.TCPConnector(ssl=ssl.create_default_context(cafile=certifi.where())),
        ) as http:
            results = await check_targets(selected, Reader(http))
    print(format_report(results, as_json=as_json))
    return int(any(not r["ok"] for r in results))


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        targets = resolve_targets(args)
    except ValueError as exc:
        print(str(exc), file=sys.stderr)
        return 1
    return asyncio.run(check(targets, as_json=args.json))


if __name__ == "__main__":
    raise SystemExit(main())
