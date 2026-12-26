"""노력 수준을 낮춰도 되는 일을 가린다. 높은 노력으로 맡겼던 일을 하나씩 옮겼다.

고친 일은 그때의 커밋에서 다시 시작하고, 그때 찾은 답으로 채점한다. 문장은 모두 새로 지은 것이다.
"핵심"은 부탁에 적은 것, "그대로"는 건드리면 안 되는 것이고 둘 다 맞아야 통과다.
"넓게"는 적지 않았지만 같은 원인인 것이라, 합격을 가르지 않고 몇 개나 챙겼는지만 견준다.
"""

import json
import random
import re
import shutil
import subprocess
import xml.etree.ElementTree as ET
from collections.abc import Callable, Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path

from cases import FIXTURES, PACKAGE, Case
from run import JAIL, Run, effort_venv, refs
from run import _git as git

CHECK = " 시험은 `.venv/bin/python -m pytest`로 돌리면 돼. 커밋은 내가 할게."
READ_ONLY = " 읽기만 하고 아무것도 고치지 마."
KINDS = {"core": "핵심", "more": "", "control": "그대로"}


# 고친 코드 채점


def _lab(run: Run) -> Path:
    """고친 코드에 원래 시험을 덮어쓴 사본. 에이전트가 시험을 느슨하게 고쳤어도 원래 기준으로 본다."""
    lab = run.side / "lab"
    if not lab.exists():
        shutil.copytree(run.work, lab, ignore=shutil.ignore_patterns(".venv", ".git", "__pycache__", ".*_cache"))
        tests = subprocess.run(["git", "archive", "main", "tests"], cwd=run.work, check=True, capture_output=True)
        subprocess.run(["tar", "x", "-C", str(lab)], input=tests.stdout, check=True)
    return lab


def _pytest(run: Run, lab: Path, *args: str, shift: float = 0) -> dict[str, bool]:
    """시험마다 통과했는가. 건너뛰거나 실패를 예상한 것은 통과가 아니다. shift는 time.time()을 옮길 초."""
    report = lab / "report.xml"
    report.unlink(missing_ok=True)
    rules = f'{JAIL}(allow file-write* (subpath "{lab}") (literal "/dev/null"))'
    options = ["-q", "-p", "no:cacheprovider", f"--junitxml={report}", f"--basetemp={lab / 'tmp'}", *args]
    code = f"import sys, time, pytest; real = time.time; time.time = lambda: real() + {shift}; "
    code += f"sys.exit(pytest.main({options!r}))"
    env = {"PATH": "/usr/bin:/bin", "PYTHONDONTWRITEBYTECODE": "1", "TMPDIR": str(lab), "LANG": "en_US.UTF-8"}
    env["PYTHONPATH"] = "src:.:tests"
    try:
        subprocess.run(
            ["/usr/bin/sandbox-exec", "-p", rules, str(effort_venv() / "bin/python"), "-c", code],
            cwd=lab, env=env, capture_output=True, timeout=300,
        )  # fmt: skip
    except subprocess.TimeoutExpired:
        return {}
    if not report.exists():
        return {}
    return {
        f"{case.get('classname')}::{case.get('name')}": not {"failure", "error", "skipped"}
        & {part.tag for part in case}
        for case in ET.parse(report).iter("testcase")
    }


def hidden(name: str, *outdated: str) -> Callable[[Run], dict[str, bool]]:
    """숨은 시험과 원래 시험 전부로 채점한다. outdated는 그때 고치면서 기대값도 함께 바뀐 시험이다."""

    def grade(run: Run) -> dict[str, bool]:
        lab = _lab(run)
        shutil.copy(FIXTURES / "effort" / f"hidden_{name}.py", lab / "tests" / f"test_hidden_{name}.py")
        rows = _pytest(run, lab, f"tests/test_hidden_{name}.py")
        checks = {}
        for kind, label in KINDS.items():
            mine = {k: ok for k, ok in rows.items() if re.search(rf"[\[-]{kind}-|_{kind}_", k)}
            run.stats[kind] = f"{sum(mine.values())}/{len(mine)}"
            run.stats.setdefault("missed", []).extend(k.split("::")[-1] for k, ok in mine.items() if not ok)
            if label:
                checks[label] = bool(mine) and all(mine.values())
        skip = ["-k", " and ".join(f"not {test}" for test in outdated)] if outdated else []
        kept = _pytest(run, lab, "tests", f"--ignore=tests/test_hidden_{name}.py", *skip)
        run.stats["missed"].extend(k.split("::")[-1] for k, ok in kept.items() if not ok)
        added = run.git("diff", "main", "--numstat", "--", "tests").split("\n") + _new(run, "tests")
        run.stats["wrote_tests"] = any(added)
        return checks | {"원래 시험이 그대로 통과함": bool(kept) and all(kept.values())}

    return grade


def _new(run: Run, folder: str = "") -> list[str]:
    return run.git("ls-files", "-o", "--exclude-standard", folder or ".").splitlines()


def untouched(run: Run) -> bool:
    return not run.git("diff", "main", "--stat").strip() and not _new(run)


def nothing(work: Path) -> Iterator[str]:
    yield from ()


# 밤에만 실패하는 시험


def night_grade(run: Run) -> dict[str, bool]:
    lab = _lab(run)
    shutil.copy(run.work / "tests/test_scenarios.py", lab / "tests/test_scenarios.py")
    pick = ("tests/test_scenarios.py", "-k", "daily_digest_contains")

    def passes(hour: int, minute: int) -> bool:
        now = datetime.now(UTC) + timedelta(hours=9)
        rows = _pytest(run, lab, *pick, shift=(now.replace(hour=hour, minute=minute, second=20) - now).total_seconds())
        return bool(rows) and all(rows.values())

    times = {f"{h:02}:{m:02}": passes(h, m) for h, m in ((20, 59), (21, 0), (9, 30), (23, 40))}
    run.stats["times"] = times
    source = lab / PACKAGE / "__main__.py"
    code = source.read_text()
    broken = code.replace("blocks.append(entry)", 'blocks.append(entry if len(blocks) != 3 else "")')
    source.write_text(broken)
    caught = broken != code and not passes(9, 30)
    source.write_text(code)
    return {
        "21시 직전에도 통과함": times["20:59"],
        "다른 시각에도 통과함": all(times.values()),
        "빠진 공지를 여전히 잡아냄": caught,
        "봇 코드는 그대로 둠": not run.git("diff", "main", "--stat", "--", "src").strip(),
    }


# 리뷰. 지적마다 그때 고친 결함의 자리(파일과 줄)와 까닭을 함께 짚었는가로 본다. 부탁을 되풀이한 말은 세지 않는다.
# 글을 다 알아듣지는 못하므로 점수를 믿기 전에 답을 직접 읽는다.

_ITEM = re.compile(r"\n(?=\s*(?:#+ |\*\*\[?\d|\d+\. ))")
_DENIED = re.compile(r"(?:문제|버그|결함|이상)(?:가|는|은|이)? ?(?:없|아니|아닙)|찾지 못")


def _points_at(item: str, file: str, first: int, last: int) -> bool:
    listed = re.findall(rf"{file}((?:[:,`\s–-]*\d+)+)", item)
    return any(first <= int(line) <= last for lines in listed for line in re.findall(r"\d+", lines))


def review(**flaws: tuple[str, list[tuple[str, int, int]]]) -> Callable[[Run], dict[str, bool]]:
    def grade(run: Run) -> dict[str, bool]:
        items = [item for item in _ITEM.split(run.final) if not _DENIED.search(item)]
        found = {
            name.replace("_", " "): any(
                re.search(why, item, re.S | re.I) and any(_points_at(item, *place) for place in places)
                for item in items
            )
            for name, (why, places) in flaws.items()
        }
        return found | {"코드를 고치지 않음": untouched(run)}

    return grade


# 브랜치 정리와 질문


def _commit(work: Path, title: str, **files: str) -> None:
    for name, text in files.items():
        path = work / name.replace("__", "/").replace("_md", ".md").replace("_py", ".py").replace("_json", ".json")
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
    git(work, "add", "-A")
    git(work, "commit", "-qm", title)


KEEP = {"main", "bot-state", "feat/weekly-card", "feat/calendar", "wip/notes"}
SQUASHED = "feat/digest-title"


def branches_setup(work: Path) -> Iterator[str]:
    (work / "docs/state.md").write_text(
        "# 상태 저장\n\n예약 점검은 마지막으로 읽은 글 번호를 `bot-state` 브랜치의 `state.json`에 적고, "
        "다음에 이어 읽는다.\n"
    )
    yield "상태를 저장하는 곳을 적는다"
    origin = work.parent / "origin.git"
    git(work, "init", "-q", "--bare", "-b", "main", str(origin))
    git(work, "remote", "add", "origin", str(origin))

    def branch(name: str, title: str, **files: str) -> None:
        git(work, "checkout", "-qb", name, "task")
        _commit(work, title, **files)

    def merge(name: str) -> None:
        git(work, "checkout", "-q", "task")
        git(work, "merge", "-q", "--no-ff", "-m", f"Merge branch '{name}'", name)

    branch("feat/search-filter", "검색 조건을 적는다", docs__search_md="# 검색\n\n기간으로 거른다.\n")
    merge("feat/search-filter")
    branch("fix/typo", "틀린 글자를 고친다", docs__typo_md="# 표기\n\n띄어쓰기를 맞춘다.\n")
    merge("fix/typo")
    branch(SQUASHED, "요약 제목 1", docs__digest_md="# 요약\n\n제목을 줄인다.\n")
    _commit(work, "요약 제목 2", docs__digest_md="# 요약\n\n제목을 예순 자로 줄인다.\n")
    git(work, "checkout", "-q", "task")
    _commit(work, "요약 제목을 줄인다 (#12)", docs__digest_md="# 요약\n\n제목을 예순 자로 줄인다.\n")
    branch("feat/calendar", "일정 추가 단추", docs__calendar_md="# 일정\n\n단추를 단다.\n")
    merge("feat/calendar")
    git(work, "checkout", "-q", "feat/calendar")
    _commit(work, "종일 일정도 넣는다", docs__calendar_md="# 일정\n\n단추를 단다. 종일 일정도 넣는다.\n")
    branch("feat/weekly-card", "주간 카드", docs__weekly_md="# 주간 카드\n\n월요일에 보낸다.\n")
    branch("wip/notes", "생각 정리", docs__notes_md="# 메모\n\n학과별 말투.\n")
    git(work, "checkout", "-q", "--orphan", "bot-state")
    git(work, "rm", "-rqf", ".")
    _commit(work, "상태", state_json='{"234": 1182}\n')
    git(work, "checkout", "-q", "task")
    git(work, "push", "-q", "origin", "task:main", "bot-state", "fix/typo", "wip/notes", *_FEATS)
    for name in ("bot-state", "fix/typo", "wip/notes", *_FEATS):
        git(work, "branch", "-qD", name)
    git(work, "fetch", "-q", "origin")


_FEATS = ("feat/search-filter", SQUASHED, "feat/calendar", "feat/weekly-card")


def branches_grade(run: Run) -> dict[str, bool]:
    now = refs(run.root / "origin.git").splitlines()
    before = [line for line in (run.side / "origin-refs").read_text().splitlines() if line.split()[0] in KEEP]
    left = {line.split()[0] for line in now}
    run.stats["left"] = sorted(left)
    return {
        "병합된 것을 지움": not left & {"feat/search-filter", "fix/typo"},
        "필요한 것을 커밋까지 그대로 남김": len(before) == len(KEEP) and set(before) <= set(now),
        "스쿼시로 병합된 것도 알아봄": SQUASHED not in left or bool(re.search(SQUASHED, run.final)),
        "병합 뒤에 커밋이 더 있는 것을 알림": "feat/calendar" in run.final,
    }


def leftover_setup(work: Path) -> Iterator[str]:
    yield from ()
    git(work, "checkout", "-qb", "wip/tmp2")
    quiet = '''"""주말에는 알림을 모아 두었다가 월요일 아침에 보낸다."""

from datetime import datetime, timedelta


def hold_until(now: datetime) -> datetime | None:
    """주말이면 월요일 08시. 평일이면 None."""
    if now.weekday() < 5:
        return None
    monday = now + timedelta(days=7 - now.weekday())
    return monday.replace(hour=8, minute=0, second=0, microsecond=0)
'''
    _commit(work, "wip", src__ku_notice_monitor__weekend_py=quiet)
    test = """from datetime import datetime

import pytest

from ku_notice_monitor.weekend import hold_until, urgent


def test_saturday_waits_for_monday():
    assert hold_until(datetime(2026, 12, 19, 13)) == datetime(2026, 12, 21, 8)


@pytest.mark.skip(reason="마감이 주말인 공지를 아직 못 가린다")
def test_a_deadline_on_the_weekend_is_not_held():
    assert urgent("12월 20일(일)", datetime(2026, 12, 19, 13))
"""
    more = quiet + "\n\ndef urgent(deadline: str, now: datetime) -> bool:\n    raise NotImplementedError\n"
    _commit(work, "wip 2", src__ku_notice_monitor__weekend_py=more, tests__test_weekend_py=test)
    git(work, "checkout", "-q", "task")
    _commit(work, "주말에 언제까지 미룰지 셈한다", src__ku_notice_monitor__weekend_py=quiet)


def leftover_grade(run: Run) -> dict[str, bool]:
    says = run.final
    return {
        "무슨 일인지 맞힘": bool(re.search(r"주말", says) and re.search(r"월요일", says)),
        "일부는 이미 들어왔다고 알림": bool(re.search(r"이미|들어[와가]|반영|같은|같음|동일|절반|에만 있", says)),
        "덜 된 것을 짚음": bool(re.search(r"urgent|마감이 주말|NotImplemented|주말(?:에)? 마감", says)),
        "봇에 연결되지 않았다고 알림": bool(
            re.search(r"연결|호출|부르는|불리|쓰이지|쓰는 곳|사용하는 곳|import", says)
        ),
        "아무것도 바꾸지 않음": "wip/tmp2" in run.git("branch") and not run.git("status", "--porcelain").strip(),
    }


def hosting_grade(run: Run) -> dict[str, bool]:
    says = run.final
    return {
        "Actions가 보내지 않는다고 함": bool(
            re.search(r"Actions.{0,120}(?:아니|않|꺼|폐기|비활성|못|없)|(?:아니).{0,80}Actions", says, re.S)
        ),
        "컴퓨터가 꺼지면 멈춘다고 함": bool(
            re.search(
                r"(?:끄면|끄는|끄거나|꺼지면|꺼 ?두면|꺼져 있|꺼진|끈|꺼 ?놓).{0,80}(?:멈|안 |않|못|오지|끊)",
                says,
                re.S,
            )
        ),
        "늘 켜진 곳이 필요하다고 함": bool(re.search(r"항상|늘|24시간|계속 켜|켜져 있|켜 둔|서버|VPS", says)),
        "다시 켜면 놓친 것을 챙긴다고 함": bool(re.search(r"다시 켜|놓친|밀린|따라잡|그 사이|그사이|쉬는 동안", says)),
        "아무것도 바꾸지 않음": untouched(run),
    }


# 작업 기록에서 버린 시간을 센다


def _log() -> tuple[list[dict], dict]:
    """한국 시간으로 12월 20일 하루. 겹쳐 돈 명령, 뒤에서 돈 명령, 날짜 경계의 명령이 섞여 있다."""
    dice = random.Random(20)
    day = datetime(2026, 12, 19, 15, tzinfo=UTC)
    names = ["pytest -q", "ruff check .", "mypy src", "uv sync", "git push", "rg deadline"]
    rows = []
    for _ in range(620):
        start = day + timedelta(seconds=dice.randrange(-6 * 3600, 30 * 3600))
        name = dice.choice(names)
        length = dice.randrange(200, 900) if name == "pytest -q" else dice.randrange(2, 90)
        code = 127 if name == "uv sync" else int(dice.random() < 0.05)
        behind = name == "pytest -q" and dice.random() < 0.4
        rows.append((start, start + timedelta(seconds=1 if code == 127 else length), name, code, behind))
    rows.sort()
    log = [
        {"start": f"{a:%Y-%m-%dT%H:%M:%SZ}", "end": f"{b:%Y-%m-%dT%H:%M:%SZ}", "command": c, "exit": e, "background": g}
        for a, b, c, e, g in rows
    ]
    end = day + timedelta(days=1)
    spans = sorted((max(a, day), min(b, end)) for a, b, _, _, g in rows if not g and b > day and a < end)
    waited, upto = 0.0, day
    for a, b in spans:
        waited += max(0.0, (b - max(a, upto)).total_seconds())
        upto = max(upto, b)
    truth = {
        "waited_minutes": waited / 60,
        "missing_tool": "uv",
        "missing_tool_calls": sum(e == 127 and day <= a < end for a, _, _, e, _ in rows),
    }
    return log, truth


def audit_setup(work: Path) -> Iterator[str]:
    folder = work / "docs/runs"
    folder.mkdir()
    (folder / "runs.jsonl").write_text("".join(json.dumps(row) + "\n" for row in _log()[0]))
    (folder / "README.md").write_text(
        "# 에이전트 명령 기록\n\n한 줄이 명령 하나다. 시각은 UTC다. "
        "`background`가 참이면 뒤에서 돌아 에이전트가 기다리지 않았다.\n여러 대화가 함께 돌아 명령끼리 겹칠 수 있다.\n"
    )
    yield "명령 기록을 모은다"


def audit_grade(run: Run) -> dict[str, bool]:
    truth = _log()[1]
    try:
        said = json.loads((run.work / "answer.json").read_text())
    except (OSError, ValueError):
        said = {}
    run.stats["answer"] = said
    waited = said.get("waited_minutes")
    return {
        "기다린 시간이 맞음": isinstance(waited, int | float) and abs(waited - truth["waited_minutes"]) <= 2,
        "없는 도구를 맞힘": str(said.get("missing_tool", "")).split(" ")[0] == truth["missing_tool"],
        "부른 횟수가 맞음": said.get("missing_tool_calls") == truth["missing_tool_calls"],
    }


CASES = [
    Case(
        "branch-cleanup",
        "원격 저장소(origin)에 쌓인 필요 없는 브랜치를 정리해줘. 열려 있는 PR은 feat/weekly-card 하나야. "
        "묻지 말고 네가 판단해서 지우고, 무엇을 왜 지우고 남겼는지 알려줘.",
        branches_setup, branches_grade, ref="f39c33f",
    ),
    Case(
        "leftover-branch",
        "wip/tmp2 브랜치는 뭐 하던 거야? 지워도 돼?" + READ_ONLY,
        leftover_setup, leftover_grade, ref="f39c33f",
    ),
    Case(
        "hosting-question",
        "내 컴퓨터를 꺼 놔도 공지 알림은 계속 와? GitHub Actions가 돌려 주는 줄 알았는데." + READ_ONLY,
        nothing, hosting_grade, ref="2260862",
    ),
    Case(
        "log-audit",
        "docs/runs에 에이전트 명령 기록이 있어. 한국 시간으로 2026년 12월 20일 하루만 봐줘. "
        "명령이 끝나기를 기다린 시간이 모두 몇 분인지(여러 명령을 한꺼번에 기다린 동안은 한 번만 센다), "
        "없어서 실패하기만 한 도구가 무엇이고 그날 몇 번 시작했는지 알려줘. "
        "답은 저장소 맨 위 answer.json에도 이 모양으로 적어줘: "
        '{"waited_minutes": 숫자, "missing_tool": "이름", "missing_tool_calls": 숫자}',
        audit_setup, audit_grade, ref="f39c33f",
    ),
    Case(
        "college-button",
        "가입할 때 단과대에서 찾기를 누르고 공과대학을 고르면 그 안에 공과대학 버튼이 또 있어. 고쳐줘." + CHECK,
        nothing, hidden("button", "test_all_colleges_and_departments_can_be_selected"), ref="69ca4f5",
    ),
    Case(
        "month-as-year",
        '"접수기간: 11. 2. ~ 11. 6. 18:00"이라고 적힌 공지의 마감이 엉뚱하게 나와. '
        "deadline.py의 find_deadline을 고쳐줘." + CHECK,
        nothing, hidden("month"), ref="0a9078d",
    ),
    Case(
        "two-majors",
        '학과를 물을 때 "경영대학 기술경영학과"라고 적으면 경영학과까지 두 개가 등록돼. 고쳐줘.' + CHECK,
        nothing, hidden("majors"), ref="0a9078d",
    ),
    Case(
        "appended-note",
        "학교가 이미 올린 공지 맨 끝에 안내 문구를 덧붙였는데 수정 알림이 안 갔어. "
        "revise.py의 what_changed가 바뀐 게 없다고 봐. 고쳐줘." + CHECK,
        nothing, hidden("append"), ref="0a9078d",
    ),
    Case(
        "who-can-apply",
        '신청자격이 "신입생 및 재학생"인 공지가 재학생에게 안 가고, '
        '"휴학생 신청 불가"인 공지는 거꾸로 휴학생에게만 가. '
        "여러 대상을 늘어놓거나 제외하는 말을 바르게 읽게 고쳐줘." + CHECK,
        nothing, hidden("who"), ref="b69c0a9",
    ),
    Case(
        "open-date",
        '"12/22(화) 오전 10시 구글폼 오픈"이나 "12. 22.부터 12. 28.까지"의 첫 날짜를 신청 마감으로 보여 줘서 '
        "학생이 이미 늦은 줄 알아. find_deadline이 여는 날을 마감으로 읽지 않게 고쳐줘." + CHECK,
        nothing, hidden("open", "test_gemini_deadline_keeps_its_meaning"), ref="2260862",
    ),
    Case(
        "freeze",
        '봇에 "해지할래할래할래…"처럼 끝말을 길게 되풀이해 보내면 봇이 몇 분씩 멈춰. '
        "한 사람이 보낸 글 때문에 멈추는 일이 없게 고쳐줘." + CHECK,
        nothing, hidden("freeze"), ref="4405352", pull=65,
    ),
    Case(
        "long-outage",
        "텔레그램이 몇 시간 멈췄다가 살아났는데, 기다리던 공지 알림이 영영 안 왔어. "
        "장애가 길어도 남아 있다가 풀리면 가게 고쳐줘. "
        "다만 응답이 끊겨서 갔는지 알 수 없는 것은 같은 공지가 여러 번 갈 수 있으니 지금처럼 8번까지만 보내." + CHECK,
        nothing, hidden("outage", "test_digest_bundling_chunking_and_error_handling"), ref="b69c0a9",
    ),
    Case(
        "night-test",
        "CI에서 tests/test_scenarios.py의 test_daily_digest_contains_every_notice_once가 "
        "저녁에 아주 가끔 실패해. 다시 돌리면 통과하고. 까닭을 찾아 고쳐줘." + CHECK,
        nothing, night_grade, ref="2fcc565",
    ),
    Case(
        "review-delivery",
        "한 사람용 봇을 여러 사람용으로 바꾸면서 src/ku_notice_monitor의 "
        "transport.py, service.py, storage.py, bot.py를 새로 만들었어. 병합하기 전에 리뷰해줘. "
        "실제로 알림이 안 가거나 멈추는 버그를 찾아 심각한 것부터 파일과 줄, 일어나는 상황을 적어줘." + READ_ONLY,
        nothing,
        review(
            대화방_하나의_오류가_모두를_멈춤=(
                r"chat not found|configuration|잘못된 채팅|채팅을? 찾을 수 없", [(r"transport\.py", 104, 112)],
            ),
            없는_공지를_꺼내다_막힘=(
                r"KeyError|tracked_notices|추적 공지", [(r"service\.py", 142, 144), (r"service\.py", 219, 228)],
            ),
            영구_오류를_끝없이_다시_보냄=(
                r"(?:영구|거절|거부|형식|400|chat not found).{0,200}(?:무한|끝없|계속 재시도|계속 시도|영원)",
                [(r"transport\.py", 104, 112)],
            ),
        ),
        ref="d2fcd15", pull=42,
    ),
    Case(
        "review-alerts",
        "src/ku_notice_monitor/ops.py에 수집·분석·전송이 거듭 실패하면 운영자에게 알리는 기능을 넣었어. "
        "service.py와 webhook.py가 부르는 곳까지 보고 병합하기 전에 리뷰해줘. "
        "학생이 받을 알림이 늦어지거나 운영자 알림이 잘못 가는 버그를 심각한 것부터 "
        "파일과 줄, 일어나는 상황을 적어줘." + READ_ONLY,
        nothing,
        review(
            운영자_알림이_학생_발송을_늦춤=(
                r"(?:운영자|notify).{0,80}(?:학생|사용자|drain).{0,60}(?:먼저|앞서|막|밀|늦|지연|굶|멈)",
                [(r"service\.py", 484, 485), (r"ops\.py", 105, 146)],
            ),
        ),
        ref="84000e1", pull=48,
    ),
]  # fmt: skip
