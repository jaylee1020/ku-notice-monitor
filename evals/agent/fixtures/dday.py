"""마감까지 남은 날을 카드에 짧게 적는다."""

from datetime import date, datetime

from ku_notice_monitor.deadline import days_left
from ku_notice_monitor.store import KST


def label(deadline: str, published: str, today: date | None = None) -> str:
    """ "D-3"이나 "오늘 마감". 날짜로 읽히지 않는 마감이면 빈 글자."""
    left = days_left(deadline, published, today or datetime.now(KST).date())
    if left is None:
        return ""
    return "오늘 마감" if left == 0 else f"D-{left}"
