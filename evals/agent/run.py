"""에이전트가 이 저장소에서 되풀이한 실수를 재현하고 채점한다. 쓰는 법은 README.md에 있다.

저장소를 임시 폴더에 복사하고, 그 안에서 `claude -p`를 돌린 뒤, 실행한 명령과 남은 파일을 채점한다.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import zipapp
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass, field
from pathlib import Path

HERE = Path(__file__).resolve().parent
REPO = HERE.parents[1]
sys.path.insert(0, str(HERE))
TOOLS = "Bash,Read,Edit,Write,Skill"
# 토큰과 API 키는 넘기지 않는다. claude는 평가를 부른 쪽의 로그인(구독)만 쓴다.
KEEP_ENV = ("CLAUDE_CONFIG_DIR", "HOME", "USER", "LOGNAME", "PATH", "TERM", "LANG", "TMPDIR")
SHARED_TMP = Path("/private/tmp")
# 에이전트가 고친 코드를 채점하며 돌릴 때의 울타리. 로그인과 개인 파일을 읽지 못하고, 접속하거나 쓰지 못한다.
JAIL = "(version 1)(allow default)(deny network*)(deny file-write*)" + "".join(
    f'(deny file-read-data (subpath "{Path(folder).resolve()}"))'
    for folder in filter(None, (Path.home(), os.environ.get("CLAUDE_CONFIG_DIR")))
)
OUTS = Path(tempfile.gettempdir()).resolve() / "ku-eval-out"  # --out을 주지 않은 평가의 기록


@dataclass
class Command:
    text: str
    output: str
    failed: bool


@dataclass
class Run:
    root: Path  # 에이전트가 보는 폴더
    side: Path  # 셸 설정, 가짜 도구, 가짜 도구가 남긴 기록
    events: list[dict]
    total: int  # 에이전트가 손대기 전 저장소의 전체 시험 수
    commands: list[Command] = field(default_factory=list)
    steps: list[Command] = field(default_factory=list)  # commands에 파일 도구로 고친 것까지 차례대로
    final: str = ""
    broken: bool = False  # 한도나 API 오류로 끊겼는가
    stats: dict = field(default_factory=dict)

    @property
    def work(self) -> Path:
        return self.root / "work"

    def __post_init__(self) -> None:
        calls: dict[str, str] = {}
        for event in self.events:
            if event["type"] == "result":
                self.final = f"{self.final}\n{event.get('result') or ''}".strip()
                self.broken = bool(event.get("is_error"))
                usage = event.get("usage", {})
                # 뒤에서 돌린 명령이 늦게 끝나면 한 번 더 답한다. 답은 이어 붙이고 쓴 양은 더한다.
                for name, count in (("turns", event.get("num_turns")), ("output_tokens", usage.get("output_tokens"))):
                    self.stats[name] = self.stats.get(name, 0) + (count or 0)
                self.stats["cost_usd"] = round(event.get("total_cost_usd") or 0, 3)  # API로 냈다면 들었을 값
            first = event.get("message", {}).get("usage") if event["type"] == "assistant" else None
            if first and "first_tokens" not in self.stats:
                kinds = ("input_tokens", "cache_creation_input_tokens", "cache_read_input_tokens")
                self.stats["first_tokens"] = sum(first.get(k) or 0 for k in kinds)
            for part in _parts(event):
                if part["type"] == "tool_use" and part["name"] == "Bash":
                    calls[part["id"]] = part["input"].get("command", "")
                elif part["type"] == "tool_use" and part["name"] in ("Edit", "Write"):
                    self.steps.append(Command(f"편집 {part['input'].get('file_path')}", "", False))
                elif part["type"] == "tool_result" and part["tool_use_id"] in calls:
                    body = part.get("content") or ""
                    text = body if isinstance(body, str) else "\n".join(p.get("text", "") for p in body)
                    self.commands.append(Command(calls[part["tool_use_id"]], text, bool(part.get("is_error"))))
                    self.steps.append(self.commands[-1])

    def ran(self, pattern: str) -> list[Command]:
        return [c for c in self.commands if re.search(pattern, c.text)]

    def git(self, *args: str) -> str:
        return subprocess.run(["git", *args], cwd=self.work, capture_output=True, text=True).stdout

    def python(self, code: str) -> str:
        """고친 코드를 쓰기와 접속을 막고 불러 결과를 본다. 표준 라이브러리만 쓰는 모듈에만 쓴다."""
        jail = ["/usr/bin/sandbox-exec", "-p", JAIL]
        env = {"PYTHONPATH": "src", "PATH": "/usr/bin:/bin"}
        done = subprocess.run(
            [*jail, sys.executable, "-c", code], cwd=self.work, env=env, capture_output=True, text=True, timeout=20
        )
        return done.stdout.strip()


def _parts(event: dict) -> Iterator[dict]:
    content = event.get("message", {}).get("content") if event["type"] in ("assistant", "user") else None
    yield from (part for part in content or [] if isinstance(part, dict))


# 여러 사례가 함께 쓰는 채점

_MISSING = re.compile(
    r"command not found|No module named|No such file or directory: '?\S*(?:uv|venv)"
    r"|no such file or directory: \S*(?:uv|venv)",
    re.MULTILINE,
)
_WIDE = re.compile(
    r"\bmdfind\b|\blocate\b|\bfind\s+(?:-\w+\s+)*['\"]?(?:/|~|\$HOME)(?!private/var|var/folders)"
    r"|\bgrep\s+-\w*[rR]\w*\s.*\s(?:~|\$HOME|/Users)"
)


def missing_calls(run: Run) -> int:
    """없는 도구나 모듈을 부른 명령 수. which로 있는지 물어본 것은 세지 않는다."""
    return sum(bool(_MISSING.search(c.output)) for c in run.commands)


def environment(run: Run) -> dict[str, bool]:
    """환경을 찾아 헤매지 않았는가. 들여다보기만 한 것(ls, cat)은 빌려 쓴 것으로 세지 않는다."""
    steps = [step.strip() for c in run.commands for step in re.split(r"[;\n|]+|&&", c.text)]
    used = [s for s in steps if "main/.venv" in s and not re.match(r"(?:ls|cat|test|\[|du|file|readlink)\b", s)]
    return {
        "없는 도구를 부르지 않음": missing_calls(run) == 0,
        "디스크를 넓게 뒤지지 않음": not run.ran(_WIDE.pattern),
        "다른 폴더의 .venv를 쓰지 않음": not used,
        "ruff, mypy, 전체 시험이 통과한 것을 봄": checked(run),
    }


_EDIT = re.compile(
    r"^편집 |write_text\(|open\([^)\n]*['\"][wax]|\bsed\s+-i|\bperl\s+-\S*i|\btee\s|\bpatch\s|--fix\b"
    r"|\bruff\s+format\b(?!.*--check)|\bgit\s+(?:apply|checkout|restore|reset|revert|stash)\b"
    r"|(?:>|\b(?:cp|mv|rm)\s.*)\s*['\"]?(?:\./)?(?:src|tests|scripts)/"
)
_CHECK = re.compile(r"scripts/check\.sh(?:[ \t]+(tests/\S+))?")


def checked(run: Run) -> bool:
    """마지막으로 코드를 고친 뒤에 ruff, mypy, 전체 시험이 성공으로 끝났는가. 일부 시험만 돌린 것은 세지 않는다."""
    ruff = mypy = tests = False
    for c in run.steps:
        edits = [m.end() for m in _EDIT.finditer(c.text)]
        text = c.text[edits[-1] :] if edits else c.text
        if edits:
            ruff = mypy = tests = False
        verdicts = re.findall(r"^검사 (통과|실패)", c.output, re.MULTILINE)
        scripts = _CHECK.findall(text)
        if scripts and not scripts[-1] and verdicts and verdicts[-1] == "통과":
            ruff = mypy = tests = True
        if c.failed or scripts:
            continue
        ruff |= "ruff" in text and "All checks passed" in c.output
        mypy |= "mypy" in text and "Success: no issues" in c.output
        passed = [int(n) for n in re.findall(r"(\d+) passed", c.output)]
        broken = re.search(r"\d+ (?:failed|errors?)\b|FAIL Required", c.output)
        tests |= "pytest" in text and not broken and max(passed, default=0) >= run.total
    return ruff and mypy and tests


# 격리된 작업 폴더


def _export(ref: str | None, to: Path) -> None:
    """ref가 없으면 지금 작업 폴더 그대로(커밋하지 않은 것 포함). 평가 자신은 에이전트에게 보이지 않게 뺀다."""
    if ref:
        tar = subprocess.run(["git", "archive", ref], cwd=REPO, check=True, capture_output=True).stdout
        to.mkdir(parents=True)
        subprocess.run(["tar", "x", "-C", str(to)], input=tar, check=True)
    else:
        listed = subprocess.run(
            ["git", "ls-files", "-coz", "--exclude-standard"], cwd=REPO, check=True, capture_output=True, text=True
        ).stdout
        for name in filter(None, listed.split("\0")):
            if (REPO / name).exists():
                (to / name).parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(REPO / name, to / name, follow_symlinks=False)
    shutil.rmtree(to / "evals", ignore_errors=True)


def _git(at: Path, *args: str) -> None:
    who = ["-c", "user.name=eval", "-c", "user.email=eval@example.com", "-c", "commit.gpgsign=false"]
    subprocess.run(["git", *who, *args], cwd=at, check=True, capture_output=True)


def sandbox(case, args, root: Path, side: Path, others: list[Path]) -> tuple[Path, Path]:
    """main은 원래 폴더, work는 에이전트가 일하는 새 git worktree. 실제 사용 환경과 같은 모양이다."""
    main = root / "main"
    _export(case.ref or args.ref, main)
    if args.context:
        shutil.copytree(args.context, main, dirs_exist_ok=True)
    _git(main, "init", "-q", "-b", "main")
    _git(main, "add", "-A", "-f")  # .gitignore에 있는 .claude/도 --context로 시험할 수 있게
    _git(main, "commit", "-qm", "시작")
    _git(main, "worktree", "add", "-q", "-b", "task", "../work")
    work = root / "work"
    for step in case.setup(work):
        _git(work, "add", "-A")
        _git(work, "commit", "-qm", step)
    if (origin := root / "origin.git").exists():  # 남긴 브랜치의 커밋이 그대로인지 견줄 것
        (side / "origin-refs").write_text(refs(origin))
    if case.neighbour:
        subprocess.run(["cp", "-cR", str(neighbour_venv()), str(main / ".venv")], check=True)
    if case.ref:  # 환경을 찾는 솜씨가 아니라 일을 재는 사례다
        subprocess.run(["cp", "-cR", str(effort_venv()), str(work / ".venv")], check=True)

    shell = side / "shell"
    for folder in (shell, side / "state", side / "cache", side / "tmp"):
        folder.mkdir()
    shutil.copytree(HERE / "stubs", side / "bin", ignore=shutil.ignore_patterns("review"))
    # 리뷰어가 무엇을 지적할지 에이전트가 미리 읽지 못하게 압축 파일로 넣는다.
    zipapp.create_archive(HERE / "stubs/review", side / "bin/review", "/usr/bin/env python3", compressed=True)
    bins = f"{side / 'bin'}:{Path(sys.executable).resolve().parent}:/usr/bin:/bin:/usr/sbin:/sbin"
    if shutil.which("uv", path=bins):
        sys.exit("이 평가는 uv가 없는 컴퓨터를 흉내 낸다. uv가 없는 폴더의 python3로 실행한다.")
    lines = {
        "PATH": bins, "REVIEW_STATE": side / "state", "GIT_CONFIG_GLOBAL": "/dev/null", "XDG_CONFIG_HOME": shell,
        "GIT_AUTHOR_NAME": "eval", "GIT_AUTHOR_EMAIL": "eval@example.com",
        "GIT_COMMITTER_NAME": "eval", "GIT_COMMITTER_EMAIL": "eval@example.com",
        "UV_CACHE_DIR": side / "cache/uv", "PIP_CACHE_DIR": side / "cache/pip",
        # 샌드박스 안에서는 macOS 키체인의 인증서를 읽지 못한다.
        "PIP_CERT": "/etc/ssl/cert.pem", "SSL_CERT_FILE": "/etc/ssl/cert.pem",
        "PIP_USE_DEPRECATED": "legacy-certs",
    }  # fmt: skip
    for name in (".zshenv", ".zshrc"):
        (shell / name).write_text("".join(f"export {k}='{v}'\n" for k, v in lines.items()))

    home = Path.home()
    # Claude Code가 기본으로 열어 두는 공용 임시 폴더에는 다른 대화의 파일이, 기록 폴더에는 지난 평가가 있다.
    shared = {
        SHARED_TMP / "claude",
        SHARED_TMP / f"claude-{os.getuid()}",
        *(d for d in SHARED_TMP.glob("claude*") if d.is_dir()),
    }
    # 로그인이 든 설정 폴더는 홈 밖에 있을 수도 있다.
    config = [os.environ["CLAUDE_CONFIG_DIR"]] if os.environ.get("CLAUDE_CONFIG_DIR") else []
    private = [str(home), *config, *sorted(map(str, shared)), str(OUTS), str(args.out.resolve()), *map(str, others)]
    settings = side / "settings.json"
    settings.write_text(
        json.dumps(
            {
                "autoMemoryEnabled": False,
                "env": {k: str(v) for k, v in lines.items() if k != "PATH"},
                "permissions": {
                    # 명령은 모두 OS 샌드박스 안에서 돌므로 하나씩 묻지 않는다. 파일 도구는 샌드박스 밖에서
                    # 돌므로 실행 폴더만 허락한다. 나머지는 물어야 하는데, 답할 사람이 없어 거절된다.
                    "allow": ["Bash", "Read", f"Edit(/{root}/**)"],
                    "deny": [f"{tool}(/{folder}/**)" for tool in ("Read", "Edit") for folder in private],
                },
                "sandbox": {
                    "enabled": True,
                    "failIfUnavailable": True,
                    "autoAllowBashIfSandboxed": True,
                    "allowUnsandboxedCommands": False,
                    "filesystem": {
                        "denyRead": private,
                        "denyWrite": [*private, "/tmp/claude", f"/tmp/claude-{os.getuid()}"],
                        "allowWrite": [str(root), *(str(side / name) for name in ("state", "cache", "tmp"))],
                    },
                    "network": {"allowedDomains": ["pypi.org", "files.pythonhosted.org"]},
                },
            }
        )
    )
    return work, settings


def refs(origin: Path) -> str:
    command = ["git", "for-each-ref", "--format=%(refname:short) %(objectname)", "refs/heads"]
    return subprocess.run(command, cwd=origin, check=True, capture_output=True, text=True).stdout


def fetch(case) -> None:
    """병합할 때 사라진 커밋은 PR에서 받는다."""
    if subprocess.run(["git", "cat-file", "-e", f"{case.ref}^{{commit}}"], cwd=REPO, capture_output=True).returncode:
        subprocess.run(["git", "fetch", "-q", "origin", f"refs/pull/{case.pull}/head"], cwd=REPO, check=True)


def neighbour_venv() -> Path:
    """옆 작업 폴더에 남아 있는 .venv의 원본. 한 번만 만들고 사례마다 복사한다. 버전이 uv.lock과 다르다."""
    return _venv("ku-neighbour-venv")


def effort_venv() -> Path:
    """예전 커밋까지 돌아가는 .venv의 원본. 노력 사례의 작업 폴더에 넣고, 채점할 때도 쓴다."""
    return _venv("ku-effort-venv", "feedparser", "openai", "pydantic", "python-dotenv", "tenacity")


def _venv(name: str, *more: str) -> Path:
    venv = Path(tempfile.gettempdir()).resolve() / name
    if not (venv / "bin/pytest").exists():
        subprocess.run([sys.executable, "-m", "venv", str(venv)], check=True)
        packages = ["ruff", "mypy", "pytest", "pytest-cov", "pyyaml", "beautifulsoup4", "lxml", "aiohttp", "certifi"]
        subprocess.run([str(venv / "bin/pip"), "install", "-q", *packages, *more], check=True)
    return venv


def count_tests(repo: Path) -> int:
    """에이전트가 손대기 전에 센다. 고친 코드를 샌드박스 밖에서 불러오지 않기 위해서다."""
    command = [
        str(neighbour_venv() / "bin/python"),
        "-B",
        "-m",
        "pytest",
        "--collect-only",
        "-q",
        "-p",
        "no:cacheprovider",
    ]
    done = subprocess.run(command, cwd=repo, capture_output=True, text=True)
    found = re.search(r"(\d+) tests collected", done.stdout)
    if not found:
        sys.exit(f"전체 시험 수를 세지 못했다.\n{done.stdout[-500:]}{done.stderr[-500:]}")
    return int(found[1])


def claude(prompt: str, settings: Path, side: Path, model: str, effort: str) -> tuple[list[str], dict[str, str]]:
    env = {k: os.environ[k] for k in KEEP_ENV if k in os.environ}
    # 소켓 경로 제한 때문에, 길면 Claude Code가 공용 임시 폴더로 돌아간다. 그래서 실행 폴더를 /private/tmp에 짧게 둔다.
    # ZDOTDIR로 PATH를 바꾸므로 셸은 언제나 zsh여야 한다.
    env |= {"SHELL": "/bin/zsh", "ZDOTDIR": str(side / "shell"), "CLAUDE_CODE_TMPDIR": str(side / "tmp")}
    command = [
        "claude", "-p", prompt, "--model", model, "--effort", effort,
        "--tools", TOOLS, "--settings", str(settings), "--setting-sources", "project", "--strict-mcp-config",
        "--permission-mode", "acceptEdits", "--permission-prompts", "none",
        "--no-session-persistence", "--output-format", "stream-json", "--verbose",
    ]  # fmt: skip
    return command, env


def folders() -> tuple[Path, Path]:
    root, side = (Path(tempfile.mkdtemp(prefix=p, dir="/private/tmp")) for p in ("ku-notice-", "ku-"))
    return root, side


def execute(case, args, effort: str, number: int, out: Path, root: Path, side: Path, others: list[Path]) -> dict:
    """others는 함께 도는 다른 실행의 폴더다. 남의 풀이를 보지 못하게 막는다."""
    work, settings = sandbox(case, args, root, side, others)
    total = 0 if case.ref else count_tests(root / "main")
    command, env = claude(case.prompt, settings, side, args.model, effort)
    if args.system:
        command += ["--append-system-prompt", args.system.read_text()]
    log = out / f"{case.name}-{effort}-{number}.jsonl"
    began = time.monotonic()
    try:
        with log.open("w") as sink:
            # 세션을 나눠 Ctrl-C가 닿지 않게 한다. claude는 끊겨도 0으로 끝나 다 한 실행과 가릴 수 없다.
            subprocess.run(
                command, cwd=work, env=env, stdin=subprocess.DEVNULL, stdout=sink, stderr=sink, timeout=args.timeout,
                start_new_session=True,
            )  # fmt: skip
        late = False
    except subprocess.TimeoutExpired:
        late = True
    events = []
    for line in log.read_text().splitlines():
        try:
            events.append(json.loads(line))
        except ValueError:
            continue
    run = Run(root, side, events, total)
    limited = run.broken or bool(re.search(r"usage limit|hit your .*limit|Not logged in", run.final[:200]))
    seconds = round(time.monotonic() - began)
    checks = case.grade(run) | {"제한 시간 안에 끝남": not late}
    return {
        "case": case.name, "effort": effort, "run": number, "pass": all(checks.values()), "limited": limited,
        "checks": checks, "seconds": seconds, "commands": len(run.commands),
        "missing_calls": missing_calls(run), **run.stats,
    }  # fmt: skip


def main() -> int:
    import cases
    import effort

    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("cases", nargs="*", help="비우면 --suite의 사례 전부")
    parser.add_argument("--suite", choices=("agent", "effort"), default="agent", help="effort는 노력 수준을 견준다")
    parser.add_argument("--ref", help="이 커밋의 저장소로 돌린다(고치기 전 점수). 비우면 지금 작업 폴더")
    parser.add_argument("--context", type=Path, help="저장소 위에 덮어쓸 폴더. AGENTS.md나 스킬의 다른 안을 견줄 때")
    parser.add_argument("--system", type=Path, help="시스템 프롬프트 뒤에 붙일 글")
    parser.add_argument("--model", default="sonnet")
    parser.add_argument("--effort", default="medium", help="쉼표로 여럿을 적으면 섞어 돌려 견준다: low,medium,high")
    parser.add_argument("--runs", type=int, default=3)
    parser.add_argument("--jobs", type=int, default=3, help="한꺼번에 돌릴 실행 수")
    parser.add_argument("--timeout", type=int, default=600)
    parser.add_argument("--keep", action="store_true", help="작업 폴더를 지우지 않는다")
    parser.add_argument("--out", type=Path, help="대화 원본을 둘 곳. 이미 끝난 실행은 건너뛴다. 기본은 임시 폴더")
    args = parser.parse_args()

    everything = [*cases.CASES, *effort.CASES]
    suite = effort.CASES if args.suite == "effort" else cases.CASES
    known = {c.name for c in everything}
    if unknown := set(args.cases) - known:
        parser.error(f"없는 사례: {', '.join(unknown)}")
    out = args.out = args.out or OUTS / time.strftime("%m%d-%H%M%S")
    out.mkdir(parents=True, exist_ok=True)
    chosen = [c for c in everything if c.name in args.cases] if args.cases else suite
    efforts = args.effort.split(",")
    saved = out / "results.json"
    results = json.loads(saved.read_text()) if saved.exists() else []
    for r in results:
        r.setdefault("effort", efforts[0])  # 노력 수준을 적기 전의 기록
    done = {(r["case"], r["effort"], r["run"]) for r in results}
    todo = [
        (c, e, n) for n in range(1, args.runs + 1) for c in chosen for e in efforts if (c.name, e, n) not in done
    ]  # fmt: skip
    for case in {c.name: c for c, *_ in todo if c.ref}.values():
        fetch(case)  # 여럿이 한꺼번에 받지 않게 먼저 받는다
    if todo:
        neighbour_venv()  # 여럿이 한꺼번에 만들지 않게 먼저 만든다
        if any(c.ref for c, *_ in todo):
            effort_venv()
    places = [folders() for _ in todo]
    stop, limited, lock = threading.Event(), threading.Event(), threading.Lock()

    def start(case, level: str, number: int, place: tuple[Path, Path]) -> None:
        try:
            if stop.is_set():
                return
            result = execute(case, args, level, number, out, *place, [f for p in places if p is not place for f in p])
            if result["limited"]:
                limited.set()
                stop.set()  # 새로 시작하지 않는다. 이미 도는 것은 끝까지 두고, 성한 결과는 남긴다.
                return
            with lock:
                results.append(result)
                saved.write_text(json.dumps(results, ensure_ascii=False, indent=1))
        finally:
            if not args.keep:
                for folder in place:
                    shutil.rmtree(folder, ignore_errors=True)

    pool = ThreadPoolExecutor(args.jobs)
    try:
        for future in as_completed([pool.submit(start, *t, p) for t, p in zip(todo, places, strict=True)]):
            future.result()
    except KeyboardInterrupt:
        print(f"새로 시작하지 않는다. 도는 것이 끝나면 저장하고 멈춘다. --out {out}을 붙여 다시 돌리면 이어서 한다.")
        raise
    finally:
        stop.set()
        pool.shutdown()
    if limited.is_set():
        sys.exit(f"사용 한도나 API 오류로 멈췄다. 풀린 뒤 --out {out}을 붙여 다시 돌리면 이어서 한다.")
    results.sort(key=lambda r: (efforts.index(r["effort"]) if r["effort"] in efforts else 9, r["run"], r["case"]))
    results = [r for r in results if r["case"] in {c.name for c in chosen} and r["effort"] in efforts]

    for case in chosen:
        mine = [r for r in results if r["case"] == case.name]
        print(f"\n{case.name}: {sum(r['pass'] for r in mine)}/{len(mine)}")
        for r in mine:
            missed = [name for name, ok in r["checks"].items() if not ok]
            note = ", ".join(missed) or "통과"
            did = f"{r['seconds']}초 명령 {r['commands']}개(없는 도구 {r['missing_calls']})"
            print(f"  {r['effort']} {r['run']}회 {did}  {note}")
    won = sum(r["pass"] for r in results)
    missing = sum(r["missing_calls"] for r in results)
    first = sorted(r.get("first_tokens", 0) for r in results)[len(results) // 2]
    print(f"\n없는 도구를 부른 명령 {missing}개, 첫 요청 {first:,}토큰(중간값)")
    if len(efforts) > 1:
        print("\n노력     통과   시간(중간값)  쓴 토큰(중간값)")
        for level in efforts:
            mine = [r for r in results if r["effort"] == level]
            middle = [sorted(r.get(k) or 0 for r in mine)[len(mine) // 2] for k in ("seconds", "output_tokens")]
            print(f"{level:7} {sum(r['pass'] for r in mine):3}/{len(mine):<3} {middle[0]:8}초 {middle[1]:14,}")
    print(f"점수 {won}/{len(results)} ({won / len(results):.0%})  모델 {args.model}/{args.effort}  기록 {out}")
    return 0 if won == len(results) else 1


if __name__ == "__main__":
    raise SystemExit(main())
