"""건국대학교 RSS 피드 수집 및 게시물 본문 파싱 모듈"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import ssl
import tempfile
import time
from collections.abc import Callable
from contextvars import ContextVar
from dataclasses import dataclass, field
from datetime import datetime
from html import unescape
from pathlib import Path
from typing import Any, Literal, Protocol, runtime_checkable
from urllib.parse import parse_qsl, urlencode, urljoin, urlsplit, urlunsplit

import aiohttp
import feedparser
from bs4 import BeautifulSoup
from tenacity import retry, retry_if_exception, stop_after_attempt, wait_exponential_jitter

from .constants import (
    ARTICLE_BODY_TIMEOUT,
    BOARD_CONTENT_CLASS,
    EMPTY_FEED_SENTINEL,
    FEED_FETCH_TIMEOUT,
    MAX_ARTICLE_BODY_LENGTH,
    MAX_ARTICLE_HTML_SIZE,
    MAX_CONCURRENT_BODY_FETCHES,
    MAX_FEED_SIZE,
    MAX_IMAGES_PER_ARTICLE,
    MIN_IMAGE_URL_LENGTH,
)
from .models import Article, Attachment
from .net import (
    DEFAULT_HEADERS,
    DEFAULT_RETRY_ATTEMPTS,
    ContentCache,
    DownloadError,
    HostRateLimiter,
    RobotsChecker,
    RobotsDisallowedError,
    allowed_hosts_from_config,
    describe_network_error,
    download_bytes,
    is_allowed_hostname,
    is_retryable_http_error,
    make_ssl_context,
    resolve_content_cache,
    ssl_context_from_config,
)
from .util import normalize_for_match

logger = logging.getLogger(__name__)

# 게시판별 서킷 브레이커 기본값
DEFAULT_CIRCUIT_FAILURE_THRESHOLD = 3
DEFAULT_CIRCUIT_COOLDOWN_SECONDS = 30 * 60.0

CrawlerEventKind = Literal[
    "rss_parse_error",
    "empty_feed",
    "structure_changed",
    "robots_disallowed",
    "circuit_open",
]


class FeedParseError(DownloadError):
    """RSS 형식이 아니거나 XML 파싱에 실패한 응답."""

    def __init__(self, message: str) -> None:
        super().__init__(message, status=None)


@dataclass(frozen=True)
class CrawlerEvent:
    """운영자 알림에 활용할 수 있는 수집 이상 이벤트."""

    kind: CrawlerEventKind
    board_name: str
    board_id: int | None
    url: str
    message: str
    severity: Literal["warning", "error"] = "warning"
    details: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class FeedStatus:
    name: str
    board_id: int
    success: bool
    article_count: int
    elapsed_seconds: float
    error: str | None = None
    # 연결 불가·시간 초과·5xx처럼 학교 서버가 응답하지 못한 실패. 장애 판단에 쓴다.
    server_unavailable: bool = False
    not_modified: bool = False
    skipped_by_circuit_breaker: bool = False
    robots_disallowed: bool = False


@dataclass(frozen=True)
class FeedBatch:
    articles: list[Article]
    statuses: list[FeedStatus]
    events: list[CrawlerEvent] = field(default_factory=list)

    @property
    def successful_count(self) -> int:
        return sum(status.success for status in self.statuses)

    @property
    def failed_count(self) -> int:
        return len(self.statuses) - self.successful_count

    @property
    def is_source_outage(self) -> bool:
        """모든 피드가 서버 무응답으로 실패했다면 학교 서버 쪽 장애로 본다."""
        return bool(self.statuses) and all(
            not status.success and status.server_unavailable for status in self.statuses
        )

    def failure_summary(self) -> str:
        """실패 원인별 피드 수를 '응답 시간 초과 9개'처럼 요약한다."""
        counts: dict[str, int] = {}
        for status in self.statuses:
            if not status.success:
                reason = status.error or "알 수 없는 오류"
                counts[reason] = counts.get(reason, 0) + 1
        return ", ".join(f"{reason} {count}개" for reason, count in counts.items())


@dataclass(frozen=True)
class EnrichmentResult:
    """상세 본문 보강 결과와 캐시·구조 변경 이벤트 요약."""

    enriched_keys: set[str]
    events: list[CrawlerEvent] = field(default_factory=list)
    cache_hits: int = 0
    not_modified_hits: int = 0
    fetched_count: int = 0
    failed_count: int = 0


# ---------------------------------------------------------------------------
# 게시판별 조건부 요청·서킷 브레이커 상태 저장소
# ---------------------------------------------------------------------------


@dataclass
class BoardFeedState:
    """게시판 단위 조건부 요청(ETag/Last-Modified)과 서킷 브레이커 상태."""

    etag: str | None = None
    last_modified: str | None = None
    cached_articles: list[dict[str, Any]] = field(default_factory=list)
    consecutive_failures: int = 0
    open_until: float | None = None
    last_error: str | None = None
    last_article_count: int | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "etag": self.etag,
            "last_modified": self.last_modified,
            "cached_articles": list(self.cached_articles),
            "consecutive_failures": self.consecutive_failures,
            "open_until": self.open_until,
            "last_error": self.last_error,
            "last_article_count": self.last_article_count,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> BoardFeedState:
        raw_articles = data.get("cached_articles")
        articles = [item for item in raw_articles if isinstance(item, dict)] if isinstance(raw_articles, list) else []
        open_until = data.get("open_until")
        last_count = data.get("last_article_count")
        return cls(
            etag=str(data["etag"]) if data.get("etag") else None,
            last_modified=str(data["last_modified"]) if data.get("last_modified") else None,
            cached_articles=articles,
            consecutive_failures=int(data.get("consecutive_failures") or 0),
            open_until=float(open_until) if isinstance(open_until, (int, float)) else None,
            last_error=str(data["last_error"]) if data.get("last_error") else None,
            last_article_count=int(last_count) if isinstance(last_count, int) else None,
        )


@runtime_checkable
class FeedStateStore(Protocol):
    """저장소 계층이 구현할 수 있는 게시판별 수집 상태 저장소 인터페이스."""

    def get_board_state(self, board_key: str) -> BoardFeedState: ...

    def save_board_state(self, board_key: str, state: BoardFeedState) -> None: ...


class MemoryFeedStateStore:
    """메모리 기반 게시판 수집 상태 저장소."""

    def __init__(self) -> None:
        self._boards: dict[str, BoardFeedState] = {}

    def get_board_state(self, board_key: str) -> BoardFeedState:
        stored = self._boards.get(board_key)
        return BoardFeedState.from_dict(stored.to_dict()) if stored is not None else BoardFeedState()

    def save_board_state(self, board_key: str, state: BoardFeedState) -> None:
        self._boards[board_key] = BoardFeedState.from_dict(state.to_dict())


class FileFeedStateStore:
    """JSON 파일 기반 게시판 수집 상태 저장소. 저장 경로를 인자로 받는다."""

    def __init__(self, path: str | Path) -> None:
        self.path = Path(path)

    def _load_all(self) -> dict[str, dict[str, Any]]:
        if not self.path.exists():
            return {}
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            logger.warning("피드 상태 파일을 읽지 못해 새로 시작합니다: %s", self.path)
            return {}
        return raw if isinstance(raw, dict) else {}

    def _save_all(self, data: dict[str, dict[str, Any]]) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        payload = json.dumps(data, ensure_ascii=False, indent=2, sort_keys=True).encode("utf-8")
        fd, tmp_name = tempfile.mkstemp(dir=self.path.parent, suffix=".tmp")
        try:
            with os.fdopen(fd, "wb") as handle:
                handle.write(payload)
            os.replace(tmp_name, self.path)
        except Exception:
            if os.path.exists(tmp_name):
                os.unlink(tmp_name)
            raise

    def get_board_state(self, board_key: str) -> BoardFeedState:
        raw = self._load_all().get(board_key)
        return BoardFeedState.from_dict(raw) if isinstance(raw, dict) else BoardFeedState()

    def save_board_state(self, board_key: str, state: BoardFeedState) -> None:
        data = self._load_all()
        data[board_key] = state.to_dict()
        self._save_all(data)


def resolve_feed_state_store(store: FeedStateStore | str | Path | None) -> FeedStateStore:
    """경로가 주어지면 ``FileFeedStateStore``, 없으면 메모리 저장소를 반환한다."""
    if store is None:
        return MemoryFeedStateStore()
    if isinstance(store, (str, Path)):
        return FileFeedStateStore(store)
    return store


class BoardCircuitBreaker:
    """게시판별 연속 실패를 추적해 일정 시간 동안 요청을 건너뛰는 서킷 브레이커."""

    def __init__(
        self,
        *,
        failure_threshold: int = DEFAULT_CIRCUIT_FAILURE_THRESHOLD,
        cooldown_seconds: float = DEFAULT_CIRCUIT_COOLDOWN_SECONDS,
        clock: Callable[[], float] = time.time,
    ) -> None:
        if failure_threshold < 1:
            raise ValueError("failure_threshold는 1 이상이어야 합니다.")
        if cooldown_seconds < 0:
            raise ValueError("cooldown_seconds는 0 이상이어야 합니다.")
        self.failure_threshold = failure_threshold
        self.cooldown_seconds = cooldown_seconds
        self._clock = clock

    def remaining_cooldown(self, state: BoardFeedState) -> float:
        if state.open_until is None:
            return 0.0
        return max(0.0, state.open_until - self._clock())

    def is_open(self, state: BoardFeedState) -> bool:
        return self.remaining_cooldown(state) > 0.0

    def record_success(self, state: BoardFeedState) -> None:
        state.consecutive_failures = 0
        state.open_until = None
        state.last_error = None

    def record_failure(self, state: BoardFeedState, error: str) -> bool:
        """실패를 기록한다. 서킷이 새로 열리거나 연장되면 True를 반환한다."""
        state.consecutive_failures += 1
        state.last_error = error
        if state.consecutive_failures >= self.failure_threshold:
            state.open_until = self._clock() + self.cooldown_seconds
            return True
        return False


@dataclass
class _FeedFetchContext:
    rate_limiter: HostRateLimiter | None
    robots_checker: RobotsChecker | None
    conditional_headers: dict[str, str] | None
    response_meta: dict[str, Any]
    events: list[CrawlerEvent]


_FETCH_CONTEXT: ContextVar[_FeedFetchContext | None] = ContextVar("_FETCH_CONTEXT", default=None)


# ---------------------------------------------------------------------------
# RSS 엔트리 파싱
# ---------------------------------------------------------------------------

_ARTICLE_ID_PATTERN = re.compile(r"/bbs/[^/]+/\d+/(\d+)/artclView")


def parse_pub_date(date_str: str) -> datetime:
    """건국대 RSS('YYYY-MM-DD HH:MM:SS.mmm') 및 HTML 목록 날짜('YYYY.MM.DD', 'YYYY-MM-DD') 파싱."""
    cleaned = date_str.strip()
    base = cleaned.split(".")[0]
    if " " in base or "T" in base:
        return datetime.strptime(base.replace("T", " "), "%Y-%m-%d %H:%M:%S")
    normalized = cleaned.replace(".", "-").replace("/", "-").rstrip("-")
    return datetime.strptime(normalized, "%Y-%m-%d")


def _safe_pub_date_string(entry) -> str:
    """RSS 엔트리에서 pub_date 문자열을 추출. 파싱 실패해도 원문은 보존."""
    raw = entry.get("pubdate") or entry.get("published") or ""
    if not raw:
        return ""
    try:
        parse_pub_date(raw)
    except (ValueError, TypeError):
        logger.debug("pub_date 파싱 실패(원문 유지): %r", raw)
    return raw


def extract_article_id(link: str) -> str:
    """링크 경로에서 게시물 ID 추출: /bbs/{사이트}/234/1166860/artclView.do → 1166860

    www.konkuk.ac.kr(/bbs/konkuk/...)뿐 아니라 kuinc.konkuk.ac.kr(/bbs/job/...) 등
    사이트 경로가 다른 게시판도 동일하게 처리한다.
    """
    match = _ARTICLE_ID_PATTERN.search(link)
    if not match:
        logger.debug("게시물 ID 추출 실패, 링크를 ID로 사용: %s", link)
        return link
    return match.group(1)


def normalize_link(link: str, base_url: str) -> str:
    """상대 링크를 절대 URL로 변환하고 쿼리 파라미터를 제거한다."""
    resolved = urljoin(base_url.rstrip("/") + "/", link)
    parts = urlsplit(resolved)
    return urlunsplit((parts.scheme, parts.netloc, parts.path, "", ""))


def base_url_of(url: str) -> str:
    """절대 URL에서 'scheme://host' 부분을 추출한다. 절대 URL이 아니면 빈 문자열."""
    parts = urlsplit(url)
    return f"{parts.scheme}://{parts.netloc}" if parts.scheme and parts.netloc else ""


def is_empty_feed_item(entry) -> bool:
    """빈 피드의 센티널 값을 감지한다."""
    return EMPTY_FEED_SENTINEL in entry.get("title", "").lower()


def _to_int(value, default: int = 0) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _strip_html(html: str) -> str:
    """HTML 태그 제거 후 엔티티 복원·공백 정규화 (BeautifulSoup 없이 간단 처리)"""
    if not html:
        return ""
    text = unescape(re.sub(r"<[^>]+>", " ", html))
    return re.sub(r"\s+", " ", text).strip()


def _extract_rss_content(entry) -> str:
    """RSS 엔트리에서 가장 풍부한 본문 텍스트를 선택한다.

    우선순위 후보(content:encoded → summary_detail → description → summary) 중
    HTML 제거 후 가장 긴 값을 반환한다.
    """
    candidates: list[str] = []

    content_list = entry.get("content")
    if isinstance(content_list, list):
        candidates.extend(
            item["value"] for item in content_list
            if isinstance(item, dict) and item.get("value")
        )

    for key in ("summary_detail", "description", "summary"):
        val = entry.get(key)
        if isinstance(val, dict):
            val = val.get("value", "")
        if isinstance(val, str) and val:
            candidates.append(val)

    stripped = [s for s in (_strip_html(c) for c in candidates) if s]
    return max(stripped, key=len) if stripped else ""


def _parse_entry(entry, board_name: str, board_id: int, base_url: str) -> Article | None:
    """RSS 엔트리를 Article 객체로 변환. 빈 피드 항목이면 None."""
    if is_empty_feed_item(entry):
        return None

    return Article(
        id=extract_article_id(entry.get("link", "")),
        title=entry.get("title", "").strip(),
        link=normalize_link(entry.get("link", ""), base_url),
        pub_date=_safe_pub_date_string(entry),
        author=entry.get("author", ""),
        description=_extract_rss_content(entry),
        board_name=board_name,
        board_id=board_id,
        view_count=_to_int(entry.get("viewco", 0) or 0),
        is_pinned=entry.get("topchk", "") == "FIXTOP",
        attachment_count=_to_int(entry.get("atchco", 0) or 0),
    )


# ---------------------------------------------------------------------------
# HTML 게시판 목록 파싱 (K2Web artclList.do, ITSP BoardList.do)
# ---------------------------------------------------------------------------

_DATE_YMD_RE = re.compile(r"(\d{4})[.\-/](\d{1,2})[.\-/](\d{1,2})")
_EMPTY_BOARD_MARKERS = ("등록된 게시물이 없습니다", "게시물이 없습니다", "등록된 글이 없습니다")
_BADGE_SPAN_CLASSES = ("new", "blind", "sr-only", "ico-new", "ico_new")


def resolve_board_url(feed_config: dict[str, Any], config: dict[str, Any]) -> tuple[str, str]:
    """게시판 설정에서 ``(source_type, url)`` 쌍을 해석한다."""
    source_type = str(feed_config.get("source_type") or "rss")
    if source_type == "html":
        url = str(feed_config.get("list_url") or "").strip()
        if not url:
            raise FeedParseError("HTML 게시판의 list_url이 설정되지 않았습니다")
        return "html", url
    board_id = int(feed_config["id"])
    url = str(
        feed_config.get("rss_url")
        or config["settings"]["rss_url_template"].format(board_id=board_id)
    ).strip()
    return "rss", url


def _normalize_list_date(raw: str) -> str:
    """HTML 목록의 '2026.12.18'·'2026-12-18' 날짜를 'YYYY-MM-DD 00:00:00'으로 정규화한다."""
    cleaned = raw.strip()
    match = _DATE_YMD_RE.search(cleaned)
    if not match:
        return cleaned
    year, month, day = int(match.group(1)), int(match.group(2)), int(match.group(3))
    return f"{year:04d}-{month:02d}-{day:02d} 00:00:00"


def _extract_k2web_title(a_tag) -> str:
    """K2Web 목록 링크에서 '새글' 같은 상태 배지를 제외하고 제목 텍스트를 추출한다."""
    clone = BeautifulSoup(str(a_tag), "lxml")
    for span in clone.find_all("span"):
        classes = [str(c).lower() for c in (span.get("class") or [])]
        text = span.get_text(strip=True)
        if any(cls in _BADGE_SPAN_CLASSES or cls.startswith("ico") for cls in classes) or text == "새글":
            span.decompose()
    return re.sub(r"\s+", " ", clone.get_text(" ", strip=True)).strip()


def _extract_k2web_attachment_count(td_file) -> int:
    if td_file is None:
        return 0
    file_n = td_file.find(class_="file-n")
    file_y = td_file.find(class_="file-y")
    if file_y is not None:
        count = _to_int(re.sub(r"\D", "", file_y.get_text(" ", strip=True)), 0)
        return max(1, count)
    if file_n is not None:
        return 0
    digits = re.sub(r"\D", "", td_file.get_text(" ", strip=True))
    if digits:
        return _to_int(digits, 0)
    if td_file.find(["img", "a", "i"]) is not None or td_file.find(class_=re.compile(r"file|atch", re.I)):
        return 1
    return 0


def parse_k2web_list_html(
    html: str,
    *,
    board_name: str,
    board_id: int,
    base_url: str,
) -> list[Article]:
    """건국대 K2Web 게시판 목록 HTML(``artclList.do``)을 ``Article`` 리스트로 파싱한다."""
    soup = BeautifulSoup(html, "lxml")
    table = soup.find("table", class_=re.compile(r"\bboard-table\b"))
    if table is None:
        for candidate in soup.find_all("table"):
            if candidate.find("a", href=re.compile(r"artclView\.do")):
                table = candidate
                break

    if table is None:
        page_text = soup.get_text(" ", strip=True)
        if any(marker in page_text for marker in _EMPTY_BOARD_MARKERS):
            return []
        raise FeedParseError("K2Web HTML 게시판 목록 테이블을 찾을 수 없음")

    tbody = table.find("tbody") or table
    rows = tbody.find_all("tr")

    by_id: dict[str, Article] = {}
    order: list[str] = []
    saw_empty_marker = False

    for tr in rows:
        if tr.find("th") and not tr.find("td"):
            continue
        row_text = tr.get_text(" ", strip=True)
        if tr.find("td", class_=re.compile(r"no[-_]?data|empty", re.I)) or any(
            marker in row_text for marker in _EMPTY_BOARD_MARKERS
        ):
            saw_empty_marker = True
            continue

        subject_td = tr.find("td", class_=re.compile(r"td-subject|subject|title", re.I))
        a_tag = (
            subject_td.find("a", href=re.compile(r"artclView\.do"))
            if subject_td is not None
            else None
        ) or tr.find("a", href=re.compile(r"artclView\.do"))
        if a_tag is None:
            continue

        href = str(a_tag.get("href") or "").strip()
        if not href:
            continue
        article_id = extract_article_id(href)
        link = normalize_link(href, base_url)
        title = _extract_k2web_title(a_tag)

        row_classes = {str(c).lower() for c in (tr.get("class") or [])}
        num_td = tr.find("td", class_=re.compile(r"td-num|num", re.I))
        num_text = num_td.get_text(" ", strip=True) if num_td is not None else ""
        is_pinned = "notice" in row_classes or "공지" in num_text

        if article_id in by_id:
            if is_pinned:
                by_id[article_id].is_pinned = True
            continue

        write_td = tr.find("td", class_=re.compile(r"td-write|writer|author", re.I))
        date_td = tr.find("td", class_=re.compile(r"td-date|date", re.I))
        access_td = tr.find("td", class_=re.compile(r"td-acc?ess|hit|view", re.I))
        file_td = tr.find("td", class_=re.compile(r"td-file|file|atch", re.I))

        author = re.sub(r"\s+", " ", write_td.get_text(" ", strip=True)).strip() if write_td else ""
        pub_date = _normalize_list_date(date_td.get_text(" ", strip=True)) if date_td else ""
        view_count = _to_int(re.sub(r"\D", "", access_td.get_text(" ", strip=True)), 0) if access_td else 0
        attachment_count = _extract_k2web_attachment_count(file_td)

        article = Article(
            id=article_id,
            title=title,
            link=link,
            pub_date=pub_date,
            author=author,
            description="",
            board_name=board_name,
            board_id=board_id,
            view_count=view_count,
            is_pinned=is_pinned,
            attachment_count=attachment_count,
        )
        by_id[article_id] = article
        order.append(article_id)

    if not order and not saw_empty_marker and rows:
        raise FeedParseError("K2Web HTML 게시판 목록에서 게시물 링크를 찾지 못함")
    return [by_id[aid] for aid in order]


def parse_itsp_list_html(
    html: str,
    *,
    board_name: str,
    board_id: int,
    base_url: str,
    list_url: str,
) -> list[Article]:
    """건국대 창업지원본부 등 ITSP 게시판 목록 HTML(``BoardList.do``)을 파싱한다."""
    soup = BeautifulSoup(html, "lxml")
    items = soup.select("div.post_list_item")
    if not items:
        page_text = soup.get_text(" ", strip=True)
        if any(marker in page_text for marker in _EMPTY_BOARD_MARKERS):
            return []
        raise FeedParseError("ITSP HTML 게시판 목록 구조(div.post_list_item)를 찾을 수 없음")

    list_parts = urlsplit(list_url)
    base_params = [
        (k, v)
        for k, v in parse_qsl(list_parts.query, keep_blank_values=False)
        if k in {"menuSeq", "configSeq"}
    ]

    by_id: dict[str, Article] = {}
    order: list[str] = []

    for item in items:
        a_tag = item.select_one("a.subject_click[data-itsp-view-link]")
        if a_tag is None:
            continue
        seq = str(a_tag.get("data-itsp-view-link") or "").strip()
        if not seq:
            continue
        title = re.sub(r"\s+", " ", a_tag.get_text(" ", strip=True)).strip()
        parent_tr = item.find_parent("tr")
        is_pinned = parent_tr is not None and parent_tr.find("td", class_="list_head") is not None

        if seq in by_id:
            if is_pinned:
                by_id[seq].is_pinned = True
            continue

        query = urlencode([*base_params, ("seq", seq)])
        link = urljoin(base_url.rstrip("/") + "/", f"/BoardView.do?{query}")

        write_name = item.select_one("span.write_name")
        write_date = item.select_one("span.write_date")
        author = re.sub(r"\s+", " ", write_name.get_text(" ", strip=True)).strip() if write_name else ""
        pub_date = _normalize_list_date(write_date.get_text(" ", strip=True)) if write_date else ""

        attachment_count = 0
        ico_add = item.select_one("span.ico_add")
        if ico_add is not None:
            parent_li = ico_add.find_parent("li")
            style = str(parent_li.get("style", "") if parent_li is not None else "").replace(" ", "").lower()
            if "visibility:hidden" not in style and "display:none" not in style:
                attachment_count = 1

        article = Article(
            id=seq,
            title=title,
            link=link,
            pub_date=pub_date,
            author=author,
            description="",
            board_name=board_name,
            board_id=board_id,
            view_count=0,
            is_pinned=is_pinned,
            attachment_count=attachment_count,
        )
        by_id[seq] = article
        order.append(seq)

    if not order:
        raise FeedParseError("ITSP HTML 게시판 목록에서 게시물 항목을 추출하지 못함")
    return [by_id[aid] for aid in order]


def parse_html_board_list(
    html: str,
    *,
    parser: str,
    board_name: str,
    board_id: int,
    base_url: str,
    list_url: str,
) -> list[Article]:
    """파서 이름에 따라 HTML 목록 페이지를 ``Article`` 리스트로 변환한다."""
    if parser == "k2web_list":
        return parse_k2web_list_html(
            html,
            board_name=board_name,
            board_id=board_id,
            base_url=base_url,
        )
    if parser == "itsp_list":
        return parse_itsp_list_html(
            html,
            board_name=board_name,
            board_id=board_id,
            base_url=base_url,
            list_url=list_url,
        )
    raise FeedParseError(f"지원하지 않는 HTML 게시판 파서입니다: {parser}")


# ---------------------------------------------------------------------------
# RSS/HTML 피드 수집
# ---------------------------------------------------------------------------


def _is_server_unavailable(exc: BaseException) -> bool:
    """학교 서버가 응답하지 못한 실패(연결 불가·시간 초과·연결 끊김·5xx)인지 확인한다."""
    if isinstance(exc, DownloadError):
        return exc.status is not None and exc.status >= 500
    return isinstance(
        exc,
        (
            asyncio.TimeoutError,
            TimeoutError,
            aiohttp.ClientConnectionError,
            aiohttp.ClientPayloadError,
        ),
    )


def _is_retryable_feed_error(exc: BaseException) -> bool:
    """5xx 응답과 타임아웃만 재시도한다. 4xx(429 포함)·robots·파싱 오류는 재시도하지 않는다."""
    return is_retryable_http_error(exc)


@retry(
    retry=retry_if_exception(_is_retryable_feed_error),
    stop=stop_after_attempt(DEFAULT_RETRY_ATTEMPTS),
    wait=wait_exponential_jitter(initial=1, max=10, jitter=1),
    reraise=True,
)
async def _fetch_feed_async(
    session: aiohttp.ClientSession,
    board_name: str,
    board_id: int,
    feed_config: dict,
    config: dict,
    ssl_context: ssl.SSLContext,
    *,
    rate_limiter: HostRateLimiter | None = None,
    robots_checker: RobotsChecker | None = None,
    conditional_headers: dict[str, str] | None = None,
    response_meta: dict[str, Any] | None = None,
    events: list[CrawlerEvent] | None = None,
) -> list[Article]:
    """단일 RSS 피드를 수집하고 Article 리스트로 반환 (5xx·타임아웃만 지수 백오프+지터 재시도)"""
    ctx = _FETCH_CONTEXT.get()
    effective_limiter = rate_limiter if rate_limiter is not None else (ctx.rate_limiter if ctx else None)
    effective_robots = robots_checker if robots_checker is not None else (ctx.robots_checker if ctx else None)
    effective_headers = (
        conditional_headers if conditional_headers is not None else (ctx.conditional_headers if ctx else None)
    )
    meta = response_meta if response_meta is not None else (ctx.response_meta if ctx else {})
    event_sink = events if events is not None else (ctx.events if ctx else None)

    source_type, url = resolve_board_url(feed_config, config)
    # 상대 링크는 해당 피드가 서빙되는 호스트 기준으로 해석해야 한다.
    # (예: kuinc.konkuk.ac.kr 피드의 링크를 www.konkuk.ac.kr로 잘못 연결하지 않도록)
    base_url = base_url_of(url) or config["settings"]["base_url"]

    raw_data = await download_bytes(
        session,
        url,
        ssl_context=ssl_context,
        timeout=FEED_FETCH_TIMEOUT,
        allowed_hosts=allowed_hosts_from_config(config),
        max_size=MAX_FEED_SIZE,
        raise_on_error=True,
        headers=effective_headers,
        response_meta=meta,
        rate_limiter=effective_limiter,
        robots_checker=effective_robots,
    )
    if meta.get("not_modified"):
        logger.debug("%s: 304 Not Modified (조건부 요청 적중)", board_name)
        return []
    if raw_data is None:
        raise FeedParseError("응답이 비어 있음")

    if source_type == "html":
        html = raw_data.decode("utf-8", errors="replace")
        parser_name = str(feed_config.get("parser") or "k2web_list")
        html_articles = parse_html_board_list(
            html,
            parser=parser_name,
            board_name=board_name,
            board_id=board_id,
            base_url=base_url,
            list_url=url,
        )
        if event_sink is not None:
            if not html_articles:
                event_sink.append(
                    CrawlerEvent(
                        kind="empty_feed",
                        board_name=board_name,
                        board_id=board_id,
                        url=url,
                        message=f"{board_name} HTML 목록에 수집된 게시물이 없습니다.",
                        severity="warning",
                        details={"parser": parser_name},
                    )
                )
            elif all(not article.title for article in html_articles):
                event_sink.append(
                    CrawlerEvent(
                        kind="structure_changed",
                        board_name=board_name,
                        board_id=board_id,
                        url=url,
                        message=f"{board_name} HTML 목록 제목 구조 변경이 의심됩니다.",
                        severity="warning",
                        details={"parser": parser_name, "article_count": len(html_articles)},
                    )
                )
        logger.debug("%s (HTML:%s): %d건 수집", board_name, parser_name, len(html_articles))
        return html_articles

    xml_data = raw_data
    if b"<rss" not in xml_data.lower():
        # 점검 안내·오류 페이지를 '글 0건'으로 받아들이면 게시판을 못 읽고 있는데도
        # 성공으로 집계된다. 실패로 올려 수집 성공률과 실패 원인에 반영한다.
        logger.warning("RSS 형식이 아닌 응답 - %s (board_id=%d, url=%s)", board_name, board_id, url)
        raise FeedParseError("RSS 형식이 아닌 응답")

    feed = feedparser.parse(xml_data)
    bozo = bool(getattr(feed, "bozo", False))
    bozo_exc = getattr(feed, "bozo_exception", None)

    raw_valid_entries: list[Any] = []
    articles: list[Article] = []
    for entry in feed.entries:
        article = _parse_entry(entry, board_name, board_id, base_url)
        if article is not None:
            raw_valid_entries.append(entry)
            articles.append(article)

    if bozo and (
        not articles
        or all(
            not article.title and not str(entry.get("link", "")).strip()
            for article, entry in zip(articles, raw_valid_entries, strict=True)
        )
    ):
        detail = str(bozo_exc).strip() if bozo_exc else ""
        logger.warning("RSS XML 파싱 실패 - %s (board_id=%d): %s", board_name, board_id, detail)
        raise FeedParseError(f"RSS XML 파싱 실패: {detail}" if detail else "RSS XML 파싱 실패")

    if event_sink is not None:
        if bozo:
            event_sink.append(
                CrawlerEvent(
                    kind="rss_parse_error",
                    board_name=board_name,
                    board_id=board_id,
                    url=url,
                    message=f"{board_name} RSS XML에 구문 오류가 감지되었습니다.",
                    severity="warning",
                    details={"error": str(bozo_exc) if bozo_exc else "bozo"},
                )
            )
        if not articles:
            event_sink.append(
                CrawlerEvent(
                    kind="empty_feed",
                    board_name=board_name,
                    board_id=board_id,
                    url=url,
                    message=f"{board_name} RSS 피드에 수집된 게시물이 없습니다.",
                    severity="warning",
                    details={"raw_entry_count": len(feed.entries)},
                )
            )
        else:
            all_titles_empty = all(not article.title for article in articles)
            all_links_unmatched = all(
                not _ARTICLE_ID_PATTERN.search(str(entry.get("link", "")))
                for entry in raw_valid_entries
            )
            if all_titles_empty or all_links_unmatched:
                event_sink.append(
                    CrawlerEvent(
                        kind="structure_changed",
                        board_name=board_name,
                        board_id=board_id,
                        url=url,
                        message=f"{board_name} RSS 항목 구조(제목/링크 형식) 변경이 의심됩니다.",
                        severity="warning",
                        details={
                            "article_count": len(articles),
                            "all_titles_empty": all_titles_empty,
                            "all_links_unmatched": all_links_unmatched,
                            "sample_link": articles[0].link,
                        },
                    )
                )

    logger.debug("%s: %d건 수집", board_name, len(articles))
    return articles


async def fetch_all_feeds_detailed(
    config: dict,
    *,
    state_store: FeedStateStore | str | Path | None = None,
    circuit_breaker: BoardCircuitBreaker | None = None,
    rate_limiter: HostRateLimiter | None = None,
    robots_checker: RobotsChecker | None = None,
) -> FeedBatch:
    """모든 활성 피드를 게시판당 최대 1회 수집하고 상태·운영자 이벤트를 반환한다."""
    ssl_verify = config.get("settings", {}).get("ssl_verify", True)
    if not ssl_verify:
        logger.warning("SSL 인증서 검증 비활성화 상태. ssl_verify: true로 변경하면 보안이 강화됩니다.")
    ssl_context = make_ssl_context(ssl_verify)
    store = resolve_feed_state_store(state_store)
    breaker = circuit_breaker or BoardCircuitBreaker()
    limiter = rate_limiter or HostRateLimiter()
    robots = robots_checker or RobotsChecker()

    enabled = [
        (name, feed)
        for name, feed in config["feeds"].items()
        if feed.get("enabled", True)
    ]

    async def timed_fetch(
        session: aiohttp.ClientSession,
        name: str,
        feed: dict,
    ) -> tuple[list[Article], FeedStatus, list[CrawlerEvent]]:
        board_id = int(feed["id"])
        try:
            _, url = resolve_board_url(feed, config)
        except FeedParseError:
            url = str(feed.get("list_url") or feed.get("rss_url") or "")
        board_key = str(board_id)
        board_state = store.get_board_state(board_key)
        board_events: list[CrawlerEvent] = []

        remaining = breaker.remaining_cooldown(board_state)
        if remaining > 0:
            reason = f"서킷 브레이커 열림 ({int(remaining)}초 후 재시도)"
            logger.warning("%s 피드 건너뜀: %s", name, reason)
            board_events.append(
                CrawlerEvent(
                    kind="circuit_open",
                    board_name=name,
                    board_id=board_id,
                    url=url,
                    message=f"{name} 게시판이 연속 실패({board_state.consecutive_failures}회)로 잠시 건너뛰어졌습니다.",
                    severity="warning",
                    details={
                        "consecutive_failures": board_state.consecutive_failures,
                        "remaining_seconds": round(remaining, 1),
                        "last_error": board_state.last_error,
                    },
                )
            )
            return (
                [],
                FeedStatus(
                    name=name,
                    board_id=board_id,
                    success=False,
                    article_count=0,
                    elapsed_seconds=0.0,
                    error=reason,
                    server_unavailable=False,
                    skipped_by_circuit_breaker=True,
                ),
                board_events,
            )

        conditional_headers: dict[str, str] = {}
        if board_state.etag:
            conditional_headers["If-None-Match"] = board_state.etag
        if board_state.last_modified:
            conditional_headers["If-Modified-Since"] = board_state.last_modified

        meta: dict[str, Any] = {}
        ctx = _FeedFetchContext(
            rate_limiter=limiter,
            robots_checker=robots,
            conditional_headers=conditional_headers or None,
            response_meta=meta,
            events=board_events,
        )
        started = time.monotonic()
        token = _FETCH_CONTEXT.set(ctx)
        try:
            articles = await _fetch_feed_async(
                session,
                name,
                board_id,
                feed,
                config,
                ssl_context,
            )
            elapsed = round(time.monotonic() - started, 3)
            if meta.get("not_modified"):
                if meta.get("etag"):
                    board_state.etag = str(meta["etag"])
                if meta.get("last_modified"):
                    board_state.last_modified = str(meta["last_modified"])
                cached_articles = [Article.from_dict(item) for item in board_state.cached_articles]
                breaker.record_success(board_state)
                store.save_board_state(board_key, board_state)
                return (
                    cached_articles,
                    FeedStatus(
                        name=name,
                        board_id=board_id,
                        success=True,
                        article_count=len(cached_articles),
                        elapsed_seconds=elapsed,
                        not_modified=True,
                    ),
                    board_events,
                )

            if not articles and board_state.last_article_count:
                # 직전 실행까지 글이 있던 게시판이 갑자기 비면 심각도를 높인다.
                board_events = [
                    CrawlerEvent(
                        kind=event.kind,
                        board_name=event.board_name,
                        board_id=event.board_id,
                        url=event.url,
                        message=(
                            f"{name} RSS 피드가 갑자기 비었습니다 "
                            f"(직전 {board_state.last_article_count}건 → 0건)."
                        ),
                        severity="error",
                        details={
                            **event.details,
                            "previous_article_count": board_state.last_article_count,
                        },
                    )
                    if event.kind == "empty_feed"
                    else event
                    for event in board_events
                ]

            board_state.etag = str(meta["etag"]) if meta.get("etag") else None
            board_state.last_modified = str(meta["last_modified"]) if meta.get("last_modified") else None
            board_state.cached_articles = [article.to_dict() for article in articles]
            board_state.last_article_count = len(articles)
            breaker.record_success(board_state)
            store.save_board_state(board_key, board_state)
            return (
                articles,
                FeedStatus(
                    name=name,
                    board_id=board_id,
                    success=True,
                    article_count=len(articles),
                    elapsed_seconds=elapsed,
                ),
                board_events,
            )
        except Exception as exc:
            elapsed = round(time.monotonic() - started, 3)
            reason = describe_network_error(exc)
            logger.error("%s 피드 수집 실패: %s", name, reason)
            robots_blocked = isinstance(exc, RobotsDisallowedError)
            if robots_blocked:
                board_events.append(
                    CrawlerEvent(
                        kind="robots_disallowed",
                        board_name=name,
                        board_id=board_id,
                        url=url,
                        message=f"{name} 피드 경로가 robots.txt 정책으로 차단되었습니다.",
                        severity="warning",
                        details={"error": reason},
                    )
                )
            else:
                if isinstance(exc, FeedParseError):
                    board_events.append(
                        CrawlerEvent(
                            kind="rss_parse_error",
                            board_name=name,
                            board_id=board_id,
                            url=url,
                            message=f"{name} RSS 파싱 실패: {reason}",
                            severity="error",
                            details={"error": reason},
                        )
                    )
                opened = breaker.record_failure(board_state, reason)
                store.save_board_state(board_key, board_state)
                if opened:
                    board_events.append(
                        CrawlerEvent(
                            kind="circuit_open",
                            board_name=name,
                            board_id=board_id,
                            url=url,
                            message=(
                                f"{name} 게시판 연속 실패({board_state.consecutive_failures}회)로 "
                                "서킷 브레이커가 열렸습니다."
                            ),
                            severity="error",
                            details={
                                "consecutive_failures": board_state.consecutive_failures,
                                "cooldown_seconds": breaker.cooldown_seconds,
                                "error": reason,
                            },
                        )
                    )
            return (
                [],
                FeedStatus(
                    name=name,
                    board_id=board_id,
                    success=False,
                    article_count=0,
                    elapsed_seconds=elapsed,
                    error=reason,
                    server_unavailable=_is_server_unavailable(exc),
                    robots_disallowed=robots_blocked,
                ),
                board_events,
            )
        finally:
            _FETCH_CONTEXT.reset(token)

    async with aiohttp.ClientSession(headers=DEFAULT_HEADERS) as session:
        results = await asyncio.gather(
            *(timed_fetch(session, name, feed) for name, feed in enabled),
        )

    all_articles: list[Article] = []
    statuses: list[FeedStatus] = []
    all_events: list[CrawlerEvent] = []
    for articles, status, board_events in results:
        all_articles.extend(articles)
        statuses.append(status)
        all_events.extend(board_events)
    return FeedBatch(all_articles, statuses, all_events)


# ---------------------------------------------------------------------------
# 게시물 본문/이미지/첨부파일 크롤링
# ---------------------------------------------------------------------------

_TRACKING_IMAGE_PATTERNS = re.compile(
    r"(?:^|[/_-])(spacer|blank|pixel|tracker|1x1|clear|bullet|icon|btn|button|arrow)\b",
    re.IGNORECASE,
)


def _candidate_image_urls(img_tag) -> list[str]:
    """img 태그에서 모든 src 후보를 수집한다 (lazy-load, srcset 포함)."""
    candidates: list[str] = []
    for attr in ("src", "data-src", "data-original", "data-lazy-src", "data-echo"):
        val = img_tag.get(attr, "")
        if val:
            candidates.append(val)

    srcset = img_tag.get("srcset", "")
    if srcset:
        for entry in srcset.split(","):
            url = entry.strip().split(" ")[0]
            if url:
                candidates.append(url)
    return candidates


def _is_valid_content_image(url: str) -> bool:
    """트래킹 픽셀/UI 아이콘/SVG 후보를 배제한다."""
    if len(url) < MIN_IMAGE_URL_LENGTH:
        return False
    lower = url.lower()
    if lower.endswith(".svg"):  # Responses API 이미지 입력에서 직접 지원하지 않음
        return False
    return not _TRACKING_IMAGE_PATTERNS.search(lower)


def _resolve_allowed_https_url(
    base_url: str,
    url: str,
    allowed_hosts: set[str] | None,
    *,
    kind: str,
) -> str | None:
    """상대 URL을 절대 HTTPS URL로 해석하고 허용 호스트를 검사한다."""
    if not url:
        return None
    resolved = urljoin(base_url.rstrip("/") + "/", url)
    parsed = urlsplit(resolved)
    if parsed.scheme != "https" or not parsed.hostname:
        return None
    if allowed_hosts and not is_allowed_hostname(parsed.hostname, allowed_hosts):
        logger.debug("허용되지 않은 %s 호스트를 건너뜁니다: %s", kind, parsed.hostname)
        return None
    return resolved


def _extract_image_urls(
    content_div,
    base_url: str,
    soup=None,
    allowed_hosts: set[str] | None = None,
) -> list[str]:
    """콘텐츠 div에서 이미지 URL을 추출한다 (lazy-load/srcset/og:image, 트래킹 필터 적용)."""
    image_urls: list[str] = []
    seen: set[str] = set()

    def add(url: str) -> bool:
        """이미지를 등록하고, 최대치에 도달하면 True를 반환한다."""
        resolved = _resolve_allowed_https_url(base_url, url, allowed_hosts, kind="이미지")
        if resolved is None or not _is_valid_content_image(resolved):
            return False
        if resolved not in seen:
            seen.add(resolved)
            image_urls.append(resolved)
        return len(image_urls) >= MAX_IMAGES_PER_ARTICLE

    for img in content_div.find_all("img"):
        for candidate in _candidate_image_urls(img):
            if add(candidate):
                return image_urls

    # 본문에 이미지가 전혀 없을 때만 og:image / twitter:image를 쓴다. 본문 이미지가
    # 있는데도 붙이면 대개 사이트 공통 로고라 첨부 분석 비용만 늘어난다.
    if soup is not None and not image_urls:
        for meta in soup.find_all("meta"):
            prop = (meta.get("property") or meta.get("name") or "").lower()
            if prop in ("og:image", "twitter:image") and add(meta.get("content", "")):
                break

    return image_urls


# "안내문.hwp (35KB)"처럼 파일명 뒤에 붙는 크기·설명을 떼어 낸다.
_ATTACHMENT_NAME_PATTERN = re.compile(r"^(.*?\.[A-Za-z0-9]{2,5})(?=\s*(?:[\[(].*)?$)")


def _attachment_filename(a_tag) -> str:
    text = re.sub(r"\s+", " ", a_tag.get_text(" ", strip=True)).strip()
    if not text:
        text = str(a_tag.get("title") or "").strip()
    match = _ATTACHMENT_NAME_PATTERN.match(text)
    return match.group(1).strip() if match else text


def _extract_attachments(
    soup,
    base_url: str,
    allowed_hosts: set[str] | None = None,
) -> list[Attachment]:
    """게시판 첨부 다운로드 링크(download.do)를 모은다.

    첨부 전용 영역(div.attachments)이 있으면 그 안에서, 없으면 페이지 전체에서
    찾는다. 게시판 스킨마다 첨부 목록의 마크업이 달라 전용 영역만 보면 첨부를
    하나도 찾지 못한다.
    """
    container = soup.find("div", class_="attachments") or soup

    attachments: list[Attachment] = []
    seen_urls: set[str] = set()
    for a_tag in container.find_all("a", href=True):
        href = a_tag["href"]
        if "/download.do" not in href:
            continue
        filename = _attachment_filename(a_tag)
        if not filename:
            continue
        url = _resolve_allowed_https_url(base_url, href, allowed_hosts, kind="첨부")
        if url is None or url in seen_urls:
            continue
        seen_urls.add(url)
        attachments.append(Attachment(filename=filename, url=url))
    return attachments


def _html_to_markdown(content_div) -> str:
    """공지 본문의 제목·목록·표 관계를 보존하는 제한적 Markdown 변환."""
    for table in content_div.find_all("table"):
        rows: list[list[str]] = []
        for tr in table.find_all("tr"):
            cells = [
                re.sub(r"\s+", " ", cell.get_text(" ", strip=True)).replace("|", "\\|")
                for cell in tr.find_all(["th", "td"])
            ]
            if cells:
                rows.append(cells)
        if not rows:
            table.decompose()
            continue
        width = max(len(row) for row in rows)
        normalized = [row + [""] * (width - len(row)) for row in rows]
        header = normalized[0]
        markdown_rows = [
            "| " + " | ".join(header) + " |",
            "| " + " | ".join(["---"] * width) + " |",
            *("| " + " | ".join(row) + " |" for row in normalized[1:]),
        ]
        table.replace_with("\n" + "\n".join(markdown_rows) + "\n")

    for level in range(1, 7):
        for heading in content_div.find_all(f"h{level}"):
            text = heading.get_text(" ", strip=True)
            heading.replace_with(f"\n{'#' * level} {text}\n" if text else "\n")
    for item in content_div.find_all("li"):
        text = item.get_text(" ", strip=True)
        item.replace_with(f"\n- {text}" if text else "")
    for br in content_div.find_all("br"):
        br.replace_with("\n")

    text = content_div.get_text(separator="\n", strip=True)
    text = re.sub(r"[ \t]+", " ", text)
    text = re.sub(r"\n{3,}", "\n\n", text)
    return text.strip()


@dataclass(frozen=True)
class ArticlePage:
    """상세 페이지에서 읽은 본문·이미지·첨부와, 본문 영역을 찾은 방법(진단용)."""

    body: str
    images: list[str]
    attachments: list[Attachment]
    body_source: str


# 공지 본문을 감싸는 것으로 알려진 영역. 한글 웹 에디터로 쓴 글은 첫 번째 영역에 담긴다.
_BODY_SELECTORS = ("div.artclView", "div.view-con", "div.board-view-content", "div.post_view_body")
# 표 칸(td)은 제외한다. 한글 문서를 옮긴 본문은 표로 되어 있어 첫 칸만 본문으로 잡힌다.
_BODY_BLOCK_TAGS = ["div", "article", "section", "main"]
_HIDDEN_MARKERS = ("share", "sns")
# RSS 요약으로 본문 위치를 찾을 때 쓰는 기준 길이(공백·구두점 제외 글자 수).
_SUMMARY_ANCHOR_MIN = 20
_SUMMARY_ANCHOR_MAX = 150
_STRUCTURE_HINT_KEYS = ("view", "artcl", "content", "cont", "board", "bbs", "attach", "file")


def _is_hidden_or_share_widget(element) -> bool:
    """숨김 영역이나 공유 위젯은 요약 문구를 되풀이할 수 있어 본문 후보에서 뺀다."""
    attrs = element.attrs
    if "hidden" in attrs or attrs.get("aria-hidden") == "true":
        return True
    if "display:none" in str(attrs.get("style", "")).replace(" ", "").lower():
        return True
    names = " ".join([*attrs.get("class", []), str(attrs.get("id", ""))]).lower()
    return any(marker in names for marker in _HIDDEN_MARKERS)


def _find_body_by_summary(soup, rss_summary: str):
    """RSS 요약 앞부분을 담은 가장 작은 블록을 본문 영역으로 본다.

    RSS 요약은 본문 앞부분을 그대로 옮긴 것이라, 게시판 스킨의 class 이름을 몰라도
    본문 위치를 찾을 수 있다. 너무 짧은 요약은 제목·메뉴와 헷갈릴 수 있어 쓰지 않는다.
    요약을 담은 가지만 따라 내려가므로 메뉴가 큰 페이지도 전체를 반복해 읽지 않는다.
    """
    anchor = normalize_for_match(rss_summary)[:_SUMMARY_ANCHOR_MAX]
    if len(anchor) < _SUMMARY_ANCHOR_MIN:
        return None
    best = None
    best_length = 0
    stack = [soup.body or soup]
    while stack:
        node = stack.pop()
        for child in node.find_all(True, recursive=False):
            if _is_hidden_or_share_widget(child):
                continue
            text = normalize_for_match(child.get_text(" "))
            if anchor not in text:
                continue
            if child.name in _BODY_BLOCK_TAGS and (best is None or len(text) < best_length):
                best, best_length = child, len(text)
            stack.append(child)
    return best


def _find_body(soup, rss_summary: str):
    content = soup.find("div", class_=BOARD_CONTENT_CLASS)
    if content is not None:
        return content, BOARD_CONTENT_CLASS
    content = _find_body_by_summary(soup, rss_summary)
    if content is not None:
        return content, "rss-summary"
    for selector in _BODY_SELECTORS:
        content = soup.select_one(selector)
        if content is not None:
            return content, selector
    return None, "none"


def page_structure_hint(soup) -> str:
    """본문을 찾지 못했을 때 로그로 마크업을 짐작할 수 있도록 제목과 주요 class를 요약한다."""
    title = soup.title.get_text(" ", strip=True)[:60] if soup.title else ""
    classes: list[str] = []
    for element in soup.find_all(["div", "dl", "ul", "section", "article"], class_=True):
        for name in element.get("class", []):
            lowered = name.lower()
            if name not in classes and any(key in lowered for key in _STRUCTURE_HINT_KEYS):
                classes.append(name)
    downloads = sum("/download.do" in a_tag["href"] for a_tag in soup.find_all("a", href=True))
    return f"title={title!r}, download 링크 {downloads}개, class={classes[:12]}"


def parse_article_page(
    html: str,
    *,
    base_url: str,
    allowed_hosts: set[str],
    rss_summary: str = "",
) -> ArticlePage | None:
    """상세 페이지 HTML에서 본문·이미지·첨부를 읽는다. 둘 다 없으면 ``None``."""
    soup = BeautifulSoup(html, "lxml")
    attachments = _extract_attachments(soup, base_url, allowed_hosts)
    content, source = _find_body(soup, rss_summary)
    if content is None:
        if not attachments:
            return None
        return ArticlePage("", [], attachments, source)
    image_urls = _extract_image_urls(
        content,
        base_url,
        soup=soup,
        allowed_hosts=allowed_hosts,
    )
    text = _html_to_markdown(content)
    return ArticlePage(text[:MAX_ARTICLE_BODY_LENGTH], image_urls, attachments, source)


@dataclass(frozen=True)
class _BodyFetchOutcome:
    page: ArticlePage | None
    from_cache: bool = False
    not_modified: bool = False
    robots_disallowed: bool = False
    structure_hint: str | None = None


async def _fetch_article_body_outcome(
    session: aiohttp.ClientSession,
    url: str,
    ssl_context: ssl.SSLContext,
    base_url: str,
    semaphore: asyncio.Semaphore,
    allowed_hosts: set[str],
    rss_summary: str = "",
    *,
    content_cache: ContentCache | None = None,
    force_refresh: bool = False,
    rate_limiter: HostRateLimiter | None = None,
    robots_checker: RobotsChecker | None = None,
    max_retries: int = DEFAULT_RETRY_ATTEMPTS,
) -> _BodyFetchOutcome:
    """게시물 상세 HTML을 캐시·조건부 요청·속도 제한과 함께 읽어 파싱 결과를 반환한다."""
    try:
        cached = content_cache.get(url) if content_cache is not None else None
        if cached is not None and not force_refresh:
            html = cached.data.decode("utf-8", errors="replace")
            page = parse_article_page(
                html,
                base_url=base_url,
                allowed_hosts=allowed_hosts,
                rss_summary=rss_summary,
            )
            hint = page_structure_hint(BeautifulSoup(html, "lxml")) if page is None else None
            return _BodyFetchOutcome(page=page, from_cache=True, structure_hint=hint)

        conditional_headers: dict[str, str] = {}
        if cached is not None and force_refresh:
            if cached.etag:
                conditional_headers["If-None-Match"] = cached.etag
            if cached.last_modified:
                conditional_headers["If-Modified-Since"] = cached.last_modified

        meta: dict[str, Any] = {}
        async with semaphore:
            html_data = await download_bytes(
                session,
                url,
                ssl_context=ssl_context,
                timeout=ARTICLE_BODY_TIMEOUT,
                allowed_hosts=allowed_hosts,
                max_size=MAX_ARTICLE_HTML_SIZE,
                headers=conditional_headers or None,
                response_meta=meta,
                rate_limiter=rate_limiter,
                robots_checker=robots_checker,
                max_retries=max_retries,
            )
        if meta.get("robots_disallowed"):
            return _BodyFetchOutcome(page=None, robots_disallowed=True)
        if meta.get("not_modified") and cached is not None:
            html = cached.data.decode("utf-8", errors="replace")
            page = parse_article_page(
                html,
                base_url=base_url,
                allowed_hosts=allowed_hosts,
                rss_summary=rss_summary,
            )
            hint = page_structure_hint(BeautifulSoup(html, "lxml")) if page is None else None
            return _BodyFetchOutcome(page=page, not_modified=True, structure_hint=hint)
        if html_data is None:
            return _BodyFetchOutcome(page=None)

        if content_cache is not None:
            content_cache.put(
                url,
                html_data,
                content_type=str(meta.get("content_type") or "text/html"),
                etag=meta.get("etag"),
                last_modified=meta.get("last_modified"),
            )

        html = html_data.decode("utf-8", errors="replace")
        page = parse_article_page(
            html,
            base_url=base_url,
            allowed_hosts=allowed_hosts,
            rss_summary=rss_summary,
        )
        if page is None:
            hint = page_structure_hint(BeautifulSoup(html, "lxml"))
            # 오류 페이지처럼 본문도 첨부도 없는 응답은 실패로 본다. 게시판 스킨이 바뀌어도
            # 원인을 알 수 있게 페이지 구조를 함께 남긴다.
            logger.warning("본문 영역을 찾지 못했습니다 - %s (%s)", url, hint)
            return _BodyFetchOutcome(page=None, structure_hint=hint)
        return _BodyFetchOutcome(page=page)
    except Exception as e:
        logger.warning("본문 크롤링 실패 - %s: %s", url, e)
        return _BodyFetchOutcome(page=None)


async def _fetch_article_body_async(
    session: aiohttp.ClientSession,
    url: str,
    ssl_context: ssl.SSLContext,
    base_url: str,
    semaphore: asyncio.Semaphore,
    allowed_hosts: set[str],
    rss_summary: str = "",
) -> ArticlePage | None:
    """게시물 페이지에서 본문 텍스트, 이미지 URL, 첨부파일 정보를 크롤링한다.

    페이지를 받지 못했거나 본문·첨부를 모두 찾지 못하면 ``None``을 반환한다. 이 경우를
    빈 본문으로 취급하면 이전 상세 지문과 달라져 수정 공지로 오탐하게 된다.
    """
    outcome = await _fetch_article_body_outcome(
        session,
        url,
        ssl_context,
        base_url,
        semaphore,
        allowed_hosts,
        rss_summary,
    )
    return outcome.page


def _merge_description(rss_body: str, crawled_body: str) -> str:
    """RSS 요약과 크롤된 본문을 병합하고 한쪽에 이미 들어 있는 내용은 되풀이하지 않는다.

    RSS 요약은 공백이 한 칸으로 합쳐지고 상세 본문은 줄바꿈·목록·표 기호가 있어
    문자열을 그대로 비교하면 같은 내용도 달라 보인다. 공백·구두점을 무시하고
    비교해야 같은 본문이 두 번 들어가 모델 입력을 낭비하지 않는다.
    """
    if not crawled_body:
        return rss_body  # 크롤 실패 → RSS 유지
    normalized_rss = normalize_for_match(rss_body)
    normalized_crawled = normalize_for_match(crawled_body)
    if normalized_rss in normalized_crawled:
        return crawled_body[:MAX_ARTICLE_BODY_LENGTH]
    if normalized_crawled in normalized_rss:
        return rss_body[:MAX_ARTICLE_BODY_LENGTH]
    return f"{rss_body}\n{crawled_body}"[:MAX_ARTICLE_BODY_LENGTH]


async def enrich_articles_with_body_detailed(
    articles: list[Article],
    config: dict,
    *,
    content_cache: ContentCache | str | Path | None = None,
    refresh_keys: set[str] | None = None,
    rate_limiter: HostRateLimiter | None = None,
    robots_checker: RobotsChecker | None = None,
    max_retries: int = DEFAULT_RETRY_ATTEMPTS,
) -> EnrichmentResult:
    """공지 본문·이미지·첨부를 예의 있게 보강하고 캐시 적중·구조 변경 이벤트를 함께 반환한다."""
    if not articles:
        return EnrichmentResult(set())

    ssl_context = ssl_context_from_config(config)
    base_url = config["settings"]["base_url"]
    semaphore = asyncio.Semaphore(MAX_CONCURRENT_BODY_FETCHES)
    allowed_hosts = allowed_hosts_from_config(config)
    cache = resolve_content_cache(content_cache)
    limiter = rate_limiter or HostRateLimiter()
    robots = robots_checker or RobotsChecker()
    refresh_set = refresh_keys or set()

    link_articles = [a for a in articles if a.link]
    # 같은 실행 안에서 동일 URL이 중복 요청되지 않도록 URL별 결과를 공유한다.
    in_flight: dict[tuple[str, bool], asyncio.Task[_BodyFetchOutcome]] = {}

    async def fetch_for_article(
        session: aiohttp.ClientSession,
        article: Article,
    ) -> _BodyFetchOutcome:
        force_refresh = article.key in refresh_set
        dedup_key = (article.link, force_refresh)
        task = in_flight.get(dedup_key)
        if task is None:
            task = asyncio.create_task(
                _fetch_article_body_outcome(
                    session,
                    article.link,
                    ssl_context,
                    base_url_of(article.link) or base_url,
                    semaphore,
                    allowed_hosts,
                    article.description or "",
                    content_cache=cache,
                    force_refresh=force_refresh,
                    rate_limiter=limiter,
                    robots_checker=robots,
                    max_retries=max_retries,
                )
            )
            in_flight[dedup_key] = task
        return await task

    async with aiohttp.ClientSession(headers=DEFAULT_HEADERS) as session:
        results = await asyncio.gather(
            *(fetch_for_article(session, a) for a in link_articles),
            return_exceptions=True,
        )

    enriched: set[str] = set()
    sources: dict[str, int] = {}
    events: list[CrawlerEvent] = []
    cache_hits = 0
    not_modified_hits = 0
    fetched_urls: set[str] = set()
    failed_count = 0

    for article, result in zip(link_articles, results, strict=True):
        if isinstance(result, BaseException):
            logger.warning("본문 크롤링 예외 - %s: %s", article.link, result)
            failed_count += 1
            continue
        if result.robots_disallowed:
            failed_count += 1
            events.append(
                CrawlerEvent(
                    kind="robots_disallowed",
                    board_name=article.board_name,
                    board_id=article.board_id,
                    url=article.link,
                    message=f"{article.board_name} 상세 페이지가 robots.txt로 차단되었습니다.",
                    severity="warning",
                    details={"article_key": article.key},
                )
            )
            continue
        if result.from_cache:
            cache_hits += 1
        elif result.not_modified:
            not_modified_hits += 1
        elif result.page is not None or result.structure_hint is not None:
            fetched_urls.add(article.link)

        if result.page is None:
            failed_count += 1
            if result.structure_hint is not None:
                events.append(
                    CrawlerEvent(
                        kind="structure_changed",
                        board_name=article.board_name,
                        board_id=article.board_id,
                        url=article.link,
                        message=f"{article.board_name} 상세 페이지에서 본문·첨부 영역을 찾지 못했습니다.",
                        severity="warning",
                        details={
                            "article_key": article.key,
                            "hint": result.structure_hint,
                        },
                    )
                )
            continue

        page = result.page
        enriched.add(article.key)
        sources[page.body_source] = sources.get(page.body_source, 0) + 1
        article.description = _merge_description(article.description or "", page.body)
        article.images = list(page.images)
        article.attachments = list(page.attachments)
        if article.attachment_count and not page.attachments:
            logger.warning(
                "RSS에는 첨부 %d개가 있지만 상세 페이지에서 찾지 못했습니다 - %s",
                article.attachment_count,
                article.link,
            )
            events.append(
                CrawlerEvent(
                    kind="structure_changed",
                    board_name=article.board_name,
                    board_id=article.board_id,
                    url=article.link,
                    message=(
                        f"{article.board_name} RSS 첨부 {article.attachment_count}건을 "
                        "상세 페이지에서 찾지 못했습니다."
                    ),
                    severity="warning",
                    details={
                        "article_key": article.key,
                        "expected_attachments": article.attachment_count,
                    },
                )
            )
        if page.attachments:
            logger.debug(
                "첨부파일 %d건 발견 - %s: %s",
                len(page.attachments),
                article.title,
                ", ".join(att.filename for att in page.attachments),
            )
    fetched_count = len(fetched_urls)
    if sources:
        logger.info(
            "상세 본문 %d/%d건 확인 (캐시 %d, 304 %d, 신규수집 %d, 본문 영역: %s)",
            len(enriched),
            len(link_articles),
            cache_hits,
            not_modified_hits,
            fetched_count,
            sources,
        )
    return EnrichmentResult(
        enriched_keys=enriched,
        events=events,
        cache_hits=cache_hits,
        not_modified_hits=not_modified_hits,
        fetched_count=fetched_count,
        failed_count=failed_count,
    )


async def enrich_articles_with_body(
    articles: list[Article],
    config: dict,
    *,
    content_cache: ContentCache | str | Path | None = None,
    refresh_keys: set[str] | None = None,
    rate_limiter: HostRateLimiter | None = None,
    robots_checker: RobotsChecker | None = None,
    events: list[CrawlerEvent] | None = None,
    max_retries: int = DEFAULT_RETRY_ATTEMPTS,
) -> set[str]:
    """공지 본문·이미지·첨부를 크롤링해 채우고, 성공한 공지 key를 반환한다."""
    result = await enrich_articles_with_body_detailed(
        articles,
        config,
        content_cache=content_cache,
        refresh_keys=refresh_keys,
        rate_limiter=rate_limiter,
        robots_checker=robots_checker,
        max_retries=max_retries,
    )
    if events is not None:
        events.extend(result.events)
    return result.enriched_keys


async def check_ssl_health(config: dict) -> bool:
    """건국대 SSL 인증서 상태를 점검하고 결과를 로그로 기록한다."""
    base_url = config.get("settings", {}).get("base_url", "")
    if not base_url:
        return False

    ssl_context = make_ssl_context(ssl_verify=True)
    try:
        async with aiohttp.ClientSession(headers=DEFAULT_HEADERS) as session:
            async with session.get(
                base_url, ssl=ssl_context, timeout=aiohttp.ClientTimeout(total=FEED_FETCH_TIMEOUT)
            ) as resp:
                logger.info(
                    "SSL 인증서 점검 성공 (status=%d). ssl_verify: true로 전환을 권장합니다.",
                    resp.status,
                )
                return True
    except Exception as e:
        logger.info("SSL 인증서 점검 실패 (현재 설정 유지): %s", e)
        return False
