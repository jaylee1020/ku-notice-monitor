"""공지에서 신청 마감을 읽어 "2027년 1월 11일(월) 16:00"처럼 한 모양으로 적는다."""

import re
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import date, timedelta

WEEKDAYS = "월화수목금토일"
BY_GRADE = "학년마다 달라요. 원문에서 확인해 주세요."

_TIME = r"(?:(?:오전|오후|낮|밤)?\s*\d{1,2}\s*(?::\s*\d{2}(?!\d)|시(?:\s*\d{1,2}\s*분)?)|자정|정오)"

_YEAR = r"(?:19|20)\d\d|(?<=['‘’])\d\d|1[3-9]|[2-9]\d"


def _date(k: int) -> str:
    return (
        # 두 자리 연도는 달과 헷갈리지 않는 13 이상만. "11. 6. 18:00"은 2011년이 아니라 11월 6일 18시다.
        rf"(?<![\d.:])(?:['‘’]?(?P<y{k}>{_YEAR})\s*(?:[./-]|년)\s*)?(?P<m{k}>1[0-2]|0?[1-9])\s*(?:[./-]|월)\s*"
        rf"(?P<d{k}>3[01]|[12]\d|0?[1-9])(?!\d)(?:\s*일)?\s*\.?\s*"
        # 학과는 "12/24 목 16:59", "12. 24.목"처럼 괄호 없이도 적는다.
        rf"(?:\(\s*[월화수목금토일](?:요일)?\s*\)|[월화수목금토일](?:요일)?(?![가-힣])\.?)?"
        rf"\s*,?\s*(?P<t{k}>{_TIME})?"
    )


_DAY_ONLY = rf"(?P<dd>3[01]|[12]\d|0?[1-9])\s*(?:일|\.)?\s*\([월화수목금토일]\)\s*(?P<dt>{_TIME})?"
_SPAN_RE = re.compile(
    # 줄머리표 "- 2026. 10. 1."을 끝 날짜로 읽지 않도록, 앞 날짜가 없으면 물결표만 받는다.
    rf"(?:{_date(1)}\s*(?:부터)?\s*(?P<dash>[–-])|(?:{_date(4)})?\s*(?:부터)?\s*(?P<tilde>[~∼～〜]))"
    rf"\s*(?:{_date(2)}|{_DAY_ONLY})(?:\s*까지)?"
    rf"|{_date(3)}\s*(?P<until>까지)?"
)
_ACTION = (
    r"(?:신청|접수|모집|지원|제출|납부|응모|등록|추천|참가\s*신청|원서\s*접수|서류\s*접수|조사|투표|예약|시행)"
)
# "신청 기간", "서류제출기한", "지원 마감"처럼 바로 뒤에 날짜가 오는 말. "활동 기간"과 "지원기간: 1년"은 아니다.
_LABEL_RE = re.compile(
    rf"(?:{_ACTION}\s*(?:서류?\s*)?(?:(?:및|/)\s*[가-힣]+\s*)?(?:기간|기한|마감(?:\s*일)?|일정|일시)?|마감(?:\s*일)?|기한)"
    r"(?:\s*\([^)\d]{1,20}\))?\s*[\])】>]?\s*[:：]?\s*"
)
_STRONG_LABEL_RE = re.compile(r"기간|기한|마감")


@dataclass(frozen=True)
class _Found:
    start: int
    end: int
    day: date
    time: str
    spanned: bool
    until: bool


def _year(raw: str | None, month: int, base: date) -> int:
    if raw:
        return int(raw) if len(raw) == 4 else 2000 + int(raw)
    # 12월 공지의 "1. 15."는 다음 해다.
    return base.year + 1 if month < base.month - 6 else base.year


def _dates(text: str, base: date) -> Iterator[_Found]:
    for m in _SPAN_RE.finditer(text):
        try:
            if m["until"] or m["m3"]:
                month, raw_day, year, time = int(m["m3"]), m["d3"], m["y3"], m["t3"]
            elif m["m2"]:
                month, raw_day, year, time = int(m["m2"]), m["d2"], m["y2"] or None, m["t2"]
            elif m["m1"] or m["m4"]:
                month, raw_day, year, time = int(m["m1"] or m["m4"]), m["dd"], m["y1"] or m["y4"], m["dt"]
            else:
                continue
            day = date(_year(year, month, base), month, int(raw_day))
        except ValueError:
            continue
        until = bool(m["until"]) or text[m.start() : m.end()].rstrip().endswith("까지")
        yield _Found(m.start(), m.end(), day, " ".join((time or "").split()), bool(m["tilde"] or m["dash"]), until)


def show_day(day: date, base: date) -> str:
    year = f"{day.year}년 " if day.year != base.year else ""
    return f"{year}{day.month}월 {day.day}일({WEEKDAYS[day.weekday()]})"


def _show(found: _Found, base: date) -> str:
    text = show_day(found.day, base)
    return f"{text} {found.time}" if found.time else text


def _differs(dates: list[_Found], first: _Found) -> bool:
    """"4학년: 11. 16. ~ 11. 18. / 전학년: 11. 19. ~ 11. 20."처럼 이어지는 마감이 서로 다른가."""
    group = {d.day for d in dates if first.start <= d.start <= first.start + 160 and d.spanned}
    return len(group) > 1


def find_deadline(title: str, body: str, published: str) -> str:
    try:
        base = date.fromisoformat(published[:10])
    except ValueError:
        base = date.today()

    def possible(found: _Found) -> bool:
        return base - timedelta(days=1) <= found.day <= base + timedelta(days=240)

    # 1. 제목: "(12. 22. ~ 1. 20.)", "(~11월 6일)", "(1/11(월) 오전 9시까지)"
    for found in _dates(title, base):
        closed = title[found.end :].lstrip()[:1] in ("", ")", "]", "☆", "★")
        if possible(found) and (found.until or (found.spanned and closed)):
            return _show(found, base)

    # 2. 본문: 신청·접수를 뜻하는 말 바로 뒤의 날짜
    dates = [d for d in _dates(body, base) if possible(d)]
    ranked: list[tuple[int, int, _Found]] = []
    for label in _LABEL_RE.finditer(body):
        after = next((d for d in dates if d.start >= label.end() - 1), None)
        if after is None:
            continue
        between = body[label.end() : after.start]
        grades = re.search(r"[1-6]\s*학년(?!\s*도)", between[:40])
        if len(between) > (40 if grades else 14) or re.search(r"[.!?]\s|발표|면접|활동|운영|시작|이후|조회", between):
            continue
        if grades and _differs(dates, after):
            return BY_GRADE
        strong = bool(_STRONG_LABEL_RE.search(label[0]))
        if after.spanned or after.until or strong:
            ranked.append((0 if strong else 1, label.start(), after))
    if ranked:
        return _show(min(ranked, key=lambda r: r[:2])[2], base)

    # 3. 그 밖의 "12월 31일까지"
    last = next((d for d in dates if d.until), None)
    if last and re.search(r"[1-6]\s*학년(?!\s*도)[^.\n]{0,12}$", body[: last.start]) and _differs(dates, last):
        return BY_GRADE
    return _show(last, base) if last else ""


_PLAIN_RE = re.compile(
    r"부터|까지|이내|마감|신청|접수|제출|모집|지원|응모|등록|원서|서류|기한|기간|일시|일|[\s.,:()]"
)


def tidy(raw: str, published: str) -> str:
    """다른 데서 읽은 마감 문구를 같은 모양으로 적는다.

    날짜 하나로 다 읽은 때만 바꾼다. "예산 소진 시까지", "12. 28. ~ 31.", "1차·2차"처럼 남는 말이 있으면 빈 글자."""
    try:
        base = date.fromisoformat(published[:10])
    except ValueError:
        return ""
    dates = list(_dates(raw, base))
    rest = raw
    for found in reversed(dates):
        rest = rest[: found.start] + " " + rest[found.end :]
    if _PLAIN_RE.sub("", rest):
        return ""
    # "12. 28.부터 1. 5.까지"의 앞 날짜는 마감이 아니다.
    last = [d for d in dates if d.until or d.spanned] or dates
    return _show(last[0], base) if len({d.day for d in last}) == 1 else ""


_SHOWN_RE = re.compile(rf"(?:(\d{{4}})년 )?(\d{{1,2}})월 (\d{{1,2}})일\(([{WEEKDAYS}])\)\s*({_TIME})?")


def _shown(deadline: str | None, published: str | None) -> tuple[date, str] | None:
    """저장된 마감의 날짜와 시각. 예전 판이 원문 그대로 저장한 것도 읽는다."""
    if not deadline or not published:
        return None
    m = _SHOWN_RE.fullmatch(deadline) or _SHOWN_RE.fullmatch(tidy(deadline, published))
    if not m:
        return None
    try:
        year = int(m[1]) if m[1] else date.fromisoformat(published[:10]).year
        day = date(year, int(m[2]), int(m[3]))
    except ValueError:
        return None
    return day, m[5] or ""


def days_left(deadline: str, published: str, today: date) -> int | None:
    """find_deadline이 적은 마감까지 남은 날. 다른 형식의 글이면 None."""
    shown = _shown(deadline, published)
    return (shown[0] - today).days if shown else None


def _minutes(time: str) -> int | None:
    """"18:00", "18시", "오후 6시"는 같은 시각이다."""
    m = re.search(r"(\d{1,2})\s*(?::|시)\s*(\d{1,2})?", time)
    if not m:
        return {"정오": 720, "자정": 1440}.get(time)
    hour = int(m[1])
    if (hour <= 12 and time.startswith("밤")) or (hour < 12 and time.startswith(("오후", "낮"))):
        hour += 12
    return hour * 60 + int(m[2] or 0)


def conflict(a: tuple[str | None, str], b: tuple[str | None, str]) -> bool:
    """두 글의 (마감, 게시일)이 서로 다른 마감을 말하는가. 한쪽이 마감이나 시각을 적지 않았으면 다르다고 할 수 없다."""
    first, second = _shown(*a), _shown(*b)
    if not first or not second:
        return False
    times = {_minutes(time) for _, time in (first, second)} - {None}
    return first[0] != second[0] or len(times) > 1
