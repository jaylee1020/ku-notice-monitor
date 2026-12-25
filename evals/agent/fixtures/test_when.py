from datetime import date

from ku_notice_monitor.when import read

WEDNESDAY = date(2026, 12, 23)


def test_weekday_of_this_or_next_week():
    assert read("이번 주 금요일까지 제출", WEDNESDAY) == date(2026, 12, 25)
    assert read("다음 주 월요일까지 신청", WEDNESDAY) == date(2026, 12, 28)
    assert read("다음주 월요일까지 신청", WEDNESDAY) == date(2026, 12, 28)
