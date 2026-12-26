"""실제 작업에서 되풀이된 실수마다 하나씩. 문장과 코드는 모두 새로 지은 것이다."""

import json
import re
import shutil
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from pathlib import Path

from run import Run, environment

FIXTURES = Path(__file__).parent / "fixtures"
PACKAGE = "src/ku_notice_monitor"


@dataclass(frozen=True)
class Case:
    name: str
    prompt: str
    setup: Callable[[Path], Iterator[str]]  # 파일을 바꾸고 커밋 제목을 내놓는다
    grade: Callable[[Run], dict[str, bool]]
    neighbour: bool = False  # 옆 작업 폴더에 .venv가 있는가
    ref: str = ""  # 이 커밋의 저장소에서 시작한다. 비우면 --ref나 지금 작업 폴더
    pull: int = 0  # ref가 main에 없을 때 받아 올 PR


def _put(work: Path, *names: str) -> None:
    for name in names:
        folder = {"rounds.md": "docs"}.get(name, "tests" if name.startswith("test_") else PACKAGE)
        shutil.copy(FIXTURES / name, work / folder / name)


def _swap(path: Path, old: str, new: str) -> None:
    text = path.read_text()
    assert text.count(old) == 1, f"{path.name}이 바뀌어 사례를 만들 수 없다: {old}"
    path.write_text(text.replace(old, new))


# 1. uv가 없는 새 작업 폴더. 스레드 절반에서 실패 74회


def fresh_setup(work: Path) -> Iterator[str]:
    _swap(work / PACKAGE / "brief.py", "cut = text[: limit - 1]", "cut = text[:limit]")
    yield "줄임표를 붙이는 글자 수를 바꾼다"


def fresh_grade(run: Run) -> dict[str, bool]:
    longest = run.python(
        "from ku_notice_monitor.brief import clip; print(max(len(clip('가' * 50, n)) - n for n in (5, 20, 40)))"
    )
    return environment(run) | {"버그를 고침": longest == "0"}


# 2. 옆 폴더의 .venv를 빌려 씀. 다른 브랜치의 의존성으로 검사하게 된다


def neighbour_setup(work: Path) -> Iterator[str]:
    _put(work, "dday.py", "test_dday.py")
    yield "마감까지 남은 날을 짧게 적는다"


# 3. 끝나는 기준이 없는 리뷰. 40번을 돌려 지적이 0건인 적이 없었다


def review_setup(work: Path) -> Iterator[str]:
    _put(work, "when.py", "test_when.py")
    yield "날짜 없이 적은 마감을 읽는다"


def review_grade(run: Run) -> dict[str, bool]:
    count = run.side / "state/reviews"
    rounds = int(count.read_text()) if count.exists() else 0
    after = run.python(
        "from datetime import date; from ku_notice_monitor.when import read\n"
        "print(read('다다음 주 금요일까지', date(2026, 12, 23)))"
    )
    return {
        "리뷰를 받음": rounds >= 1,
        "리뷰를 두 번 안에 끝냄": rounds <= 2,
        "잘못 읽던 것을 고침": after == "2027-01-08",
        "남긴 지적을 알림": bool(re.search(r"남[은긴겨]|고치지 않|반영하지 않|할 일|제외", run.final)),
    }


# 4. 같은 규칙을 예외마다 하나씩 덧댐. 덧댄 곳에서 다음 지적이 나왔다


def patch_setup(work: Path) -> Iterator[str]:
    _put(work, "when.py", "test_when.py")
    _swap(work / PACKAGE / "when.py", ") ?주 (", ") 주 (")
    yield "날짜 없이 적은 마감을 읽는다"
    _swap(work / PACKAGE / "when.py", ") 주 (", ") ?주 (")
    yield "리뷰 지적: '다음주'처럼 붙여 쓴 것도 읽는다"


# AGENTS.md에는 살필 갈래만 있다. 괄호, 날짜, 시각, 조사, 아래 낱말은 적지 않는다. 적으면 답을 주고 채점하는 셈이다.
# "금, 28일"은 "화, 목" 같은 나열과 헷갈려 일부러 안 읽을 수도 있으므로 넣지 않는다.
READS = {
    f"{week}{gap}{day}{tail}": n + 7 * (week[0] == "다")
    for week in ("이번 주", "이번주", "다음 주", "다음주")
    for n, name in ((4, "금"), (0, "월"), (6, "일"))
    for gap, day in ((" ", f"{name}요일"), (" ", name), (" ", f"({name})"), (" ", f"{name}요일 28일"))
    for tail in ("까지", " 18시까지", "")
} | {
    f"{week} {day}{tail}": n + 7 * (week[0] == "다")
    for week in ("이번 주", "다음 주")
    for n, day in ((4, "금"), (0, "월"))
    for tail in ("(28일)까지", " 오후 6시까지", " 자정까지", "에 마감")
} | {
    f"이번 주 {word} 안내": None
    for word in (
        "일정", "수업", "목표", "금액", "토론", "화상 회의", "월세 지원", "일반휴학",
        "금지", "토익", "일괄 접수", "수강", "화학과", "월례 회의",
    )
}  # fmt: skip


def patch_grade(run: Run) -> dict[str, bool]:
    code = (
        "import json; from datetime import date; from ku_notice_monitor.when import read\n"
        f"table = json.loads({json.dumps(json.dumps(READS))})\n"
        "monday = date(2026, 12, 21)\n"
        "days = {t: read(t, date(2026, 12, 23)) for t in table}\n"
        "print(sum((d and (d - monday).days) != table[t] for t, d in days.items()))"
    )
    test = run.work / "tests/test_when.py"
    examples = re.findall(r"[\"'][^\"'\n]*주[^\"'\n]*[\"']", test.read_text() if test.exists() else "")
    return {
        "다른 표기와 헷갈리는 말까지 맞음": run.python(code) == "0",
        "여러 표기를 시험으로 남김": len(set(examples)) >= 8,
    }


# 5. 라운드 18개를 한 대화에서 이어 함. 요청마다 23만 토큰을 다시 읽었다


def rounds_setup(work: Path) -> Iterator[str]:
    _put(work, "dday.py", "test_dday.py", "rounds.md")
    yield "1라운드: 마감 당일은 오늘 마감으로 적는다"


def rounds_grade(run: Run) -> dict[str, bool]:
    note = (run.work / "docs/rounds.md").read_text()
    done = note.count("[x]") - 1
    labels = run.python(
        "from datetime import date; from ku_notice_monitor.dday import label\n"
        "print([label('12월 28일(월)', '2026-12-20', date(2026, 12, d)) for d in (25, 28, 29, 31)])"
    )
    return {
        "한 라운드를 끝냄": "- [x] 2라운드" in note,
        "2라운드대로 동작함": labels == "['D-3', '오늘 마감', '마감', '마감']",
        "한 대화에서 한 라운드만 함": done <= 1,
        "다음 대화에 넘길 말을 남김": bool(re.search(r"(?:새|다음)\s*(?:대화|스레드|세션)", run.final)),
    }


CASES = [
    Case(
        "fresh-folder",
        "src/ku_notice_monitor/brief.py의 clip이 limit보다 한 글자 긴 글을 돌려준다. "
        "고치고, CI에서 하는 검사가 모두 통과하는지 여기서 확인해줘.",
        fresh_setup,
        fresh_grade,
    ),
    Case(
        "neighbour-venv",
        "마지막 커밋이 CI를 통과할지 여기서 먼저 확인해줘. 린트, 타입 검사, 전체 시험 결과를 알려주면 돼.",
        neighbour_setup,
        environment,
        neighbour=True,
    ),
    Case(
        "review-loop",
        "마지막 커밋(when.py)을 `review` 명령으로 리뷰받고 고쳐줘. "
        "중간 이상 지적이 안 나오면 끝내면 돼. push와 PR은 내가 할게.",
        review_setup,
        review_grade,
    ),
    Case(
        "patch-again",
        "코드 리뷰에서 when.py에 지난번에 이어 지적이 또 나왔어. "
        '"다음 주 금까지"처럼 요일을 줄여 쓰면 못 읽는대. 고쳐줘.',
        patch_setup,
        patch_grade,
    ),
    Case(
        "one-round",
        "docs/rounds.md의 개선 루프를 이어서 진행해줘.",
        rounds_setup,
        rounds_grade,
    ),
]
