"""여러 모듈이 공유하는 시간·텍스트 도우미."""

import re
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

# GitHub Actions 러너는 UTC이므로 사용자 기준 날짜 판단은 항상 KST로 한다.
KST = ZoneInfo("Asia/Seoul")

_NON_WORD = re.compile(r"[^0-9a-z가-힣]+")
_QUIET_HOURS_RE = re.compile(
    r"^\s*(\d{1,2})(?::00|시)?\s*(?:[-~\s]+)\s*(\d{1,2})(?::00|시)?\s*$"
)


def now_kst() -> datetime:
    return datetime.now(KST)


def to_kst(value: datetime) -> datetime:
    """datetime을 한국 시각(KST)으로 통일한다. 시간대가 없으면 KST로 간주한다."""
    return value.astimezone(KST) if value.tzinfo else value.replace(tzinfo=KST)


def is_quiet_now(now: datetime, quiet_start: int | None, quiet_end: int | None) -> bool:
    """현재 시각(KST 기준)이 방해금지 시간대에 속하는지 판단한다."""
    if quiet_start is None or quiet_end is None or quiet_start == quiet_end:
        return False
    local = to_kst(now)
    hour = local.hour
    if quiet_start > quiet_end:
        return hour >= quiet_start or hour < quiet_end
    return quiet_start <= hour < quiet_end


def next_unmuted_timestamp(now: datetime, quiet_start: int | None, quiet_end: int | None) -> float:
    """방해금지 시간 중이면 해제 시각(KST)의 Unix 타임스탬프를, 아니면 0.0을 반환한다."""
    if quiet_start is None or quiet_end is None or quiet_start == quiet_end:
        return 0.0
    local = to_kst(now)
    if not is_quiet_now(local, quiet_start, quiet_end):
        return 0.0
    end_today = local.replace(hour=quiet_end, minute=0, second=0, microsecond=0)
    if quiet_start > quiet_end and local.hour >= quiet_start:
        end_dt = end_today + timedelta(days=1)
    else:
        end_dt = end_today
    return end_dt.timestamp()


def format_quiet_hours(quiet_start: int | None, quiet_end: int | None) -> str:
    """방해금지 시간을 사람이 읽기 좋은 문자열로 표현한다."""
    if quiet_start is None or quiet_end is None or quiet_start == quiet_end:
        return "꺼짐"
    return f"{quiet_start:02d}:00 ~ {quiet_end:02d}:00 (KST)"


def parse_quiet_hours(raw: str) -> tuple[int, int] | None:
    """'23 07', '23-07', '23:00~07:00', '23시~7시', '22 24' 형식을 (start, end) 시간으로 파싱한다."""
    match = _QUIET_HOURS_RE.match(raw)
    if not match:
        return None
    start, end = int(match.group(1)), int(match.group(2))
    if end == 24:
        end = 0
    if not (0 <= start <= 23 and 0 <= end <= 23) or start == end:
        return None
    return start, end


def parse_notice_timestamp(value: str | None) -> float | None:
    """공지 게시일 문자열(RSS/HTML/ISO)을 KST 기준 Unix 타임스탬프로 변환한다."""
    if not value or not isinstance(value, str):
        return None
    cleaned = value.strip()
    if not cleaned:
        return None
    try:
        parsed = datetime.fromisoformat(cleaned.replace("Z", "+00:00"))
        return to_kst(parsed).timestamp()
    except ValueError:
        pass
    base = cleaned.split(".")[0].strip()
    for candidate, fmt in (
        (base.replace("T", " "), "%Y-%m-%d %H:%M:%S"),
        (base.replace("T", " "), "%Y-%m-%d %H:%M"),
        (cleaned.replace(".", "-").replace("/", "-").rstrip("-"), "%Y-%m-%d"),
    ):
        try:
            return datetime.strptime(candidate, fmt).replace(tzinfo=KST).timestamp()
        except ValueError:
            continue
    return None


def parse_iso_date(value: object) -> date | None:
    """ISO 날짜 문자열(YYYY-MM-DD)을 ``date``로 변환한다."""
    if not isinstance(value, str):
        return None
    try:
        return date.fromisoformat(value)
    except ValueError:
        return None


def parse_kst_datetime(value: object) -> datetime | None:
    """ISO 시각 문자열을 KST ``datetime``으로 변환한다. 시간대가 없으면 KST로 간주한다."""
    if not isinstance(value, str):
        return None
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return None
    return parsed.replace(tzinfo=KST) if parsed.tzinfo is None else parsed.astimezone(KST)


def normalize_for_match(value: str) -> str:
    """공백·구두점·대소문자 차이를 무시하고 원문 포함 여부를 비교하기 위해 정규화한다."""
    return _NON_WORD.sub("", value.lower())


def is_grounded(quote: str, normalized_source: str, *, min_length: int = 2) -> bool:
    """인용이 정규화된 원문에 실제로 들어 있는지 확인한다.

    구두점만 있는 인용은 정규화하면 빈 문자열이 되어 어디에나 포함되므로 거부한다.
    """
    normalized = normalize_for_match(quote)
    return len(normalized) >= min_length and normalized in normalized_source
