"""명령어를 모르는 학생이 평소 말로 부탁할 때."""

import json
from datetime import datetime, timedelta

import pytest
from test_first_chat import Chat

from ku_notice_monitor.phrases import command
from ku_notice_monitor.select import Facts, Notice, publish
from ku_notice_monitor.store import KST, connect

TODAY = datetime.now(KST).date()


def add(db, key: str, title: str, board: str, days_ago: int = 0, body: str = "본문") -> None:
    day = (TODAY - timedelta(days=days_ago)).isoformat()
    publish(db, Notice(key, title, board, day, f"https://www.konkuk.ac.kr/{key}", body), Facts("요약"), baseline=True)


@pytest.fixture
def chat():
    with connect(":memory:") as db:
        person = Chat(db, 700)
        person.send("/start")
        profile = dict(major="컴퓨터공학부", college="공과대학", year="3학년", status="재학", interests=["장학"])
        db.execute("update people set profile=?", (json.dumps(profile),))
        add(db, "775:1", "2027학년도 캡스톤디자인 안내", "컴퓨터공학부", 40)
        add(db, "235:1", "장학생 선발", "장학공지", 3)
        add(db, "235:2", "지난달 장학생 선발", "장학공지", 20)
        add(db, "234:1", "수강신청 취소 및 정정", "학사공지", 60, "알림 메뉴를 설정하세요. 해지할 수 없어요. 경영학과")
        add(db, "437:1", "재입학 시행", "경영대학", 60)
        yield person


@pytest.mark.parametrize(
    ("said", "expected"),
    [
        ("알림 꺼줘", "일시정지"),
        ("알림 끄고 싶어요", "일시정지"),
        ("그만 받을래요", "일시정지"),
        ("알림이 너무 많아요", "일시정지"),
        ("해지할래요", "구독 해지"),
        ("탈퇴", "구독 해지"),
        ("구독 취소해주세요", "구독 해지"),
        ("하루에 한 번만 받고 싶어요", "하루 요약"),
        ("모아서 보내줘", "하루 요약"),
        ("학과 바꾸고 싶어요", "한 항목 수정"),
        ("학년이 틀렸어요", "한 항목 수정"),
        ("저 전과했어요", "한 항목 수정"),
        ("내 정보", "한 항목 수정"),
        ("도움말", "알림이 안 와요"),
        ("왜 알림이 안 와요?", "지금 테스트 받기"),
        ("안녕하세요!", "공지 검색"),
        ("고마워 ㅠㅠ", "공지 검색"),
        ("새 공지 있어?", "검색어 입력"),
    ],
)
def test_requests_open_the_matching_screen(chat, said, expected):
    before = dict(chat.row())
    assert "공지가 없어요" not in chat.send(said)
    assert expected in chat.buttons(), chat.buttons()
    after = dict(chat.row())
    for field in ("profile", "state", "mode", "draft"):
        assert before[field] == after[field], "말만으로 설정을 바꾸지 않아요"


@pytest.mark.parametrize(
    "words",
    ["수강신청 취소", "학과 변경", "휴학", "졸업", "메뉴얼", "시작하는 창업", "해지 신청", "정보처리기사", "설정 특강"],
)
def test_words_that_look_for_notices_are_still_searched(words):
    assert command(words, writing=False) == ""


def test_spoken_periods_and_vague_words_in_a_search(chat):
    recent = chat.send("이번 주 장학 공지 있어?")
    assert "장학생 선발" in recent and "지난달" not in recent and "최근 7일" in recent
    assert "지난달" in chat.send("이번 달 장학")
    assert "수강신청 취소 및 정정" in chat.send("수강신청 취소")
    # 오늘 올라온 글이 없으면 그렇게 말하고 기간을 넓힐 수 있게 한다.
    assert "조건에 맞는 저장된 공지가 없어요" in chat.send("오늘 공지")
    assert "장학생 선발" in chat.tap("전체 기간으로 검색")


def test_department_names_search_that_department_board(chat):
    assert "캡스톤디자인" in chat.send("컴공 공지")
    # 다른 게시판의 본문에 학과 이름이 한 번 나온 글이 아니라 그 학과 게시판의 글이다.
    screen = chat.send("경영학과 공지")
    assert "재입학 시행" in screen and "수강신청" not in screen
    # 그 학과 게시판에 없으면 학과를 빼고 찾는다.
    assert "장학생 선발" in chat.send("컴공 장학")


def test_cancel_words_while_answering_a_prompt(chat):
    chat.send("input:exclude", button=True)
    chat.send("취소")
    assert not json.loads(chat.row()["profile"]).get("excludes")
    chat.send("field:interests", button=True)
    assert "취소했어요" in chat.send("취소")
    assert chat.row()["draft"] is None


@pytest.mark.parametrize(
    ("year", "status", "saved"),
    [
        ("3학년이에요", "재학 중이에요", ("3학년", "재학")),
        ("3", "군대 갔어요", ("3학년", "군휴학")),
        ("신입생입니다", "학교 다니고 있어요", ("1학년", "재학")),
        ("4 학년", "졸업 예정자", ("4학년", "졸업예정")),
        ("2학년", "휴학생", ("2학년", "휴학")),
    ],
)
def test_year_and_status_can_be_said_in_words(year, status, saved):
    with connect(":memory:") as db:
        chat = Chat(db, 701)
        chat.send("/start")
        chat.send("edit", button=True)
        chat.send("컴공")
        assert "[3/5]" in chat.send(year)
        assert "[4/5]" in chat.send(status)
        draft = json.loads(chat.row()["draft"])
        assert (draft["year"], draft["status"]) == saved


@pytest.mark.parametrize("unclear", ["군대 다녀왔어요", "휴학 예정이에요", "복학했어요"])
def test_an_unclear_status_is_asked_again(unclear):
    with connect(":memory:") as db:
        chat = Chat(db, 703)
        chat.send("/start")
        chat.send("edit", button=True)
        chat.send("컴공")
        chat.send("3학년")
        assert "[3/5]" in chat.send(unclear)


@pytest.mark.parametrize("unclear", ["26학번", "3학년 2학기", "2학년인가 3학년", "올해 복학"])
def test_an_unclear_year_is_asked_again(unclear):
    with connect(":memory:") as db:
        chat = Chat(db, 702)
        chat.send("/start")
        chat.send("edit", button=True)
        chat.send("컴공")
        assert "[2/5]" in chat.send(unclear)
