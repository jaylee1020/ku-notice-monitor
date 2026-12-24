"""명령어를 모르는 학생이 평소 말로 부탁할 때."""

import json
import re
import time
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
        ("알림 다시 켜줘", "일시정지"),
        ("알림이 너무 많아요", "일시정지"),
        ("해지할래요", "구독 해지"),
        ("탈퇴", "구독 해지"),
        ("구독 취소해주세요", "구독 해지"),
        ("구독을 끊을래요", "구독 해지"),
        ("알림 안 받을래요", "일시정지"),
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
        ("개인정보 지워줘", "구독 해지"),
        ("제 정보 다 삭제해주세요", "구독 해지"),
        ("공지 너무 많아", "일시정지"),
        ("밤에는 보내지마", "일시정지"),
        ("이런 공지 그만 보내", "제외할 단어 추가"),
        ("이런 거 안 받을래요", "제외할 단어 추가"),
        ("왜 이 공지가 왔어?", "한 항목 수정"),
        ("3학년 됐어", "한 항목 수정"),
        ("전과했어 경영으로", "한 항목 수정"),
        ("취업 빼줘", "한 항목 수정"),
        ("장학금 관심 추가", "한 항목 수정"),
        ("공모전만 받고 싶어", "한 항목 수정"),
        ("취업 추가할래요", "한 항목 수정"),
        ("장학 추가하고 싶어요", "한 항목 수정"),
        ("취업 빼", "한 항목 수정"),
        ("수강신청 빼줘", "한 항목 수정"),
        ("아이폰인데 알림이 안 울려", "지금 테스트 받기"),
        ("아이폰인데 알림이 안 왔어요", "지금 테스트 받기"),
        ("갤럭시인데 알림이 안 떠요", "지금 테스트 받기"),
        ("휴대폰 알림 안옴", "지금 테스트 받기"),
        ("아이폰인데 안 와요", "지금 테스트 받기"),
        ("안 울려요", "지금 테스트 받기"),
        ("알림 소리가 안 나요", "지금 테스트 받기"),
        ("알림 소리가 안 울려요", "지금 테스트 받기"),
        ("시험기간엔 꺼줘", "일시정지"),
        ("주말엔 쉬고 싶어", "일시정지"),
        ("매일 아침 9시에", "✓ 즉시 알림"),
        ("매일 저녁 7시에 받을래요", "✓ 즉시 알림"),
        ("받은 공지 목록", "맞춤 공지 보기"),
        ("지난 알림 다시 보여줘", "맞춤 공지 보기"),
        ("알림 기록", "맞춤 공지 보기"),
        ("공지 목록 보여줘", "✓ 7일"),
        ("새 글 보여줘", "✓ 7일"),
        ("뭐 있어", "✓ 7일"),
        ("버튼이 안 눌려", "알림이 안 와요"),
        ("문의하기", "알림이 안 와요"),
    ],
)
def test_requests_open_the_matching_screen(chat, said, expected):
    before = dict(chat.row())
    assert "저장된 공지가 없어요" not in chat.send(said)
    assert expected in chat.buttons(), chat.buttons()
    after = dict(chat.row())
    for field in ("profile", "state", "mode", "draft"):
        assert before[field] == after[field], "말만으로 설정을 바꾸지 않아요"


@pytest.mark.parametrize(
    "words",
    [
        "수강신청 취소",
        "학과 변경",
        "휴학",
        "졸업",
        "메뉴얼",
        "시작하는 창업",
        "해지 신청",
        "정보처리기사",
        "설정 특강",
        "안녕하세요 국가장학금 언제까지인가요",
        "휴학했는데 장학금 받을 수 있나요",
        "공지 있나요 장학금",
        "감사위원 모집",
        "쉬는 날",
        "장학금 추가 모집",
        "장학금 보내줘",
        "인턴만",
        "3학년",
        "3학년 전공배정",
        "개인정보 교육",
        "졸업했는데 증명서 발급",
        "주말 특강",
        "이 공지",
        "공지 많은 게시판",
        "수강신청 추가하는 방법",
        "수강신청 추가할 수 있나요",
        "수강신청 빼는 법",
        "안나푸르나",
        "취업 빼고 다",
        "취업 추가 모집",
        "수강신청 추가하고 싶은데 방법",
        "매일 장학금",
        "시험기간 도서관",
        "주말",
        "지난 공지 장학금",
        "문의 전화",
    ],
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


def test_widening_the_period_keeps_what_the_student_asked_for(chat):
    # 기간에만 없는 말은 버리지 않는다.
    add(chat.db, "235:3", "기숙사 신청", "장학공지", 1)
    screen = chat.send("이번 주 재입학 신청")
    assert "기숙사" not in screen and "재입학" in screen
    assert "기간:" not in screen and "캡스톤디자인" in _widen(chat, "이번 주 컴공 공지")
    chat.send("이번 주 경영학과 공지")
    # 모든 게시판으로 넓히면 학과 이름으로 찾는다. 아무 공지나 보여 주지 않는다.
    everywhere = chat.tap("모든 게시판으로 검색")
    assert "경영학과" in everywhere and "캡스톤" not in everywhere


def _widen(chat: Chat, words: str) -> str:
    assert "조건에 맞는 저장된 공지가 없어요" in chat.send(words)
    return chat.tap("전체 기간으로 검색")


def test_explicit_filters_are_not_overridden(chat):
    assert "지난달" in chat.send("/search 게시판:장학공지")
    assert "수강신청 취소" in chat.send("/search 기간:전체")
    assert "지난달" in chat.send("/search 기간:전체 최근 장학")


def test_closing_soon_uses_the_deadline_not_the_posting_day(chat):
    def closing(key: str, title: str, days: int) -> None:
        day = TODAY + timedelta(days=days)
        shown = f"{day.year}년 {day.month}월 {day.day}일({'월화수목금토일'[day.weekday()]})"
        notice = Notice(
            key, title, "장학공지", (TODAY - timedelta(days=14)).isoformat(), "https://www.konkuk.ac.kr/1", ""
        )
        publish(chat.db, notice, Facts("요약", shown), baseline=True)

    closing("235:11", "닷새 뒤 장학", 5)
    closing("235:12", "오늘까지 장학", 0)
    closing("235:13", "어제까지 장학", -1)
    closing("235:14", "다음 달 장학", 25)
    assert re.findall(r"\d\. (\S+ ?\S*) 장학", chat.send("오늘 마감 장학")) == ["오늘까지"]
    soon = ["오늘까지", "닷새 뒤"]
    for words in ("마감 임박한 공지", "이번 주 마감", "곧 마감되는 공지 알려줘"):
        assert re.findall(r"\d\. (\S+ ?\S*) 장학", chat.send(words)) == soon, words
    closing("235:15", "열흘 뒤 장학", 10)
    for words in ("다음 주 마감", "다음주까지 장학"):
        assert re.findall(r"\d\. (\S+ ?\S*) 장학", chat.send(words)) == [*soon, "열흘 뒤"], words
    chat.send("/search")
    assert re.findall(r"\d\. (\S+ ?\S*) 장학", chat.tap("7일 안에 마감하는 공지")) == soon


@pytest.mark.parametrize(
    ("asked", "found"),
    [
        ("안녕하세요 장학생은 언제까지인가요", "장학생 선발"),
        ("휴학했는데 장학생 받을 수 있나요", "장학생 선발"),
        ("감사위원 모집", ""),
    ],
)
def test_long_questions_keep_the_important_word(chat, asked, found):
    add(chat.db, "234:9", "근로자 모집", "학사공지", 2, "받을 수 있는 급여")
    screen = chat.send(asked)
    assert found in screen if found else "찾은 공지가 없어요" in screen


def test_period_words_with_particles_and_words_that_only_look_like_periods(chat):
    recent = chat.send("이번 주에 올라온 장학 공지")
    assert "최근 7일" in recent and "지난달" not in recent
    assert "7일 안에 마감" in chat.send("이번 주에 마감하는 공지")
    add(chat.db, "234:7", "이번 주제 발표회", "학사공지", 30)
    assert "이번 주제 발표회" in chat.send("이번 주제 발표회")


def test_nickname_prefers_the_board_even_if_one_notice_uses_it(chat):
    add(chat.db, "234:6", "컴공 학생회 참여", "학사공지", 5)
    for number in range(3):
        add(chat.db, f"775:{number + 5}", f"학과 소식 {number}", "컴퓨터공학부", 5)
    assert "게시판:컴퓨터공학부" in chat.send("컴공 공지")


def test_a_message_cannot_freeze_the_bot(chat):
    for words in ("해지" + "할래" * 40 + "가나다라마바", "알림꺼" * 60, "공지" + "알려" * 90):
        started = time.perf_counter()
        chat.send(words)
        assert time.perf_counter() - started < 1


def test_cancel_words_while_answering_a_prompt(chat):
    chat.send("input:search", button=True)
    assert "검색 · 취소" not in chat.send("취소")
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


@pytest.mark.parametrize(
    "unclear",
    [
        "군대 다녀왔어요",
        "휴학 예정이에요",
        "복학했어요",
        "군필 재학생",
        "군 복무 마치고 재학 중",
        "군대 안 갔어요",
        "입대 예정",
        "졸업 안 했어요",
        "졸업하려면 멀었어요",
        "휴학 안 해요",
        "휴학생 아님",
        "군대 가요",
        "재학 중 아님",
        "곧 졸업해요",
        "내년에 졸업해요",
        "졸업할 예정",
    ],
)
def test_an_unclear_status_is_asked_again(unclear):
    with connect(":memory:") as db:
        chat = Chat(db, 703)
        chat.send("/start")
        chat.send("edit", button=True)
        chat.send("컴공")
        chat.send("3학년")
        assert "[3/5]" in chat.send(unclear)


@pytest.mark.parametrize(
    "unclear",
    [
        "26학번",
        "2학년인가 3학년",
        "올해 복학",
        "올해 3월 입학했어요",
        "졸업까지 1년 남았어요",
        "대학원 준비 중",
        "신입생 아니에요",
        "내년에 3학년",
        "3학년 아님",
        "3학년 2학기",
    ],
)
def test_an_unclear_year_is_asked_again(unclear):
    with connect(":memory:") as db:
        chat = Chat(db, 702)
        chat.send("/start")
        chat.send("edit", button=True)
        chat.send("컴공")
        assert "[2/5]" in chat.send(unclear)


@pytest.mark.parametrize(
    ("asked", "found"),
    [
        # 말끝은 찾을 말이 아니다.
        ("다전공 신청하고 싶은데", "다전공 신청"),
        ("다전공 신청하려면 어떻게 해요", "다전공 신청"),
        ("재입학하려면", "재입학 시행"),
        ("재입학 관심있어요", "재입학 시행"),
        ("다전공 신청 어떻게 해야 해요", "다전공 신청"),
        ("다전공 신청할 수 있을까요", "다전공 신청"),
        ("다전공 신청 자격이 뭐예요", "다전공 신청"),
        ("다전공 신청기간 언제인지 알려줘", "다전공 신청"),
        ("이번주 마감 다전공 신청하고 싶은데", "다전공 신청"),
        ("다전공 신청 마감됐어?", "다전공 신청"),
        # 학교는 다르게 부른다.
        ("복수전공", "다전공 신청"),
        ("복수전공 신청하고 싶은데", "다전공 신청"),
        ("졸업식 언제야?", "학위수여식"),
        ("겨울방학 특강", "동계 특강"),
        ("교외장학금", "우양재단"),
        ("마감 언제야", "마감이 가까운 공지"),
        # 무엇을 찾는지 말하지 않았다.
        ("이거 신청 어떻게 해", ""),
        ("어떻게 하는 거예요", ""),
    ],
)
def test_the_way_students_ask_finds_the_notice(chat, asked, found):
    add(chat.db, "234:21", "1학기 다전공 신청 안내", "학사공지", 2)
    add(chat.db, "234:22", "제140회 학위수여식 안내", "학사공지", 2)
    add(chat.db, "234:24", "마감이 가까운 공지", "학사공지", 1)
    add(chat.db, "234:23", "동계 특강 안내", "학생생활", 2)
    add(chat.db, "235:21", "[교외] 우양재단 장학금", "장학공지", 2)
    vague = "다전공 인턴도 신청하고 싶은데 어떻게 해야 할지, 할 수 있을지 막막하다면 신청하세요. 자격이 필요 없습니다."
    add(chat.db, "238:21", "비전 프로그램 모집", "학생생활", 1, vague)
    soon = (TODAY + timedelta(days=2)).isoformat()
    for title in ("1학기 다전공 신청 안내", "마감이 가까운 공지"):
        chat.db.execute("update posts set deadline=? where title=?", (soon, title))
    screen = chat.send(asked)
    first = screen.partition("1. ")[2].partition("\n")[0]
    assert found in first if found else "찾은 공지가 없어요" in screen


def test_winter_is_not_inside_an_activity_plan(chat):
    add(chat.db, "234:31", "동계 특강 안내", "학생생활", 3)
    add(chat.db, "234:32", "동아리 활동계획서 제출 안내", "학생생활", 1)
    add(chat.db, "234:39", "2026학년도동하계 계절학기 안내", "학사공지", 1)
    for words in ("겨울방학 특강", "겨울방학 특강 뭐 있어"):
        screen = chat.send(words)
        assert "동계 특강" in screen and "활동계획서" not in screen, words
    assert "동하계" in chat.send("여름방학")
    assert "활동계획서" not in chat.send("겨울방학")
    assert "활동계획서" in chat.send("활동계획서")


def test_a_word_that_looks_like_an_ending_is_still_searched(chat):
    add(chat.db, "234:33", "돼지 사육 실습생 모집", "학생생활", 3)
    add(chat.db, "234:34", "토끼 사육 실습생 모집", "학생생활", 1)
    add(chat.db, "234:35", "찾아가는 취업상담", "학생생활", 3)
    add(chat.db, "234:36", "취업상담 만족도 조사", "학생생활", 1)
    add(chat.db, "234:37", "전문가 특강", "학생생활", 3)
    add(chat.db, "234:38", "전문 자격 특강", "학생생활", 1)
    assert "토끼" not in chat.send("돼지 실습생")
    assert "만족도" not in chat.send("찾아가는 취업상담")
    assert "전문 자격" not in chat.send("전문가 특강 알려줘")
    # 물은 것("정보", "안내")과 찾을 말이 같은 글자일 수 있다.
    add(chat.db, "234:47", "정보 전문가 특강", "학생생활", 4)
    assert "총 1건" in chat.send("정보 전문가 특강 알려줘")


@pytest.mark.parametrize(
    ("asked", "header"),
    [
        ("모집 공고 보여줘", "모집 공고 · 전체 기간"),
        ("신청 마감 언제야", "7일 안에 마감"),
        ("이번 주 마감 장학금 신청", "장학금 · 7일 안에 마감"),
        ("지금 신청 가능한 거 뭐 있어", "신청 · 전체 기간"),
    ],
)
def test_the_heading_shows_how_the_words_were_read(chat, asked, header):
    add(chat.db, "234:43", "신청 모집 공고", "학사공지", 1)
    add(chat.db, "235:43", "장학금 신청", "장학공지", 1)
    chat.db.execute("update posts set deadline=?", ((TODAY + timedelta(days=2)).isoformat(),))
    assert chat.send(asked).startswith(f"🔎 검색 · {header}\n")


def test_closed_notices_are_not_the_ones_closing_soon(chat):
    chat.db.execute("update posts set deadline=? where key='234:1'", ((TODAY + timedelta(days=2)).isoformat(),))
    for words in ("마감된 공지", "어제 마감된 공지"):
        assert "수강신청 취소" not in chat.send(words), words


def test_the_subject_in_the_title_comes_first(chat):
    add(chat.db, "234:44", "휴학 및 복학 안내", "학사공지", 5, "포털에서 신청")
    add(chat.db, "234:45", "전과 시행 안내", "학사공지", 1, "휴학생도 신청할 수 있어요")
    screen = chat.send("휴학 신청")
    assert screen.index("휴학 및 복학") < screen.index("전과 시행")


def test_the_second_page_keeps_every_word(chat):
    for number in range(7):
        add(chat.db, f"235:5{number}", f"[교외] 재단 장학금 {number}차 신청 모집 안내 공고 접수", "장학공지", 2)
        add(chat.db, f"235:6{number}", f"[교외] 재단 장학금 {number}차 신청 모집 안내 공고", "장학공지", 2)
    first = chat.send("교외장학금 신청 모집 안내 공고 접수")
    assert "총 7건" in first
    assert "총 7건" in chat.tap("다음 ▶")


def test_received_notices_are_the_ones_that_were_sent(chat):
    db = chat.db
    for number, title in enumerate(("바로 받은 공지", "요약으로 받은 공지", "아직 안 보낸 공지", "남이 받은 공지")):
        add(db, f"234:4{number}", title, "학사공지", 3)
    add(db, "catchup:1", "놓친 공지 요약", "", 1)
    ids = {title: post for post, title in db.execute("select id,title from posts")}
    me = chat.row()["chat"]
    mail = [
        (me, ids["바로 받은 공지"], 200.0, None),
        (me, ids["놓친 공지 요약"], 100.0, None),
        (me, ids["요약으로 받은 공지"], None, ids["놓친 공지 요약"]),
        (me, ids["아직 안 보낸 공지"], None, None),
        (me + 1, ids["남이 받은 공지"], 300.0, None),
    ]
    db.executemany("insert into mail(chat,post,sent,bundled) values(?,?,?,?)", mail)
    # 보내기 전에 고쳐진 공지. 고쳐진 것만 보냈다.
    add(db, "234:46", "고치기 전 공지", "학사공지", 3)
    add(db, "234:46#rev:1", "고친 공지", "학사공지", 3)
    ids = {title: post for post, title in db.execute("select id,title from posts")}
    mail = [(me, ids["고친 공지"], 90.0, None), (me, ids["고치기 전 공지"], None, ids["고친 공지"])]
    db.executemany("insert into mail(chat,post,sent,bundled) values(?,?,?,?)", mail)
    screen = chat.send("지난 알림 다시 보여줘")
    assert "공지 3건" in screen and "고치기 전" not in screen
    assert screen.index("바로 받은 공지") < screen.index("요약으로 받은 공지")
    assert "아직 안 보낸" not in screen and "남이 받은" not in screen and "놓친 공지" not in screen


def test_my_department_means_the_one_i_registered(chat):
    for words in ("내 학과 공지", "우리 학과 공지", "우리과 공지 보여줘"):
        screen = chat.send(words)
        assert "캡스톤디자인" in screen and "재입학" not in screen, words
    # 내 학과 게시판에서 찾는다. 학과 이름이 적힌 다른 게시판의 공지가 아니다.
    add(chat.db, "775:2", "동문 장학금 안내", "컴퓨터공학부", 30)
    add(chat.db, "235:3", "교외 장학금 안내", "장학공지", 1, "컴퓨터공학부, 경영학과 재학생")
    screen = chat.send("우리 과 장학금")
    assert "동문 장학금" in screen and "교외 장학금" not in screen
    chat.db.execute("update people set profile=json_set(profile, '$.major', '컴퓨터공학부/경영학과')")
    assert "캡스톤디자인" in chat.send("내 학과 공지")
    # 학과 게시판에 없으면 학과 이름이 적힌 다른 공지라도 보여 준다.
    add(chat.db, "235:4", "근로장학생 모집", "장학공지", 1, "컴퓨터공학부 재학생")
    assert "근로장학생" in chat.send("우리 과 근로장학생")
