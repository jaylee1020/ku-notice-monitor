"""처음 쓰는 사람과 운영자가 겪는 흐름을 처음부터 끝까지 돌린다.

묶음 이름은 docs/quality.md의 평가 항목과 같다. scripts/evaluate.py가 묶음마다 통과 수를 센다.
네트워크와 실제 봇은 쓰지 않는다. 학교 서버는 School이, 텔레그램은 Phone이 흉내 낸다.
"""

import asyncio
import fcntl
import json
import re
import sqlite3
import time
from datetime import date, datetime, timedelta
from html import escape
from pathlib import Path
from unittest.mock import MagicMock, patch
from urllib.parse import parse_qs, urlsplit

import pytest
from test_migration_rehearsal import _create_legacy_db, _run_script

from ku_notice_monitor import __main__ as runtime
from ku_notice_monitor import crawl
from ku_notice_monitor.catchup import CatchupSession, touch_crawl_cursor
from ku_notice_monitor.dialog import handle
from ku_notice_monitor.ops import backup_db, health_check, restore_db, write_heartbeat
from ku_notice_monitor.select import Facts, Notice, local_facts, publish
from ku_notice_monitor.store import KST, connect
from scripts import ops as ops_cli

ROOT = Path(__file__).resolve().parents[1]
TODAY = datetime.now(KST).date()
BOARDS = {b["id"]: b for b in crawl.catalog()}


class Phone:
    """학생 한 명의 텔레그램 화면. 버튼은 화면에 보이는 이름으로만 누른다."""

    def __init__(self, db: sqlite3.Connection, uid: int = 7):
        self.db, self.uid = db, uid
        self.screen: dict = {}
        self.inbox: list[dict] = []
        self.down = False

    @property
    def text(self) -> str:
        return str(self.screen.get("text", ""))

    def buttons(self) -> dict[str, str]:
        rows = self.screen.get("reply_markup", {}).get("inline_keyboard", [])
        return {b["text"]: b["callback_data"] for row in rows for b in row if "callback_data" in b}

    def say(self, text: str) -> str:
        chat = {"id": self.uid, "type": "private"}
        return self._show(handle(self.db, {"message": {"chat": chat, "from": chat, "text": text}}))

    def tap(self, *labels: str) -> str:
        for label in labels:
            found = [v for k, v in self.buttons().items() if label in k]
            assert found, f"‘{label}’ 버튼이 없어요. 보이는 버튼: {list(self.buttons())}"
            chat = {"id": self.uid, "type": "private"}
            message = {"chat": chat, "message_id": 1, "text": self.text}
            self._show(handle(self.db, {"callback_query": {"from": chat, "data": found[0], "message": message}}))
        return self.text

    def _show(self, result) -> str:
        if result and result[1]:
            self.screen = result[1]
        return self.text

    async def call(self, method: str, **payload):
        if self.down:
            raise runtime.Failure(503)
        self.inbox.append(payload)
        self.screen = payload
        return True

    def receive(self, at: float | None = None) -> list[str]:
        """기다리던 알림을 모두 받는다. 예약 시각이 있으면 그 시각으로 옮긴다."""
        before = len(self.inbox)
        with self.db:
            self.db.execute("update people set start=null,end=null")
            if at is not None:
                self.db.execute("update mail set due=0 where sent is null and due<=?", (at,))
        for _ in range(500):
            with self.db:
                self.db.execute("update mail set due=0 where sent is null and due<=?", (time.time() + 60,))
            if not asyncio.run(runtime.drain(self.db, self)):  # type: ignore[arg-type]
                break
            if self.down:
                break
        return [str(m["text"]) for m in self.inbox[before:]]

    def join(self, major: str, year: str, status: str, *interests: str) -> str:
        self.say("/start")
        self.tap("동의하고 시작하기")
        self.say(major)
        self.tap(year, status, *interests, "선택 완료", "건너뛰기")
        assert "저장 완료" in self.text
        return self.text


class School:
    """학교 게시판. 목록은 최신 글부터 한 쪽씩, 실제 서버처럼 row와 page로 나눠 준다."""

    def __init__(self) -> None:
        self.http = MagicMock()
        self.posts: dict[int, list[dict]] = {}
        self.broken: set[int] = set()
        self.error: type[Exception] = TimeoutError
        self.page_failures: dict[int, int] = {}
        self.body_waits: dict[str, int] = {}
        self.unread_pages: dict[str, int] = {}
        self.full_reads: dict[int, tuple[float, str]] = {}
        self.wasted_probes: dict[int, int] = {}
        self.calls: list[str] = []

    def write(self, board: int, title: str, body: str = "", days_ago: int = 0) -> None:
        posts = self.posts.setdefault(board, [])
        posts.append(dict(seq=1000 + len(posts), title=title, body=body, day=TODAY - timedelta(days=days_ago)))

    def edit(self, board: int, **changes: str) -> None:
        """가장 최근 글을 고친다."""
        self.posts[board][-1].update(changes)

    async def fetch(self, url: str, headers: dict, robots: bool = False) -> tuple[bytes, str, str]:
        self.calls.append(url)
        parts = urlsplit(url)
        board = int(re.findall(r"/bbs/[\w-]+/(\d+)/", parts.path)[0])
        if board in self.broken:
            raise self.error
        posts = sorted(self.posts.get(board, []), key=lambda p: -p["seq"])
        view = re.search(r"/(\d+)/artclView", parts.path)
        if view:
            body = next(p["body"] for p in posts if p["seq"] == int(view[1]))
            return f'<div class="view-con">{escape(body)}</div>'.encode(), "", ""
        query = parse_qs(parts.query)
        size = int(query.get("row", ["20"])[0])
        start = (int(query.get("page", ["1"])[0]) - 1) * size
        base = parts.path.rsplit("/", 1)[0]
        shown = posts[start : start + size]
        if "rssList" in parts.path:
            items = "".join(
                f"<item><title>{escape(p['title'])}</title><link>https://{parts.netloc}{base}/{p['seq']}/artclView.do"
                f"</link><pubDate>{p['day']} 00:00:00.0</pubDate><description>{escape(p['body'][:300])}</description>"
                "</item>"
                for p in shown
            )
            return f"<rss><channel><title>공지</title>{items}</channel></rss>".encode(), "", ""
        rows = "".join(
            f'<tr><td class="td-num">{len(posts) - i}</td>'
            f'<td><a href="{base}/{p["seq"]}/artclView.do"><strong>{escape(p["title"])}</strong></a></td>'
            f'<td class="td-date">{p["day"]:%Y.%m.%d}</td></tr>'
            for i, p in enumerate(shown, start)
        )
        return f"<table>{rows}</table>".encode(), "", ""

    def visit(self, db: sqlite3.Connection, *boards: int, after_outage: bool = False) -> None:
        """봇이 게시판을 한 바퀴 돈다. 실패한 게시판은 건너뛴다."""
        session = CatchupSession()
        if after_outage:
            session.hold_backlog(db)
        for board in boards:
            try:
                asyncio.run(crawl.collect(db, self, BOARDS[board], catchup=session if after_outage else None))  # type: ignore[arg-type]
            except TimeoutError:
                pass
        session.flush(db)


@pytest.fixture
def db(monkeypatch):
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    conn = connect(":memory:")
    yield conn
    conn.close()


@pytest.fixture
def phone(db):
    return Phone(db)


@pytest.fixture
def school():
    return School()


class TestSignUp:
    """가입 흐름"""

    def test_freshman_joins_with_buttons_only(self, phone):
        phone.say("/start")
        phone.tap("동의하고 시작하기", "단과대에서 찾기")
        phone.tap("KU자유전공학부", "1학년", "재학", "장학", "수강신청", "선택 완료", "건너뛰기")
        assert "저장 완료" in phone.text and "KU자유전공학부" in phone.text

    def test_draft_survives_a_detour(self, phone):
        phone.say("/start")
        phone.tap("동의하고 시작하기")
        phone.say("컴퓨터공학부")
        phone.say("/search 장학")
        phone.say("/start")
        assert "학년" in phone.text
        phone.tap("1학년", "재학", "장학", "선택 완료", "건너뛰기")
        assert "컴퓨터공학부" in phone.text

    def test_unknown_department_is_reported_before_saving(self, phone):
        phone.say("/start")
        phone.tap("동의하고 시작하기")
        phone.say("마법학과")
        assert "찾지 못해" in phone.text

    def test_cancelled_edit_keeps_the_saved_profile(self, phone):
        phone.join("경영학과", "2학년", "휴학", "장학")
        phone.say("/profile")
        phone.tap("전체 수정")
        phone.say("수학과")
        phone.tap("취소")
        assert "경영" in phone.say("/profile") and "수학과" not in phone.text

    def test_first_screen_after_joining_shows_real_notices(self, phone, school):
        school.write(235, "[교외][생활비] 2027학년도 장학생 모집", "대상: 전 학년 재학생")
        school.visit(phone.db, 235)
        phone.join("컴퓨터공학부", "1학년", "재학", "장학")
        phone.tap("맞춤 공지 보기")
        assert "장학생 모집" in phone.text and "관심 분야" in phone.text


class TestDelivery:
    """빠짐·중복 발송"""

    def test_restart_does_not_repeat_a_notice(self, phone, school):
        phone.join("컴퓨터공학부", "1학년", "재학", "장학")
        school.write(235, "이전 장학 공지")
        school.visit(phone.db, 235)
        school.write(235, "성적 장학생 선발 안내", "대상: 재학생")
        school.visit(phone.db, 235)
        assert len(phone.receive()) == 1
        school.visit(phone.db, 235)
        school.visit(phone.db, 235, after_outage=True)
        assert phone.receive() == []

    @pytest.mark.parametrize("board", [235, 262])
    def test_notices_pushed_off_the_first_page_are_recovered(self, db, school, board):
        with db:
            db.execute("insert into people(chat,profile) values(7,?)", (json.dumps({"interests": ["장학"]}),))
        school.write(board, "장학 안내 시작")
        school.visit(db, board)
        for i in range(45):
            school.write(board, f"장학생 모집 {i}호", f"{i}번째 재단의 장학생 모집이에요.", days_ago=3 - i // 15)
        school.calls.clear()
        school.visit(db, board, after_outage=True)
        assert db.execute("select count(*) from posts where title like '장학생 모집%'").fetchone()[0] == 45
        assert sum("artclView" not in url for url in school.calls) <= 4

    def test_first_visit_to_a_board_does_not_flood(self, phone, school):
        phone.join("컴퓨터공학부", "1학년", "재학", "장학")
        for i in range(20):
            school.write(235, f"장학생 모집 {i}호")
        school.visit(phone.db, 235)
        assert phone.receive() == []

    def test_an_hour_long_telegram_outage_loses_nothing(self, phone, school):
        phone.join("컴퓨터공학부", "1학년", "재학", "장학")
        school.write(235, "이전 공지")
        school.visit(phone.db, 235)
        school.write(235, "성적 장학생 선발 안내")
        school.visit(phone.db, 235)
        phone.down = True
        for _ in range(12):
            assert phone.receive() == []
            with phone.db:
                phone.db.execute("update mail set due=0")
        phone.down = False
        assert len(phone.receive()) == 1

    def test_daily_digest_contains_every_notice_once(self, phone, school, monkeypatch):
        # receive()는 1분 안에 보낼 것까지 꺼낸다. 요약이 나가는 21시 직전에 돌면 요약이 미리 나온다.
        noon = datetime.combine(TODAY, datetime.min.time(), KST) + timedelta(hours=12)
        monkeypatch.setattr("time.time", noon.timestamp)
        phone.join("컴퓨터공학부", "1학년", "재학", "장학")
        phone.tap("알림 방식 선택", "하루 요약")
        school.write(235, "이전 공지")
        school.visit(phone.db, 235)
        for i in range(12):
            school.write(235, f"장학생 모집 {i}호", f"{i}번 재단 장학생을 모집해요.")
        school.visit(phone.db, 235)
        assert phone.receive() == []
        text = "\n".join(phone.receive(at=time.time() + 86400 * 2))
        assert [text.count(f"장학생 모집 {i}호\n") for i in range(12)] == [1] * 12

    def test_weekly_digest_student_hears_before_the_deadline(self, phone, school):
        """요약은 닷새 뒤에 가고 접수는 이틀 뒤에 끝난다."""
        phone.join("컴퓨터공학부", "1학년", "재학", "장학")
        phone.tap("알림 방식 선택", "주간 요약", "월화수목금토일"[(TODAY.weekday() + 5) % 7])
        school.write(235, "이전 공지")
        school.visit(phone.db, 235)
        end = TODAY + timedelta(days=2)
        school.write(235, "재단 장학생 모집", f"신청기간: {end:%Y. %m. %d.} 18:00까지")
        school.visit(phone.db, 235)
        assert "재단 장학생 모집" in "\n".join(phone.receive())

    def test_summary_after_a_long_outage_lists_every_matching_notice(self, phone, school):
        phone.join("컴퓨터공학부", "1학년", "재학", "장학")
        school.write(235, "이전 공지", days_ago=9)
        school.visit(phone.db, 235)
        for i in range(40):
            school.write(235, f"제{i}호 재단 장학생 모집", days_ago=4)
        school.visit(phone.db, 235, after_outage=True)
        messages = phone.receive()
        text = "\n".join(messages)
        assert [text.count(f"제{i}호 재단") for i in range(40)] == [1] * 40
        assert len(messages) <= 5 and all(len(m) <= 4096 for m in messages)


    def test_a_student_who_moved_up_a_year_misses_nothing(self, phone, school):
        """1학년으로 가입한 학생은 다음 3월에 2학년이다. 아직 고치지 않았어도 2학년 공지를 받는다."""
        phone.join("컴퓨터공학부", "1학년", "재학", "장학")
        school.write(235, "이전 공지")
        school.visit(phone.db, 235)
        march = date(TODAY.year + (TODAY.month > 2), 3, 5)
        for year in (1, 2, 3):
            body = f"지원대상: {year}학년 재학생"
            school.write(235, f"새봄 {year}학년 장학생 모집", body, days_ago=(TODAY - march).days)
        school.visit(phone.db, 235)
        got = " ".join(phone.receive())
        assert "1학년 장학생" in got and "2학년 장학생" in got and "3학년 장학생" not in got

    def test_must_know_academic_notices_arrive_whatever_the_interests(self, db, school):
        """철학과는 게시판을 모으지 않는다. 학사공지에서 놓치면 다른 곳에서 알 길이 없다."""
        people = {
            "신입생": Phone(db, 1),
            "휴학생": Phone(db, 2),
            "졸업 예정자": Phone(db, 3),
        }
        for phone, answers in zip(
            people.values(), (("1학년", "재학"), ("2학년", "휴학"), ("4학년", "졸업예정")), strict=True
        ):
            phone.join("철학과", *answers, "봉사")
        school.write(234, "이전 학사 공지")
        school.visit(db, 234)
        year = TODAY.year - (TODAY.month < 3)
        school.write(234, f"{year}년 졸업예정자 졸업유예 신청 안내", "신청 대상: 졸업예정자")
        school.write(234, f"{year}학년도 신입생 기초학력평가 실시 안내", "대상: 신입생")
        school.write(234, "이번 학기 등록금 납부(등록) 안내", "학사정보시스템에서 고지서를 확인하세요.")
        school.visit(db, 234)
        got: dict[str, set[str]] = {}
        for name, phone in people.items():
            with db:
                db.execute("update mail set due=9e9 where chat!=? and sent is null", (phone.uid,))
                db.execute("update mail set due=0 where chat=? and sent is null", (phone.uid,))
            text = "\n".join(phone.receive())
            got[name] = {word for word in ("졸업유예", "기초학력평가", "등록금 납부") if word in text}
        assert got == {
            "신입생": {"기초학력평가", "등록금 납부"},
            "휴학생": {"등록금 납부"},
            "졸업 예정자": {"졸업유예", "등록금 납부"},
        }


class TestReadability:
    """메시지 가독성"""

    def _card(self, phone: Phone, title: str, body: str) -> str:
        n = Notice("235:1", title, "장학공지", TODAY.isoformat(), "https://www.konkuk.ac.kr/1", body)
        publish(phone.db, n, local_facts(n), verdicts={7: (True, "관심 분야예요.")})
        return phone.receive()[0]

    def test_image_only_notice_says_so(self, phone):
        phone.join("컴퓨터공학부", "1학년", "재학", "장학")
        text = self._card(phone, "재단 장학생 선발 안내", "")
        assert re.search("그림|이미지|첨부", text) and "원문" in text

    def test_deadline_tells_how_many_days_are_left(self, phone):
        phone.join("컴퓨터공학부", "1학년", "재학", "장학")
        end = TODAY + timedelta(days=5)
        text = self._card(phone, "재단 장학생 선발 안내", f"접수 기간: ~ {end:%Y. %m. %d.} 18:00")
        assert re.search(r"D-5|5일 (남|뒤|전)", text)

    def test_every_digest_entry_links_to_the_original(self, phone, school):
        phone.join("컴퓨터공학부", "1학년", "재학", "장학")
        phone.tap("알림 방식 선택", "하루 요약")
        school.write(235, "이전 공지")
        school.visit(phone.db, 235)
        for i in range(3):
            school.write(235, f"장학생 모집 {i}호", f"{i}번 재단")
        school.visit(phone.db, 235)
        text = phone.receive(at=time.time() + 86400 * 2)[0]
        assert text.count("https://") == 3

    def test_a_correction_says_what_changed_and_small_edits_stay_silent(self, phone, school):
        phone.join("컴퓨터공학부", "1학년", "재학", "장학")
        school.write(235, "이전 공지")
        school.visit(phone.db, 235)
        body = "대상: 재학생\n신청기간: {:%Y. %m. %d.}까지"
        school.write(235, "재단 장학생 모집", body.format(TODAY + timedelta(days=3)))
        school.visit(phone.db, 235)
        assert len(phone.receive()) == 1
        school.edit(235, body=body.format(TODAY + timedelta(days=3)) + " 감사합니다.")
        school.visit(phone.db, 235)
        assert phone.receive() == []
        for days in (5, 8, 12):
            school.edit(235, body=body.format(TODAY + timedelta(days=days)))
            school.visit(phone.db, 235)
            (card,) = phone.receive()
            assert "마감이 바뀌었어요" in card and f"D-{days}" in card

    def test_summary_after_an_outage_puts_open_deadlines_first(self, phone, school):
        phone.join("컴퓨터공학부", "1학년", "재학", "장학")
        school.write(235, "이전 공지", days_ago=9)
        school.visit(phone.db, 235)
        for name, days in (("지난", -1), ("느긋한", 20), ("급한", 2)):
            due = TODAY + timedelta(days=days)
            school.write(235, f"{name} 장학생 모집", f"신청기간: {due:%Y. %m. %d.}까지", days_ago=4)
        school.visit(phone.db, 235, after_outage=True)
        text = "\n".join(phone.receive())
        assert text.index("급한") < text.index("느긋한") < text.index("지난")
        assert "D-2" in text and "마감 지났어요" in text


class TestSettings:
    """검색·설정"""

    def test_search_by_buttons_and_free_text(self, phone, school):
        school.write(235, "[교외] 2027학년도 국가근로 장학생 모집")
        school.visit(phone.db, 235)
        phone.say("/start")
        phone.say("/search")
        phone.tap("검색어 입력")
        phone.say("국가 근로")
        assert "국가근로" in phone.text

    def test_plain_words_are_searched_right_away(self, phone, school):
        school.write(235, "2027학년도 1학기 국가근로장학생 신청")
        school.visit(phone.db, 235)
        phone.join("컴퓨터공학부", "1학년", "재학", "취업")
        assert "국가근로장학생 신청" in phone.say("국가근로")
        assert "국가근로장학생 신청" in phone.say("국가근로는 언제까지야?")
        phone.say("고마워")
        assert any("내 정보" in b for b in phone.buttons())
        assert "따로 보내지 않아요" in phone.say("/pause")
        assert "수신 중" in phone.say("/resume") and any("맞춤 공지" in b for b in phone.buttons())

    def test_no_result_offers_a_way_forward(self, phone):
        phone.say("/search 없는단어 기간:7일")
        assert "없어요" in phone.text and any("전체 기간" in b for b in phone.buttons())

    def test_quiet_hours_and_pause_by_buttons(self, phone):
        phone.join("경영학과", "2학년", "휴학", "장학")
        phone.say("/settings")
        assert "22시~8시" in phone.tap("밤 10시~아침 8시")
        assert "꺼짐" in phone.tap("방해 금지 끄기")
        assert "일시정지" in phone.tap("일시정지")
        assert "수신 중" in phone.tap("다시 받기")

    def test_unwanted_topic_can_be_excluded_from_the_card(self, phone, school):
        phone.join("경영학과", "2학년", "휴학", "장학")
        school.write(235, "이전 공지")
        school.visit(phone.db, 235)
        school.write(235, "멘토링 장학생 모집")
        school.visit(phone.db, 235)
        assert len(phone.receive()) == 1
        phone.tap("관련 없어요", "제외할 단어 추가")
        assert "멘토링" in phone.say("멘토링")
        school.write(235, "하반기 멘토링 장학생 모집")
        school.visit(phone.db, 235)
        assert phone.receive() == []

    def test_unsubscribe_needs_one_confirmation_and_no_typing(self, phone):
        phone.join("전기전자공학부", "4학년", "졸업예정", "취업")
        phone.say("/unsubscribe")
        phone.tap("해지")
        assert phone.db.execute("select count(*) from people").fetchone()[0] == 1, "확인 없이 지워졌어요"
        phone.tap("삭제")
        assert phone.db.execute("select count(*) from people").fetchone()[0] == 0


    def test_a_new_school_year_is_confirmed_once_with_one_tap(self, phone):
        from ku_notice_monitor import grade

        phone.join("컴퓨터공학부", "1학년", "재학", "장학")
        march = datetime(TODAY.year + (TODAY.month > 2), 3, 2, 12, tzinfo=KST).timestamp()
        assert grade.ask(phone.db, march - 86400 * 3) == 0
        assert grade.ask(phone.db, march) == 1
        assert grade.ask(phone.db, march + 3600) == 0
        [question] = phone.receive()
        assert "몇 학년이세요?" in question
        phone.screen = phone.inbox[-1]
        phone.tap("2학년이 됐어요")
        assert "2학년으로" in phone.text
        assert "2학년 · 재학" in phone.say("/profile")
        assert grade.ask(phone.db, march + 86400) == 0


class TestRecovery:
    """오류 회복"""

    def test_one_failing_board_does_not_block_the_others(self, phone, school):
        phone.join("컴퓨터공학부", "1학년", "재학", "장학", "봉사")
        for board in (235, 238):
            school.write(board, "이전 공지")
        school.visit(phone.db, 235, 238)
        school.broken = {235}
        school.write(235, "성적 장학생 선발 안내")
        school.write(238, "봉사단 모집")
        school.visit(phone.db, 235, 238)
        assert len(phone.receive()) == 1
        school.broken = set()
        school.visit(phone.db, 235, 238)
        assert "성적 장학생" in phone.receive()[0]

    def test_page_layout_change_keeps_old_records(self, db, school):
        school.write(235, "이전 공지")
        school.visit(db, 235)

        async def maintenance(url, headers, robots=False):
            return "<html>점검 중입니다</html>".encode(), "", ""

        with pytest.raises(ValueError):
            asyncio.run(crawl.collect(db, MagicMock(fetch=maintenance), BOARDS[235]))
        assert db.execute("select count(*) from posts").fetchone()[0] == 1

    def test_student_who_blocked_the_bot_can_come_back(self, phone, school):
        phone.join("컴퓨터공학부", "1학년", "재학", "장학")
        with phone.db:
            phone.db.execute("update people set state='blocked'")
        phone.say("/start")
        assert "수신 중" in phone.text and "컴퓨터공학부" in phone.text

    def test_a_broken_update_does_not_stop_the_chat(self, db):
        phone = Phone(db)
        updates = [
            {"update_id": 5, "message": {"chat": {"id": 7, "type": "private"}, "text": ["깨진 값"]}},
            {"update_id": 6, "message": {"chat": {"id": 7, "type": "private"}, "from": {"id": 7}, "text": "/start"}},
        ]

        class Api:
            async def call(self, method, **payload):
                return updates if method == "getUpdates" else await phone.call(method, **payload)

        asyncio.run(runtime.poll(db, Api()))  # type: ignore[arg-type]
        assert "안녕하세요" in phone.inbox[-1]["text"]
        assert db.execute("select offset from cursor_state").fetchone()[0] == 7


class TestOperation:
    """운영·이전 문서"""

    def test_backup_and_restore_bring_everyone_back(self, tmp_path):
        path = tmp_path / "ku.sqlite3"
        db = connect(str(path))
        phone = Phone(db)
        phone.join("컴퓨터공학부", "1학년", "재학", "장학")
        publish(db, Notice("235:1", "장학생 모집", "장학공지", TODAY.isoformat(), "", ""), Facts(""))
        assert len(phone.receive()) == 1
        backup = backup_db(path, backup_dir=tmp_path / "backups")
        with db:
            db.execute("delete from people")
            db.execute("delete from mail")
        db.close()
        restore_db(backup, path)
        db = connect(str(path))
        assert db.execute("select count(*) from people").fetchone()[0] == 1
        assert db.execute("select count(*) from mail where sent is not null").fetchone()[0] == 1
        db.close()

    def test_old_subscribers_and_sent_records_survive_the_move(self, tmp_path):
        old, new = tmp_path / "old.sqlite3", tmp_path / "new.sqlite3"
        _create_legacy_db(old, 5, wal=True)
        for script in ("migrate.py", "verify_migration.py"):
            done = _run_script(ROOT / "scripts" / script, str(old), str(new))
            assert done.returncode == 0, done.stdout + done.stderr
        source, db = sqlite3.connect(old), connect(str(new))
        people = {row[0] for row in source.execute("select chat_id from users")}
        assert people and {row[0] for row in db.execute("select chat from people")} == people
        source.close()
        for chat, key in db.execute("select chat,key from receipts").fetchall():
            publish(db, Notice(key, "장학 모집", "장학공지", TODAY.isoformat(), "", ""), Facts(""))
            assert not db.execute(
                "select 1 from mail m join posts p on p.id=m.post where m.chat=? and p.key=?", (chat, key)
            ).fetchone()
        db.close()

    def test_health_check_notices_a_stopped_crawler(self, tmp_path, monkeypatch):
        path, beat = tmp_path / "ku.sqlite3", tmp_path / "beat.json"
        connect(str(path)).close()
        write_heartbeat(beat, {"status": "ok"})
        assert health_check(path, heartbeat_path=beat)["ok"]
        now = time.time()
        monkeypatch.setattr(time, "time", lambda: now + 7200)
        assert not health_check(path, heartbeat_path=beat)["ok"]

    def test_health_check_notices_unreadable_boards_and_a_stopped_bot(self, tmp_path):
        path, beat = tmp_path / "ku.sqlite3", tmp_path / "beat.json"
        connect(str(path)).close()

        def issues(**fields) -> str:
            write_heartbeat(beat, {"status": "degraded", "boards_ok": 43, "boards_failed": 1, **fields})
            result = health_check(path, heartbeat_path=beat)
            assert result["ok"] == (not result["issues"])
            return str(result["issues"])

        def failing(hours: int) -> list[dict]:
            return [{"id": 775, "name": "컴퓨터공학부", "since": time.time() - hours * 3600}]

        assert issues(failing_boards=failing(1)) == "[]"
        assert "컴퓨터공학부" in issues(failing_boards=failing(30))
        assert "44개를 읽지 못했습니다" in issues(boards_ok=0, boards_failed=44)
        assert "멈춰 있습니다" in issues(status="stopped")

    def test_health_check_notices_a_bot_that_cannot_hear_students(self, tmp_path, monkeypatch):
        """예전 웹훅이 남아 있으면 게시판은 잘 읽지만 학생이 보낸 말은 하나도 받지 못한다."""
        path, beat = tmp_path / "ku.sqlite3", tmp_path / "beat.json"
        monkeypatch.setenv("HEARTBEAT_PATH", str(beat))
        db, school = connect(str(path)), School()
        school.write(235, "공지")
        reports: list[str] = []

        async def wait(stop: asyncio.Event, timeout: float) -> bool:
            await asyncio.sleep(0.01)
            if timeout >= 60:
                await asyncio.sleep(0.05)
                reports.append(str(health_check(path, heartbeat_path=beat)["issues"]))
                if len(reports) == 2:
                    api.call = answered
                elif len(reports) == 4:
                    stop.set()
            return stop.is_set()

        async def refused(method: str, **_):
            if method == "getUpdates":
                raise runtime.Failure(409)
            return True

        async def answered(method: str, **_):
            await asyncio.sleep(0.01)
            return [] if method == "getUpdates" else True

        api = MagicMock(call=refused)
        with (
            patch.object(runtime, "Telegram", return_value=api),
            patch.object(runtime, "Reader", return_value=school),
            patch.object(runtime, "catalog", return_value=[BOARDS[235]]),
            patch.object(runtime, "_wait_or_stop", wait),
        ):
            asyncio.run(asyncio.wait_for(runtime.run(db), timeout=5))
        assert "학생이 보낸 메시지를 받지 못하고" in reports[1] and "웹훅" in reports[1]
        assert reports[3] == "[]"

    def test_operator_is_told_when_the_bot_stops(self, tmp_path, monkeypatch):
        path, sent = tmp_path / "ku.sqlite3", []
        connect(str(path)).close()

        async def call(self, method: str, **payload):
            sent.append((method, payload))
            return True

        monkeypatch.setattr(runtime.Telegram, "call", call)
        monkeypatch.setenv("OPERATOR_CHAT_ID", "77")
        monkeypatch.delenv("HEARTBEAT_PATH", raising=False)
        for status in ("ok", "stopped", "stopped", "ok", "ok"):
            write_heartbeat(Path(f"{path}.heartbeat.json"), {"status": status, "boards_ok": 44, "boards_failed": 0})
            ops_cli.main(["health", "--db", str(path), "--notify"])
        assert [(m, p["chat_id"]) for m, p in sent] == [("sendMessage", 77)] * 2
        assert "멈춰" in sent[0][1]["text"] and "정상" in sent[1][1]["text"]

    def test_starting_a_second_bot_says_why_it_stops(self, tmp_path, monkeypatch):
        path = tmp_path / "ku.sqlite3"
        monkeypatch.setenv("DATABASE_PATH", str(path))
        monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "dummy")
        with open(f"{path}.lockfile", "a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            with pytest.raises(SystemExit, match="이미 실행 중"):
                runtime.main()

    def test_every_command_in_the_guides_exists(self):
        text = "\n".join((ROOT / p).read_text(encoding="utf-8") for p in ("README.md", "docs/self-hosting.md"))
        used: dict[str, set[str]] = {}
        for line in text.replace("\\\n", " ").splitlines():
            for script, rest in re.findall(r"(scripts/\w+\.py)([^`|]*)", line):
                used.setdefault(script, set()).update(re.findall(r"--[a-z][a-z-]+", rest))
        assert len(used) >= 4
        for script, options in used.items():
            source = (ROOT / script).read_text(encoding="utf-8")
            assert not [o for o in options if o not in source], script


class TestCost:
    """비용"""

    def test_no_paid_call_without_a_key(self, phone, school):
        phone.join("컴퓨터공학부", "1학년", "재학", "장학")
        school.write(235, "이전 공지")
        school.visit(phone.db, 235)
        school.write(235, "성적 장학생 선발 안내", "대상: 재학생 " * 100)
        school.visit(phone.db, 235)
        assert len(phone.receive()) == 1
        assert school.http.mock_calls == []

    def test_quiet_day_costs_one_request_per_board(self, db, school):
        for board in (234, 235, 262):
            school.write(board, "공지", "본문 " * 200)
        school.visit(db, 234, 235, 262)
        touch_crawl_cursor(db)
        school.calls.clear()
        school.visit(db, 234, 235, 262)
        assert len(school.calls) == 3

    def test_one_small_computer_serves_a_thousand_students(self, db):
        profile = dict(major="컴퓨터공학부", college="공과대학", year="1학년", status="재학", interests=["장학"])
        with db:
            db.executemany(
                "insert into people(chat,profile) values(?,?)",
                ((i, json.dumps(profile, ensure_ascii=False)) for i in range(1000)),
            )
        started = time.perf_counter()
        for i in range(10):
            n = Notice(f"235:{i}", f"장학생 모집 {i}호", "장학공지", TODAY.isoformat(), "", "신청 자격: 재학생\n" * 100)
            assert publish(db, n, Facts("")) == 1000
        assert time.perf_counter() - started < 10
