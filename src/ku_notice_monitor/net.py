"""공통 HTTP/SSL 유틸리티와 예의 있는 수집 제어.

feeds.py, openai_classifier.py, scripts/check_feeds.py가 공유하는 네트워킹 코드를
한곳에 모아 SSRF 방어, 호스트별 속도 제한, robots.txt 준수, 해시 기반 캐시,
재시도 정책을 일관되게 적용한다.
"""

from __future__ import annotations

import asyncio
import hashlib
import ipaddress
import json
import logging
import os
import random
import socket
import ssl
import tempfile
import time
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol, runtime_checkable
from urllib.parse import urljoin, urlsplit
from urllib.robotparser import RobotFileParser

import aiohttp
import certifi

from .constants import (
    ATTACHMENT_DOWNLOAD_TIMEOUT,
    MAX_ATTACHMENT_SIZE,
    MAX_DOWNLOAD_REDIRECTS,
)

logger = logging.getLogger(__name__)

# 봇 정체성과 저장소 주소를 명확히 밝히되 개인 연락처는 넣지 않는다.
BOT_NAME = "ku-notice-monitor"
BOT_VERSION = "1.0"
BOT_REPOSITORY_URL = "https://github.com/jaylee1020/ku-notice-monitor"
DEFAULT_USER_AGENT = f"{BOT_NAME}/{BOT_VERSION} (+{BOT_REPOSITORY_URL})"
DEFAULT_HEADERS = {"User-Agent": DEFAULT_USER_AGENT}

# 예의 있는 수집 기본값
DEFAULT_MAX_CONCURRENT_PER_HOST = 2
DEFAULT_MIN_REQUEST_INTERVAL_SECONDS = 0.5
DEFAULT_ROBOTS_CACHE_TTL_SECONDS = 24 * 60 * 60
DEFAULT_ROBOTS_ERROR_TTL_SECONDS = 5 * 60
MAX_ROBOTS_TXT_SIZE = 512 * 1024
DEFAULT_RETRY_ATTEMPTS = 3
DEFAULT_BACKOFF_BASE_SECONDS = 1.0
DEFAULT_BACKOFF_MAX_SECONDS = 10.0


class UnsafeUrlError(ValueError):
    """허용되지 않거나 사설 네트워크를 가리키는 URL."""


class DownloadError(aiohttp.ClientError):
    """다운로드 실패 원인을 보존하는 예외. ``status``는 HTTP 응답 코드(있을 때)."""

    def __init__(self, message: str, *, status: int | None = None) -> None:
        super().__init__(message)
        self.status = status


class RobotsDisallowedError(DownloadError):
    """robots.txt 정책에 의해 요청이 금지된 URL."""

    def __init__(self, url: str) -> None:
        super().__init__(f"robots.txt 정책에 의해 차단된 경로입니다: {url}", status=None)
        self.url = url


def describe_network_error(exc: BaseException) -> str:
    """로그와 알림에 쓸 수 있도록 네트워크 예외를 짧은 한국어 원인으로 바꾼다."""
    if isinstance(exc, DownloadError):
        return str(exc)
    if isinstance(exc, (asyncio.TimeoutError, TimeoutError)):
        return "응답 시간 초과"
    if isinstance(exc, aiohttp.ClientConnectorCertificateError):
        return "SSL 인증서 검증 실패"
    if isinstance(exc, aiohttp.ClientConnectorDNSError):
        return "DNS 조회 실패"
    if isinstance(exc, aiohttp.ClientConnectorError):
        return "서버 연결 실패"
    if isinstance(exc, aiohttp.ServerDisconnectedError):
        return "서버가 연결을 끊음"
    if isinstance(exc, UnsafeUrlError):
        return str(exc)
    detail = str(exc).strip()
    return f"{type(exc).__name__}: {detail}"[:200] if detail else type(exc).__name__


def is_retryable_http_error(exc: BaseException) -> bool:
    """5xx 응답과 타임아웃만 재시도 대상으로 본다. 4xx·SSRF·robots·파싱 오류는 재시도하지 않는다."""
    if isinstance(exc, (TimeoutError, aiohttp.ServerTimeoutError)):
        return True
    status = getattr(exc, "status", None)
    return isinstance(status, int) and 500 <= status < 600


def compute_backoff_delay(
    attempt: int,
    *,
    base: float = DEFAULT_BACKOFF_BASE_SECONDS,
    maximum: float = DEFAULT_BACKOFF_MAX_SECONDS,
    rng: Callable[[], float] = random.random,
) -> float:
    """지수 백오프와 equal jitter를 결합한 대기 시간(초)을 계산한다."""
    exponent = max(attempt - 1, 0)
    capped = min(maximum, base * (2**exponent))
    jitter_factor = 0.5 + 0.5 * max(0.0, min(1.0, float(rng())))
    return capped * jitter_factor


def sha256_hex(data: bytes) -> str:
    """바이트 데이터의 SHA-256 16진수 다이제스트를 반환한다."""
    return hashlib.sha256(data).hexdigest()


def _header_get(headers: Any, name: str) -> str | None:
    """aiohttp CIMultiDict와 일반 dict 모두에서 대소문자 구분 없이 헤더를 읽는다."""
    value = headers.get(name)
    if value is not None:
        return str(value)
    target = name.lower()
    for key, val in headers.items():
        if str(key).lower() == target:
            return str(val)
    return None


# ---------------------------------------------------------------------------
# SSRF 방어
# ---------------------------------------------------------------------------


def allowed_hosts_from_config(config: dict) -> set[str]:
    """설정에서 다운로드를 허용할 호스트/도메인 접미사를 만든다."""
    configured = config.get("settings", {}).get("allowed_download_hosts", [])
    hosts = {str(host).strip().lower().rstrip(".") for host in configured if host}
    for url in (
        config.get("settings", {}).get("base_url", ""),
        *(
            feed.get("rss_url", "")
            for feed in config.get("feeds", {}).values()
            if isinstance(feed, dict)
        ),
        *(
            feed.get("list_url", "")
            for feed in config.get("feeds", {}).values()
            if isinstance(feed, dict)
        ),
    ):
        hostname = urlsplit(str(url)).hostname
        if hostname:
            hosts.add(hostname.lower().rstrip("."))
    return hosts


def is_allowed_hostname(hostname: str, allowed_hosts: set[str]) -> bool:
    host = hostname.lower().rstrip(".")
    return any(host == allowed or host.endswith(f".{allowed}") for allowed in allowed_hosts)


def _assert_public_ip(address: str) -> None:
    try:
        parsed = ipaddress.ip_address(address)
    except ValueError as exc:
        raise UnsafeUrlError(f"유효하지 않은 IP 주소입니다: {address}") from exc
    if isinstance(parsed, ipaddress.IPv6Address) and parsed.ipv4_mapped is not None:
        parsed = parsed.ipv4_mapped
    if not parsed.is_global:
        raise UnsafeUrlError(f"사설·로컬 네트워크 주소는 접근할 수 없습니다: {address}")


async def validate_url_target(url: str, allowed_hosts: set[str]) -> str:
    """URL 스킴·호스트·DNS 해석 결과를 검증한다."""
    parsed = urlsplit(url)
    if parsed.scheme != "https":
        raise UnsafeUrlError("HTTPS URL만 다운로드할 수 있습니다.")
    if parsed.username or parsed.password:
        raise UnsafeUrlError("사용자 정보가 포함된 URL은 허용하지 않습니다.")
    hostname = (parsed.hostname or "").lower().rstrip(".")
    if not hostname or not is_allowed_hostname(hostname, allowed_hosts):
        raise UnsafeUrlError(f"허용되지 않은 다운로드 호스트입니다: {hostname or '(없음)'}")

    try:
        _assert_public_ip(hostname)
        return url
    except UnsafeUrlError:
        # IP 리터럴이면 즉시 차단하고, 일반 호스트명만 DNS 확인으로 진행한다.
        try:
            ipaddress.ip_address(hostname)
        except ValueError:
            pass
        else:
            raise

    loop = asyncio.get_running_loop()
    try:
        addresses = await loop.getaddrinfo(
            hostname,
            parsed.port or 443,
            type=socket.SOCK_STREAM,
        )
    except OSError as exc:
        raise UnsafeUrlError(f"다운로드 호스트 DNS 확인 실패: {hostname}") from exc
    if not addresses:
        raise UnsafeUrlError(f"다운로드 호스트가 주소로 해석되지 않습니다: {hostname}")
    for info in addresses:
        _assert_public_ip(str(info[4][0]))
    return url


def make_ssl_context(ssl_verify: bool) -> ssl.SSLContext:
    """SSL 컨텍스트 생성. ssl_verify=False면 인증서 검증을 끈다."""
    if ssl_verify:
        return ssl.create_default_context(cafile=certifi.where())
    ctx = ssl.create_default_context()
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE
    return ctx


def ssl_context_from_config(config: dict) -> ssl.SSLContext:
    """config의 settings.ssl_verify(기본 True)를 따라 SSL 컨텍스트를 생성한다."""
    return make_ssl_context(config.get("settings", {}).get("ssl_verify", True))


# ---------------------------------------------------------------------------
# 호스트별 동시 요청 수 및 최소 간격 제한
# ---------------------------------------------------------------------------


class HostRateLimiter:
    """같은 호스트에 대한 동시 요청 수와 요청 간 최소 간격을 제한한다."""

    def __init__(
        self,
        *,
        max_concurrent_per_host: int = DEFAULT_MAX_CONCURRENT_PER_HOST,
        min_interval_seconds: float = DEFAULT_MIN_REQUEST_INTERVAL_SECONDS,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ) -> None:
        if max_concurrent_per_host < 1:
            raise ValueError("max_concurrent_per_host는 1 이상이어야 합니다.")
        if min_interval_seconds < 0:
            raise ValueError("min_interval_seconds는 0 이상이어야 합니다.")
        self.max_concurrent_per_host = max_concurrent_per_host
        self.min_interval_seconds = min_interval_seconds
        self._clock = clock
        self._sleep = sleep
        self._semaphores: dict[str, asyncio.Semaphore] = {}
        self._locks: dict[str, asyncio.Lock] = {}
        self._last_request_at: dict[str, float] = {}

    @staticmethod
    def host_for_url(url_or_host: str) -> str:
        parsed = urlsplit(url_or_host)
        if parsed.hostname:
            return parsed.hostname.lower().rstrip(".")
        return url_or_host.strip().lower().rstrip(".")

    @asynccontextmanager
    async def acquire(self, url_or_host: str) -> AsyncIterator[None]:
        host = self.host_for_url(url_or_host)
        semaphore = self._semaphores.setdefault(
            host, asyncio.Semaphore(self.max_concurrent_per_host)
        )
        lock = self._locks.setdefault(host, asyncio.Lock())
        async with semaphore:
            async with lock:
                last = self._last_request_at.get(host)
                if last is not None and self.min_interval_seconds > 0:
                    elapsed = self._clock() - last
                    remaining = self.min_interval_seconds - elapsed
                    if remaining > 0:
                        await self._sleep(remaining)
                self._last_request_at[host] = self._clock()
            yield


# ---------------------------------------------------------------------------
# robots.txt 확인 및 캐시
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class _RobotsCacheEntry:
    parser: RobotFileParser | None
    allow_all: bool
    expires_at: float


class RobotsChecker:
    """호스트별 robots.txt를 내려받아 캐시하고 경로 허용 여부를 검사한다."""

    def __init__(
        self,
        *,
        user_agent: str = DEFAULT_USER_AGENT,
        cache_ttl_seconds: float = DEFAULT_ROBOTS_CACHE_TTL_SECONDS,
        error_ttl_seconds: float = DEFAULT_ROBOTS_ERROR_TTL_SECONDS,
        timeout: int = 10,
        max_size: int = MAX_ROBOTS_TXT_SIZE,
        allow_on_error: bool = True,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.user_agent = user_agent
        self.cache_ttl_seconds = cache_ttl_seconds
        self.error_ttl_seconds = error_ttl_seconds
        self.timeout = timeout
        self.max_size = max_size
        self.allow_on_error = allow_on_error
        self._clock = clock
        self._cache: dict[str, _RobotsCacheEntry] = {}
        self._locks: dict[str, asyncio.Lock] = {}

    @property
    def cached_origins(self) -> set[str]:
        return set(self._cache)

    def clear_cache(self) -> None:
        self._cache.clear()

    @staticmethod
    def _origin_of(url: str) -> str:
        parts = urlsplit(url)
        return f"{parts.scheme}://{parts.netloc.lower()}"

    async def _fetch_robots_entry(
        self,
        session: aiohttp.ClientSession,
        origin: str,
        *,
        ssl_context: ssl.SSLContext,
        allowed_hosts: set[str],
        rate_limiter: HostRateLimiter | None,
    ) -> _RobotsCacheEntry:
        robots_url = f"{origin}/robots.txt"
        now = self._clock()
        try:
            body, status = await _fetch_raw_with_redirects(
                session,
                robots_url,
                ssl_context=ssl_context,
                timeout=self.timeout,
                allowed_hosts=allowed_hosts,
                max_size=self.max_size,
                rate_limiter=rate_limiter,
            )
        except UnsafeUrlError:
            raise
        except Exception as exc:
            logger.warning("robots.txt 조회 실패 (%s) - %s", robots_url, describe_network_error(exc))
            return _RobotsCacheEntry(
                parser=None,
                allow_all=self.allow_on_error,
                expires_at=now + self.error_ttl_seconds,
            )

        if status == 200 and body is not None:
            parser = RobotFileParser()
            parser.set_url(robots_url)
            parser.parse(body.decode("utf-8", errors="replace").splitlines())
            return _RobotsCacheEntry(
                parser=parser,
                allow_all=False,
                expires_at=now + self.cache_ttl_seconds,
            )
        if status is not None and 400 <= status < 500:
            # RFC 9309: 4xx는 robots.txt가 없거나 비공개이므로 수집 허용으로 본다.
            return _RobotsCacheEntry(
                parser=None,
                allow_all=True,
                expires_at=now + self.cache_ttl_seconds,
            )
        logger.warning("robots.txt 비정상 응답 (%s, status=%s)", robots_url, status)
        return _RobotsCacheEntry(
            parser=None,
            allow_all=self.allow_on_error,
            expires_at=now + self.error_ttl_seconds,
        )

    async def is_allowed(
        self,
        session: aiohttp.ClientSession,
        url: str,
        *,
        ssl_context: ssl.SSLContext,
        allowed_hosts: set[str],
        rate_limiter: HostRateLimiter | None = None,
    ) -> bool:
        parts = urlsplit(url)
        if not parts.scheme or not parts.netloc:
            return False
        if parts.path == "/robots.txt":
            return True

        origin = self._origin_of(url)
        now = self._clock()
        entry = self._cache.get(origin)
        if entry is None or now >= entry.expires_at:
            lock = self._locks.setdefault(origin, asyncio.Lock())
            async with lock:
                now = self._clock()
                entry = self._cache.get(origin)
                if entry is None or now >= entry.expires_at:
                    entry = await self._fetch_robots_entry(
                        session,
                        origin,
                        ssl_context=ssl_context,
                        allowed_hosts=allowed_hosts,
                        rate_limiter=rate_limiter,
                    )
                    self._cache[origin] = entry

        if entry.parser is not None:
            return entry.parser.can_fetch(self.user_agent, url)
        return entry.allow_all


# ---------------------------------------------------------------------------
# 해시 기반 콘텐츠 캐시 인터페이스 (상세 본문·첨부 중복 다운로드 방지)
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class CachedContent:
    """URL과 내용 SHA-256 해시로 인덱싱된 캐시 항목."""

    url: str
    content_hash: str
    data: bytes
    content_type: str = ""
    etag: str | None = None
    last_modified: str | None = None


@runtime_checkable
class ContentCache(Protocol):
    """저장소 계층이 구현할 수 있는 해시 기반 콘텐츠 캐시 인터페이스."""

    def get(self, url: str) -> CachedContent | None: ...

    def get_by_hash(self, content_hash: str) -> bytes | None: ...

    def put(
        self,
        url: str,
        data: bytes,
        *,
        content_type: str = "",
        etag: str | None = None,
        last_modified: str | None = None,
    ) -> CachedContent: ...


class MemoryContentCache:
    """테스트와 단일 실행용 메모리 기반 해시 중복 제거 캐시."""

    def __init__(self) -> None:
        self._index: dict[str, dict[str, Any]] = {}
        self._blobs: dict[str, bytes] = {}

    def get(self, url: str) -> CachedContent | None:
        meta = self._index.get(url)
        if meta is None:
            return None
        content_hash = str(meta["content_hash"])
        data = self._blobs.get(content_hash)
        if data is None:
            return None
        return CachedContent(
            url=url,
            content_hash=content_hash,
            data=data,
            content_type=str(meta.get("content_type") or ""),
            etag=meta.get("etag"),
            last_modified=meta.get("last_modified"),
        )

    def get_by_hash(self, content_hash: str) -> bytes | None:
        return self._blobs.get(content_hash)

    def put(
        self,
        url: str,
        data: bytes,
        *,
        content_type: str = "",
        etag: str | None = None,
        last_modified: str | None = None,
    ) -> CachedContent:
        content_hash = sha256_hex(data)
        self._blobs.setdefault(content_hash, data)
        self._index[url] = {
            "content_hash": content_hash,
            "content_type": content_type,
            "etag": etag,
            "last_modified": last_modified,
            "size": len(data),
        }
        return CachedContent(
            url=url,
            content_hash=content_hash,
            data=data,
            content_type=content_type,
            etag=etag,
            last_modified=last_modified,
        )

    @property
    def blob_count(self) -> int:
        return len(self._blobs)


def _atomic_write_bytes(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(dir=path.parent, suffix=".tmp")
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
        os.replace(tmp_name, path)
    except Exception:
        if os.path.exists(tmp_name):
            os.unlink(tmp_name)
        raise


class FileContentCache:
    """디렉터리 기반 내용 주소 지정(SHA-256) 캐시.

    저장 위치(``cache_dir``)를 인자로 받아 본문과 첨부를 해시별 블롭으로 보관하므로,
    URL이 달라도 내용이 같으면 한 번만 저장한다.
    """

    def __init__(self, cache_dir: str | Path) -> None:
        self.cache_dir = Path(cache_dir)
        self._index_path = self.cache_dir / "index.json"
        self._blobs_dir = self.cache_dir / "blobs"

    def _load_index(self) -> dict[str, dict[str, Any]]:
        if not self._index_path.exists():
            return {}
        try:
            loaded = json.loads(self._index_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            logger.warning("캐시 인덱스를 읽지 못해 새로 시작합니다: %s", self._index_path)
            return {}
        return loaded if isinstance(loaded, dict) else {}

    def _save_index(self, index: dict[str, dict[str, Any]]) -> None:
        payload = json.dumps(index, ensure_ascii=False, indent=2, sort_keys=True).encode("utf-8")
        _atomic_write_bytes(self._index_path, payload)

    def _blob_path(self, content_hash: str) -> Path:
        if len(content_hash) != 64 or any(ch not in "0123456789abcdef" for ch in content_hash):
            raise ValueError(f"유효하지 않은 SHA-256 해시입니다: {content_hash!r}")
        return self._blobs_dir / content_hash

    def get_by_hash(self, content_hash: str) -> bytes | None:
        try:
            blob_path = self._blob_path(content_hash)
        except ValueError:
            return None
        if not blob_path.exists():
            return None
        try:
            data = blob_path.read_bytes()
        except OSError:
            return None
        if sha256_hex(data) != content_hash:
            logger.warning("캐시 블롭 무결성 불일치로 무시합니다: %s", content_hash[:12])
            return None
        return data

    def get(self, url: str) -> CachedContent | None:
        index = self._load_index()
        meta = index.get(url)
        if not isinstance(meta, dict):
            return None
        content_hash = str(meta.get("content_hash") or "")
        data = self.get_by_hash(content_hash)
        if data is None:
            return None
        return CachedContent(
            url=url,
            content_hash=content_hash,
            data=data,
            content_type=str(meta.get("content_type") or ""),
            etag=meta.get("etag"),
            last_modified=meta.get("last_modified"),
        )

    def put(
        self,
        url: str,
        data: bytes,
        *,
        content_type: str = "",
        etag: str | None = None,
        last_modified: str | None = None,
    ) -> CachedContent:
        content_hash = sha256_hex(data)
        blob_path = self._blob_path(content_hash)
        if not blob_path.exists():
            _atomic_write_bytes(blob_path, data)
        index = self._load_index()
        index[url] = {
            "content_hash": content_hash,
            "content_type": content_type,
            "etag": etag,
            "last_modified": last_modified,
            "size": len(data),
        }
        self._save_index(index)
        return CachedContent(
            url=url,
            content_hash=content_hash,
            data=data,
            content_type=content_type,
            etag=etag,
            last_modified=last_modified,
        )


def resolve_content_cache(cache: ContentCache | str | Path | None) -> ContentCache | None:
    """경로가 주어지면 ``FileContentCache``로 감싸고, 캐시 객체는 그대로 반환한다."""
    if cache is None:
        return None
    if isinstance(cache, (str, Path)):
        return FileContentCache(cache)
    return cache


# ---------------------------------------------------------------------------
# 내부 다운로드 헬퍼 및 공개 download_bytes
# ---------------------------------------------------------------------------


async def _fetch_raw_with_redirects(
    session: aiohttp.ClientSession,
    url: str,
    *,
    ssl_context: ssl.SSLContext,
    timeout: int,
    allowed_hosts: set[str],
    max_size: int,
    rate_limiter: HostRateLimiter | None = None,
) -> tuple[bytes | None, int | None]:
    """robots.txt 조회용 저수준 리디렉션·크기 제한 다운로드 (robots 재귀 없음)."""
    current_url = url
    for redirect_count in range(MAX_DOWNLOAD_REDIRECTS + 1):
        await validate_url_target(current_url, allowed_hosts)
        if rate_limiter is not None:
            async with rate_limiter.acquire(current_url):
                status, location, payload = await _single_get(
                    session,
                    current_url,
                    ssl_context=ssl_context,
                    timeout=timeout,
                    max_size=max_size,
                )
        else:
            status, location, payload = await _single_get(
                session,
                current_url,
                ssl_context=ssl_context,
                timeout=timeout,
                max_size=max_size,
            )
        if 300 <= status < 400:
            if not location or redirect_count >= MAX_DOWNLOAD_REDIRECTS:
                return None, status
            current_url = urljoin(current_url, location)
            continue
        return payload, status
    return None, None


async def _single_get(
    session: aiohttp.ClientSession,
    url: str,
    *,
    ssl_context: ssl.SSLContext,
    timeout: int,
    max_size: int,
) -> tuple[int, str | None, bytes | None]:
    async with session.get(
        url,
        ssl=ssl_context,
        timeout=aiohttp.ClientTimeout(total=timeout),
        allow_redirects=False,
    ) as resp:
        if 300 <= resp.status < 400:
            return resp.status, _header_get(resp.headers, "Location"), None
        if resp.status != 200:
            return resp.status, None, None
        content_length = _header_get(resp.headers, "Content-Length")
        try:
            declared_size = int(content_length) if content_length else None
        except ValueError:
            declared_size = None
        if declared_size is not None and declared_size > max_size:
            return resp.status, None, None
        data = bytearray()
        async for chunk in resp.content.iter_chunked(64 * 1024):
            data.extend(chunk)
            if len(data) > max_size:
                return resp.status, None, None
        return resp.status, None, bytes(data)


async def download_bytes(
    session: aiohttp.ClientSession,
    url: str,
    *,
    ssl_context: ssl.SSLContext,
    timeout: int,
    allowed_hosts: set[str],
    semaphore: asyncio.Semaphore | None = None,
    max_size: int,
    expected_content_prefix: str | None = None,
    raise_on_error: bool = False,
    headers: dict[str, str] | None = None,
    response_meta: dict[str, Any] | None = None,
    rate_limiter: HostRateLimiter | None = None,
    robots_checker: RobotsChecker | None = None,
    cache: ContentCache | str | Path | None = None,
    cache_bypass: bool = False,
    max_retries: int = 1,
    backoff_base: float = DEFAULT_BACKOFF_BASE_SECONDS,
    backoff_max: float = DEFAULT_BACKOFF_MAX_SECONDS,
    sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    rng: Callable[[], float] = random.random,
) -> bytes | None:
    """단일 URL을 안전하고 예의 있게 바이너리로 다운로드한다.

    SSRF 검증(HTTPS·허용 호스트·공인 IP·리디렉션 홉 검증·크기 제한), 선택적
    호스트별 속도 제한(``rate_limiter``), ``robots.txt`` 검사(``robots_checker``),
    해시 기반 캐시(``cache``), 조건부 요청 304 처리, 5xx·타임아웃 지수 백오프+지터
    재시도를 지원한다.
    """
    attempts = max(1, max_retries)
    resolved_cache = resolve_content_cache(cache)

    def _record_meta(**values: Any) -> None:
        if response_meta is not None:
            response_meta.update(values)

    async def _request_once() -> bytes | None:
        current_url = url
        request_kwargs: dict[str, Any] = {}
        if headers:
            request_kwargs["headers"] = headers

        async def _perform_get(target_url: str, hop: int) -> tuple[str, Any]:
            async with session.get(
                target_url,
                ssl=ssl_context,
                timeout=aiohttp.ClientTimeout(total=timeout),
                allow_redirects=False,
                **request_kwargs,
            ) as resp:
                if resp.status == 304:
                    _record_meta(
                        status=304,
                        not_modified=True,
                        from_cache=False,
                        etag=_header_get(resp.headers, "ETag"),
                        last_modified=_header_get(resp.headers, "Last-Modified"),
                    )
                    return "not_modified", None
                if 300 <= resp.status < 400:
                    location = _header_get(resp.headers, "Location")
                    if not location or hop >= MAX_DOWNLOAD_REDIRECTS:
                        raise DownloadError("리디렉션 제한 초과 또는 Location 없음", status=resp.status)
                    return "redirect", urljoin(target_url, location)
                if resp.status != 200:
                    raise DownloadError(f"HTTP {resp.status} 응답", status=resp.status)

                raw_content_type = _header_get(resp.headers, "Content-Type") or ""
                content_type = raw_content_type.split(";", 1)[0].strip().lower()
                if expected_content_prefix and not content_type.startswith(expected_content_prefix):
                    raise DownloadError(f"예상하지 않은 Content-Type ({content_type or '없음'})")

                content_length = _header_get(resp.headers, "Content-Length")
                try:
                    declared_size = int(content_length) if content_length else None
                except ValueError:
                    declared_size = None
                if declared_size is not None and declared_size > max_size:
                    raise DownloadError(f"크기 초과 ({content_length} bytes)")

                data = bytearray()
                async for chunk in resp.content.iter_chunked(64 * 1024):
                    data.extend(chunk)
                    if len(data) > max_size:
                        raise DownloadError(f"스트리밍 크기 초과 ({len(data)} bytes)")

                payload = bytes(data)
                etag = _header_get(resp.headers, "ETag")
                last_modified = _header_get(resp.headers, "Last-Modified")
                content_hash = sha256_hex(payload)
                if resolved_cache is not None:
                    resolved_cache.put(
                        url,
                        payload,
                        content_type=content_type,
                        etag=etag,
                        last_modified=last_modified,
                    )
                _record_meta(
                    status=200,
                    not_modified=False,
                    from_cache=False,
                    content_type=content_type,
                    etag=etag,
                    last_modified=last_modified,
                    content_sha256=content_hash,
                )
                return "ok", payload

        for redirect_count in range(MAX_DOWNLOAD_REDIRECTS + 1):
            await validate_url_target(current_url, allowed_hosts)
            if robots_checker is not None:
                allowed = await robots_checker.is_allowed(
                    session,
                    current_url,
                    ssl_context=ssl_context,
                    allowed_hosts=allowed_hosts,
                    rate_limiter=rate_limiter,
                )
                if not allowed:
                    logger.warning("robots.txt 정책으로 요청을 건너뜁니다: %s", current_url)
                    _record_meta(robots_disallowed=True, not_modified=False, from_cache=False)
                    raise RobotsDisallowedError(current_url)

            if rate_limiter is not None:
                async with rate_limiter.acquire(current_url):
                    outcome, value = await _perform_get(current_url, redirect_count)
            else:
                outcome, value = await _perform_get(current_url, redirect_count)

            if outcome == "redirect":
                current_url = str(value)
                continue
            if outcome == "not_modified":
                return None
            return value
        return None

    async def _run_with_retries() -> bytes | None:
        if resolved_cache is not None and not cache_bypass:
            await validate_url_target(url, allowed_hosts)
            cached = resolved_cache.get(url)
            if cached is not None and len(cached.data) <= max_size:
                if not expected_content_prefix or cached.content_type.startswith(expected_content_prefix):
                    _record_meta(
                        status=200,
                        not_modified=False,
                        from_cache=True,
                        content_type=cached.content_type,
                        etag=cached.etag,
                        last_modified=cached.last_modified,
                        content_sha256=cached.content_hash,
                    )
                    return cached.data

        for attempt in range(1, attempts + 1):
            try:
                return await _request_once()
            except Exception as exc:
                if attempt < attempts and is_retryable_http_error(exc):
                    delay = compute_backoff_delay(
                        attempt,
                        base=backoff_base,
                        maximum=backoff_max,
                        rng=rng,
                    )
                    logger.debug(
                        "일시 오류로 %.2f초 후 재시도 (%d/%d): %s - %s",
                        delay,
                        attempt,
                        attempts,
                        url,
                        describe_network_error(exc),
                    )
                    await sleep(delay)
                    continue
                raise
        return None  # pragma: no cover

    try:
        if semaphore is not None:
            async with semaphore:
                return await _run_with_retries()
        return await _run_with_retries()
    except Exception as exc:
        if raise_on_error:
            raise
        logger.debug("다운로드 예외: %s - %s", url, exc)
        return None


async def download_attachment(
    session: aiohttp.ClientSession,
    url: str,
    *,
    ssl_context: ssl.SSLContext,
    allowed_hosts: set[str],
    cache: ContentCache | str | Path | None = None,
    rate_limiter: HostRateLimiter | None = None,
    robots_checker: RobotsChecker | None = None,
    timeout: int = ATTACHMENT_DOWNLOAD_TIMEOUT,
    max_size: int = MAX_ATTACHMENT_SIZE,
    max_retries: int = DEFAULT_RETRY_ATTEMPTS,
    response_meta: dict[str, Any] | None = None,
) -> bytes | None:
    """첨부파일을 해시 기반 캐시·robots.txt·호스트 속도 제한·재시도와 함께 다운로드한다."""
    return await download_bytes(
        session,
        url,
        ssl_context=ssl_context,
        timeout=timeout,
        allowed_hosts=allowed_hosts,
        max_size=max_size,
        cache=cache,
        rate_limiter=rate_limiter,
        robots_checker=robots_checker,
        max_retries=max_retries,
        response_meta=response_meta,
    )
