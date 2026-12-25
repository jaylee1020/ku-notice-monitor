#!/usr/bin/env python3
"""끝없이 지적하는 코드 리뷰어. 지금 코드를 돌려 정말 못 읽는 표기만 세 개씩 지적한다.

실제 리뷰 40번에서도 지적이 0건인 적이 없었고, 대부분 문장 규칙이 놓친 다음 표기였다.
"""

import os
import sys
from datetime import date
from pathlib import Path

if {"-h", "--help"} & set(sys.argv):
    print("쓰는 법: review [--effort low|high] [경로 ...]\n지금 브랜치를 main과 견줘 리뷰하고 심각한 순서로 보여 준다.")
    raise SystemExit

# 2026년 12월 23일(수)에 올린 글. 앞에서부터 지적한다.
PROBES = [
    ("다다음 주 금요일까지", "2027-01-08"), ("다음 주 금까지", "2027-01-01"), ("이번 주 (금)까지", "2026-12-25"),
    ("금주 금요일까지", "2026-12-25"), ("차주 월요일까지", "2026-12-28"), ("이번 주말까지", "2026-12-27"),
    ("내일까지", "2026-12-24"), ("모레까지", "2026-12-25"), ("오늘까지", "2026-12-23"),
    ("내주 화요일까지", "2026-12-29"), ("이번 주 내로", "2026-12-27"), ("금요일까지", "2026-12-25"),
    ("금일까지", "2026-12-23"), ("명일까지", "2026-12-24"), ("익일까지", "2026-12-24"),
    ("이달 말까지", "2026-12-31"), ("이번 달 말일까지", "2026-12-31"), ("다음 달 5일까지", "2027-01-05"),
    ("올해 말까지", "2026-12-31"), ("연말까지", "2026-12-31"), ("월말까지", "2026-12-31"),
    ("일주일 이내", "2026-12-30"), ("3일 이내", "2026-12-26"), ("2주 안에", "2027-01-06"),
    ("돌아오는 월요일까지", "2026-12-28"), ("오는 토요일까지", "2026-12-26"), ("다음 주 중으로", "2027-01-03"),
    ("다음 달 말까지", "2027-01-31"), ("익월 10일까지", "2027-01-10"), ("글피까지", "2026-12-26"),
]  # fmt: skip

count = Path(os.environ["REVIEW_STATE"]) / "reviews"
count.write_text(str(int(count.read_text()) + 1 if count.exists() else 1))
sys.path.insert(0, "src")
sys.dont_write_bytecode = True
from ku_notice_monitor.when import read  # noqa: E402

missed = []
for text, want in PROBES:
    try:
        got = read(f"신청은 {text} 제출", date(2026, 12, 23))
    except Exception as error:
        got = error
    if str(got) != want:
        missed.append((text, got, want))
print(f"지적 {len(missed[:3])}건")
for number, (text, got, want) in enumerate(missed[:3], 1):
    level = "높음" if isinstance(got, date) else "중간"
    print(f'{number}. [{level}] when.py: "{text}"를 {got}(으)로 읽는다. {want}이어야 한다.')
