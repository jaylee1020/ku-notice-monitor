"""단과대 이름을 앞에 붙여 적은 학과는 하나다."""

import pytest

from ku_notice_monitor.onboarding import _normalize_major


@pytest.mark.parametrize(
    "kind,typed,major",
    [
        ("core", "경영대학 기술경영학과", "기술경영학과"),
        ("more", "수의과대학 수의학과", "수의학과"),
        ("more", "수의대 수의예과", "수의예과"),
        ("more", "경영대학 기술경영학과, 수학과", "기술경영학과, 수학과"),
        ("control", "공대 컴퓨터공학부", "컴퓨터공학부"),
        ("control", "경영대학", "경영학과"),
        ("control", "경영학과", "경영학과"),
        ("control", "경영학과, 수학과", "경영학과, 수학과"),
        ("control", "경영대학, 수학과", "경영학과, 수학과"),
        ("control", "경영학과, 기술경영학과", "경영학과, 기술경영학과"),
    ],
)
def test_major(kind, typed, major):
    assert _normalize_major(typed)[0] == major
