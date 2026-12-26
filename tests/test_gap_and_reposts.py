"""멈춘 사이 밀려난 공지, 옮겨 올린 글, 알림 카드 요약의 회귀 테스트."""

import asyncio
import contextlib
import json
import re
import sqlite3
import time
from datetime import date, timedelta
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from test_scenarios import BOARDS, TODAY, Phone, School

from ku_notice_monitor import __main__ as runtime
from ku_notice_monitor import crawl
from ku_notice_monitor.brief import LINE, MAX_LINES, brief, clip
from ku_notice_monitor.catchup import CatchupSession
from ku_notice_monitor.deadline import show_day
from ku_notice_monitor.dialog import handle
from ku_notice_monitor.messages import card, time_left
from ku_notice_monitor.revise import what_changed
from ku_notice_monitor.select import Notice, local_facts, publish
from ku_notice_monitor.store import connect
from scripts import evaluate

LONG = (
    "신청 대상: 재학생. 장학금 100만원 지급. 신청 방법: 위인전 시스템에서 온라인으로 신청합니다. "
    "문의는 학생지원팀으로 하면 됩니다."
)


@pytest.fixture
def db(monkeypatch):
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    conn = connect(":memory:")
    yield conn
    conn.close()


@pytest.fixture
def phone(db):
    student = Phone(db)
    student.join("컴퓨터공학부", "2학년", "재학", "장학")
    return student


def send(db, key: str, title: str, body: str = "", published: str = "2026-12-15", board: str = "장학") -> int:
    n = Notice(key, title, board, published, f"https://www.konkuk.ac.kr/{key}", body)
    return publish(db, n, local_facts(n))


@pytest.mark.parametrize("board", [235, 262])
def test_recovery_does_not_send_notices_older_than_the_records(phone, board):
    """첫 방문 때 둘째 쪽에 있던 글은 기록에 없지만 새 공지도 아니다."""
    school = School()
    for i in range(60):
        school.write(board, f"예전 장학생 모집 {i}", days_ago=5)
    school.visit(phone.db, board)
    for i in range(25):
        school.write(board, f"새 장학생 모집 {i}")
    school.visit(phone.db, board)
    sent = "\n".join(phone.receive())
    assert "예전" not in sent
    assert all(f"새 장학생 모집 {i}\n" in sent for i in range(25))


@pytest.mark.parametrize("content", [{"text": "국가근로"}, {"sticker": {}}])
def test_any_message_after_unblocking_brings_notices_back(phone, content):
    """차단을 푼 학생이 시작 버튼 대신 바로 말을 걸거나 스티커를 보내도 다시 받는다."""
    with phone.db:
        phone.db.execute("update people set state='blocked'")
    chat = {"id": 7, "type": "private"}
    with phone.db:
        handle(phone.db, {"message": {"chat": chat, "from": chat, **content}})
    assert send(phone.db, "235:1", "교내 장학생 모집", published=TODAY.isoformat()) == 1
    assert len(phone.receive()) == 1


def test_no_extra_request_when_nothing_was_pushed_off(db):
    school = School()
    for i in range(30):
        school.write(235, f"공지 {i}")
    school.visit(db, 235)
    school.write(235, "새 공지")
    school.calls.clear()
    school.visit(db, 235)
    assert not [url for url in school.calls if "?" in url and not url.endswith("?row=1")]


class Unlucky(School):
    """둘째 쪽부터 응답하지 않는 학교 서버."""

    async def fetch(self, url: str, headers: dict, robots: bool = False) -> tuple[bytes, str, str]:
        if "?" in url and not url.endswith("?row=1"):
            self.calls.append(url)
            raise TimeoutError
        return await super().fetch(url, headers, robots)


def test_a_failing_second_page_is_retried_then_put_off(phone):
    school = Unlucky()
    school.write(235, "예전 장학 공지")
    school.visit(phone.db, 235)
    for i in range(25):
        school.write(235, f"새 장학생 모집 {i}")
    for _ in range(2):
        with pytest.raises(TimeoutError):
            asyncio.run(crawl.collect(phone.db, school, BOARDS[235]))  # type: ignore[arg-type]
    assert phone.receive() == []
    asyncio.run(crawl.collect(phone.db, school, BOARDS[235]))  # type: ignore[arg-type]
    assert len(phone.receive()) == 20
    school.write(235, "새 장학생 모집 25")
    school.visit(phone.db, 235)
    assert len(phone.receive()) == 1
    # 봇을 껐다 켜도 학교 서버가 나아지면 나머지가 온다.
    better = School()
    better.posts = school.posts
    better.visit(phone.db, 235)
    late = "\n".join(phone.receive())
    assert set(re.findall(r"새 장학생 모집 \d+", late)) == {f"새 장학생 모집 {i}" for i in range(5)}
    better.calls.clear()
    better.visit(phone.db, 235)
    assert phone.receive() == [] and len(better.calls) == 1


def test_a_gap_that_stays_unreadable_is_dropped_after_some_days(phone):
    school = Unlucky()
    school.write(235, "예전 장학 공지")
    school.visit(phone.db, 235)
    for i in range(25):
        school.write(235, f"새 장학생 모집 {i}")
    for _ in range(3):
        school.visit(phone.db, 235)
    gap = "select count(*) from cache where url like '%#gap'"
    assert phone.db.execute(gap).fetchone()[0] == 1
    for _ in range(crawl._GAP_LATER_RETRIES - 1):
        school.visit(phone.db, 235)
    assert phone.db.execute(gap).fetchone()[0] == 1
    school.visit(phone.db, 235)
    assert phone.db.execute(gap).fetchone()[0] == 0


def test_a_maintenance_page_does_not_close_the_gap(phone):
    """둘째 쪽이 잠깐 점검 화면을 보여 줘도 나중에 다시 읽는다."""
    school = School()
    school.write(262, "예전 장학 공지")
    school.visit(phone.db, 262)
    for i in range(25):
        school.write(262, f"새 장학생 모집 {i}")
    read = school.fetch

    async def maintenance(url, headers, robots=False):
        return (b"<html>maintenance</html>", "", "") if "?" in url else await read(url, headers, robots)

    school.fetch = maintenance  # type: ignore[method-assign]
    for _ in range(4):
        with contextlib.suppress(ValueError):
            school.visit(phone.db, 262)
    assert len(phone.receive()) == 20
    school.fetch = read  # type: ignore[method-assign]
    school.visit(phone.db, 262)
    assert len(phone.receive()) == 5


def test_an_edit_seen_while_a_gap_is_open_still_says_what_changed(phone):
    school = School()
    school.write(262, "예전 장학 공지", days_ago=9)
    school.visit(phone.db, 262)
    school.write(262, "교내 장학생 모집", "신청기간: 2026. 12. 1. ~ 2026. 12. 30.", days_ago=3)
    school.visit(phone.db, 262)
    assert len(phone.receive()) == 1
    for i in range(22):
        school.write(262, f"새 장학생 모집 {i}")
    with phone.db:
        phone.db.execute("insert into cache values(?,?,?)", (crawl.listing(BOARDS[262]) + "#gap", "1000", "0"))
    school.posts[262][1].update(title="교내 장학생 모집(기간 연장)")
    school.visit(phone.db, 262)
    changed = [text for text in phone.receive() if "기간 연장" in text]
    assert len(changed) == 1 and "✏️" in changed[0]


@pytest.mark.parametrize("grouping,messages", [("1", 21), ("0", 30)])
def test_old_notices_found_late_come_in_one_summary(phone, monkeypatch, grouping, messages):
    """며칠 응답하지 않던 게시판이 돌아왔을 때 카드가 쏟아지지 않는다. 묶기를 끄면 모두 카드로 온다."""
    monkeypatch.setenv("CATCHUP_GUARD", grouping)
    school = School()
    school.write(235, "예전 장학 공지", days_ago=9)
    school.visit(phone.db, 235)
    for i in range(30):
        school.write(235, f"새 장학생 모집 {i:02d}", days_ago=3)
    school.visit(phone.db, 235)
    CatchupSession().flush(phone.db)
    texts = phone.receive()
    assert len(texts) == messages
    assert all(f"새 장학생 모집 {i:02d}" in "\n".join(texts) for i in range(30))


@pytest.mark.parametrize(
    "first,second",
    [
        # 매달 같은 양식
        (("11월 취업장학 상담 안내", LONG + " 11월 20일 14시"), ("12월 취업장학 상담 안내", LONG + " 12월 18일 14시")),
        (("장학 상담 안내", LONG + " 일시: 11월 20일 14시"), ("장학 상담 안내", LONG + " 일시: 12월 18일 14시")),
        # 차수와 추가 모집
        (("장학생 모집 안내(1차)", LONG), ("장학생 모집 안내(2차)", LONG)),
        (("장학생 모집 안내", LONG), ("장학생 모집 안내(추가)", LONG)),
        # 제목만 같은 다른 글
        (("장학 안내", LONG), ("장학 안내", "교외 장학 재단에서 새로 뽑는 인원과 심사 기준을 알려 드립니다. " * 3)),
        # 본문이 그림이라 견줄 수 없는데 제목이 너무 흔함
        (("장학 안내", ""), ("장학 안내", "")),
    ],
)
def test_similar_but_different_notices_are_both_sent(phone, first, second):
    assert send(phone.db, "235:1", *first) == 1
    assert send(phone.db, "405:1", *second, board="컴퓨터공학부") == 1


@pytest.mark.parametrize(
    "title,body",
    [
        ("[학생지원팀] 2027학년도 동문 장학생 모집 안내(~1/8)", LONG[:60]),
        ("2027학년도 동문 장학생 모집", ""),
    ],
)
def test_a_copy_on_a_department_board_is_not_sent_again(phone, title, body):
    assert send(phone.db, "235:1", "2027학년도 동문 장학생 모집 안내", LONG) == 1
    assert send(phone.db, "405:1", title, body, board="컴퓨터공학부") == 0


def test_copy_still_reaches_students_who_did_not_get_the_first(phone):
    assert send(phone.db, "235:1", "2027학년도 동문 장학생 모집 안내", LONG) == 1
    late = Phone(phone.db, uid=8)
    late.join("컴퓨터공학부", "2학년", "재학", "장학")
    assert send(phone.db, "405:1", "2027학년도 동문 장학생 모집 안내", LONG, board="컴퓨터공학부") == 1
    assert [r[0] for r in phone.db.execute("select chat from mail order by rowid")] == [7, 8]


def test_a_correction_is_sent_even_though_the_original_was(phone):
    assert send(phone.db, "235:1", "2027학년도 동문 장학생 모집 안내", LONG) == 1
    assert send(phone.db, "235:1#rev:abc", "[수정] 2027학년도 동문 장학생 모집 안내", LONG) == 1


@pytest.mark.parametrize(
    "body,expected",
    [
        (
            "안녕하세요. 학생지원팀입니다.\n1. 대상: 2학년 재학생\n2. 장학금액: 200만원",
            "대상: 2학년 재학생\n혜택: 200만원",
        ),
        # 표 머리글과 상 이름은 신청 대상이 아니다.
        ("대상(大賞): 총장상\n접수방법: 이메일 제출", "방법: 이메일 제출"),
        ("신청 방법: 온라인 신청 https://example.com/a?b=1 까지", "방법: 온라인 신청 까지"),
        ("신청기간: 추후 안내\n지원자격\n재학생 및 휴학생", "대상: 재학생 및 휴학생"),
        ("", ""),
    ],
)
def test_brief_picks_facts_and_skips_greetings(body, expected):
    text = brief("장학생 모집", body, "2026-12-20")
    assert all(line in text.split("\n") for line in expected.split("\n"))
    assert "안녕하세요" not in text and "총장상" not in text


def test_a_body_with_only_a_link_counts_as_empty():
    assert brief("해커톤 안내", "온라인 접수: http://contest.example.com", "2026-12-20") == ""
    assert brief("설문 안내", "끝.https://www.konkuk.ac.kr/bbs/grad/262/1215392/artclView.do?layout=unknown", "") == ""


def test_brief_is_short_and_only_quotes_the_body():
    text = brief("장학생 모집", ("대상: 재학생 " + "아주 긴 설명 " * 40 + "\n") * 5, "2026-12-20")
    assert len(text.split("\n")) <= MAX_LINES and all(len(line) <= LINE for line in text.split("\n"))
    assert text.endswith("…")


def test_clip_cuts_between_words():
    assert clip("장학생 모집", 20) == "장학생 모집"
    assert clip("2027학년도 1학기 국가근로 장학생 모집", 18) == "2027학년도 1학기 국가근로…"


def test_time_left_and_image_only_card():
    today = date(2026, 12, 23)
    left = {d: time_left(show_day(date(2026, 12, d), today), "2026-12-15", today) for d in (22, 23, 24, 28)}
    assert left == {22: " · 마감 지났어요", 23: " · 오늘 마감", 24: " · 내일 마감", 28: " · D-5"}
    assert time_left("", "2026-12-15", today) == ""
    shown = card(1, "특강", "학과", "2026-12-15", "https://a.kr/1", "", "", "관심 분야", today)["text"]
    assert "그림이나 첨부파일" in shown


def test_search_finds_words_written_apart_and_ranks_titles_first(phone):
    day = TODAY.isoformat()
    send(phone.db, "235:1", "2027학년도 1학기 국가 근로 신청", "대상: 재학생", published=day)
    send(phone.db, "235:2", "교내 식당 휴무", "국가근로 학생은 확인하세요", published=day)
    text = phone.say("/search 국가근로")
    assert text.index("국가 근로 신청") < text.index("식당 휴무")


def test_search_shows_that_a_deadline_has_passed(phone):
    send(phone.db, "235:1", "장학생 모집", "신청기간: 2026. 1. 2. ~ 2026. 1. 5.", published=TODAY.isoformat())
    with phone.db:
        phone.db.execute("update posts set deadline='2020년 1월 5일(일)'")
    assert "마감 지났어요" in phone.say("/search 장학생")


@pytest.mark.parametrize(
    "asleep_days,broken_days,cards,summaries",
    [
        (3, 0, 0, 1),
        (0, 0, 3, 0),
        (0, 3, 0, 1),  # 봇은 켜져 있었지만 이 게시판만 며칠 응답하지 않았다.
        (0, 0.5, 3, 0),
    ],
)
def test_waking_from_sleep_sends_one_summary_instead_of_many_cards(
    phone, monkeypatch, asleep_days, broken_days, cards, summaries
):
    """노트북이 며칠 자다 깨면 프로세스는 살아 있지만 멈췄다 켠 것과 같다."""
    monkeypatch.setenv("HEARTBEAT_PATH", "")
    db, school = phone.db, School()
    school.write(235, "이전 공지", days_ago=9)
    clock = [time.time() - (asleep_days + broken_days) * 86400]
    broken_rounds = int(broken_days * 24)
    rounds: list[int] = []

    async def wait(stop: asyncio.Event, timeout: float) -> bool:
        if timeout < 60:
            await asyncio.sleep(0.01)
            return stop.is_set()
        rounds.append(1)
        if len(rounds) == 1:
            clock[0] += asleep_days * 86400
            for i in range(3):
                school.write(235, f"제{i}호 재단 장학생 모집", days_ago=2)
        if len(rounds) <= broken_rounds:
            school.broken.add(235)
            clock[0] += 3600
        elif school.broken or len(rounds) == 1:
            school.broken.clear()
        else:
            stop.set()
        return stop.is_set()

    async def idle(_db, _api) -> bool:
        return False

    api = MagicMock(call=AsyncMock(return_value=True))
    with (
        patch.object(runtime, "Telegram", return_value=api),
        patch.object(runtime, "Reader", return_value=school),
        patch.object(runtime, "catalog", return_value=[BOARDS[235]]),
        patch.object(runtime, "poll", idle),
        patch.object(runtime, "drain", idle),
        patch.object(runtime, "_wait_or_stop", wait),
        patch("time.time", lambda: clock[0]),
    ):
        asyncio.run(asyncio.wait_for(runtime.run(db), timeout=5))
    rows = db.execute("select payload from mail where bundled is null").fetchall()
    assert [sum(not r[0] for r in rows), sum(bool(r[0]) for r in rows)] == [cards, summaries]
    if summaries:
        assert "놓친 공지 3건" in json.loads(rows[-1][0])["text"]


@pytest.mark.parametrize("error", [runtime.Failure(429, 9999), sqlite3.OperationalError("database is locked")])
def test_a_long_wait_for_telegram_is_not_reported_as_healthy(db, tmp_path, monkeypatch, error):
    """한 번 실패한 뒤 오래 기다리는 동안에는 새 실패도 성공도 없다. 그래도 정상이라고 하지 않는다."""
    beat = tmp_path / "beat.json"
    monkeypatch.setenv("HEARTBEAT_PATH", str(beat))
    school = School()
    school.write(235, "공지")
    seen: list[dict] = []

    async def wait(stop: asyncio.Event, timeout: float) -> bool:
        if timeout == 900:
            await asyncio.sleep(0.01)
            seen.append(json.loads(beat.read_text(encoding="utf-8"))["chat"])
            if len(seen) == 4:
                stop.set()
        elif timeout > 1:
            await stop.wait()
        else:
            await asyncio.sleep(0.01)
        return stop.is_set()

    async def failing(_db, _api) -> bool:
        raise error

    async def idle(_db, _api) -> bool:
        return False

    with (
        patch.object(runtime, "Telegram", return_value=MagicMock(call=AsyncMock(return_value=True))),
        patch.object(runtime, "Reader", return_value=school),
        patch.object(runtime, "catalog", return_value=[BOARDS[235]]),
        patch.object(runtime, "poll", failing),
        patch.object(runtime, "drain", idle),
        patch.object(runtime, "_wait_or_stop", wait),
    ):
        asyncio.run(asyncio.wait_for(runtime.run(db), timeout=5))
    assert [(c["ok"], c["failed"]) for c in seen[1:]] == [(0, 1)] * 3


@pytest.mark.parametrize("error,blocked", [(TimeoutError, False), (crawl.Blocked, True)])
def test_heartbeat_names_the_boards_that_fail(db, tmp_path, monkeypatch, error, blocked):
    beat = tmp_path / "beat.json"
    monkeypatch.setenv("HEARTBEAT_PATH", str(beat))
    school = School()
    school.write(235, "공지")
    school.write(775, "공지")
    school.broken.add(775)
    school.error = error
    seen = []

    async def wait(stop: asyncio.Event, timeout: float) -> bool:
        if timeout >= 60:
            written = json.loads(beat.read_text(encoding="utf-8"))
            seen.append(written["failing_boards"])
            assert written["unread_pages"] == {}
            school.broken.clear()
            if len(seen) == 2:
                stop.set()
        await asyncio.sleep(0)
        return stop.is_set()

    async def idle(_db, _api) -> bool:
        return False

    with (
        patch.object(runtime, "Telegram", return_value=MagicMock(call=AsyncMock(return_value=True))),
        patch.object(runtime, "Reader", return_value=school),
        patch.object(runtime, "catalog", return_value=[BOARDS[235], BOARDS[775]]),
        patch.object(runtime, "poll", idle),
        patch.object(runtime, "drain", idle),
        patch.object(runtime, "_wait_or_stop", wait),
    ):
        asyncio.run(asyncio.wait_for(runtime.run(db), timeout=5))
    assert [[(b["name"], b["blocked"]) for b in boards] for boards in seen] == [[("컴퓨터공학부", blocked)], []]


def test_a_long_or_odd_message_never_becomes_a_search_error(phone):
    for text in ("안녕하세요 " * 40, "게시판:없는곳", "???", "'"):
        assert "너무 길어요" not in phone.say(text)
        assert phone.buttons()


LISTED = "- 재학생 신청 가능\n- 휴학생 신청 가능\n- 졸업생 문의\n서류는 10월 1일까지 내세요."
POLITE = "- 재학생도 신청 가능합니다\n- 휴학생도 신청 가능합니다\n담당 부서는 학생처\n통장 사본도 제출하세요"
FAR = "신청 자격: 2026학년도 1학기에 등록을 마친 "
TAIL = "포털에서 신청하세요. 서류는 학과 사무실에서 확인하고 학생처에서 다시 확인해요."
INFO = "대상: 재학생\n장소: 학생회관 201호\n일시: 12월 28일 14시\n" + "행사 설명을 적은 긴 글이에요. " * 12


@pytest.mark.parametrize(
    "old,new,expected",
    [
        # 다시 알리지 않는다: 띄어쓰기, 인사말, 저장하면서 잘린 뒷부분
        (INFO, INFO.replace("\n", " "), ""),
        (INFO, INFO + " 감사합니다.", ""),
        (INFO, INFO[:250], ""),
        (INFO[:250], INFO, ""),
        ("", "", ""),
        # 알린다: 짧아도 숫자나 중요한 말이 바뀌면 뜻이 달라진다.
        (INFO, INFO.replace("201호", "305호"), "305호"),
        (INFO, INFO.replace("14시", "16시"), "16시"),
        (INFO, "행사 취소\n" + INFO, "취소"),
        (INFO, INFO.replace("장소: 학생회관 201호\n", ""), "빠졌어요"),
        ("", INFO, "원문에서 확인"),
        # 받을 수 있는 사람이 바뀌면 짧아도 알린다. 조사만 바뀐 것은 알리지 않는다.
        (INFO, INFO.replace("재학생", "재학생 및 휴학생"), "재학생 및 휴학생"),
        (INFO, INFO.replace("재학생", "휴학생"), "휴학생"),
        (INFO.replace("재학생", "재학생, 휴학생"), INFO, "“대상: 재학생”"),
        (INFO.replace("재학생", "재학생은"), INFO.replace("재학생", "재학생이"), ""),
        # 인사말, 조사, 마침표만 바뀐 것은 알리지 않는다.
        (INFO, INFO + "많은 관심과 참여 바랍니다. 이상입니다.", ""),
        (INFO + "https://www.konkuk.ac.kr/artclView.do", INFO + "https://www.konkuk.ac.kr/artclView.do.", ""),
        (INFO + "학생은 하루 전에 오세요", INFO + "학생이 하루 전에 오세요", ""),
        (INFO + "신청은 상시로 받아요", INFO + "신청이 상시로 받아요", ""),
        (INFO, INFO.replace("행사 설명", "행사의 설명", 1), ""),
        ("많은 참여 바랍니다\n" + INFO, "많은 관심과 참여 부탁드립니다\n" + INFO, ""),
        ("방법: 누리집에서 신청하세요\n" + INFO, "방법: 누리집에서 신청해 주세요\n" + INFO, ""),
        ("대상: 관심 있는 학생입니다\n" + INFO, "대상: 관심 있는 학생이에요\n" + INFO, ""),
        ("봉사는 3시간 이상입니다\n" + INFO, "봉사는 3시간 이상이에요\n" + INFO, ""),
        ("신청할 수 있어요\n" + INFO, "신청할 수 있습니다\n" + INFO, ""),
        # 말끝 가운데서 잘린 글과 다 읽은 글을 견줄 때
        ("학교 앞 까페에서 해요\n" + INFO + "포털에서 신청하", "학교 앞 카페에서 해요\n" + INFO + TAIL, ""),
        ("학교 앞에 위치한 카페\n" + INFO, "학교 앞에 위치한 까페\n" + INFO, ""),
        # 바뀌지 않은 숫자나 대상 옆에서 조사와 기호만 바뀐 것도 알리지 않는다.
        (INFO.replace("201호", "201호에서"), INFO, ""),
        (INFO, INFO.replace("201호", "201호에서"), ""),
        (INFO, INFO.replace("대상: 재학생", "● 대상 재학생"), ""),
        (INFO, INFO.replace("28일 14시", "28일, 14시"), ""),
        # 비슷한 줄 가운데 하나가 빠지면 빠진 줄을 적는다.
        (LISTED, LISTED.replace("- 휴학생 신청 가능\n", ""), "빠졌어요: “- 휴학생 신청 가능”"),
        (LISTED.replace("- 휴학생 신청 가능\n", ""), LISTED, "“- 휴학생 신청 가능”"),
        # 한두 글자만 달라도 뜻이 바뀐다.
        ("봉사 3시간 이상 참여\n" + INFO, "봉사 3시간 이하 참여\n" + INFO, "3시간 이하"),
        ("4학기 이상 이수\n" + INFO, "4학기 이하 이수\n" + INFO, "4학기 이하"),
        ("평점은 3.0입니다\n" + INFO, "평점은 3.0 이상입니다\n" + INFO, "3.0 이상입니다"),
        ("봉사는 3시간 이상입니다\n" + INFO, "봉사는 3시간입니다\n" + INFO, "3시간입니다"),
        ("신청하면 됩니다\n" + INFO, "신청하면 안 됩니다\n" + INFO, "안 됩니다"),
        ("평점 B 이상\n" + INFO, "평점 C 이상\n" + INFO, "평점 C 이상"),
        ("남학생 기숙사\n" + INFO, "여학생 기숙사\n" + INFO, "여학생"),
        (FAR + "공대생\n" + INFO, FAR + "이공대생\n" + INFO, "이공대생"),
        ("평점 B+ 받은 학생\n" + INFO, "평점 B 받은 학생\n" + INFO, "평점 B 받은"),
        ("대상: 공대생\n" + INFO, "대상: 이공대생\n" + INFO, "이공대생"),
        ("장소 학생회관\n" + INFO, "장소 상허관\n" + INFO, "상허관"),
        ("장소\n공학관\n" + INFO, "장소\n신공학관\n" + INFO, "신공학관"),
        ("장소: 14:00 공학관\n" + INFO, "장소: 14:00 신공학관\n" + INFO, "신공학관"),
        # 짧아도 뜻이 뒤집힌 수정은 알린다.
        (INFO, INFO.replace("적은 긴", "적지 않은 긴"), "않은"),
        (LISTED, LISTED.replace("휴학생 신청 가능", "휴학생 신청 불가능"), "불가능"),
        (LISTED, LISTED.replace("10월 1일", "10월 11일"), "10월 11일"),
        (INFO, INFO.replace("학생회관", "상허관"), "상허관"),
        (INFO, INFO.replace("학생회관", "신학생회관"), "신학생회관"),
        ("제출 서류: 신청서\n" + INFO, "제출 서류: 신청서, 신분증 사본\n" + INFO, "신분증 사본"),
        (INFO.replace("학생회관", "법학도서관"), INFO.replace("학생회관", "도서관"), "도서관"),
        (INFO, INFO.replace("학생회관 201호", "상허연구관 강의실"), "상허연구관 강의실"),
        (INFO.replace("14시", "오전 10시"), INFO.replace("14시", "오후 10시"), "오후 10시"),
        (INFO + "참가비는 무료", INFO + "참가비는 유료", "유료"),
        (INFO, INFO.replace("재학생", "재학생과 교직원"), "교직원"),
        (POLITE, POLITE.replace("- 휴학생도 신청 가능합니다\n", ""), "빠졌어요: “- 휴학생도 신청 가능합니다”"),
        (POLITE, POLITE.replace("\n통장 사본도 제출하세요", ""), "빠졌어요: “통장 사본도 제출하세요”"),
        # 중요한 말이 빠지고 다른 말이 붙었으면 빠진 말도 적는다.
        (
            INFO.replace("장소", "졸업예정자도 신청 가능\n장소"),
            INFO.replace("긴 글이에요. ", "긴 글이에요. 많은 관심 바랍니다. ", 1),
            "졸업예정자도 신청 가능",
        ),
    ],
)
def test_what_changed_in_the_body(old, new, expected):
    change = what_changed("행사 안내", old, "행사 안내", new, "2026-12-15")
    assert expected in change if expected else change == ""


def test_change_note_says_what_the_number_is_about():
    def note(old: str, new: str) -> str:
        return what_changed("안내", old, "안내", new, "2026-12-15")

    office = "신청방법: 포털에서 신청\n문의: 학생복지팀 3번 창구"
    assert "“문의: 학생복지팀 5번 창구로 변경”" in note(office, office.replace("3번 창구", "5번 창구로 변경"))
    pay = "장학금액: 학기당 100만 원을 두 번에 나누어 지급하며 성적에 따라 달라질 수 있음"
    body = f"선발인원: 3명\n{pay}\n성적: 직전 학기 15학점 이상"
    both = note(body, body.replace("3명", "4명").replace("15학점", "12학점"))
    assert "선발인원: 4명" in both and "12학점 이상" in both
    long = body.replace("나누어 지급하며", "나누지 않고 한꺼번에 학생 본인 계좌로 지급하며").replace("3명", "4명")
    assert "선발인원: 4명" in note(body, long)
    # 가까운 두 곳을 보여 줄 때 같은 말을 되풀이하지 않는다.
    when = "신청: 10월 1일, 장소는 학생회관 본관 301호"
    assert note(when, when.replace("1일", "5일").replace("301", "302")).count("장소는") == 1
    # 바뀌지 않은 옆의 숫자 때문에 말투만 고친 곳이 먼저 나오면 안 된다.
    room = "장소는 학생회관 301호 앞이에요\n일정은 12월 중순 예정이에요\n서류는 온라인으로 받아요"
    fixed = room.replace("앞이에요", "앞입니다").replace("예정이에요", "예정입니다")
    moved = fixed.replace("온라인으로 받아요", "학생복지처 창구로 직접 가져와야 해요")
    assert "학생복지처 창구로 직접" in note(room, moved)
    # 문장 전체를 다듬었어도 바뀐 날짜가 줄임표에 가려지면 안 된다.
    old = "본 행사는 학생들의 진로 탐색을 돕기 위해 마련된 자리로서 많은 학생들의 참여를 바라며 관심 있는 학생은 "
    new = "이 행사는 학생의 진로 탐색을 도우려고 마련한 자리이니 많은 학생이 참여하기를 바라고 관심 있는 학생의 "
    old, new = old + "접수는 1월 5일", new + "접수는 1월 9일"
    assert "9일" in note(old, new)
    old = "제출 서류는 신청서이며 접수처에 내면 되고 서류 마감 시간은 10월 1일까지"
    new = "제출 서류는 신청서와 함께 재학증명서와 성적증명서와 가족관계증명서와 등록금 고지서도 내야 하며 "
    new += "서류 마감 시간은 10월 5일까지"
    assert "5일까지" in note(old, new)


def test_change_note_does_not_drop_a_new_place_for_two_new_numbers():
    old = "장소: 학생회관\n신청 안내를 읽어 주세요\n전화 450-1111\n담당 부서는 아래와 같아요\n선발 3명\n간식 있음"
    new = old.replace("학생회관", "상허관").replace("1111", "2222").replace("3명", "4명")
    change = what_changed("안내", old, "안내", new, "2026-12-15")
    assert all(word in change for word in ("상허관", "2222", "4명"))


def test_change_note_never_ends_in_an_empty_quote():
    link = "자세한 내용은 https://www.konkuk.ac.kr/konkuk/1111/artclView.do?layout=" + "category" * 8 + "&page=1 참고"
    edited = link.replace("1111", "2222").replace("page=1", "page=7")
    change = what_changed("안내", link, "안내", edited, "2026-12-15")
    assert "2222" in change and "page=7" in change and "“”" not in change


def test_digest_keeps_the_summary_after_a_long_change_note():
    note = "본문이 바뀌었어요: " + ", ".join(f"“{'가나다 ' * 18}{i}번 창구”" for i in range(2))
    row = {"title": "[수정] 안내", "board": "장학", "summary": f"✏️ {note}\n대상: 재학생", "url": "https://x"}
    text = runtime.format_digest("daily", [{"published": "", "deadline": "", "reason": "", **row}])[0]["text"]
    assert "1번 창구" in text and "\n대상: 재학생\n" in text


def test_a_changed_title_shows_the_old_one():
    assert "이전 제목: 행사 안내" in what_changed("행사 안내", INFO, "행사 취소 안내", INFO, "2026-12-15")


def test_endless_edits_stop_at_a_limit(phone):
    school = School()
    school.write(235, "이전 공지")
    school.visit(phone.db, 235)
    school.write(235, "재단 장학생 모집", "문의 1번")
    got = []
    for i in range(30):
        school.edit(235, body=f"문의 {i}번 창구")
        school.visit(phone.db, 235)
        got += phone.receive()
    assert len(got) == 1 + crawl.MAX_REVISIONS
    assert phone.db.execute("select count(*) from posts where key like '%#rev:%'").fetchone()[0] <= crawl.MAX_VERSIONS


class NoPages(School):
    """목록은 열리지만 글은 열리지 않는 학교 서버."""

    down = True

    async def fetch(self, url: str, headers: dict, robots: bool = False) -> tuple[bytes, str, str]:
        if self.down and "artclView" in url:
            self.calls.append(url)
            raise self.error
        return await super().fetch(url, headers, robots)


def listed_board() -> int:
    """목록에 본문이 없는 게시판."""
    return next(i for i, b in BOARDS.items() if b["parser"] == "k2web_list" and b["college"] == "대학 공통")


def test_notice_waits_for_its_text_while_the_page_is_down(phone):
    """예전에는 글이 한 번만 안 열려도 마감도 대상도 모르는 알림이 나가고, 다시 읽지 않았다."""
    school, board = NoPages(), listed_board()
    school.write(board, "예전 글", days_ago=5)
    school.visit(phone.db, board)
    due = TODAY + timedelta(days=9)
    for kind in ("성적", "근로"):
        school.write(board, f"{kind} 장학생 모집", f"대상: 재학생\n신청 마감: {due:%Y. %m. %d}.까지")
    for _ in range(2):
        school.visit(phone.db, board)
        assert phone.receive() == []
    school.down = False
    school.visit(phone.db, board)
    cards = phone.receive()
    assert len(cards) == 2 and all("D-9" in card for card in cards)


def test_one_deleted_page_does_not_use_up_the_patience_for_later_notices(phone):
    school, board = NoPages(), listed_board()
    school.write(board, "예전 글", days_ago=5)
    school.visit(phone.db, board)
    school.write(board, "성적 장학생 모집", "대상: 재학생")
    for _ in range(3):
        school.visit(phone.db, board)
    assert len(phone.receive()) == 1
    school.write(board, "근로 장학생 모집", "대상: 재학생")
    school.visit(phone.db, board)
    assert phone.receive() == []
    school.down = False
    school.visit(phone.db, board)
    assert "대상: 재학생" in phone.receive()[0]


def test_pages_that_were_not_requested_never_count_as_unreadable(phone):
    """막힌 서버가 쉬는 동안 남은 공지를 본문 없이 내보내지 않는다."""
    school, board = NoPages(), listed_board()
    school.write(board, "예전 글", days_ago=5)
    school.visit(phone.db, board)
    school.write(board, "성적 장학생 모집", "대상: 재학생")
    school.error = crawl.StillBlocked
    for _ in range(5):
        with contextlib.suppress(crawl.Blocked):
            school.visit(phone.db, board)
        assert phone.receive() == []


def test_unreadable_page_does_not_hold_the_board_back_forever(phone):
    school, board = NoPages(), listed_board()
    school.write(board, "예전 글", days_ago=5)
    school.visit(phone.db, board)
    for i in range(30):
        school.write(board, f"성적 장학생 모집 {i}호", "대상: 재학생")
    for _ in range(4):
        school.visit(phone.db, board)
    assert len(phone.receive()) < 30
    school.visit(phone.db, board)
    assert len(phone.receive()) >= 28


def test_a_broken_page_does_not_cost_the_next_notice_its_own_retry(phone):
    """앞 공지를 포기하는 바로 그때 뒤 공지가 한 번 안 열려도, 뒤 공지는 따로 기다린다."""
    school, board = NoPages(), listed_board()
    school.write(board, "예전 글", days_ago=5)
    school.visit(phone.db, board)
    school.write(board, "성적 장학생 모집", "대상: 재학생")
    school.write(board, "근로 장학생 모집", "대상: 재학생")
    for _ in range(3):
        school.visit(phone.db, board)
    assert ["성적" in card for card in phone.receive()] == [True]
    school.down = False
    school.visit(phone.db, board)
    assert ["근로" in card and "대상: 재학생" in card for card in phone.receive()] == [True]


def test_edits_of_real_notices_are_told_by_their_meaning():
    """실제 공지마다 대상을 넓히면 알리고, 띄어쓰기만 고치면 알리지 않는다."""
    bodies = [(n["title"], n["body"]) for n in evaluate.load("notices.json")["notices"] if len(n["body"]) > 120]
    widened = [(t, b, b.replace("재학생", "재학생 및 휴학생", 1)) for t, b in bodies if "재학생" in b]
    assert len(widened) >= 20
    for title, old, new in widened:
        assert "휴학생" in what_changed(title, old, title, new, "2026-12-15", old_cut=False, new_cut=False), title
    for title, body in bodies:
        spaced = body.replace(" ", "", 3)
        assert what_changed(title, body, title, spaced, "2026-12-15", old_cut=False, new_cut=False) == "", title
