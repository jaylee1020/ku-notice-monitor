"""RSS 피드 점검 도구.

설정된 피드와 인자로 받은 후보 URL을 내려받아 상태 코드, 채널 제목, 글 수,
최신 글을 출력한다. 게시판 ID가 바뀌었거나 새 게시판을 추가하기 전에 확인하는 용도다.
최신 글의 상세 페이지도 모니터와 같은 방식으로 읽어 본문·첨부를 찾는지 보여 준다.
모든 요청은 net.py의 SSRF 검증, robots.txt 확인, 호스트별 속도 제한을 따른다.

    uv run --no-sync python scripts/check_feeds.py [URL ...]
    uv run --no-sync python scripts/check_feeds.py --scan-konkuk 230-260
"""

from __future__ import annotations

import argparse
import asyncio
import ssl
import sys
import urllib.parse
from pathlib import Path
from typing import Any

import aiohttp
import feedparser
import yaml
from bs4 import BeautifulSoup

from ku_notice_monitor.config import _resolve_boards_into_config
from ku_notice_monitor.constants import (
    ARTICLE_BODY_TIMEOUT,
    EMPTY_FEED_SENTINEL,
    FEED_FETCH_TIMEOUT,
    MAX_ARTICLE_HTML_SIZE,
    MAX_FEED_SIZE,
)
from ku_notice_monitor.feeds import (
    FeedParseError,
    base_url_of,
    page_structure_hint,
    parse_article_page,
    parse_html_board_list,
    resolve_board_url,
)
from ku_notice_monitor.net import (
    DEFAULT_HEADERS,
    DEFAULT_RETRY_ATTEMPTS,
    DownloadError,
    HostRateLimiter,
    RobotsChecker,
    RobotsDisallowedError,
    UnsafeUrlError,
    allowed_hosts_from_config,
    describe_network_error,
    download_bytes,
    ssl_context_from_config,
)

ROOT = Path(__file__).resolve().parent.parent
MAX_SCAN_RANGE = 50


def _load_raw_config() -> dict[str, Any]:
    raw = yaml.safe_load((ROOT / "config.yaml").read_text(encoding="utf-8")) or {}
    return _resolve_boards_into_config(raw, base_dir=ROOT)


def configured_feeds(config: dict[str, Any]) -> list[tuple[str, str, bool]]:
    result: list[tuple[str, str, bool]] = []
    for name, feed in config["feeds"].items():
        try:
            _, url = resolve_board_url(feed, config)
        except FeedParseError:
            url = str(feed.get("list_url") or feed.get("rss_url") or "")
        result.append((name, url, bool(feed.get("enabled", True))))
    return result


def parse_scan_range(spec: str) -> tuple[int, int]:
    """'START-END' 또는 'ID' 문자열을 검증해 (start, end)로 반환한다."""
    start_raw, sep, end_raw = spec.partition("-")
    start = int(start_raw)
    end = int(end_raw) if sep and end_raw else start
    if start < 0 or end < start:
        raise ValueError(f"유효하지 않은 게시판 ID 범위입니다: {spec}")
    if end - start + 1 > MAX_SCAN_RANGE:
        raise ValueError(
            f"서버 부담 방지를 위해 한 번에 최대 {MAX_SCAN_RANGE}개 ID만 스캔할 수 있습니다: {spec}"
        )
    return start, end


async def fetch_async(
    session: aiohttp.ClientSession,
    url: str,
    *,
    ssl_context: ssl.SSLContext,
    allowed_hosts: set[str],
    rate_limiter: HostRateLimiter,
    robots_checker: RobotsChecker,
    timeout: int = FEED_FETCH_TIMEOUT,
    max_size: int = MAX_FEED_SIZE,
    max_retries: int = DEFAULT_RETRY_ATTEMPTS,
) -> tuple[int, bytes]:
    """net.py의 SSRF·robots.txt·속도 제한·재시도를 적용해 단일 URL을 내려받는다."""
    meta: dict[str, Any] = {}
    body = await download_bytes(
        session,
        url,
        ssl_context=ssl_context,
        timeout=timeout,
        allowed_hosts=allowed_hosts,
        max_size=max_size,
        raise_on_error=True,
        response_meta=meta,
        rate_limiter=rate_limiter,
        robots_checker=robots_checker,
        max_retries=max_retries,
    )
    if body is None:
        raise DownloadError("응답 본문이 비어 있습니다")
    status = int(meta.get("status") or 200)
    return status, body


async def probe_article_async(
    session: aiohttp.ClientSession,
    link: str,
    rss_summary: str,
    *,
    ssl_context: ssl.SSLContext,
    allowed_hosts: set[str],
    rate_limiter: HostRateLimiter,
    robots_checker: RobotsChecker,
) -> str:
    """상세 페이지에서 모니터가 본문·첨부를 찾는지 확인한다."""
    try:
        _, body = await fetch_async(
            session,
            link,
            ssl_context=ssl_context,
            allowed_hosts=allowed_hosts,
            rate_limiter=rate_limiter,
            robots_checker=robots_checker,
            timeout=ARTICLE_BODY_TIMEOUT,
            max_size=MAX_ARTICLE_HTML_SIZE,
        )
    except RobotsDisallowedError:
        return "상세: robots.txt 차단"
    except UnsafeUrlError as exc:
        return f"상세: 안전하지 않은 URL ({exc})"
    except DownloadError as exc:
        if exc.status is not None:
            return f"상세 페이지 HTTP {exc.status}"
        return f"상세 페이지 실패: {exc}"
    except Exception as exc:  # noqa: BLE001 - 점검 도구는 모든 실패를 보고한다.
        return f"상세 페이지 실패: {describe_network_error(exc)}"

    html = body.decode("utf-8", errors="replace")
    page = parse_article_page(
        html,
        base_url=base_url_of(link),
        allowed_hosts=allowed_hosts,
        rss_summary=rss_summary,
    )
    if page is None:
        return f"상세: 본문·첨부를 찾지 못함 ({page_structure_hint(BeautifulSoup(html, 'lxml'))})"
    files = ", ".join(att.filename for att in page.attachments[:3])
    return (
        f"상세: 본문 {len(page.body)}자(영역 {page.body_source}), "
        f"이미지 {len(page.images)}개, 첨부 {len(page.attachments)}개"
        + (f" [{files}]" if files else "")
    )


async def probe_async(
    session: aiohttp.ClientSession,
    url: str,
    *,
    ssl_context: ssl.SSLContext,
    allowed_hosts: set[str],
    rate_limiter: HostRateLimiter,
    robots_checker: RobotsChecker,
    check_article: bool = True,
    source_type: str = "rss",
    parser: str | None = None,
) -> str:
    try:
        status, body = await fetch_async(
            session,
            url,
            ssl_context=ssl_context,
            allowed_hosts=allowed_hosts,
            rate_limiter=rate_limiter,
            robots_checker=robots_checker,
        )
    except RobotsDisallowedError:
        return "robots.txt 차단"
    except UnsafeUrlError as exc:
        return f"안전하지 않은 URL: {exc}"
    except DownloadError as exc:
        if exc.status is not None:
            return f"HTTP {exc.status}"
        return f"실패: {exc}"
    except Exception as exc:  # noqa: BLE001 - 점검 도구는 모든 실패를 보고한다.
        return f"실패: {describe_network_error(exc)}"

    if source_type == "html":
        html = body.decode("utf-8", errors="replace")
        parser_name = parser or "k2web_list"
        try:
            articles = parse_html_board_list(
                html,
                parser=parser_name,
                board_name="probe",
                board_id=0,
                base_url=base_url_of(url),
                list_url=url,
            )
        except FeedParseError as exc:
            return f"HTTP {status}, HTML 파싱 실패 ({exc})"
        empty_note = " (빈 게시판)" if not articles else ""
        lines = [f"HTTP {status}, HTML({parser_name}), 글 {len(articles)}건{empty_note}"]
        for article in articles[:3]:
            lines.append(f"    - {article.pub_date[:10]} {article.title[:70]}")
            lines.append(f"      {article.link}")
        if check_article and articles:
            lines.append(
                "    "
                + await probe_article_async(
                    session,
                    articles[0].link,
                    "",
                    ssl_context=ssl_context,
                    allowed_hosts=allowed_hosts,
                    rate_limiter=rate_limiter,
                    robots_checker=robots_checker,
                )
            )
        return "\n".join(lines)

    if b"<rss" not in body.lower():
        return f"HTTP {status}, RSS 아님 ({len(body)} bytes)"
    feed = feedparser.parse(body)
    bozo = bool(getattr(feed, "bozo", False))
    entries = [e for e in feed.entries if EMPTY_FEED_SENTINEL not in e.get("title", "").lower()]
    if bozo and (
        not entries or all(not str(e.get("title", "")).strip() and not str(e.get("link", "")).strip() for e in entries)
    ):
        return f"HTTP {status}, RSS XML 파싱 실패 ({getattr(feed, 'bozo_exception', 'bozo')})"
    title = feed.feed.get("title", "(제목 없음)")
    empty_note = " (빈 피드)" if not entries else ""
    lines = [f"HTTP {status}, 채널 '{title}', 글 {len(entries)}건{empty_note}"]
    for entry in entries[:3]:
        date = entry.get("pubdate") or entry.get("published") or ""
        lines.append(f"    - {date[:10]} {entry.get('title', '').strip()[:70]}")
        lines.append(f"      {entry.get('link', '')}")
    if check_article and entries:
        latest = entries[0]
        link = urllib.parse.urljoin(url, latest.get("link", ""))
        summary = BeautifulSoup(latest.get("description", ""), "lxml").get_text(" ", strip=True)
        lines.append(
            "    "
            + await probe_article_async(
                session,
                link,
                summary,
                ssl_context=ssl_context,
                allowed_hosts=allowed_hosts,
                rate_limiter=rate_limiter,
                robots_checker=robots_checker,
            )
        )
    return "\n".join(lines)


async def run_checks(
    config: dict[str, Any],
    *,
    urls: list[str] | None = None,
    scan_konkuk: str | None = None,
    rate_limiter: HostRateLimiter | None = None,
    robots_checker: RobotsChecker | None = None,
) -> list[str]:
    """설정된 피드·후보 URL·스캔 범위를 순차/예의 있게 점검하고 출력 줄 목록을 반환한다."""
    allowed_hosts = allowed_hosts_from_config(config)
    ssl_context = ssl_context_from_config(config)
    rss_template = config["settings"]["rss_url_template"]
    limiter = rate_limiter or HostRateLimiter()
    robots = robots_checker or RobotsChecker()
    output: list[str] = []

    async with aiohttp.ClientSession(headers=DEFAULT_HEADERS) as session:
        output.append("== 설정된 피드 ==")
        for name, url, enabled in configured_feeds(config):
            feed = config["feeds"][name]
            reason = feed.get("disabled_reason")
            state = "" if enabled else (f" (비활성: {reason})" if reason else " (비활성)")
            result = await probe_async(
                session,
                url,
                ssl_context=ssl_context,
                allowed_hosts=allowed_hosts,
                rate_limiter=limiter,
                robots_checker=robots,
                source_type=str(feed.get("source_type") or "rss"),
                parser=feed.get("parser"),
            )
            output.append(f"[{name}{state}] {url}\n  {result}")

        if urls:
            output.append("\n== 후보 URL ==")
            for url in urls:
                result = await probe_async(
                    session,
                    url,
                    ssl_context=ssl_context,
                    allowed_hosts=allowed_hosts,
                    rate_limiter=limiter,
                    robots_checker=robots,
                )
                output.append(f"{url}\n  {result}")

        if scan_konkuk:
            start, end = parse_scan_range(scan_konkuk)
            output.append(f"\n== www.konkuk.ac.kr 게시판 {start}~{end} ==")
            for board_id in range(start, end + 1):
                result = await probe_async(
                    session,
                    rss_template.format(board_id=board_id),
                    ssl_context=ssl_context,
                    allowed_hosts=allowed_hosts,
                    rate_limiter=limiter,
                    robots_checker=robots,
                    check_article=False,
                )
                if result.startswith("HTTP 200, 채널"):
                    output.append(f"[{board_id}] {result}")

    return output


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("urls", nargs="*", help="추가로 확인할 RSS URL")
    parser.add_argument(
        "--scan-konkuk",
        metavar="START-END",
        help=f"www.konkuk.ac.kr 게시판 ID 범위를 훑어 RSS가 있는 게시판을 찾는다 (최대 {MAX_SCAN_RANGE}개)",
    )
    args = parser.parse_args(argv)

    config = _load_raw_config()
    try:
        lines = asyncio.run(
            run_checks(
                config,
                urls=args.urls,
                scan_konkuk=args.scan_konkuk,
            )
        )
    except ValueError as exc:
        print(f"오류: {exc}", file=sys.stderr)
        return 2
    for line in lines:
        print(line)
    return 0


if __name__ == "__main__":
    sys.exit(main())
