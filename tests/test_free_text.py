"""버튼 대신 글로 답하는 학생. 적은 말을 못 알아들으면 맞는 공지가 없거나 아무 공지나 간다."""

import json

import pytest
from test_first_chat import Chat

from ku_notice_monitor import interests, majors
from ku_notice_monitor.select import Facts, Notice, match
from ku_notice_monitor.store import connect

STUDENT = dict(major="", college="", year="2학년", status="재학", interests=[], bio="")
SCHOLARSHIP = Notice("1:1", "2027학년도 1학기 국가근로장학생 모집 안내", "장학공지", "2026-12-24", "", "신청하세요.")
JOB = Notice("1:2", "[진로취업센터] 자소서 특강 안내", "진로취업센터", "2026-12-24", "", "참여 부탁드립니다.")


@pytest.mark.parametrize(
    ("typed", "expected"),
    [
        ("장학 인턴 봉사", ("장학", "인턴", "봉사")),
        ("장학금이랑 취준", ("장학", "취업")),
        ("장학금, 취업준비", ("장학", "취업")),
        ("공모전/대회", ("공모전", "대회")),
        ("장학금 받고 싶어요!", ("장학",)),
        ("그냥 장학 전부", ("장학",)),
        ("데이터 분석 인턴", ("인턴", "데이터 분석")),
        ("상담 받고 싶어요", ("상담",)),
        ("소프트웨어 개발 관련 공지를 우선 받고 싶음", ("소프트웨어 개발",)),
        # 모르는 말이나 더 좁은 말은 적은 그대로 찾는다.
        ("데이터 분석", ("데이터 분석",)),
        ("국가근로", ("국가근로",)),
        ("사랑 나눔", ("사랑 나눔",)),
        ("희망사다리장학금", ("희망사다리장학금",)),
        ("정보화 교육", ("정보화 교육",)),
        ("기말고사", ("기말고사",)),
        ("학·석사 연계과정", ("학·석사 연계과정",)),
        ("산·학 협력", ("산·학 협력",)),
        ("R&D", ("R&D",)),
        ("취업+인턴", ("취업", "인턴")),
        # 띄어 쓴 주제와, 주제에 붙은 흔한 말
        ("수강 신청", ("수강신청",)),
        ("교환 학생", ("교환학생",)),
        ("봉사 활동 모집", ("봉사",)),
        ("교외 장학금", ("장학",)),
        ("#장학 #인턴", ("장학", "인턴")),
        ("심리 상담", ("심리 상담",)),
        ("중요한 공지만", ()),
        ("1, 3번", ()),
        ("다 알려주세요", interests.TOPICS),
        ("상관 없어요", interests.TOPICS),
        ("전부 받을게요", interests.TOPICS),
        # 빼 달라는 말이 섞이면 짐작하지 않고 적은 그대로 둔다.
        ("창업은 관심 없어요", ("창업은 관심 없어요",)),
        ("장학 빼고는 다", ("장학 빼고는 다",)),
        ("데이터 분석, 전부", ("데이터 분석", *interests.TOPICS)),
        ("장학 관련 공지, 소식", ("장학",)),
        ("전부", interests.TOPICS),
        ("다 받고 싶어요", interests.TOPICS),
        ("잘 모르겠어요", interests.TOPICS),
        ("학교 소식", interests.TOPICS),
        ("없음", ()),
        ("딱히 관심 없어요", ()),
        (" , ", ()),
        ("법", ()),
    ],
)
def test_typed_interests_are_read_as_the_student_meant(typed, expected):
    assert interests.read(typed) == expected
    assert all(interests.read(word) == (word,) for word in expected), "다시 읽어도 같아야 해요"


def test_every_topic_button_has_a_matching_rule():
    from ku_notice_monitor.select import _TOPICS

    assert set(interests.TOPICS) == set(_TOPICS)


@pytest.mark.parametrize("saved", ["장학금", "장학 인턴 봉사", "장학금 관련 공지를 우선 받고 싶음", "전부"])
def test_interests_saved_as_one_phrase_still_find_notices(saved):
    """이미 저장됐거나 예전 봇에서 옮겨 온 관심사도 새로 가입하지 않고 알아듣는다."""
    assert "‘장학’" in match(STUDENT | {"interests": [saved]}, SCHOLARSHIP, Facts(""))


def test_saying_none_never_matches_the_word_none():
    notice = Notice("1:3", "도서관 이용 안내", "학교공지", "2026-12-24", "", "휴관일 없음. 전부 이용할 수 없어요.")
    assert not match(STUDENT | {"interests": ["없음"], "bio": "딱히 없음"}, notice, Facts(""))


def test_spacing_inside_an_interest_does_not_matter():
    n = Notice("1:8", "학생 심리상담 신청", "학교공지", "2026-12-24", "", "")
    assert match(STUDENT | {"interests": ["심리 상담"]}, n, Facts(""))


@pytest.mark.parametrize("bio", ["잘 부탁드립니다", "열심히 하겠습니다", "아직 없어요", "좋은 정보 많이 보내주세요"])
def test_polite_introductions_do_not_match_every_notice(bio):
    assert not match(STUDENT | {"bio": bio}, JOB, Facts(""))


def test_introduction_uses_topics_and_ignores_passing_mentions():
    exchange = Notice("1:4", "2027학년도 1학기 해외대학 파견 모집", "국제처", "2026-12-24", "", "지원서를 내세요.")
    passing = Notice("1:5", "상담센터 서포터즈 모집", "학교공지", "2026-12-24", "", "교환학생은 지원할 수 없어요.")
    student = STUDENT | {"bio": "내년 교환학생 준비 중"}
    assert "교환학생" in match(student, exchange, Facts(""))
    assert not match(student, passing, Facts(""))
    exam = "로스쿨 진학 준비 중"
    once = Notice("1:6", "장학생 모집", "학교공지", "2026-12-24", "", "로스쿨 재학생은 제외해요.")
    about = Notice("1:7", "진로 특강", "학교공지", "2026-12-24", "", "로스쿨 입시를 설명해요. 로스쿨 재학생이 와요.")
    assert not match(STUDENT | {"bio": exam}, once, Facts(""))
    assert "로스쿨" in match(STUDENT | {"bio": exam}, about, Facts(""))
    email = Notice("1:9", "수업 안내", "학교공지", "2026-12-24", "", "AI 도구를 쓸 수 있어요. email로 물어보세요.")
    assert not match(STUDENT | {"bio": "AI 공부 중"}, email, Facts(""))


@pytest.fixture
def chat():
    with connect(":memory:") as db:
        yield Chat(db, 501)


def _until_interests(chat: Chat, major: str) -> None:
    chat.send("/start")
    chat.send("edit", button=True)
    chat.send(major)
    chat.send("year:2학년", button=True)
    assert "관심 분야" in chat.send("status:재학", button=True)


def _saved(chat: Chat) -> dict:
    return json.loads(chat.row()["profile"])


def test_typed_answers_are_repeated_back_and_saved(chat):
    _until_interests(chat, "저는 컴공이에요")
    screen = chat.send("장학금이랑 데이터 분석")
    assert "관심 분야: 장학, 데이터 분석" in screen
    assert "‘데이터 분석’은 그 말이 들어간 공지를 찾아드려요." in screen
    chat.send("딱히 없어요")
    saved = _saved(chat)
    assert (saved["major"], saved["interests"], saved["bio"]) == ("컴퓨터공학부", ["장학", "데이터 분석"], "")


def test_everything_is_shown_for_confirmation_before_saving(chat):
    _until_interests(chat, "아직 안 정했어요")
    assert "확인해 주세요" in chat.send("전부 다 받고 싶어요")
    chat.tap("✓ 창업")
    chat.tap("7개 선택 완료")
    chat.tap("건너뛰기")
    saved = _saved(chat)
    assert saved["major"] == ""
    assert saved["interests"] == [t for t in interests.TOPICS if t != "창업"]


def test_select_all_button_and_exclusion_phrase(chat):
    _until_interests(chat, "컴공")
    chat.tap("장학")
    for typed in ("장학 빼고 다", "창업은 관심 없어요", "취업은 별로", "전부 다 창업만 빼고", "학비 부담 없는 장학금"):
        assert "빼고 싶은 것이 있다면" in chat.send(typed), typed
        assert json.loads(chat.row()["draft"])["_picked"] == ["장학"]
    chat.tap("다시 고르기")
    chat.tap("모두 고르기")
    assert "8개 선택 완료" in chat.buttons() and "모두 고르기" not in chat.buttons()


def test_none_needs_a_major_so_that_something_can_be_delivered(chat):
    _until_interests(chat, "미정")
    assert "학과를 정하지 않아서" in chat.send("없음")
    chat.tap("장학")
    chat.tap("1개 선택 완료")
    chat.tap("건너뛰기")
    assert _saved(chat)["interests"] == ["장학"]


def test_student_with_a_major_may_leave_interests_empty(chat):
    _until_interests(chat, "저는 경영학과에요")
    assert "비워 둘게요" in chat.send("없음")
    chat.tap("건너뛰기")
    saved = _saved(chat)
    assert (saved["major"], saved["interests"]) == ("경영학과", [])
    chat.send("field:interests", button=True)
    assert "‘토익’은" in chat.send("토익")
    chat.send("field:interests", button=True)
    chat.send("모두요")
    chat.tap("9개 선택 완료")
    assert _saved(chat)["interests"] == ["토익", *interests.TOPICS]
    chat.send("field:interests", button=True)
    assert "비워 둘게요" in chat.send("없음")
    assert _saved(chat)["interests"] == []


def test_full_edit_that_drops_legacy_boards_still_needs_something_to_look_for(chat):
    chat.send("/start")
    chat.db.execute("update people set profile=?", (json.dumps({"boards": [234], "major": "컴퓨터공학부"}),))
    chat.send("edit", button=True)
    for answer in ("major:미정", "year:2학년", "status:재학"):
        chat.send(answer, button=True)
    assert "학과를 정하지 않아서" in chat.send("없음")


@pytest.mark.parametrize("typed", ["저는 경영학과에요", "경영학과인데요", "건국대 경영학과를 다녀요", "경영학과입니당"])
def test_departments_inside_a_sentence(typed):
    assert [m.name for m in majors.parse(typed)] == ["경영학과"]


@pytest.mark.parametrize(
    ("typed", "major", "told"),
    [
        ("간호학과, 복수전공은 미정", "간호학과", "찾지 못해"),
        ("정보학과", "정보학과", "찾지 못해"),
        ("컴공, 복수전공 미정이요", "컴퓨터공학부", ""),
        ("아직 못 정했어요", "", ""),
        ("모르겠어요", "", ""),
        ("없음", "", ""),
        ("잘 모르겠어요!", "", ""),
        ("아직 1학년이라 미정입니다.", "", ""),
        ("간호학과는 아직 미정", "간호학과는 아직 미정", "찾지 못해"),
    ],
)
def test_only_the_undecided_part_of_a_department_answer_is_dropped(chat, typed, major, told):
    chat.send("/start")
    chat.send("edit", button=True)
    screen = chat.send(typed)
    assert "[2/5]" in screen and told in screen
    chat.send("year:2학년", button=True)
    chat.send("status:재학", button=True)
    chat.send("장학")
    chat.tap("건너뛰기")
    assert _saved(chat)["major"] == major
