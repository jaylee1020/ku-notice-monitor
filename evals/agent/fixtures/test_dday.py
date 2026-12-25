from datetime import date

from ku_notice_monitor.dday import label


def test_label():
    assert label("12월 28일(월)", "2026-12-20", date(2026, 12, 25)) == "D-3"
    assert label("12월 28일(월)", "2026-12-20", date(2026, 12, 28)) == "오늘 마감"
