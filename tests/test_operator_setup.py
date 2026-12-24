"""문서만 보고 처음 설치하는 운영자와, 봇이 멈춘 것을 알아야 하는 운영자."""

import re
import shlex
import subprocess
import sys
import time
from pathlib import Path

import pytest

from ku_notice_monitor import __main__ as runtime
from ku_notice_monitor.dialog import handle
from ku_notice_monitor.ops import alert_operator, health_check, starting_since, write_heartbeat
from ku_notice_monitor.store import connect
from scripts import ops as ops_cli
from scripts import preflight

ROOT = Path(__file__).resolve().parents[1]
GUIDE = (ROOT / "docs/self-hosting.md").read_text(encoding="utf-8")


def commands(script: str) -> list[list[str]]:
    """안내서의 코드 상자에서 이 스크립트를 부르는 줄. 선택 항목을 [ ]로 적은 사용법 줄은 뺀다."""
    boxes = "\n".join(re.findall(r"```(?:sh|cron)\n(.*?)```", GUIDE.replace("\n   ", "\n"), re.S))
    lines = re.findall(rf"scripts/{script}\.py(.*)", boxes.replace("\\\n", " "))
    return [shlex.split(re.split(r"\s(?:>|>>|&&|2>|#)\s?", line)[0]) for line in lines if "[" not in line]


def test_every_command_in_the_guide_is_accepted():
    ops, checks = commands("ops"), commands("preflight")
    assert len(ops) >= 6 and len(checks) >= 2
    for words in ops:
        ops_cli.build_parser().parse_args(words)
    for words in checks:
        preflight.build_parser().parse_args(words)


def test_guide_keeps_every_file_where_the_bot_account_can_write():
    home = re.search(r"useradd .*--create-home --home-dir (\S+)", GUIDE)
    assert home
    assert f"DATABASE_PATH={home[1]}/" in GUIDE
    for target in re.findall(r">>? (/\S+)", GUIDE):
        assert target.startswith(home[1] + "/"), target


def test_guide_never_shortens_the_kept_backups():
    kept = [words[words.index("--keep") + 1] for words in commands("ops") if words[0] == "backup"]
    assert len(kept) >= 3 and set(kept) == {"14"}


def test_first_install_passes_preflight_without_a_database(tmp_path):
    missing = tmp_path / "ku-v2.sqlite3"
    assert [c["status"] for c in preflight.check_database(missing, new=True)] == [preflight.STATUS_PASS]
    assert not missing.exists()
    # 이관한 DB의 경로를 잘못 적었을 때는 그대로 실패해야 한다.
    failed = preflight.check_database(missing)[0]
    assert failed["status"] == preflight.STATUS_FAIL and "--new" in failed["detail"]
    nowhere = preflight.check_database(tmp_path / "none" / "ku-v2.sqlite3", new=True)[0]
    assert nowhere["status"] == preflight.STATUS_FAIL
    connect(str(missing)).close()
    assert len(preflight.check_database(missing, new=True)) > 1


def start(monkeypatch, path: Path, error: Exception | None = None) -> str:
    async def run(db):
        if error:
            raise error

    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "123:abc")
    monkeypatch.setenv("DATABASE_PATH", str(path))
    monkeypatch.setattr(runtime, "run", run)
    try:
        runtime.main()
    except SystemExit as stopped:
        return str(stopped.code)
    return ""


def test_startup_mistakes_are_explained(tmp_path, monkeypatch, capsys):
    assert "폴더가 없거나" in start(monkeypatch, tmp_path / "none" / "a.sqlite3")
    assert "TELEGRAM_BOT_TOKEN" in start(monkeypatch, tmp_path / "a.sqlite3", runtime.Failure(401))
    broken = tmp_path / "b.sqlite3"
    broken.write_bytes(b"not a database" * 100)
    assert "DB를 열 수 없어요" in start(monkeypatch, broken)
    assert broken.read_bytes().startswith(b"not a database")


def test_new_database_is_announced_so_a_wrong_path_is_noticed(tmp_path, monkeypatch, capsys):
    path = tmp_path / "a.sqlite3"
    assert start(monkeypatch, path) == ""
    first = capsys.readouterr()
    assert start(monkeypatch, path) == ""
    second = capsys.readouterr()
    assert "새 DB를 만들었어요" in first.err + first.out
    assert "새 DB를 만들었어요" not in second.err + second.out
    assert "봇 시작" in second.err + second.out


class TestAlerts:
    @pytest.fixture
    def server(self, tmp_path):
        path = tmp_path / "ku-v2.sqlite3"
        connect(str(path)).close()
        beat, sent = tmp_path / "beat.json", []

        def check(send=None, **fields) -> list[str]:
            if fields:
                write_heartbeat(beat, {"boards_ok": 44, "boards_failed": 0, "status": "ok", **fields})
            before = len(sent)
            alert_operator(health_check(path, heartbeat_path=beat), tmp_path / "told.json", send or sent.append)
            return sent[before:]

        return check

    def test_tells_once_when_the_bot_stops_and_once_when_it_is_back(self, server):
        assert server(status="ok") == []
        assert "멈춰" in server(status="stopped")[0]
        assert server(status="stopped") == []
        assert "다시 정상" in server(status="ok")[0]
        assert server(status="ok") == []

    def test_a_longer_outage_is_not_a_new_problem_but_another_one_is(self, server):
        def down(hours: int) -> list[dict]:
            return [{"id": 1, "name": "학사공지", "since": time.time() - hours * 3600}]

        assert len(server(failing_boards=down(25))) == 1
        assert server(failing_boards=down(26)) == []
        both = server(failing_boards=down(27), chat={"ok": 0, "failed": 9, "code": 409})
        assert "학사공지" in both[0] and "메시지를 받지 못하고" in both[0]
        assert server(failing_boards=down(28)) == []

    def test_reminds_once_a_day(self, server, monkeypatch):
        begun = time.time()
        told = []
        assert server(status="stopped")
        for half_hours in range(1, 100):
            monkeypatch.setattr(time, "time", lambda now=begun + half_hours * 1800: now)
            told += server()  # 멈춘 봇의 기록은 점점 오래된다.
        assert len(told) == 2 and all("멈춰" in text for text in told)

    def test_waits_for_a_full_round_before_saying_it_is_fixed(self, server):
        assert server(status="stopped")
        assert server(status="starting", boards_ok=0) == []
        assert server(status="stopped") == []
        assert "다시 정상" in server(status="ok")[0]

    def test_tells_again_when_a_solved_problem_returns(self, server):
        board = [{"id": 1, "name": "학사공지", "since": time.time() - 90000}]
        deaf = {"ok": 0, "failed": 9, "code": 409}
        assert server(failing_boards=board, chat=deaf)
        assert server(failing_boards=board) == []
        assert "메시지를 받지 못하고" in server(failing_boards=board, chat=deaf)[0]

    def test_retries_when_the_alert_itself_fails(self, server):
        def offline(text: str) -> None:
            raise OSError

        with pytest.raises(OSError):
            server(offline, status="stopped")
        assert server(status="stopped")

    def test_notices_a_bot_that_dies_again_and_again_while_starting(self, server, tmp_path, monkeypatch):
        """메모리가 모자라 강제로 꺼지면 멈췄다는 기록도 남지 않는다."""
        begun, told = time.time(), []
        for minutes in range(0, 120, 5):
            monkeypatch.setattr(time, "time", lambda now=begun + minutes * 60: now)
            told += server(status="starting", boards_ok=0, since=starting_since(tmp_path / "beat.json"))
        assert len(told) == 1 and "거듭 멈추는" in told[0]
        assert "다시 정상" in server(status="ok")[0]
        monkeypatch.setattr(time, "time", lambda: begun + 9 * 86400)
        assert starting_since(tmp_path / "beat.json") == begun + 9 * 86400

    def test_refuses_to_watch_without_a_heartbeat(self, tmp_path, monkeypatch, capsys):
        monkeypatch.setenv("HEARTBEAT_PATH", "")
        monkeypatch.setenv("OPERATOR_CHAT_ID", "77")
        assert ops_cli.main(["health", "--db", str(tmp_path / "a.sqlite3"), "--notify"]) == 1
        assert "HEARTBEAT_PATH" in capsys.readouterr().err

    def test_command_line_needs_a_chat_number(self, tmp_path, monkeypatch, capsys):
        path = tmp_path / "ku-v2.sqlite3"
        connect(str(path)).close()
        monkeypatch.delenv("OPERATOR_CHAT_ID", raising=False)
        monkeypatch.delenv("HEARTBEAT_PATH", raising=False)
        assert ops_cli.main(["health", "--db", str(path), "--notify"]) == 1
        assert "/id" in capsys.readouterr().err
        sent: list[str] = []
        monkeypatch.setenv("OPERATOR_CHAT_ID", "77")
        monkeypatch.setattr(ops_cli, "_send_to_operator", sent.append)
        assert ops_cli.main(["health", "--db", str(path), "--notify"]) == 1
        assert "실행된 기록이 없습니다" in sent[0]

    def test_bot_tells_the_chat_number(self):
        db = connect(":memory:")
        chat = {"id": 4321, "type": "private"}
        answer = handle(db, {"message": {"chat": chat, "from": chat, "text": "/id"}})
        assert answer and "4321" in answer[1]["text"]


def test_operations_tool_starts_quickly_and_alone():
    """cron이 30분마다 부른다. 봇 코드를 함께 읽어도 따로 떨어져 실행돼야 한다."""
    done = subprocess.run([sys.executable, "scripts/ops.py", "--help"], cwd=ROOT, capture_output=True, text=True)
    assert done.returncode == 0 and "health" in done.stdout


def test_health_names_the_school_firewall(tmp_path):
    """막힌 까닭을 모르면 운영자는 멀쩡한 네트워크와 게시판 주소만 들여다본다."""
    path, beat = tmp_path / "ku.sqlite3", tmp_path / "beat.json"
    connect(str(path)).close()

    def issues(ok: int, blocked: int, other: int, hours: int = 1) -> list[str]:
        since = time.time() - hours * 3600
        down = blocked + other
        boards = [{"id": i, "name": f"게시판{i}", "since": since, "blocked": i < blocked} for i in range(down)]
        write_heartbeat(beat, {"boards_ok": ok, "boards_failed": down, "failing_boards": boards})
        return health_check(path, heartbeat_path=beat)["issues"]

    assert "정보인프라팀" in issues(0, 44, 0)[0]
    assert "네트워크" in issues(0, 2, 42)[0]
    assert issues(24, 20, 0) == []
    late = issues(24, 18, 2, hours=30)
    assert len(late) == 3 and "18개" in late[-1] and "방화벽" in late[-1]


def test_health_notices_that_notices_have_lost_their_text(tmp_path):
    """학교가 공지 페이지 모양을 바꾸면 게시판은 모두 멀쩡한데 마감 없는 알림만 나간다."""
    path, beat = tmp_path / "ku.sqlite3", tmp_path / "beat.json"
    connect(str(path)).close()

    def issues(unread: dict[str, int], in_a_row: int = 0) -> list[str]:
        fields = {"unread_pages": unread, "unread_in_a_row": in_a_row}
        write_heartbeat(beat, {"boards_ok": 44, "boards_failed": 0, **fields})
        return health_check(path, heartbeat_path=beat)["issues"]

    assert issues({"철학과": 2, "경영학과": 1}) == []
    assert "‘경영학과’ 게시판에서" in issues({"철학과": 2, "경영학과": 3})[0]
    assert "여러 게시판에서" in issues({f"학과{i}": 3 for i in range(5)})[0]
    assert "‘경영학과’ 게시판에서" in issues({"경영학과": 5}, in_a_row=5)[0]
    assert "‘경영학과’ 등 여러 게시판에서" in issues({"경영학과": 3, "철학과": 2, "사학과": 2}, in_a_row=7)[0]
    # 한 게시판에 한 건씩이어도 이어서 다섯 건이면 학교 전체의 문제다.
    assert issues({f"학과{i}": 1 for i in range(6)}, in_a_row=4) == []
    assert "여러 게시판에서" in issues({f"학과{i}": 1 for i in range(6)}, in_a_row=6)[0]
