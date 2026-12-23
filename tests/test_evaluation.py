"""공개 공지로 만든 고정 평가 세트. 점수가 떨어지면 실패한다. 기준은 docs/quality.md에 있다."""

import pytest

from ku_notice_monitor import majors
from ku_notice_monitor.deadline import BY_GRADE, days_left, find_deadline
from ku_notice_monitor.select import Facts, Notice, match
from scripts import evaluate


def person(major: str = "", year: str = "", status: str = "", *interests: str, bio: str = "") -> dict:
    found = majors.find(major)
    college = found.college if found else ""
    return dict(major=major, college=college, year=year, status=status, interests=list(interests), bio=bio)


def notice(title: str, body: str = "", board: str = "학생생활", published: str = "2026-12-15") -> Notice:
    return Notice("238:1", title, board, published, "https://www.konkuk.ac.kr/1", body)


def test_every_labeled_mistake_in_the_development_set_stays_fixed():
    score = evaluate.score_matching("dev")
    assert score.missed == [] and score.wrong == []


def test_unseen_notices_do_not_get_worse():
    # 오답 이름은 일부러 출력하지 않는다. 확인 세트에 맞춰 규칙을 고치지 않기 위해서다.
    assert evaluate.score_matching("holdout").points >= 91


def test_deadlines_and_department_names():
    good, total, errors = evaluate.score_deadline()
    assert good / total >= 0.98, errors
    good, total, errors = evaluate.score_majors()
    assert good == total, errors


def test_reposts_cards_and_search():
    good, total, errors = evaluate.score_reposts()
    assert good / total >= 0.95, errors
    # 두 번 보내는 것보다 하나를 빠뜨리는 게 더 나쁘다.
    assert not [e for e in errors if "빠뜨" in e]
    for score in (evaluate.score_cards, evaluate.score_search):
        good, total, errors = score()
        assert good / total >= 0.95, errors


@pytest.mark.parametrize(
    "interest,title",
    [
        ("인턴", "2027학년도 2학기 국외 현장실습학기제(호주) 모집안내"),
        ("교환학생", "2026 동계방학 국제단기 프로그램 모집 안내"),
        ("취업", "삼성생명 채용상담회 안내"),
        ("공모전", "ANCHOR AI-LivingLab Challenge 모집안내"),
        ("수강신청", "동계 계절학기 수업료 납부 안내"),
        ("장학", "2027학년도 1학기 국가근로 신청 안내"),
        ("창업", "학생 스타트업 모집"),
        ("봉사", "교육 재능기부 참여자 모집"),
    ],
)
def test_interest_buttons_mean_topics_not_letters(interest, title):
    assert match(person("", "3학년", "재학", interest), notice(title), Facts(""))


@pytest.mark.parametrize(
    "interest,title,body",
    [
        ("인턴", "심리상담센터 인턴상담원 모집", "석사 이상"),
        ("창업", "예비창업패키지 창업기업 외주용역계획 공고", ""),
        ("장학", "캠퍼스간 소속변경 신청 안내", "성적 장학금은 이전 학적을 따름"),
        ("취업", "참여학생 수기 모집", "참여 뒤 취업에 도움이 된 경험"),
        ("교환학생", "외국인 유학생 특별전형 모집요강", ""),
        ("장학", "제1기 외국인 유학생 장학생 선발 안내", ""),
    ],
)
def test_words_in_passing_do_not_trigger_an_alert(interest, title, body):
    assert not match(person("", "3학년", "재학", interest), notice(title, body), Facts(""))


@pytest.mark.parametrize(
    "body,allowed,refused",
    [
        ("신청 대상: 5~8학기 재학생", ("3학년", "재학"), ("1학년", "재학")),
        ("자격요건: 2~7학기 재학생(휴학생 불가)", ("2학년", "재학"), ("2학년", "휴학")),
        ("3. 대상:\n- 재학생 누구나(휴학생,초과학기생 불가)", ("1학년", "재학"), ("2학년", "휴학")),
        ("지원 제한 : 휴학생, 대학원생, 졸업예정자·유예자", ("2학년", "재학"), ("4학년", "졸업예정")),
        ("6. 지원자격\n가. 8학기 이내 재적생 중 휴학생으로 근무 가능한 자", ("2학년", "휴학"), ("2학년", "재학")),
        ("자격요건: 본교 대학원 재학생 또는 입학 예정인 자", None, ("4학년", "재학")),
        ("선발인원: 2명 (2027학년도 기준 3학년 1명 4학년 1명)", ("2학년", "재학"), ("1학년", "재학")),
        ("참여 대상 본교 3, 4학년 재학생, 휴학생", ("4학년", "졸업예정"), ("2학년", "휴학")),
        ("지원자격: 학사학위 이상 소지자(2027년 2월 졸업예정자 가능)", ("4학년", "졸업예정"), ("2학년", "휴학")),
        ("※ 2학기 신입생, 편입생 및 휴학생 지원 불가", ("3학년", "재학"), ("3학년", "휴학")),
    ],
)
def test_who_may_apply(body, allowed, refused):
    n = notice("장학생 모집", body)
    if allowed:
        assert match(person("", *allowed, "장학"), n, Facts(""))
    assert not match(person("", *refused, "장학"), n, Facts(""))


def test_college_only_notices_reach_that_college():
    n = notice("장학생 모집", "신청 대상: 공과대학 재학생")
    assert match(person("컴퓨터공학부", "2학년", "재학", "장학"), n, Facts(""))
    assert not match(person("경영학과", "2학년", "재학", "장학"), n, Facts(""))


def college_notice(title: str, board: str, body: str = "") -> Notice:
    key = {"사범대학": "495:1", "공과대학": "755:1"}[board]
    return Notice(key, title, board, "2026-12-15", "https://www.konkuk.ac.kr/1", body, board)


@pytest.mark.parametrize(
    "title,board,major,other",
    [
        ("사범대학 재학생 교육실습영역 이수기준학점 변경 안내", "사범대학", "교육공학과", "컴퓨터공학부"),
        ("[교육실습] 2027학년도 교육실습 협력학교 신청 안내 (2차)", "사범대학", "교육학과", "수학과"),
        ("2026 한국공학한림원 차세대공학리더 YEHS 선발 안내", "공과대학", "전기전자공학부", "경영학과"),
        ("「2026년 AI동행 프로젝트」 자율탐구 청년멘토 모집 안내", "공과대학", "사회환경공학부", "교육공학과"),
        ("건국대 공과대학, 재학생 멘토 모집", "공과대학", "전기전자공학부", "경영학과"),
        # "교수"와 "선정"이 있어도 학생이 신청하는 글
        ("지도교수 추천 장학생 선정 안내", "공과대학", "전기전자공학부", "경영학과"),
    ],
)
def test_college_board_notices_reach_every_student_of_the_college(title, board, major, other):
    """관심 단어가 하나도 맞지 않아도 자기 단과대 게시판의 안내는 받아야 한다."""
    n = college_notice(title, board)
    assert match(person(major, "3학년", "재학", "창업"), n, Facts("")) == f"설정한 단과대({board}) 관련 공지예요."
    assert not match(person(other, "3학년", "재학", "창업"), n, Facts(""))
    # 복수전공한 단과대의 글도 받는다.
    both = {**person(other, "3학년", "재학", "창업"), "major": f"{other}, {major}"}
    assert match(both, n, Facts(""))


def test_every_department_hears_from_its_own_college():
    """학과 게시판이 따로 있는 학과도 단과대 게시판에서 빠지지 않는다."""
    for college in ("사범대학", "공과대학"):
        n = college_notice("2027학년도 1학기 학생 간담회 참여 신청 안내", college)
        members = [m.name for m in majors.MAJORS if college in m.colleges]
        assert len(members) >= 7
        assert [name for name in members if not match(person(name, "2학년", "재학", "창업"), n, Facts(""))] == []


@pytest.mark.parametrize(
    "title",
    [
        "건국대 심정욱 교수, 미국콘크리트학회 최고 권위 ‘와슨 메달 최우수논문상’ 수상",
        "건국대 주지봉 교수, 화학산업 발전 공로로 산업통상부 장관 표창",
        "건국대, ‘QS 세계대학평가 2위’ 임페리얼칼리지 런던과 협력 나서",
        "건국대 연구팀, 차세대 배터리 기술 개발",
        "건국대학교 홍길동 교수, 세계 상위 연구자 선정",
        # 학생이 신청할 수 없는 글
        "2027학년도 1학기 공과대학 시간강사 채용 공고",
        "공과대학 실습동 환경개선 공사 입찰 공고",
    ],
)
def test_college_news_is_not_a_notice_for_students(title):
    assert not match(person("전기전자공학부", "3학년", "재학", "창업"), college_notice(title, "공과대학"), Facts(""))


@pytest.mark.parametrize(
    "title,sent",
    [
        # 학부생이 미리 지원하는 제도
        ("2027학년도 전기 4+1학석사연계과정 신입학 모집 안내", True),
        ("2026학년도 2학기 ‘공과대학 학·석·박사통합연계과정’ 예비선발 모집 안내", True),
        ("2027학년도 전기 석사예약입학제 신입학 및 예비선발 모집 안내", True),
        # 이미 대학원생이어야 하는 제도
        ("2027학년도 전기 석·박사통합과정 전환 예비선발 모집 안내", False),
        ("공학석사 학위논문 제출 안내", False),
    ],
)
def test_programmes_that_undergraduates_join_early(title, sent):
    n = notice(title, board="사회환경공학부")
    assert bool(match(person("사회환경공학부", "4학년", "재학", "봉사"), n, Facts(""))) is sent


def test_reason_uses_the_right_particle():
    assert "‘봉사’와" in match(person("", "", "", "봉사"), notice("봉사 모집"), Facts(""))
    assert "‘인턴’과" in match(person("", "", "", "인턴"), notice("인턴 모집"), Facts(""))


@pytest.mark.parametrize(
    "old,new",
    [("기계항공공학부", "기계·로봇·자동차공학부"), ("화학공학부", "화공·생명·에너지공학부")],
)
def test_profiles_saved_under_an_old_department_name_keep_working(old, new):
    """학교가 학과 이름을 바꿔도 이미 저장된 프로필은 그대로 두고 같은 게시판을 받는다."""
    board = {"기계항공공학부": 405, "화학공학부": 409}[old]
    n = Notice(f"{board}:1", "강의실 변경 안내", old, "2026-12-01", "", "", "공과대학")
    for name in (old, new):
        assert match(person(name, "2학년", "재학"), n, Facts(""))


def test_renamed_departments_are_offered_from_the_day_the_school_switches():
    from datetime import date

    before, after = dict(majors.offered(date(2027, 2, 28))), dict(majors.offered(date(2027, 3, 1)))
    assert before["생명과학특성학과"] == "생명과학대학" and "생명과학과" not in before
    assert after["생명과학과"] == "융합생명과학대학" and "생명과학특성학과" not in after


@pytest.mark.parametrize(
    "title,body,expected",
    [
        ("장학생 모집(~ 2027. 1. 8.)", "지원기간: 두 개 학기", "2027년 1월 8일(금)"),
        # 학과 게시판은 요일을 괄호 없이 적는다.
        ("(~12/24 목 16:59) 2026학년도 2학기 학부 강의평가 시행 안내", "", "12월 24일(목) 16:59"),
        ("★ [학과 공지] (~1/14 목) 2027년 2월 졸업대상자 공인영어성적 제출 안내 ★", "", "2027년 1월 14일(목)"),
        ("졸업논문 대체 보고서 제출 안내(12. 14.월~12. 24.목 15:00까지)", "", "12월 24일(목) 15:00"),
        ("★산업공학종합설계 지도교수 신청(~12.21.월. 15시까지)", "", "12월 21일(월) 15시"),
        # 계절학기가 끝나는 날이지 신청 마감이 아니다.
        ("(~ 1/14 목 계절학기) 동계 계절학기 개설계획 안내", "", ""),
        (
            "전과 선발 안내(12. 21. 수정)",
            "전과 신청 2027. 1. 8.(금) 14:00 ~ 1. 11.(월) 16:00",
            "2027년 1월 11일(월) 16:00",
        ),
        ("실습 안내", "신청기간\n- 2026. 12. 16.(수) 10:00 ~ 2026. 12. 18.(금) 00:00", "12월 18일(금) 00:00"),
        ("채용 공고", "서류접수 마감일 기준 2년 이내 성적만 유효", ""),
        ("캠페인(12/18(금)~20(일), 새천년관)", "활동 기간: 2026. 12. 18. ~ 12. 20.", ""),
        ("응급처치 실습", "신청 기간 가) 4학년 재학생: 12. 16. ~ 12. 18. 나) 전학년: 12. 19. ~ 12. 21.", BY_GRADE),
    ],
)
def test_deadline_wording(title, body, expected):
    assert find_deadline(title, body, "2026-12-15") == expected


def test_days_left_counts_from_the_shown_deadline():
    from datetime import date

    assert days_left("2027년 1월 11일(월) 16:00", "2026-12-15", date(2026, 12, 23)) == 19
    assert days_left("12월 31일(목)", "2026-12-15", date(2026, 12, 31)) == 0
    assert days_left("상시", "2026-12-15", date(2026, 12, 31)) is None
