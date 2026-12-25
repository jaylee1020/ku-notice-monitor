"""“이번 주 금요일까지”처럼 날짜 없이 적은 마감을 날짜로 바꾼다."""

import re
from datetime import date, timedelta

_DAYS = "월화수목금토일"
_WEEK_RE = re.compile(r"(이번|다음) ?주 ([월화수목금토일])요일")


def read(text: str, published: date) -> date | None:
    """게시한 주를 기준으로 읽는다. 한 주는 월요일에 시작한다. 읽지 못하면 None."""
    m = _WEEK_RE.search(text)
    if not m:
        return None
    monday = published - timedelta(days=published.weekday())
    return monday + timedelta(days=_DAYS.index(m[2]), weeks=1 if m[1] == "다음" else 0)
