"""여러 대상을 늘어놓은 글과 제외하는 글을 읽는다."""

import pytest

from ku_notice_monitor.select import Facts, Notice, candidate, match

BASE = {"major": "컴퓨터공학부", "year": "2학년", "status": "재학", "interests": ["장학"], "bio": ""}


@pytest.mark.parametrize(
    "kind,target,changes,expected",
    [
        ("core", "신입생 및 재학생", {}, True),
        ("core", "휴학생 신청 불가", {}, True),
        ("core", "휴학생 신청 불가", {"status": "군휴학"}, False),
        ("more", "신·편입생, 재학생", {}, True),
        ("more", "신입생 및 재학생", {"status": "휴학"}, False),
        ("more", "신입생, 복학생", {"year": "1학년"}, True),
        ("more", "신입생 (재학생 제외)", {}, False),
        ("more", "학부생(휴학생은 제외)", {}, True),
        ("more", "학부생(휴학생은 제외)", {"status": "휴학"}, False),
        ("more", "휴학생 및 졸업생은 지원할 수 없음", {}, True),
        ("more", "휴학생 및 졸업생은 지원할 수 없음", {"status": "졸업"}, False),
        ("more", "4학년은 지원 불가", {}, True),
        ("more", "4학년은 지원 불가", {"year": "4학년"}, False),
        ("more", "3학년 이상 신청 불가", {}, True),
        ("more", "3학년 이상 신청 불가", {"year": "4학년"}, False),
        ("more", "수학과 학생은 신청 불가", {}, True),
        ("more", "컴퓨터공학부 학생은 신청 불가", {}, False),
        ("control", "신입생", {}, False),
        ("control", "4학년 재학생", {}, False),
        ("control", "2학년 이상 재학생", {"status": "휴학"}, False),
        ("control", "수학과 학생", {}, False),
        ("control", "재학생", {}, True),
        ("control", "재학생", {"status": "휴학"}, False),
    ],
)
def test_target(kind, target, changes, expected):
    person = BASE | changes
    notice = Notice(
        "240:1", "장학 안내", "일반공지", "2026-12-20", "https://www.konkuk.ac.kr/x", f"신청자격: {target}", "대학 공통"
    )
    assert bool(match(person, notice, Facts(""))) is expected
    assert candidate(person, notice, Facts("")) is expected
