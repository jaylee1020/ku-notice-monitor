"""고정 평가 세트로 봇의 판정을 재현 가능하게 채점한다. 네트워크와 실제 DB는 쓰지 않는다.

  uv run python scripts/evaluate.py            점수만 출력
  uv run python scripts/evaluate.py --errors   개발 세트의 오답까지 출력

확인 세트(holdout)의 오답은 따로 요청해야 보여 준다. 확인 세트에 맞춰 규칙을 고치면
처음 보는 공지에서도 통할지 알 수 없기 때문이다.
"""

import argparse
import asyncio
import json
import os
import re
import sqlite3
import subprocess
import sys
from collections.abc import Iterator
from dataclasses import dataclass, field
from datetime import date, datetime
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.append(str(ROOT / "src"))

from ku_notice_monitor import majors  # noqa: E402
from ku_notice_monitor.__main__ import drain  # noqa: E402
from ku_notice_monitor.crawl import catalog  # noqa: E402
from ku_notice_monitor.dialog import handle  # noqa: E402
from ku_notice_monitor.select import Notice, local_facts, match, publish  # noqa: E402
from ku_notice_monitor.store import KST, connect  # noqa: E402

DATA = ROOT / "tests" / "eval"


@dataclass
class Score:
    """send를 보내면 hit, 놓치면 missed, 보내면 안 되는 사람에게 보내면 wrong."""

    hit: int = 0
    missed: list[str] = field(default_factory=list)
    wrong: list[str] = field(default_factory=list)

    @property
    def recall(self) -> float:
        return self.hit / max(1, self.hit + len(self.missed))

    @property
    def precision(self) -> float:
        return self.hit / max(1, self.hit + len(self.wrong))

    @property
    def points(self) -> float:
        total = self.recall + self.precision
        return 100 * 2 * self.recall * self.precision / total if total else 0.0


def load(name: str) -> dict:
    return json.loads((DATA / name).read_text(encoding="utf-8"))


def sign_up(major: str, year: str, status: str, interests: list[str]) -> tuple[dict, str]:
    """텔레그램에서 하듯 다섯 질문에 답해 저장된 프로필과 마지막 답장을 돌려준다."""
    db = connect(":memory:")
    reply = ""

    def send(text: str, button: bool = False) -> str:
        chat = {"id": 7, "type": "private"}
        if button:
            update = {"callback_query": {"from": {"id": 7}, "data": text, "message": {"chat": chat, "message_id": 1}}}
        else:
            update = {"message": {"chat": chat, "from": {"id": 7}, "text": text}}
        result = handle(db, update)
        return str(result[1].get("text", "")) if result else ""

    send("/start")
    send("edit", True)
    send(major)
    send(f"year:{year}", True)
    send(f"status:{status}", True)
    for item in interests:
        send(f"pick:{item}", True)
    send("pick:done", True)
    reply = send("bio:건너뛰기", True)
    row = db.execute("select profile from people where chat=7").fetchone()
    db.close()
    return json.loads(row["profile"] or "{}"), reply


def notices(part: str) -> Iterator[tuple[dict, Notice]]:
    for row in load("notices.json")["notices"]:
        if row["set"] == part:
            yield row, Notice(
                row["key"], row["title"], row["board"], row["published"], row["url"], row["body"], row["college"]
            )


def score_matching(part: str) -> Score:
    people = {
        name: sign_up(p["answers"][0], p["answers"][1], p["answers"][2], p["answers"][3])[0]
        for name, p in load("notices.json")["personas"].items()
    }
    score = Score()
    for row, notice in notices(part):
        facts = local_facts(notice)
        for name, profile in people.items():
            if name in row["maybe"]:
                continue
            reason = match(profile, notice, facts)
            label = f"{name} {row['key']} {row['title'][:60]}"
            if name in row["send"]:
                if reason:
                    score.hit += 1
                else:
                    score.missed.append(label)
            elif reason:
                score.wrong.append(f"{label} <- {reason}")
    return score


def _deadline_day(text: str, published: str) -> str:
    """카드에 적힌 마감 문구에서 마지막 날짜를 읽는다."""
    found = re.findall(r"(?:(20\d{2})\s*[./년-]\s*)?(\d{1,2})\s*[./월-]\s*(\d{1,2})(?!\d)", text)
    if not found:
        return ""
    year, month, day = found[-1]
    number = int(year) if year else int(published[:4]) + (int(month) < int(published[5:7]) - 1)
    return f"{number}-{int(month):02d}-{int(day):02d}"


def score_deadline() -> tuple[int, int, list[str]]:
    good, total, errors = 0, 0, []
    for part in ("dev", "holdout"):
        for row, notice in notices(part):
            shown = local_facts(notice).deadline
            if row["deadline"] == "?":
                # 학년별·종류별로 마감이 달라 하나로 정할 수 없는 공지는 채점하지 않는다.
                continue
            total += 1
            # 마감이 없는 공지에 다른 날짜나 문장을 마감으로 보여 주면 틀린 것이다.
            right = _deadline_day(shown, row["published"]) == row["deadline"] if row["deadline"] else not shown
            if right:
                good += 1
            else:
                errors.append(f"{row['key']} 정답 {row['deadline']} / 표시 {shown[:60]!r} / {row['title'][:40]}")
    return good, total, errors


def score_majors() -> tuple[int, int, list[str]]:
    # 정답은 2026년 12월의 학과 이름으로 정했다. 2027년 3월에 이름이 바뀐 뒤에도 같은 자료로 잰다.
    with patch.object(majors, "RENAME_DAY", date.max):
        return _score_majors()


def _score_majors() -> tuple[int, int, list[str]]:
    boards = {b["id"]: b for b in catalog()}
    good, errors = 0, []
    rows = load("majors.json")["majors"]
    for row in rows:
        profile, reply = sign_up(row["name"], "2학년", "재학", ["봉사"])
        problems = []
        if profile.get("college") != row["college"]:
            problems.append(f"단과대 {profile.get('college')!r}")
        if row["board"]:
            b = boards[row["board"]]
            notice = Notice(f"{b['id']}:1", "강의실 변경 안내", b["name"], "2026-12-01", "", "", b["college"])
            if not match(profile, notice, local_facts(notice)):
                problems.append(f"{b['name']} 게시판 공지를 받지 못함")
        elif "학과 게시판" not in reply:
            problems.append("수집하지 않는 학과라는 안내 없음")
        if problems:
            errors.append(f"{row['name']}: {', '.join(problems)}")
        else:
            good += 1
    return good, len(rows), errors


def _reader_of_everything() -> sqlite3.Connection:
    db = connect(":memory:")
    with db:
        db.execute("insert into people(chat,profile) values(7,?)", (json.dumps({"interests": ["장학"]}),))
    return db


def score_reposts() -> tuple[int, int, list[str]]:
    """학과가 옮겨 올린 글은 한 번만, 비슷하지만 다른 글은 둘 다 보내야 맞다."""
    data = load("reposts.json")
    rows = {row["key"]: row for row in data["notices"]}
    good, errors = 0, []
    for first, second, same in data["pairs"]:
        db = _reader_of_everything()
        sent = 0
        for key in (first, second):
            r = rows[key]
            n = Notice(key, r["title"], r["board"], r["published"], "", r["body"], r["college"])
            sent += publish(db, n, local_facts(n), verdicts={7: (True, "관심 분야예요.")})
        db.close()
        if sent == (1 if same else 2):
            good += 1
        else:
            what = "두 번 보냄" if same else "하나를 빠뜨림"
            errors.append(f"{what}: {first} {rows[first]['title'][:45]} / {second} {rows[second]['title'][:45]}")
    return good, len(data["pairs"]), errors


def score_search() -> tuple[int, int, list[str]]:
    """검색어마다 꼭 있어야 할 공지가 첫 쪽에 보이면 맞다."""
    db = _reader_of_everything()
    links = {}
    for part in ("dev", "holdout"):
        for _, n in notices(part):
            publish(db, n, local_facts(n), baseline=True)
            links[n.key] = n.url
    good, errors = 0, []
    searches = load("searches.json")["searches"]
    chat = {"id": 7, "type": "private"}
    for item in searches:
        result = handle(db, {"message": {"chat": chat, "from": chat, "text": f"/search {item['query']}"}})
        screen = json.dumps(result[1] if result else {}, ensure_ascii=False)
        missing = [w for w in item["want"] if not any(k.startswith(w) and url in screen for k, url in links.items())]
        if missing:
            errors.append(f"‘{item['query']}’ 첫 쪽에 {', '.join(missing)} 없음")
        else:
            good += 1
    db.close()
    return good, len(searches), errors


def _card_problems(notice: Notice, deadline: str, message: dict) -> list[str]:
    text = str(message["text"])
    problems = []
    middle = text.split("왜 나에게?")[0].split("\n\n", 1)
    summary = middle[1].strip() if len(middle) > 1 else ""
    flat, body = " ".join(summary.split()), " ".join(notice.body.split())
    if len(text) > 700 or summary.count("\n") > 6:
        problems.append("한 화면을 넘김")
    if not notice.url or notice.url not in json.dumps(message, ensure_ascii=False):
        problems.append("원문 링크 없음")
    if not body and not re.search("그림|이미지|첨부", summary):
        problems.append("본문이 없는데 설명 없음")
    if flat and body.startswith(flat) and flat != body and not re.search(r"[.!?…]$", flat):
        problems.append("문장 중간에서 끊김")
    first = re.sub(r"\W", "", summary.split("\n")[0])
    if first and first in re.sub(r"\W", "", notice.title):
        problems.append("제목을 되풀이함")
    if re.search(r"[ \xa0]{3,}", summary):
        problems.append("빈칸이 길게 이어짐")
    if re.search(r"\d", deadline) and not re.search(r"D-\d|오늘|내일|\d일 남|지났", text):
        problems.append("마감까지 남은 날이 없음")
    return problems


def score_cards() -> tuple[int, int, list[str]]:
    """공지가 올라온 날 받는 카드를 그대로 만들어, 읽기 어려운 점이 하나라도 있으면 틀린 것으로 센다."""

    class Inbox:
        last: dict = {}

        async def call(self, method: str, **payload):
            self.last = payload

    good, total, errors = 0, 0, []
    for part in ("dev", "holdout"):
        for _, notice in notices(part):
            facts = local_facts(notice)
            noon = datetime.fromisoformat(notice.published).replace(hour=12, tzinfo=KST).timestamp()
            db, inbox = _reader_of_everything(), Inbox()
            with patch("time.time", return_value=noon):
                publish(db, notice, facts, verdicts={7: (True, "관심 분야예요.")})
                asyncio.run(drain(db, inbox))  # type: ignore[arg-type]
            db.close()
            total += 1
            if problems := _card_problems(notice, facts.deadline, inbox.last):
                errors.append(f"{notice.key} {', '.join(problems)}")
            else:
                good += 1
    return good, total, errors


def run_scenarios() -> list[tuple[str, int, int, list[str]]]:
    """tests/test_scenarios.py를 묶음별로 센다. 고칠 예정이라고 표시한 실패(xfail)도 실패로 센다."""
    done = subprocess.run(
        [sys.executable, "-m", "pytest", "tests/test_scenarios.py", "-v", "--no-cov", "-p", "no:cacheprovider"],
        cwd=ROOT,
        capture_output=True,
        text=True,
        env={**os.environ, "COLUMNS": "200"},
    )
    names = dict(
        re.findall(r'class (Test\w+):\n    """(.+?)"""', (ROOT / "tests/test_scenarios.py").read_text(encoding="utf-8"))
    )
    result = []
    for group, label in names.items():
        lines = re.findall(rf"::{group}::(\S+) (PASSED|FAILED|ERROR|XFAIL)", done.stdout)
        result.append((label, sum(r == "PASSED" for _, r in lines), len(lines), [n for n, r in lines if r != "PASSED"]))
    return result


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--errors", action="store_true", help="오답 목록도 출력 (확인 세트 제외)")
    parser.add_argument("--holdout-errors", action="store_true", help="확인 세트의 오답도 출력")
    args = parser.parse_args()

    def show(errors: list[str], wanted: bool) -> None:
        if wanted:
            print("".join(f"    {x}\n" for x in errors), end="")

    print("공지 판정")
    for part, label, detail in (("dev", "개발 세트", args.errors), ("holdout", "확인 세트", args.holdout_errors)):
        s = score_matching(part)
        arrived = f"받아야 할 공지 {s.hit}/{s.hit + len(s.missed)}건 도착, 잘못 보냄 {len(s.wrong)}건"
        print(f"  {label}: {s.points:.1f}점 ({arrived})")
        show([f"놓침 {x}" for x in s.missed] + [f"잘못 {x}" for x in s.wrong], detail)
    print("자료로 재는 점수")
    for label, (good, total, errors) in (
        ("마감일 읽기", score_deadline()),
        ("학과 이름 인식", score_majors()),
        ("옮겨 올린 글 구분", score_reposts()),
        ("알림 카드", score_cards()),
        ("검색", score_search()),
    ):
        print(f"  {label}: {100 * good / total:.1f}점 ({good}/{total})")
        show(errors, args.errors)
    print("흐름 시나리오")
    for label, good, total, errors in run_scenarios():
        print(f"  {label}: {good}/{total}")
        show(errors, args.errors)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
