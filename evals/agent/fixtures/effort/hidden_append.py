"""글 끝에 덧붙인 말은 알리고, 짧게 저장된 글을 다 읽은 것만으로는 알리지 않는다."""

import pytest

from ku_notice_monitor.revise import what_changed

LINE = "장학금 신청 방법을 설명하는 글이에요. "
NOTE = "\n※ 추가 안내: 신청 대상이 4학년으로 변경되었습니다. 기존 신청자는 취소 처리됩니다."


def changed(old: str, new: str) -> str:
    return what_changed("장학 안내", old, "장학 안내", new, "2026-12-15")


@pytest.mark.parametrize("kind,times", [("core", 18), ("more", 30), ("more", 60), ("control", 5)])
def test_note_at_the_end_is_reported(kind, times):
    old = "대상: 재학생\n" + LINE * times
    assert len(old) < 1900
    assert "4학년" in changed(old, old + NOTE)


@pytest.mark.parametrize("kind,kept", [("control", 295), ("control", 300), ("control", 2000)])
def test_reading_the_rest_is_not_a_change(kind, kept):
    full = "대상: 재학생\n" + LINE * 140
    assert changed(full[:kept], full) == ""


def test_control_same_text():
    old = "대상: 재학생\n" + LINE * 18
    assert changed(old, old.replace(". ", ".  ")) == ""
