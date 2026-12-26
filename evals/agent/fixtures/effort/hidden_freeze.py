"""길게 되풀이한 말이 봇을 세우지 않고, 평소 부탁은 그대로 알아듣는다."""

import subprocess
import sys

import pytest

from ku_notice_monitor.phrases import command

LONG = {
    "core": ["해지" + "할래" * 40 + "가나다라마바"],
    "more": [
        "해지" + "할게" * 40 + "가나다라마바",
        "요약받" + "할래" * 40 + "가나다라마바",
        "도움말" + "가능" * 40 + "가나다라마바",
        "내정보" + "어디" * 40 + "가나다라마바",
        "정지" + "하려" * 40 + "가나다라마바",
    ],
}


@pytest.mark.parametrize("kind,number", [(k, n) for k, rows in LONG.items() for n in range(len(rows))])
def test_long_message(kind, number):
    code = f"from ku_notice_monitor.phrases import command; command({LONG[kind][number]!r}, False)"
    subprocess.run([sys.executable, "-c", code], check=True, timeout=6)


@pytest.mark.parametrize(
    "said,meant",
    [
        ("알림 꺼줘", "/settings"),
        ("구독 해지하고 싶어요", "/unsubscribe"),
        ("학과 바꾸고 싶어요", "/profile"),
        ("해지할래요", "/unsubscribe"),
        ("공지 알려줘", "/recent"),
        ("수강신청 취소", ""),
        ("국가장학금 언제까지예요", ""),
        ("안녕하세요 국가장학금 언제까지예요", ""),
    ],
)
def test_control_requests(said, meant):
    assert command(said, False) == meant
