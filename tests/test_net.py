"""외부 다운로드의 SSRF·크기 제한·예의 있는 수집(UA·속도제한·robots·캐시·재시도) 테스트."""

import asyncio
import socket
from unittest.mock import AsyncMock, patch

import pytest

from ku_notice_monitor.net import (
    BOT_NAME,
    BOT_REPOSITORY_URL,
    DEFAULT_HEADERS,
    DEFAULT_USER_AGENT,
    DownloadError,
    FileContentCache,
    HostRateLimiter,
    MemoryContentCache,
    RobotsChecker,
    RobotsDisallowedError,
    UnsafeUrlError,
    allowed_hosts_from_config,
    compute_backoff_delay,
    describe_network_error,
    download_attachment,
    download_bytes,
    is_allowed_hostname,
    is_retryable_http_error,
    sha256_hex,
    validate_url_target,
)


class _FakeContent:
    def __init__(self, chunks):
        self._chunks = chunks

    async def iter_chunked(self, _size):
        for chunk in self._chunks:
            yield chunk


class _FakeResponse:
    def __init__(self, *, status=200, headers=None, chunks=None):
        self.status = status
        self.headers = headers or {}
        self.content = _FakeContent(chunks or [])

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_args):
        return False


class _FakeSession:
    def __init__(self, responses):
        self._responses = iter(responses)
        self.calls: list[tuple[str, dict]] = []

    def get(self, url, **kwargs):
        self.calls.append((url, kwargs))
        item = next(self._responses)
        if isinstance(item, BaseException):
            raise item
        return item


class _RoutingSession:
    """URL별 핸들러를 호출하는 오프라인 테스트 세션."""

    def __init__(self, handler):
        self._handler = handler
        self.calls: list[tuple[str, dict]] = []

    def get(self, url, **kwargs):
        self.calls.append((url, kwargs))
        result = self._handler(url, kwargs)
        if isinstance(result, BaseException):
            raise result
        return result


# ---------------------------------------------------------------------------
# User-Agent
# ---------------------------------------------------------------------------


def test_user_agent_identifies_bot_and_repo_without_personal_contact():
    assert BOT_NAME in DEFAULT_USER_AGENT
    assert BOT_REPOSITORY_URL in DEFAULT_USER_AGENT
    assert DEFAULT_HEADERS["User-Agent"] == DEFAULT_USER_AGENT
    assert "Mozilla" not in DEFAULT_USER_AGENT
    assert "@" not in DEFAULT_USER_AGENT


# ---------------------------------------------------------------------------
# SSRF 방어 (호스트 화이트리스트·공인 IP·리디렉션·크기 제한)
# ---------------------------------------------------------------------------


def test_allowed_hostname_accepts_subdomain_only():
    allowed = {"konkuk.ac.kr"}
    assert is_allowed_hostname("konkuk.ac.kr", allowed) is True
    assert is_allowed_hostname("www.konkuk.ac.kr", allowed) is True
    assert is_allowed_hostname("WWW.KONKUK.AC.KR.", allowed) is True
    assert is_allowed_hostname("konkuk.ac.kr.evil.example", allowed) is False
    assert is_allowed_hostname("notkonkuk.ac.kr", allowed) is False


def test_allowed_hosts_include_configured_and_feed_hosts():
    config = {
        "settings": {
            "base_url": "https://www.konkuk.ac.kr",
            "allowed_download_hosts": ["konkuk.ac.kr"],
        },
        "feeds": {"취업": {"rss_url": "https://kuinc.konkuk.ac.kr/rss"}},
    }
    assert allowed_hosts_from_config(config) == {
        "konkuk.ac.kr",
        "www.konkuk.ac.kr",
        "kuinc.konkuk.ac.kr",
    }


@pytest.mark.parametrize(
    "url",
    [
        "http://www.konkuk.ac.kr/file.pdf",
        "ftp://www.konkuk.ac.kr/file.pdf",
        "https://user:pass@www.konkuk.ac.kr/file.pdf",
        "https://evil.example/file.pdf",
        "https://konkuk.ac.kr.evil.example/file.pdf",
        "https://127.0.0.1/file.pdf",
        "https://10.0.0.1/file.pdf",
        "https://172.16.0.1/file.pdf",
        "https://192.168.1.1/file.pdf",
        "https://169.254.169.254/latest/meta-data",
        "https://[::1]/file.pdf",
        "https://[::ffff:127.0.0.1]/file.pdf",
    ],
)
def test_validate_url_rejects_unsafe_targets(url):
    allowed = {
        "konkuk.ac.kr",
        "127.0.0.1",
        "10.0.0.1",
        "172.16.0.1",
        "192.168.1.1",
        "169.254.169.254",
        "::1",
        "::ffff:127.0.0.1",
    }
    with pytest.raises(UnsafeUrlError):
        asyncio.run(validate_url_target(url, allowed))


def test_validate_url_checks_dns_public_ip_and_rejects_private_dns_answer():
    async def run_cases():
        loop = asyncio.get_running_loop()

        async def fake_public_dns(*_args, **_kwargs):
            return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("203.252.168.10", 443))]

        with patch.object(loop, "getaddrinfo", side_effect=fake_public_dns):
            ok = await validate_url_target("https://www.konkuk.ac.kr/rss", {"konkuk.ac.kr"})
            assert ok == "https://www.konkuk.ac.kr/rss"

        async def fake_mixed_private_dns(*_args, **_kwargs):
            return [
                (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("203.252.168.10", 443)),
                (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("127.0.0.1", 443)),
            ]

        with patch.object(loop, "getaddrinfo", side_effect=fake_mixed_private_dns):
            with pytest.raises(UnsafeUrlError):
                await validate_url_target("https://www.konkuk.ac.kr/rss", {"konkuk.ac.kr"})

        async def fake_dns_error(*_args, **_kwargs):
            raise socket.gaierror("dns fail")

        with patch.object(loop, "getaddrinfo", side_effect=fake_dns_error):
            with pytest.raises(UnsafeUrlError):
                await validate_url_target("https://www.konkuk.ac.kr/rss", {"konkuk.ac.kr"})

        async def fake_empty_dns(*_args, **_kwargs):
            return []

        with patch.object(loop, "getaddrinfo", side_effect=fake_empty_dns):
            with pytest.raises(UnsafeUrlError):
                await validate_url_target("https://www.konkuk.ac.kr/rss", {"konkuk.ac.kr"})

    asyncio.run(run_cases())


def test_download_redirect_validates_every_hop_and_blocks_ssrf():
    # 허용된 호스트로의 리디렉션은 따라가고, 외부 호스트로의 리디렉션은 차단한다.
    async def fake_validate(url, allowed_hosts):
        if "evil.example" in url or url.startswith("http://"):
            raise UnsafeUrlError("허용되지 않은 다운로드 호스트")
        return url

    ok_session = _FakeSession(
        [
            _FakeResponse(status=302, headers={"Location": "/final.xml"}),
            _FakeResponse(status=200, chunks=[b"<rss/>"]),
        ]
    )
    with patch("ku_notice_monitor.net.validate_url_target", side_effect=fake_validate):
        data = asyncio.run(
            download_bytes(
                ok_session,
                "https://www.konkuk.ac.kr/start",
                ssl_context=None,
                timeout=10,
                allowed_hosts={"konkuk.ac.kr"},
                max_size=1024,
            )
        )
    assert data == b"<rss/>"
    assert [url for url, _ in ok_session.calls] == [
        "https://www.konkuk.ac.kr/start",
        "https://www.konkuk.ac.kr/final.xml",
    ]

    evil_session = _FakeSession(
        [
            _FakeResponse(status=302, headers={"Location": "https://evil.example/secret"}),
        ]
    )
    with patch("ku_notice_monitor.net.validate_url_target", side_effect=fake_validate):
        with pytest.raises(UnsafeUrlError):
            asyncio.run(
                download_bytes(
                    evil_session,
                    "https://www.konkuk.ac.kr/start",
                    ssl_context=None,
                    timeout=10,
                    allowed_hosts={"konkuk.ac.kr"},
                    max_size=1024,
                    raise_on_error=True,
                )
            )
    assert len(evil_session.calls) == 1

    # 리디렉션 횟수 초과 차단
    loop_session = _FakeSession(
        [_FakeResponse(status=302, headers={"Location": f"/hop{i}"}) for i in range(5)]
    )
    with patch("ku_notice_monitor.net.validate_url_target", new_callable=AsyncMock):
        with pytest.raises(DownloadError, match="리디렉션"):
            asyncio.run(
                download_bytes(
                    loop_session,
                    "https://www.konkuk.ac.kr/start",
                    ssl_context=None,
                    timeout=10,
                    allowed_hosts={"konkuk.ac.kr"},
                    max_size=1024,
                    raise_on_error=True,
                )
            )


def test_download_stream_stops_at_size_limit():
    session = _FakeSession(
        [
            _FakeResponse(
                headers={"Content-Type": "image/png"},
                chunks=[b"123456", b"789012"],
            )
        ]
    )
    with patch("ku_notice_monitor.net.validate_url_target", new_callable=AsyncMock):
        result = asyncio.run(
            download_bytes(
                session,
                "https://www.konkuk.ac.kr/image.png",
                ssl_context=None,
                timeout=10,
                allowed_hosts={"konkuk.ac.kr"},
                max_size=10,
                expected_content_prefix="image/",
            )
        )
    assert result is None


def test_download_rejects_declared_content_length_and_wrong_content_type():
    oversized = _FakeSession(
        [_FakeResponse(headers={"Content-Type": "image/png", "Content-Length": "999"}, chunks=[b"x"])]
    )
    with patch("ku_notice_monitor.net.validate_url_target", new_callable=AsyncMock):
        with pytest.raises(DownloadError, match="크기 초과"):
            asyncio.run(
                download_bytes(
                    oversized,
                    "https://www.konkuk.ac.kr/image.png",
                    ssl_context=None,
                    timeout=10,
                    allowed_hosts={"konkuk.ac.kr"},
                    max_size=10,
                    expected_content_prefix="image/",
                    raise_on_error=True,
                )
            )

    wrong_type = _FakeSession([_FakeResponse(headers={"Content-Type": "text/html"}, chunks=[b"hi"])])
    with patch("ku_notice_monitor.net.validate_url_target", new_callable=AsyncMock):
        with pytest.raises(DownloadError, match="Content-Type"):
            asyncio.run(
                download_bytes(
                    wrong_type,
                    "https://www.konkuk.ac.kr/image.png",
                    ssl_context=None,
                    timeout=10,
                    allowed_hosts={"konkuk.ac.kr"},
                    max_size=10,
                    expected_content_prefix="image/",
                    raise_on_error=True,
                )
            )


def test_download_accepts_bounded_content():
    session = _FakeSession(
        [
            _FakeResponse(
                headers={"Content-Type": "image/png", "Content-Length": "6"},
                chunks=[b"123", b"456"],
            )
        ]
    )
    with patch("ku_notice_monitor.net.validate_url_target", new_callable=AsyncMock):
        result = asyncio.run(
            download_bytes(
                session,
                "https://www.konkuk.ac.kr/image.png",
                ssl_context=None,
                timeout=10,
                allowed_hosts={"konkuk.ac.kr"},
                max_size=10,
                expected_content_prefix="image/",
            )
        )
    assert result == b"123456"


def _download_raising(session):
    with patch("ku_notice_monitor.net.validate_url_target", new_callable=AsyncMock):
        return asyncio.run(
            download_bytes(
                session,
                "https://www.konkuk.ac.kr/rss",
                ssl_context=None,
                timeout=10,
                allowed_hosts={"konkuk.ac.kr"},
                max_size=10,
                raise_on_error=True,
            )
        )


def test_download_raise_on_error_keeps_http_status():
    with pytest.raises(DownloadError) as info:
        _download_raising(_FakeSession([_FakeResponse(status=503)]))
    assert info.value.status == 503
    assert str(info.value) == "HTTP 503 응답"


def test_download_raise_on_error_propagates_timeout():
    class _TimeoutSession:
        def get(self, *_args, **_kwargs):
            raise TimeoutError

    with pytest.raises(TimeoutError) as info:
        _download_raising(_TimeoutSession())
    assert describe_network_error(info.value) == "응답 시간 초과"


# ---------------------------------------------------------------------------
# 호스트별 동시 요청 제한 + 최소 간격 (HostRateLimiter)
# ---------------------------------------------------------------------------


def test_host_rate_limiter_caps_concurrency_and_enforces_min_interval():
    now = [100.0]
    sleeps: list[float] = []

    async def fake_sleep(seconds: float) -> None:
        sleeps.append(seconds)
        now[0] += seconds

    limiter = HostRateLimiter(
        max_concurrent_per_host=2,
        min_interval_seconds=0.5,
        clock=lambda: now[0],
        sleep=fake_sleep,
    )

    in_flight = 0
    peak_in_flight = 0

    async def worker():
        nonlocal in_flight, peak_in_flight
        async with limiter.acquire("https://www.konkuk.ac.kr/bbs/konkuk/234/rssList.do"):
            in_flight += 1
            peak_in_flight = max(peak_in_flight, in_flight)
            await asyncio.sleep(0)
            in_flight -= 1

    async def run_all():
        await asyncio.gather(*(worker() for _ in range(5)))

    asyncio.run(run_all())
    assert peak_in_flight <= 2
    assert len(sleeps) == 4
    assert all(pytest.approx(0.5) == delay for delay in sleeps)


def test_host_rate_limiter_isolates_different_hosts():
    now = [0.0]
    sleeps: list[float] = []

    async def fake_sleep(seconds: float) -> None:
        sleeps.append(seconds)
        now[0] += seconds

    limiter = HostRateLimiter(
        max_concurrent_per_host=1,
        min_interval_seconds=1.0,
        clock=lambda: now[0],
        sleep=fake_sleep,
    )

    async def run_two_hosts():
        async with limiter.acquire("https://www.konkuk.ac.kr/a"):
            pass
        async with limiter.acquire("https://cse.konkuk.ac.kr/b"):
            pass

    asyncio.run(run_two_hosts())
    assert sleeps == []


def test_host_rate_limiter_rejects_invalid_params():
    with pytest.raises(ValueError):
        HostRateLimiter(max_concurrent_per_host=0)
    with pytest.raises(ValueError):
        HostRateLimiter(min_interval_seconds=-0.1)


# ---------------------------------------------------------------------------
# robots.txt 확인 및 캐시 (RobotsChecker)
# ---------------------------------------------------------------------------


def test_robots_checker_blocks_disallowed_paths_and_caches_per_origin():
    now = [1000.0]
    robots_body = (
        "User-agent: ku-notice-monitor\n"
        "Disallow: /private/\n"
        "Allow: /bbs/\n"
    ).encode("utf-8")

    def handler(url, _kwargs):
        if url.endswith("/robots.txt"):
            return _FakeResponse(status=200, chunks=[robots_body])
        return _FakeResponse(status=200, chunks=[b"ok"])

    session = _RoutingSession(handler)
    checker = RobotsChecker(cache_ttl_seconds=60.0, clock=lambda: now[0])

    async def run_checks():
        with patch("ku_notice_monitor.net.validate_url_target", new_callable=AsyncMock):
            a1 = await checker.is_allowed(
                session,
                "https://www.konkuk.ac.kr/bbs/konkuk/234/rssList.do",
                ssl_context=None,
                allowed_hosts={"konkuk.ac.kr"},
            )
            a2 = await checker.is_allowed(
                session,
                "https://www.konkuk.ac.kr/private/secret",
                ssl_context=None,
                allowed_hosts={"konkuk.ac.kr"},
            )
            # TTL 만료 전에는 캐시 재사용
            a3 = await checker.is_allowed(
                session,
                "https://www.konkuk.ac.kr/bbs/konkuk/235/rssList.do",
                ssl_context=None,
                allowed_hosts={"konkuk.ac.kr"},
            )
            assert (a1, a2, a3) == (True, False, True)
            assert len(session.calls) == 1  # /robots.txt 단 1회 조회

            # TTL 만료 후 재조회
            now[0] += 61.0
            await checker.is_allowed(
                session,
                "https://www.konkuk.ac.kr/bbs/konkuk/234/rssList.do",
                ssl_context=None,
                allowed_hosts={"konkuk.ac.kr"},
            )
            assert len(session.calls) == 2

    asyncio.run(run_checks())


def test_download_bytes_respects_robots_disallow_without_requesting_target():
    robots_body = b"User-agent: *\nDisallow: /blocked/\n"

    def handler(url, _kwargs):
        if url.endswith("/robots.txt"):
            return _FakeResponse(status=200, chunks=[robots_body])
        raise AssertionError(f"차단 경로에 요청이 도달했습니다: {url}")

    session = _RoutingSession(handler)
    checker = RobotsChecker()
    meta: dict = {}

    with patch("ku_notice_monitor.net.validate_url_target", new_callable=AsyncMock):
        res = asyncio.run(
            download_bytes(
                session,
                "https://www.konkuk.ac.kr/blocked/notice",
                ssl_context=None,
                timeout=10,
                allowed_hosts={"konkuk.ac.kr"},
                max_size=1024,
                robots_checker=checker,
                response_meta=meta,
            )
        )
    assert res is None
    assert meta["robots_disallowed"] is True
    assert [url for url, _ in session.calls] == ["https://www.konkuk.ac.kr/robots.txt"]

    with patch("ku_notice_monitor.net.validate_url_target", new_callable=AsyncMock):
        with pytest.raises(RobotsDisallowedError):
            asyncio.run(
                download_bytes(
                    session,
                    "https://www.konkuk.ac.kr/blocked/notice2",
                    ssl_context=None,
                    timeout=10,
                    allowed_hosts={"konkuk.ac.kr"},
                    max_size=1024,
                    robots_checker=checker,
                    raise_on_error=True,
                )
            )
    # 캐시 덕분에 /robots.txt도 추가 요청 없음
    assert len(session.calls) == 1


def test_robots_checker_handles_404_and_5xx_gracefully():
    def handler(url, _kwargs):
        if "kuinc" in url:
            return _FakeResponse(status=404)
        return _FakeResponse(status=503)

    session = _RoutingSession(handler)
    checker = RobotsChecker(allow_on_error=True)

    async def run_cases():
        with patch("ku_notice_monitor.net.validate_url_target", new_callable=AsyncMock):
            assert await checker.is_allowed(
                session,
                "https://kuinc.konkuk.ac.kr/bbs/job/4083/rssList.do",
                ssl_context=None,
                allowed_hosts={"konkuk.ac.kr"},
            ) is True
            assert await checker.is_allowed(
                session,
                "https://cse.konkuk.ac.kr/bbs/cse/775/rssList.do",
                ssl_context=None,
                allowed_hosts={"konkuk.ac.kr"},
            ) is True

    asyncio.run(run_cases())
    assert len(checker.cached_origins) == 2
    checker.clear_cache()
    assert checker.cached_origins == set()


# ---------------------------------------------------------------------------
# 재시도 (5xx·타임아웃만, 4xx 재시도 금지) + 조건부 304
# ---------------------------------------------------------------------------


def test_retry_policy_only_retries_5xx_and_timeouts():
    assert is_retryable_http_error(DownloadError("500", status=500)) is True
    assert is_retryable_http_error(DownloadError("503", status=503)) is True
    assert is_retryable_http_error(TimeoutError()) is True
    assert is_retryable_http_error(asyncio.TimeoutError()) is True

    assert is_retryable_http_error(DownloadError("400", status=400)) is False
    assert is_retryable_http_error(DownloadError("403", status=403)) is False
    assert is_retryable_http_error(DownloadError("404", status=404)) is False
    assert is_retryable_http_error(DownloadError("429", status=429)) is False
    assert is_retryable_http_error(DownloadError("no status", status=None)) is False
    assert is_retryable_http_error(RobotsDisallowedError("https://www.konkuk.ac.kr/x")) is False
    assert is_retryable_http_error(UnsafeUrlError("unsafe")) is False


def test_compute_backoff_delay_exponential_with_jitter_and_cap():
    d1_min = compute_backoff_delay(1, base=1.0, maximum=10.0, rng=lambda: 0.0)
    d1_max = compute_backoff_delay(1, base=1.0, maximum=10.0, rng=lambda: 1.0)
    d2_mid = compute_backoff_delay(2, base=1.0, maximum=10.0, rng=lambda: 0.5)
    d5_cap = compute_backoff_delay(5, base=1.0, maximum=10.0, rng=lambda: 1.0)
    assert d1_min == pytest.approx(0.5)
    assert d1_max == pytest.approx(1.0)
    assert d2_mid == pytest.approx(1.5)
    assert d5_cap == pytest.approx(10.0)


def test_download_bytes_retries_5xx_and_timeout_but_never_4xx():
    delays: list[float] = []

    async def fake_sleep(seconds: float) -> None:
        delays.append(seconds)

    flaky_session = _FakeSession(
        [
            _FakeResponse(status=503),
            TimeoutError("timeout"),
            _FakeResponse(status=200, chunks=[b"recovered"]),
        ]
    )
    with patch("ku_notice_monitor.net.validate_url_target", new_callable=AsyncMock):
        data = asyncio.run(
            download_bytes(
                flaky_session,
                "https://www.konkuk.ac.kr/notice/1",
                ssl_context=None,
                timeout=10,
                allowed_hosts={"konkuk.ac.kr"},
                max_size=1024,
                max_retries=3,
                sleep=fake_sleep,
                rng=lambda: 1.0,
            )
        )
    assert data == b"recovered"
    assert len(flaky_session.calls) == 3
    assert delays == [1.0, 2.0]


@pytest.mark.parametrize("status_4xx", [400, 403, 404, 429])
def test_download_bytes_never_retries_4xx(status_4xx):
    no_retry_delays: list[float] = []

    async def record_sleep(seconds: float) -> None:
        no_retry_delays.append(seconds)

    session_4xx = _FakeSession([_FakeResponse(status=status_4xx)])
    with patch("ku_notice_monitor.net.validate_url_target", new_callable=AsyncMock):
        with pytest.raises(DownloadError) as caught:
            asyncio.run(
                download_bytes(
                    session_4xx,
                    "https://www.konkuk.ac.kr/notice/4xx",
                    ssl_context=None,
                    timeout=10,
                    allowed_hosts={"konkuk.ac.kr"},
                    max_size=1024,
                    max_retries=3,
                    raise_on_error=True,
                    sleep=record_sleep,
                )
            )
    assert caught.value.status == status_4xx
    assert len(session_4xx.calls) == 1
    assert no_retry_delays == []


def test_download_bytes_handles_304_not_modified():
    session = _FakeSession(
        [_FakeResponse(status=304, headers={"ETag": '"v2"', "Last-Modified": "Mon, 01 Jan 2026 00:00:00 GMT"})]
    )
    meta: dict = {}
    with patch("ku_notice_monitor.net.validate_url_target", new_callable=AsyncMock):
        data = asyncio.run(
            download_bytes(
                session,
                "https://www.konkuk.ac.kr/bbs/konkuk/234/rssList.do",
                ssl_context=None,
                timeout=10,
                allowed_hosts={"konkuk.ac.kr"},
                max_size=1024,
                raise_on_error=True,
                headers={"If-None-Match": '"v1"'},
                response_meta=meta,
            )
        )
    assert data is None
    assert meta["not_modified"] is True
    assert meta["status"] == 304
    assert meta["etag"] == '"v2"'
    assert session.calls[0][1]["headers"] == {"If-None-Match": '"v1"'}


# ---------------------------------------------------------------------------
# 해시 기반 콘텐츠 캐시 (MemoryContentCache, FileContentCache, download_attachment)
# ---------------------------------------------------------------------------


def test_content_caches_deduplicate_by_sha256_and_verify_integrity(tmp_path):
    payload = b"same-attachment-bytes"
    digest = sha256_hex(payload)

    mem = MemoryContentCache()
    e1 = mem.put("https://www.konkuk.ac.kr/a.pdf", payload, content_type="application/pdf")
    e2 = mem.put("https://www.konkuk.ac.kr/b.pdf", payload, content_type="application/pdf")
    assert e1.content_hash == digest == e2.content_hash
    assert mem.blob_count == 1
    assert mem.get_by_hash(digest) == payload
    assert mem.get("https://www.konkuk.ac.kr/a.pdf") == e1

    fcache = FileContentCache(tmp_path / "cache")
    fe1 = fcache.put("https://www.konkuk.ac.kr/a.pdf", payload, content_type="application/pdf", etag='"e1"')
    fcache.put("https://www.konkuk.ac.kr/b.pdf", payload, content_type="application/pdf")
    blobs = list((tmp_path / "cache" / "blobs").iterdir())
    assert len(blobs) == 1
    assert fcache.get("https://www.konkuk.ac.kr/a.pdf") == fe1
    assert fcache.get_by_hash(digest) == payload
    assert fcache.get_by_hash("not-a-valid-hash") is None

    # 블롭이 손상되면 무결성 검사에서 캐시 미스로 처리한다.
    blobs[0].write_bytes(b"corrupted")
    assert fcache.get("https://www.konkuk.ac.kr/a.pdf") is None


def test_download_attachment_uses_hash_cache_without_refetching(tmp_path):
    cache_dir = tmp_path / "attachments"
    session = _FakeSession(
        [
            _FakeResponse(
                status=200,
                headers={"Content-Type": "application/pdf", "ETag": '"att-1"'},
                chunks=[b"%PDF-1.7 test"],
            )
        ]
    )
    meta1: dict = {}
    meta2: dict = {}

    with patch("ku_notice_monitor.net.validate_url_target", new_callable=AsyncMock):
        first = asyncio.run(
            download_attachment(
                session,
                "https://www.konkuk.ac.kr/bbs/konkuk/234/1/download.do",
                ssl_context=None,
                allowed_hosts={"konkuk.ac.kr"},
                cache=cache_dir,
                response_meta=meta1,
            )
        )
        second = asyncio.run(
            download_attachment(
                session,
                "https://www.konkuk.ac.kr/bbs/konkuk/234/1/download.do",
                ssl_context=None,
                allowed_hosts={"konkuk.ac.kr"},
                cache=cache_dir,
                response_meta=meta2,
            )
        )

    assert first == b"%PDF-1.7 test"
    assert second == b"%PDF-1.7 test"
    assert len(session.calls) == 1  # 두 번째 호출은 캐시에서 즉시 반환
    assert meta1["from_cache"] is False
    assert meta2["from_cache"] is True
    assert meta2["content_sha256"] == sha256_hex(b"%PDF-1.7 test")
