"""Compare local matching and personalized decisions on public fixtures only."""

import argparse
import asyncio
import json
import os
import sqlite3
from pathlib import Path

from ku_notice_monitor import decision
from ku_notice_monitor.models import Article
from ku_notice_monitor.personalization import personalize
from ku_notice_monitor.profile_models import ProfileSnapshot
from ku_notice_monitor.storage import SQLiteStorage, User


async def compare(demo: bool = False) -> None:
    if demo:
        print("모의 응답 예시 — 모델 성능 측정값이 아닙니다.")
    elif not os.getenv("GEMINI_API_KEY", "").strip():
        print("GEMINI_API_KEY 없음 — 요청을 보내지 않았습니다.")
        return
    db = SQLiteStorage(sqlite3.connect(":memory:"))
    users = [
        User(
            chat_id=i,
            boards={1},
            profile_text=text,
            profile=ProfileSnapshot.model_validate(
                {
                    "summary": "예시",
                    "facts": [
                        {"key": key, "value": value, "certainty": "explicit", "source_quote": value}
                        for key, value in attributes.items()
                    ],
                }
            ),
            keywords=[keyword],
            followups={"google_consent": True},
        )
        for i, (text, keyword, attributes) in enumerate(
            [
                (
                    "컴퓨터공학과 2학년 재학, 학비 지원 관심",
                    "학비",
                    dict(major="컴퓨터공학과", academic_year="2학년", enrollment_status="재학"),
                ),
                (
                    "경영학과 3학년 군휴학, 장학금 관심",
                    "장학",
                    dict(major="경영학과", academic_year="3학년", enrollment_status="군휴학"),
                ),
                ("대학원생 연구지원 관심", "연구", dict(degree_level="대학원")),
            ]
        )
    ]
    path = Path(__file__).resolve().parents[1] / "evals/notice_grounding_cases.jsonl"
    hits = [0, 0]
    total = 0
    for i, line in enumerate(path.read_text().splitlines()):
        row = json.loads(line)
        a = Article(str(i), row["article"]["title"], "", "", "", row["article"]["description"], "학교", 1, 0, False, 0)
        config: dict = {"classification": {}}
        try:
            if demo:
                f = decision.Attributes.model_validate(
                    {
                        **decision.keyword_fallback(a, {}).model_dump(),
                        "targets": [{"academic_year": "2학년"}, {"degree_level": "대학원"}, {}][i],
                        "has_deadline": i == 0,
                    }
                )
            else:
                f = await decision.extract(db, a)
            candidates = [u for u in users if decision.candidate(u, a, f)]
            if demo:
                answers = {
                    u.chat_id: decision.Verdict(0.9 if (i, u.chat_id) in {(0, 0), (1, 2)} else 0.1, 1)
                    for u in candidates
                }
            else:
                answers = await decision.judge(db, candidates, a, f) if candidates else {}
        except decision.ERRORS:
            print(a.title, "API 실패 — 비교 제외")
            continue
        baseline = personalize(a, None, users[0], config)
        expected = row["assessment"]["category"]
        hits[0] += int(baseline.category == expected)
        hits[1] += int(f.category == expected)
        total += 1
        print(a.title, baseline.category, "→", f.category, "정답", expected)
        for u in users:
            before = personalize(a, None, u, config)
            after = personalize(a, f, u, config)
            v = answers.get(u.chat_id)
            if v:
                after = v.apply(after)
            change = "유지"
            if before.delivery == "suppress" and after.delivery != "suppress":
                change = "추가"
            if before.delivery != "suppress" and after.delivery == "suppress":
                change = "제외"
            print(
                u.profile_text,
                before.delivery,
                "→",
                after.delivery,
                change,
                after.summary,
                after.reason,
                v.probability if v else "규칙",
            )
    if total and not demo:
        print(f"분류 정확도 규칙 {hits[0]}/{total}, Gemini {hits[1]}/{total}")


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--demo", action="store_true")
    asyncio.run(compare(parser.parse_args().demo))
