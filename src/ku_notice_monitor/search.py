"""저장된 공지 검색: 쿼리 파싱, 필터링, 페이지네이션, 텔레그램 응답 구성."""

from __future__ import annotations

import math
import re
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from html import escape
from typing import Any, Literal

from .constants import MAX_TELEGRAM_MESSAGE_LENGTH
from .storage import NoticeSearchHit, NoticeSearchPage, Storage, User
from .util import KST, to_kst

SEARCH_PAGE_SIZE = 5
SEARCH_MAX_RESULTS = 50
SEARCH_MAX_QUERY_LEN = 200
SEARCH_MAX_KEYWORDS = 8

_TOKEN_RE = re.compile(r'"([^"]*)"|\'([^\']*)\'|(\S+)')
_RELATIVE_PERIOD_RE = re.compile(r"^(\d{1,4})(일|d|주|w|개월|달|m)$", re.IGNORECASE)
_DATE_RANGE_RE = re.compile(r"^(\d{4}-\d{2}-\d{2})\s*(?:~|\.\.)\s*(\d{4}-\d{2}-\d{2})$")
_SINGLE_DATE_RE = re.compile(r"^(\d{4}-\d{2}-\d{2})$")

_PERIOD_PRESETS: tuple[tuple[str, str, int | None], ...] = (
    ("7d", "최근 7일", 7),
    ("30d", "최근 30일", 30),
    ("90d", "최근 90일", 90),
    ("all", "전체 기간", None),
)


@dataclass
class SearchQuery:
    sid: str
    keywords: list[str]
    board_ids: list[int] | None = None
    board_label: str | None = None
    scope: Literal["all", "subscribed"] = "all"
    period_code: str = "all"
    period_label: str = "전체 기간"
    since_ts: float | None = None
    until_ts: float | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "sid": self.sid,
            "keywords": list(self.keywords),
            "board_ids": list(self.board_ids) if self.board_ids is not None else None,
            "board_label": self.board_label,
            "scope": self.scope,
            "period_code": self.period_code,
            "period_label": self.period_label,
            "since_ts": self.since_ts,
            "until_ts": self.until_ts,
        }

    @classmethod
    def from_dict(cls, raw: Any) -> SearchQuery | None:
        if not isinstance(raw, dict):
            return None
        sid = raw.get("sid")
        keywords = raw.get("keywords")
        if not isinstance(sid, str) or not sid or not isinstance(keywords, list):
            return None
        raw_boards = raw.get("board_ids")
        board_ids: list[int] | None = None
        if isinstance(raw_boards, list):
            try:
                board_ids = [int(x) for x in raw_boards]
            except (TypeError, ValueError):
                return None
        scope_val = raw.get("scope", "all")
        scope: Literal["all", "subscribed"] = "subscribed" if scope_val == "subscribed" else "all"
        since_raw = raw.get("since_ts")
        until_raw = raw.get("until_ts")
        return cls(
            sid=sid,
            keywords=[str(k) for k in keywords if isinstance(k, str) and k.strip()][:SEARCH_MAX_KEYWORDS],
            board_ids=board_ids,
            board_label=str(raw["board_label"]) if isinstance(raw.get("board_label"), str) else None,
            scope=scope,
            period_code=str(raw.get("period_code") or "all"),
            period_label=str(raw.get("period_label") or "전체 기간"),
            since_ts=float(since_raw) if isinstance(since_raw, (int, float)) else None,
            until_ts=float(until_raw) if isinstance(until_raw, (int, float)) else None,
        )


def _tokenize_query(raw: str) -> list[str]:
    """따옴표 구문을 지원하되 닫히지 않은 따옴표도 예외 없이 리터럴 토큰으로 처리한다."""
    tokens: list[str] = []
    pos = 0
    length = len(raw)
    while pos < length:
        while pos < length and raw[pos].isspace():
            pos += 1
        if pos >= length:
            break
        ch = raw[pos]
        if ch in {'"', "'"}:
            end = raw.find(ch, pos + 1)
            if end != -1 and (end + 1 == length or raw[end + 1].isspace()):
                inner = raw[pos + 1 : end].strip()
                if inner:
                    tokens.append(inner)
                pos = end + 1
                continue
        next_ws = pos
        while next_ws < length and not raw[next_ws].isspace():
            next_ws += 1
        token = raw[pos:next_ws].strip()
        if token:
            tokens.append(token)
        pos = next_ws
    return tokens


def _resolve_board_filter(raw_value: str, boards: dict[int, str]) -> tuple[list[int], str] | None:
    cleaned = raw_value.strip()
    if not cleaned:
        return None
    if cleaned.isdecimal():
        bid = int(cleaned)
        if bid in boards:
            return [bid], boards[bid]
        return None
    lowered = cleaned.casefold()
    exact = [(bid, name) for bid, name in boards.items() if name.casefold() == lowered]
    if exact:
        bid, name = exact[0]
        return [bid], name
    partial = [(bid, name) for bid, name in boards.items() if lowered in name.casefold()]
    if not partial:
        return None
    if len(partial) == 1:
        bid, name = partial[0]
        return [bid], name
    return [bid for bid, _ in partial], f"{cleaned} ({len(partial)}개 게시판)"


def _kst_day_start(day: date) -> float:
    return datetime(day.year, day.month, day.day, 0, 0, 0, tzinfo=KST).timestamp()


def _kst_day_end(day: date) -> float:
    return datetime(day.year, day.month, day.day, 23, 59, 59, 999999, tzinfo=KST).timestamp()


def resolve_period_preset(code: str, now: datetime) -> tuple[str, str, float | None, float | None] | None:
    local = to_kst(now)
    for preset_code, label, days in _PERIOD_PRESETS:
        if code == preset_code:
            if days is None:
                return preset_code, label, None, None
            since = (local - timedelta(days=days)).timestamp()
            return preset_code, label, since, None
    return None


def _parse_period_filter(raw_value: str, now: datetime) -> tuple[str, str, float | None, float | None] | None:
    cleaned = raw_value.strip()
    if not cleaned:
        return None
    lowered = cleaned.casefold()
    local = to_kst(now)

    if lowered in {"전체", "all", "무제한"}:
        return "all", "전체 기간", None, None
    if lowered in {"오늘", "today"}:
        return "custom", "오늘", _kst_day_start(local.date()), None
    if lowered in {"어제", "yesterday"}:
        day = local.date() - timedelta(days=1)
        return "custom", "어제", _kst_day_start(day), _kst_day_end(day)

    rel = _RELATIVE_PERIOD_RE.match(cleaned)
    if rel:
        amount = int(rel.group(1))
        unit = rel.group(2).lower()
        if amount <= 0:
            return None
        if unit in {"일", "d"} and amount <= 3650:
            code = f"{amount}d" if amount in {7, 30, 90} else "custom"
            return code, f"최근 {amount}일", (local - timedelta(days=amount)).timestamp(), None
        if unit in {"주", "w"} and amount <= 520:
            return "custom", f"최근 {amount}주", (local - timedelta(days=amount * 7)).timestamp(), None
        if unit in {"개월", "달", "m"} and amount <= 120:
            return "custom", f"최근 {amount}개월", (local - timedelta(days=amount * 30)).timestamp(), None
        return None

    date_range = _DATE_RANGE_RE.match(cleaned)
    if date_range:
        try:
            start_day = date.fromisoformat(date_range.group(1))
            end_day = date.fromisoformat(date_range.group(2))
        except ValueError:
            return None
        if start_day > end_day:
            return None
        return (
            "custom",
            f"{start_day.isoformat()} ~ {end_day.isoformat()}",
            _kst_day_start(start_day),
            _kst_day_end(end_day),
        )

    single = _SINGLE_DATE_RE.match(cleaned)
    if single:
        try:
            start_day = date.fromisoformat(single.group(1))
        except ValueError:
            return None
        return "custom", f"{start_day.isoformat()} 이후", _kst_day_start(start_day), None

    return None


def parse_search_query(
    raw: str,
    boards: dict[int, str],
    now: datetime,
    *,
    sid: str,
) -> tuple[SearchQuery | None, str | None]:
    """/search 인자를 파싱해 SearchQuery 또는 한국어 오류 메시지를 반환한다."""
    cleaned = raw.replace("\x00", "").strip()
    if not cleaned:
        return None, None
    if len(cleaned) > SEARCH_MAX_QUERY_LEN:
        return None, f"검색어가 너무 깁니다. {SEARCH_MAX_QUERY_LEN}자 이내로 입력해 주세요."

    tokens = _tokenize_query(cleaned)
    if not tokens:
        return None, None

    keywords: list[str] = []
    board_ids: list[int] | None = None
    board_label: str | None = None
    scope: Literal["all", "subscribed"] = "all"
    period_code = "all"
    period_label = "전체 기간"
    since_ts: float | None = None
    until_ts: float | None = None

    for token in tokens:
        key, sep, value = token.partition(":")
        key_lower = key.casefold()
        if sep and key_lower in {"게시판", "board", "b"}:
            resolved = _resolve_board_filter(value, boards)
            if resolved is None:
                sample = ", ".join(list(boards.values())[:5])
                return (
                    None,
                    f"게시판 '{value}'을(를) 찾지 못했습니다.\n"
                    f"예: 게시판:학사공지, 게시판:장학, 게시판:234\n"
                    f"참고 게시판: {sample}",
                )
            board_ids, board_label = resolved
            continue

        if sep and key_lower in {"기간", "period", "days", "d"}:
            parsed_period = _parse_period_filter(value, now)
            if parsed_period is None:
                return (
                    None,
                    f"기간 형식 '{value}'을(를) 인식하지 못했습니다.\n"
                    "예: 기간:7일, 기간:30일, 기간:2주, 기간:2026-12-01~2026-12-19, 기간:전체",
                )
            period_code, period_label, since_ts, until_ts = parsed_period
            continue

        if sep and key_lower in {"범위", "scope"}:
            val_lower = value.strip().casefold()
            if val_lower in {"구독", "내구독", "my", "subscribed"}:
                scope = "subscribed"
                continue
            if val_lower in {"전체", "all"}:
                scope = "all"
                continue
            return None, "범위는 '범위:구독' 또는 '범위:전체'로 입력해 주세요."

        keywords.append(token)

    if len(keywords) > SEARCH_MAX_KEYWORDS:
        return None, f"검색 키워드는 최대 {SEARCH_MAX_KEYWORDS}개까지 입력할 수 있습니다."

    if not keywords and board_ids is None and since_ts is None and until_ts is None:
        return None, None

    return (
        SearchQuery(
            sid=sid,
            keywords=keywords,
            board_ids=board_ids,
            board_label=board_label,
            scope=scope,
            period_code=period_code,
            period_label=period_label,
            since_ts=since_ts,
            until_ts=until_ts,
        ),
        None,
    )


def search_help_payload(sid: str) -> dict[str, Any]:
    """인자 없이 /search 를 입력했을 때 안내 문구와 빠른 검색 버튼을 반환한다."""
    text = (
        "🔎 <b>저장된 공지 검색</b>\n\n"
        "키워드·게시판·기간을 조합해 저장된 공지를 찾을 수 있습니다.\n\n"
        "사용 예시:\n"
        "· <code>/search 장학금</code>\n"
        "· <code>/search 수강신청 게시판:학사공지</code>\n"
        "· <code>/search 인턴 기간:30일</code>\n"
        "· <code>/search 교환학생 게시판:국제 기간:2026-12-01~2026-12-19</code>\n\n"
        "지원 기간: <code>오늘</code> · <code>7일</code> · <code>30일</code> · <code>2주</code> · "
        "<code>1개월</code> · <code>YYYY-MM-DD~YYYY-MM-DD</code> · <code>전체</code>"
    )
    rows = [
        [
            {"text": "📌 내 구독 · 최근 7일", "callback_data": f"srch:q:{sid}:my:7d"},
            {"text": "📌 내 구독 · 최근 30일", "callback_data": f"srch:q:{sid}:my:30d"},
        ],
        [
            {"text": "🌐 전체 게시판 · 최근 7일", "callback_data": f"srch:q:{sid}:all:7d"},
            {"text": "🌐 전체 게시판 · 최근 30일", "callback_data": f"srch:q:{sid}:all:30d"},
        ],
    ]
    return {
        "text": text,
        "parse_mode": "HTML",
        "link_preview_options": {"is_disabled": True},
        "reply_markup": {"inline_keyboard": rows},
    }


def _compact(value: str, limit: int) -> str:
    clean = re.sub(r"\s+", " ", value).strip()
    if len(clean) <= limit:
        return clean
    return clean[: limit - 1].rstrip() + "…"


def _format_hit_date(hit: NoticeSearchHit) -> str:
    if hit.published_at is not None:
        return datetime.fromtimestamp(hit.published_at, KST).strftime("%Y-%m-%d")
    if hit.pub_date:
        return _compact(hit.pub_date, 16)
    return ""


def _format_hit(index: int, hit: NoticeSearchHit) -> str:
    title = escape(_compact(hit.title or "(제목 없음)", 110), quote=True)
    if hit.url.startswith(("http://", "https://")):
        url = escape(hit.url, quote=True)
        head = f'<b>{index}.</b> <a href="{url}">{title}</a>'
    else:
        head = f"<b>{index}.</b> {title}"

    meta_parts = [escape(_compact(hit.board_name, 30), quote=True)]
    date_label = _format_hit_date(hit)
    if date_label:
        meta_parts.append(escape(date_label, quote=True))
    if hit.deadline:
        meta_parts.append(f"마감 {escape(_compact(hit.deadline, 20), quote=True)}")
    lines = [head, " · ".join(meta_parts)]
    if hit.summary and hit.summary.strip() != hit.title.strip():
        lines.append(escape(_compact(hit.summary, 110), quote=True))
    return "\n".join(lines)


def _query_summary_line(query: SearchQuery) -> str:
    parts: list[str] = []
    if query.keywords:
        joined = " ".join(query.keywords)
        parts.append(f"키워드: {escape(_compact(joined, 60), quote=True)}")
    if query.board_label:
        parts.append(f"게시판: {escape(_compact(query.board_label, 40), quote=True)}")
    elif query.scope == "subscribed":
        parts.append("게시판: 내 구독 게시판")
    else:
        parts.append("게시판: 전체")
    parts.append(f"기간: {escape(query.period_label, quote=True)}")
    return " · ".join(parts)


def execute_search(
    db: Storage,
    user: User,
    query: SearchQuery,
    boards: dict[int, str],
    *,
    page: int = 0,
    page_size: int = SEARCH_PAGE_SIZE,
    max_results: int = SEARCH_MAX_RESULTS,
) -> NoticeSearchPage:
    effective_boards: list[int] | None
    if query.board_ids is not None:
        effective_boards = query.board_ids
    elif query.scope == "subscribed":
        effective_boards = sorted(user.boards)
    else:
        effective_boards = None

    return db.search_notices(
        keywords=query.keywords,
        board_ids=effective_boards,
        board_names=boards,
        since_ts=query.since_ts,
        until_ts=query.until_ts,
        page=page,
        page_size=page_size,
        max_results=max_results,
    )


def render_search_response(
    query: SearchQuery,
    result: NoticeSearchPage,
    *,
    has_subscribed_boards: bool,
) -> dict[str, Any]:
    """검색 결과 페이지와 인라인 키보드(페이지 넘김·기간·범위 필터)를 구성한다."""
    cond_line = _query_summary_line(query)
    rows: list[list[dict[str, str]]] = []

    if result.total_matches == 0:
        lines = [
            "🔎 <b>공지 검색 결과 (0건)</b>",
            f"조건: {cond_line}",
            "",
            "조건에 맞는 저장된 공지가 없습니다.",
            "키워드를 줄이거나 게시판·기간 범위를 넓혀 다시 검색해 보세요.",
        ]
        relax_row: list[dict[str, str]] = []
        if query.period_code != "all":
            relax_row.append({"text": "📅 전체 기간으로 검색", "callback_data": f"srch:f:{query.sid}:all"})
        if query.board_ids is not None or query.scope == "subscribed":
            relax_row.append({"text": "🌐 전체 게시판에서 검색", "callback_data": f"srch:s:{query.sid}:all"})
        if relax_row:
            rows.append(relax_row)
        return {
            "text": "\n".join(lines),
            "parse_mode": "HTML",
            "link_preview_options": {"is_disabled": True},
            **({"reply_markup": {"inline_keyboard": rows}} if rows else {}),
        }

    displayed_total = min(result.total_matches, result.max_results)
    total_pages = max(1, math.ceil(displayed_total / result.page_size))
    header = f"🔎 <b>공지 검색 결과 ({result.total_matches}건)</b>"
    if total_pages > 1:
        header += f" · {result.page + 1}/{total_pages}페이지"

    lines = [header, f"조건: {cond_line}"]
    if result.capped:
        lines.append(
            f"⚠️ 검색 결과가 <b>{result.total_matches}건</b>으로 너무 많아 최근 {result.max_results}건만 표시합니다.\n"
            "키워드를 더 구체적으로 적거나 게시판·기간(예: 기간:7일, 게시판:학사공지)을 좁혀 보세요."
        )

    start_num = result.page * result.page_size + 1
    body_blocks: list[str] = []
    prefix_text = "\n".join(lines) + "\n\n"
    budget = (MAX_TELEGRAM_MESSAGE_LENGTH - len(prefix_text)) // max(1, len(result.items)) - 2
    for offset, hit in enumerate(result.items):
        block = _format_hit(start_num + offset, hit)
        if len(block) > budget:
            # Preserve every result on this page even for long URLs or expanded HTML entities.
            title = escape(_compact(hit.title or "(제목 없음)", max(2, (budget - 24) // 6)))
            block = f"<b>{start_num + offset}.</b> {title}"
            if hit.url.startswith(("https://", "http://")):
                linked = f'<a href="{escape(hit.url)}">{block}</a>'
                if len(linked) <= budget:
                    block = linked
        body_blocks.append(block)
    text = prefix_text + "\n\n".join(body_blocks)

    if total_pages > 1:
        nav_row: list[dict[str, str]] = []
        if result.page > 0:
            nav_row.append({"text": "⬅️ 이전", "callback_data": f"srch:p:{query.sid}:{result.page - 1}"})
        nav_row.append({"text": f"{result.page + 1}/{total_pages}", "callback_data": "srch:noop"})
        if result.page + 1 < total_pages:
            nav_row.append({"text": "다음 ➡️", "callback_data": f"srch:p:{query.sid}:{result.page + 1}"})
        rows.append(nav_row)

    period_row = [
        {
            "text": ("✅ " if query.period_code == code else "") + label.replace("최근 ", ""),
            "callback_data": f"srch:f:{query.sid}:{code}",
        }
        for code, label, _ in _PERIOD_PRESETS
    ]
    rows.append(period_row)

    if query.board_ids is None and has_subscribed_boards:
        rows.append(
            [
                {
                    "text": ("✅ " if query.scope == "all" else "▫️ ") + "전체 게시판",
                    "callback_data": f"srch:s:{query.sid}:all",
                },
                {
                    "text": ("✅ " if query.scope == "subscribed" else "▫️ ") + "내 구독만",
                    "callback_data": f"srch:s:{query.sid}:my",
                },
            ]
        )

    return {
        "text": text,
        "parse_mode": "HTML",
        "link_preview_options": {"is_disabled": True},
        "reply_markup": {"inline_keyboard": rows},
    }
