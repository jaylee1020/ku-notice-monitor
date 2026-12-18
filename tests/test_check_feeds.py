"""scripts/check_feeds.py 오프라인 단위 테스트."""

import asyncio
import importlib.util
from pathlib import Path
from unittest.mock import patch

import pytest

from ku_notice_monitor.net import (
    DownloadError,
    HostRateLimiter,
    RobotsChecker,
    RobotsDisallowedError,
    UnsafeUrlError,
)

_SCRIPT_PATH = Path(__file__).resolve().parent.parent / "scripts" / "check_feeds.py"
_SPEC = importlib.util.spec_from_file_location("check_feeds", _SCRIPT_PATH)
assert _SPEC is not None and _SPEC.loader is not None
check_feeds = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(check_feeds)

_RSS_OK = """<?xml version="1.0" encoding="UTF-8"?>
<rss version="2.0">
  <channel>
    <title>KU Notice</title>
    <item>
      <title>2026-2학기 학사공지</title>
      <link>/bbs/konkuk/234/1166860/artclView.do</link>
      <pubDate>2026-09-01 10:00:00.0</pubDate>
      <description>학사 일정 안내입니다.</description>
    </item>
  </channel>
</rss>""".encode()

_RSS_EMPTY = b"""<?xml version="1.0" encoding="UTF-8"?>
<rss version="2.0"><channel><title>Empty</title></channel></rss>"""

_DETAIL_OK = """<html><body>
<div class="hwp_editor_board_content"><p>상세 본문 내용입니다.</p></div>
<div class="attachments"><a href="/bbs/konkuk/234/1/download.do">안내.pdf</a></div>
</body></html>""".encode()


def _zero_limiter() -> HostRateLimiter:
    async def noop_sleep(_seconds: float) -> None:
        return None

    return HostRateLimiter(max_concurrent_per_host=2, min_interval_seconds=0.0, sleep=noop_sleep)


def test_parse_scan_range_valid_and_guarded():
    assert check_feeds.parse_scan_range("234") == (234, 234)
    assert check_feeds.parse_scan_range("230-260") == (230, 260)

    with pytest.raises(ValueError):
        check_feeds.parse_scan_range("260-230")
    with pytest.raises(ValueError):
        check_feeds.parse_scan_range("-1-5")
    with pytest.raises(ValueError, match="최대"):
        check_feeds.parse_scan_range("1-200")


def test_probe_async_reports_valid_feed_and_article_detail():
    async def fake_download(_session, url, **kwargs):
        meta = kwargs.get("response_meta")
        if meta is not None:
            meta["status"] = 200
        if "rssList.do" in url:
            return _RSS_OK
        return _DETAIL_OK

    with patch.object(check_feeds, "download_bytes", side_effect=fake_download):
        result = asyncio.run(
            check_feeds.probe_async(
                None,
                "https://www.konkuk.ac.kr/bbs/konkuk/234/rssList.do",
                ssl_context=None,
                allowed_hosts={"konkuk.ac.kr"},
                rate_limiter=_zero_limiter(),
                robots_checker=RobotsChecker(),
            )
        )

    assert "HTTP 200, 채널 'KU Notice', 글 1건" in result
    assert "상세: 본문" in result
    assert "안내.pdf" in result


def test_probe_async_reports_empty_non_rss_robots_unsafe_and_http_errors():
    async def run_case(side_effect):
        with patch.object(check_feeds, "download_bytes", side_effect=side_effect):
            return await check_feeds.probe_async(
                None,
                "https://www.konkuk.ac.kr/bbs/konkuk/234/rssList.do",
                ssl_context=None,
                allowed_hosts={"konkuk.ac.kr"},
                rate_limiter=_zero_limiter(),
                robots_checker=RobotsChecker(),
                check_article=False,
            )

    async def ret_empty(*_args, **_kwargs):
        return _RSS_EMPTY

    async def ret_html(*_args, **_kwargs):
        return b"<html>maintenance</html>"

    async def ret_bozo(*_args, **_kwargs):
        return b"<rss><channel><item><title>broken"

    async def raise_robots(*_args, **_kwargs):
        raise RobotsDisallowedError("https://www.konkuk.ac.kr/bbs/konkuk/234/rssList.do")

    async def raise_unsafe(*_args, **_kwargs):
        raise UnsafeUrlError("허용되지 않은 호스트")

    async def raise_404(*_args, **_kwargs):
        raise DownloadError("HTTP 404 응답", status=404)

    assert "(빈 피드)" in asyncio.run(run_case(ret_empty))
    assert "RSS 아님" in asyncio.run(run_case(ret_html))
    assert "RSS XML 파싱 실패" in asyncio.run(run_case(ret_bozo))
    assert asyncio.run(run_case(raise_robots)) == "robots.txt 차단"
    assert "안전하지 않은 URL" in asyncio.run(run_case(raise_unsafe))
    assert asyncio.run(run_case(raise_404)) == "HTTP 404"


def test_run_checks_executes_configured_candidate_and_scan_offline():
    config = {
        "feeds": {
            "학사": {"id": 234, "enabled": True},
            "비활성": {"id": 236, "enabled": False},
        },
        "settings": {
            "ssl_verify": True,
            "base_url": "https://www.konkuk.ac.kr",
            "rss_url_template": "https://www.konkuk.ac.kr/bbs/konkuk/{board_id}/rssList.do",
            "allowed_download_hosts": ["konkuk.ac.kr"],
        },
    }

    async def fake_download(_session, url, **kwargs):
        meta = kwargs.get("response_meta")
        if meta is not None:
            meta["status"] = 200
        if "234" in url:
            return _RSS_OK
        if "artclView" in url:
            return _DETAIL_OK
        return _RSS_EMPTY

    with (
        patch.object(check_feeds, "ssl_context_from_config", return_value=None),
        patch.object(check_feeds, "download_bytes", side_effect=fake_download),
    ):
        lines = asyncio.run(
            check_feeds.run_checks(
                config,
                urls=["https://cse.konkuk.ac.kr/bbs/cse/775/rssList.do"],
                scan_konkuk="234-235",
                rate_limiter=_zero_limiter(),
                robots_checker=RobotsChecker(),
            )
        )

    joined = "\n".join(lines)
    assert "== 설정된 피드 ==" in joined
    assert "[학사]" in joined
    assert "[비활성 (비활성)]" in joined
    assert "== 후보 URL ==" in joined
    assert "== www.konkuk.ac.kr 게시판 234~235 ==" in joined
    assert "[234] HTTP 200, 채널 'KU Notice', 글 1건" in joined
