"""대상을 잘못 읽어 정작 필요한 학생이 못 받던 공지. 긴 본문은 저장한 실제 공지에서, 짧은 글은 흔한 제목에서 옮겼다."""

import asyncio
import json
import time
from unittest.mock import MagicMock

import pytest

from ku_notice_monitor import majors
from ku_notice_monitor.select import Facts, Notice, judge_notice, match, publish
from ku_notice_monitor.store import connect

FRESHMAN, SOPHOMORE, JUNIOR, SENIOR = (
    ("1학년", "재학"),
    ("2학년", "재학"),
    ("3학년", "재학"),
    ("4학년", "재학"),
)
ON_LEAVE, LEAVING = ("2학년", "휴학"), ("4학년", "졸업예정")
EVERYONE = [FRESHMAN, SOPHOMORE, JUNIOR, SENIOR, ON_LEAVE, LEAVING]
STUDYING = [FRESHMAN, SOPHOMORE, JUNIOR, SENIOR, LEAVING]


def person(major: str, year: str, status: str, *interests: str) -> dict:
    found = majors.find(major)
    college = found.college if found else ""
    return dict(major=major, college=college, year=year, status=status, interests=list(interests), bio="", year_of=2026)


def post(title: str, body: str = "", board: str = "학사공지", key: str = "234:1", day: str = "2026-10-22") -> Notice:
    return Notice(key, title, board, day, "https://www.konkuk.ac.kr/1", body)


def readers(n: Notice, major: str = "", *interests: str) -> list[tuple[str, str]]:
    return [who for who in EVERYONE if match(person(major, *who, *interests), n, Facts(""))]


@pytest.mark.parametrize(
    "title,body,expected",
    [
        # "졸업대상자 취득학점확인원"의 "대상"은 이 공지의 대상이 아니다.
        (
            "2026학년도 동계 계절학기 예비수강신청 안내",
            "가. 1~3학년: 2026. 10. 26.(월) 10:00 나. 4학년: 2026. 10. 28.(수) 10:00 ※ 졸업대상자 취득학점확인원 출력"
            " 작업 진행 예정에 따라 4학년은 2026. 10. 28.(수) 10:00부터 참여 가능 2. 신청 대상: 본교 서울캠퍼스 학부생"
            "(2026학년도 2학기 재학생 및 휴학생)",
            EVERYONE,
        ),
        (
            "★2027년 2월 졸업대상자 졸업논문 제출 신청(~11. 12(목)까지)",
            "1. 신청 대상자 : 2027년 2월 졸업대상자 중 졸업논문 미제출 상태인 학생(휴학생 제외, 휴학생은 복학학기에"
            " 정해진 기간에 제출)",
            [SENIOR, LEAVING],
        ),
        # 졸업하지 못한 학생은 졸업생이 아니라 졸업을 앞둔 학생이다.
        (
            "2026년도 8월 미졸업자 수강신청학점(미졸코드) 변경 안내",
            "2. 신청대상: 2026년도 8월 미졸업 확정자 중 수강신청학점을 변경하고자 하는 학생 (졸업유예자 및 논문미제출"
            " 미졸업자 중 과목수강 희망자 포함, 조기졸업대상자 제외)",
            [SENIOR, LEAVING],
        ),
        ("2026년 8월 졸업유예자 도서관 이용 안내", "대상: 졸업유예자", [LEAVING]),
        # 신입생 때부터 적용된 규정은 지금 졸업할 학생의 이야기다.
        ("[졸업] 인턴십 의무이수제 졸업요건 안내(2017학년도 서울캠퍼스 신입생부터 적용)", "", EVERYONE),
        ("2024학년도 신입생 교육과정 이수 안내", "", EVERYONE),
        ("2026학년도 신입생 간담회 안내", "", [FRESHMAN]),
        # 휴학을 신청하는 사람은 재학생이다.
        ("2027학년도 1학기 휴학 및 복학 개시 안내", "", EVERYONE),
        # 행사 대상은 누구나이고, 수료자는 발표하는 사람이다.
        (
            "2026학년도 동계방학 국제단기 프로그램 설명회 참가 신청 안내",
            "대상: 관심있는 누구나 혜택: 쿠폰, 공결증(승인 검토 중) 방식: 국제단기 프로그램 수료자 경험 공유",
            EVERYONE,
        ),
        (
            "2026학년도 제140회 학위수여식 안내",
            "가. 박사(석박사통합과정 포함) 2) (박사)안내문 내 박사학위자 대상 한정 참석여부 사전조사 설문 작성 필수",
            EVERYONE,
        ),
        # 범위를 적은 말과 정말 신입생에게 하는 말은 그대로 읽는다.
        ("학과 간담회 안내", "대상: 신입생부터 4학년까지", EVERYONE),
        ("학과 개강 모임 안내", "대상: 신입생부터 2학년까지", [FRESHMAN, SOPHOMORE, ON_LEAVE]),
        ("학과 새내기 간담회 안내", "", [FRESHMAN]),
        ("교류 행사 안내", "대상: 대학원생 및 학부 신입생", [FRESHMAN]),
        ("조기졸업예정자 신청 안내", "", [SENIOR, LEAVING]),
        # 조기졸업을 하려는 학생은 아직 졸업생이 아니다. 몇 학년인지는 모르니 막지 않는다.
        ("조기졸업자 신청 안내", "", EVERYONE),
        ("조기졸업 안내", "대상: 조기졸업신청자", EVERYONE),
        ("교내 근로 안내", "신청대상: 재학생 (조기졸업예정자 및 휴학생 제외)", [*EVERYONE[:4], LEAVING]),
        ("교내 근로 안내", "신청대상: 재학생 (휴학생, 조기졸업자 제외)", [*EVERYONE[:4], LEAVING]),
        # 신입생을 돕거나 맞이할 사람을 찾는 글은 신입생에게 하는 말이 아니다.
        ("새내기 멘토 모집 안내", "", EVERYONE),
        ("새내기 새로배움터 스태프 모집", "", EVERYONE),
        ("2026학년도 신입생 오리엔테이션 도우미 모집", "", EVERYONE),
        ("신입생 세미나 튜터 모집", "", EVERYONE),
        ("새내기 배움터 집행부 모집", "", EVERYONE),
        ("신입생 멘토링 신청 안내", "", [FRESHMAN]),
        # 겨울에 뽑는 봄 학기 장학금. 지금 2학년이 봄에 3학년이 된다.
        (
            "2027학년도 1학기 청년창업농 장학생 선발 안내",
            "지원대상: 국내 대학 재학생 - 대학교 3학년 이상(선발학기 기준, 3학년 1학기 진학 예정자 포함)",
            [SOPHOMORE, JUNIOR, SENIOR],
        ),
        ("장학생 선발 안내", "대상: 3학년 재학생 (3학년 2학기 진학 예정자 포함)", [JUNIOR]),
        ("장학생 선발 안내", "대상: 3학년 이상 (3학년 1학기 진학 예정자 제외)", [JUNIOR, SENIOR, LEAVING]),
        ("장학생 선발 안내", "대상: 3학년 이상 (진급예정자 제외)", [JUNIOR, SENIOR, LEAVING]),
        ("장학생 선발 안내", "대상: 2학년 재학생 및 4학년 진급 예정자", [SOPHOMORE, JUNIOR, SENIOR, LEAVING]),
        ("장학생 선발 안내", "대상: 3~4학년 진급예정자", [*EVERYONE[1:]]),
        ("장학생 선발 안내", "대상: 2, 3, 4학년 진급예정자", EVERYONE),
        ("장학생 선발 안내", "대상: 2학년 또는 3학년 진급예정자", [FRESHMAN, SOPHOMORE, JUNIOR, ON_LEAVE]),
        # 졸업생이 와서 이야기하는 자리는 다니는 학생이 듣는다.
        ("졸업생 초청 특강 안내", "", EVERYONE),
        ("졸업생 멘토링 프로그램 참가자 모집", "", EVERYONE),
        ("졸업생 대상 취업 특강 안내", "", []),
        ("신입생 대상 간담회 안내", "", [FRESHMAN]),
        ("3학년 대상 취업 특강 안내", "대상: 관심 있는 학생", [JUNIOR]),
        # "졸업유예 신청"은 할 일이고 "졸업유예자"는 사람이다.
        ("2027년 2월 졸업유예 신청 안내", "", EVERYONE),
        ("다전공 신청 안내", "대상: 2~4학년 재학생, 휴학생 신청 불가", [SOPHOMORE, JUNIOR, SENIOR, LEAVING]),
        ("졸업생 교류 행사", "대상: 졸업생 (재학생, 휴학생 제외)", []),
        # "대상: 가, 나 제외"에서 빼는 사람은 나뿐이다.
        ("교내 근로 안내", "대상: 재학생, 조기졸업자 제외", [*EVERYONE[:4], LEAVING]),
        ("교내 근로 안내", "대상: 3학년, 4학년, 휴학생 제외", [JUNIOR, SENIOR, LEAVING]),
        ("교내 근로 안내", "신청 대상: 전체 재학생 ※ 휴학생, 졸업생 신청 불가", [*EVERYONE[:4], LEAVING]),
        # 10월에 올라온 글의 "2027년 2월 졸업자"는 아직 졸업하지 않았다.
        ("2027년 2월 졸업자 학위증 수령 안내", "", [SENIOR, LEAVING]),
        ("2026년 2월 졸업자 학위증 수령 안내", "", []),
        ("학과 간담회 안내", "대상: 신입생 및 재입학생 (재학생 제외)", [FRESHMAN, ON_LEAVE, LEAVING]),
        ("신입생 맞이 오리엔테이션 안내", "", [FRESHMAN]),
        ("졸업유예 신청자 안내", "대상: 졸업유예 신청자", [LEAVING]),
        ("재학생 학술대회 지원 안내", "대상: 대학원생", []),
        ("대학원 진학 설명회, 신입생 환영회 안내", "", [FRESHMAN]),
        # 프로필로 알 수 없는 사람도 함께 부르면 학년으로 막지 않는다.
        ("전공 설명회", "대상: 1학년 및 전과 희망자", EVERYONE),
        ("전과생 및 편입생 간담회", "", EVERYONE),
        ("전공 설명회", "대상: 2학년 재학생 중 희망자", [SOPHOMORE]),
        ("졸업요건 변경 안내(신입생부터 적용, 12월 31일까지 신청)", "", EVERYONE),
        ("학과 간담회 안내", "대상: 신입생부터 졸업예정자까지", EVERYONE),
        # 대학원에 가고 싶은 학부생을 찾는 글
        ("학부연구생 모집 안내", "지원자격: 석사과정 진학 희망자", EVERYONE),
        ("연구 인턴 모집", "대상: 대학원 진학 및 석사 과정에 관심 있는 학생", EVERYONE),
        # 학부 졸업논문을 학위논문이라고 적는 학과도 있다.
        ("학위논문 제출 안내", "대상: 4학년 졸업예정자", [SENIOR, LEAVING]),
        ("2026학년도 후기 졸업논문(학위논문) 제출 안내", "", EVERYONE),
    ],
)
def test_department_notices_reach_the_students_they_are_about(title, body, expected):
    n = post(title, body, board="국어국문학과", key="330:1")
    assert readers(n, "국어국문학과") == expected


def test_a_range_that_starts_with_newcomers_includes_the_longer_degrees():
    """건축대학은 5학년, 수의과대학은 6학년까지 있다."""
    n = post("학과 간담회 안내", "대상: 신입생부터 재학생까지", board="건축학부", key="397:1")
    p = person("건축학부", "5학년", "재학") | {"boards": [397]}
    assert match(p, n, Facts(""))


def test_students_who_want_to_join_the_teaching_course_hear_about_it():
    body = "3. 교직과정 이수신청대상: 교직과정이 설치된 학과(전공)의 2학년 재학생 중 3, 4학기 등록생에 한함."
    n = post("[교직] 2026학년도 교직과정 추가 선발 신청 안내", body, board="정치외교학과", key="803:1")
    assert readers(n, "정치외교학과") == [SOPHOMORE]
    check = post("[교직] 2026학년도 2학기 2차 교직 적·인성 정기검사 실시 안내", board="정치외교학과", key="803:1")
    assert readers(check, "정치외교학과") == []


@pytest.mark.parametrize(
    "title,body",
    [
        (
            "2026학년도 2학기 대학원 학위청구논문 심사 신청 및 진행 일정 안내",
            "가. 신청대상: 2026.2학기 현재 (연구)등록을 필한 대학원 재학생 내지 수료생으로서 자격을 충족한 자",
        ),
        ("[졸업] 2027학년도 전기 학위논문 온라인 제출(dCollection업로드) 관련 일정 및 주의사항 안내", ""),
        ("2027년도 전기(2월) 석·박사 학위논문 작성방법 및 온라인 제출 관련 안내", "제출 대상 논문은 아래와 같습니다."),
        ("[졸업] 박사(통합)학위과정 입학생 대상 학술논문 제출 안내", ""),
        ("2026학년도 2학기 대학원 복지장학생 선발 안내", "가. 대상학기: 2026-2학기"),
        ("[졸업] 2026학년도 2학기 대학원 지도교수 신규위촉 및 변경 신청 안내", ""),
        ("2027학년도 전기 대학원 AI-바이오푸드테크 계약학과(채용조건형) 신입생 모집 안내", ""),
        ("행정학부 연구장학생 모집", "대상: 대학원생"),
        ("2026학년도 1학기 대학원생 대상 온라인 학습법 특강 시행 안내", ""),
        ("2027학년도 대학원 AI·로봇 계약학과 신입생 모집 안내", ""),
        ("대학원 융합학부 신입생 모집 안내", ""),
        ("대학원 학위청구논문 심사 안내", "신청대상: 2027년 2월 졸업예정자"),
    ],
)
def test_undergraduates_do_not_get_notices_for_graduate_students(title, body):
    n = post(title, body, board="행정학과", key="427:1")
    assert readers(n, "행정학과") == []
    assert match(person("행정학과", "4학년", "재학", "대학원"), n, Facts(""))


@pytest.mark.parametrize(
    "title",
    [
        "2026학년도 2학기 대학원 개설 교과목 선수강 신청 안내",
        "2027학년도 전기 대학원 일반전형 모집 안내",
        "2026학년도 신입 및 재학생(학부생,대학원생) 대상 온라인 폭력예방교육 실시 안내",
        "2027학년도 일반대학원 행정학과 특강 안내",
        "2027학년도 전기 석·박사통합과정예약입학제 신입학 및 예비선발 모집 안내",
    ],
)
def test_graduate_programmes_open_to_undergraduates_still_arrive(title):
    assert readers(post(title, board="행정학과", key="427:1"), "행정학과") == EVERYONE


@pytest.mark.parametrize(
    "title,expected",
    [
        # 졸업을 앞둔 학생. 학과 게시판이 없으면 여기서 놓치면 알 길이 없다.
        ("2026년 8월 졸업예정자 졸업유예 신청 안내", [SENIOR, LEAVING]),
        ("2026년도 8월 140회 학위수여식 및 졸업가능여부 조회 안내", [SENIOR, LEAVING]),
        ("2026년 8월 미졸업신청서 제출 안내", [SENIOR, LEAVING]),
        ("2027년 2월 졸업유예 신청 안내", [SENIOR, LEAVING]),
        ("2027학년도 신입생 및 재입학생 수강신청 안내", [FRESHMAN]),
        ("신입생 맞이 수강신청 안내", [FRESHMAN]),
        ("졸업유예 신청자 등록금 납부 안내", [LEAVING]),
        # 때를 놓치면 제적된다.
        ("2027학년도 1학기 복학 신청 안내", [ON_LEAVE]),
        ("2027학년도 1학기 휴학 및 복학 개시 안내", [ON_LEAVE]),
        ("2026학년도 2학기 미등록 제적 예정자 안내", EVERYONE),
        # 신입생
        ("2026학년도 신입생 기초학력평가 실시 안내", [FRESHMAN]),
        ("2026학년도 신입생 대상 수강신청 안내", [FRESHMAN]),
        ("[신입생용] 2026 건국대학교 가이드북 배포 안내", [FRESHMAN]),
        ("2026 새내기 새로배움터 안내", [FRESHMAN]),
        ("2026학년도 신·편입생 오리엔테이션 안내", [FRESHMAN]),
        ("2026학년도 신(편)입생 학생증 발급 안내", [FRESHMAN]),
        # 등록금을 내지 않으면 제적된다. 휴학생은 복학할 수 있으니 함께 알린다.
        ("2026학년도 2학기 등록금 납부(등록) 안내", EVERYONE),
        ("2026학년도 2학기 등록금 납부 및 환불 안내", EVERYONE),
        ("2026학년도 2학기 등록금 납부 및 영수증 출력 안내", EVERYONE),
        ("2026학년도 2학기 재학생 등록금 최종 납부 안내", [FRESHMAN, SOPHOMORE, JUNIOR, SENIOR, LEAVING]),
        # 정규 학기 수강신청과 성적. 관심 분야에서 "수강신청"을 고르지 않은 학생도 듣는 과목은 있다.
        ("2026학년도 2학기 수강신청 안내", STUDYING),
        ("2026학년도 2학기 수강신청 변경(정정) 및 초과과목 신청 안내", STUDYING),
        ("2026학년도 2학기 학점포기(수강철회) 신청 안내", STUDYING),
        ("2026학년도 2학기 성적 공시 및 이의신청 안내", STUDYING),
        ("2026학년도 2학기 학부 강의평가 시행 안내", STUDYING),
        ("2026학년도 2학기 재학생 및 신입생 수강신청 안내", STUDYING),
        ("2026학년도 2학기 기말고사 성적 공시 안내", STUDYING),
        ("2026학년도 2학기 수강신청 및 시스템 이용 안내", STUDYING),
        ("2027학년도 1학기 수강신청 안내", [FRESHMAN, SOPHOMORE, JUNIOR, SENIOR]),
    ],
)
def test_must_know_academic_notices_do_not_depend_on_interests(title, expected):
    assert readers(post(title), "철학과", "봉사") == expected


def test_training_every_student_must_take_does_not_depend_on_interests():
    must = "재학생은 6월 30일까지 반드시 이수해야 하며, 미이수 시 성적 열람이 제한됩니다."
    for board in ("일반공지", "학생생활"):
        assert readers(post("온라인 폭력예방교육 이수 안내", must, board=board), "철학과", "봉사") == STUDYING
    # 꼭 들어야 한다는 말이 없거나 일부 학생만 듣는 교육은 관심 분야로 고른 학생에게만 간다.
    assert readers(post("온라인 폭력예방교육 실시 안내", "많은 참여 바랍니다."), "철학과", "봉사") == []
    assert readers(post("법정 연구실 안전교육 필수이수 안내", must), "철학과", "봉사") == []
    for title in (
        "교직원 법정의무교육 안내",
        "일반대학원 인권교육 의무 이수 안내",
        "국가근로장학생 필수교육 이수 안내",
        "해외파견 학생 안전 의무교육 안내",
        "인권교육 강사 모집 안내",
        "전공필수 교육과정 개편 안내",
        "예비창업자 필수교육 안내",
        "기숙사생 소방안전 의무교육 안내",
    ):
        assert readers(post(title, must), "철학과", "봉사") == []
    for optional in (
        "법정 의무교육이 아닙니다. 희망자만 신청하세요.",
        "필수 이수 아님, 희망자만",
        "반드시 이수할 필요는 없습니다.",
        "이수하지 않아도 됩니다.",
        "교직원은 반드시 이수",
    ):
        assert readers(post("온라인 폭력예방교육 안내", optional), "철학과", "봉사") == []
    both = "교직원은 6월까지 반드시 이수\n재학생은 7월까지 반드시 이수"
    assert readers(post("온라인 폭력예방교육 안내", both), "철학과", "봉사") == STUDYING


@pytest.mark.parametrize(
    "title,board",
    [
        ("2027학년도 1학기 등록금 납부(등록) 안내", "학사공지"),
        ("2027학년도 1학기 최종등록 안내", "학사공지"),
        # 떠날 학생에게 다음 학기 등록금은 필요 없다.
    ],
)
def test_students_about_to_leave_do_not_get_next_terms_tuition(title, board):
    assert readers(post(title, board=board, day="2027-02-01"), "철학과", "봉사") == EVERYONE[:-1]


@pytest.mark.parametrize(
    "title,board",
    [
        ("2026 후기 학위수여식 원종필 건국대학교 총장 식사", "일반공지"),
        ("2026학년도 동계 계절학기 수업료 납부(등록) 안내", "학사공지"),
        ("2026학년도 2학기 분할납부 4차 납부안내", "학사공지"),
        ("2027학년도 신입생 모집요강 안내", "학사공지"),
        ("2027학년도 외국인 신입생 등록금 납부 안내", "학사공지"),
        ("[졸업] 일반대학원 학과별 학위명 정보 안내", "학사공지"),
        ("졸업작품 전시회 개최 안내", "학생생활"),
        ("시간강사 재임용 신청 안내", "학사공지"),
        ("등록금심의위원회 학생위원 등록 안내", "학사공지"),
        ("등록금 납부확인서 발급 안내", "학사공지"),
        ("등록금 납부 영수증 발급 안내", "학사공지"),
        ("수업료(등록금) 납부확인서 발급 안내", "학사공지"),
        ("등록금 반환 계좌 등록 안내", "학사공지"),
        ("도서관 안면인식 미등록자 등록 안내", "일반공지"),
        ("신입생 멘토 모집 안내", "학사공지"),
        ("2026학년도 동계 계절학기 수강신청 안내", "학사공지"),
        ("부정 수강신청 금지 안내", "학사공지"),
        ("수강신청 도우미 학생 모집 안내", "학사공지"),
        ("2026학년도 2학기 타대학 학점교류 수강신청 안내", "학사공지"),
        ("2026학년도 2학기 대학원 수강신청 안내", "학사공지"),
        ("성적확인서 발급 안내", "학사공지"),
        ("모의토익 성적 확인 안내", "일반공지"),
        ("2026학년도 2학기 TOEIC 특별시험 성적 확인 안내", "학사공지"),
        ("2026학년도 2학기 한국어능력시험(TOPIK) 성적 조회 안내", "학사공지"),
        ("2026학년도 2학기 평생교육원 수강신청 안내", "학사공지"),
        ("K-MOOC 2학기 수강신청 안내", "학사공지"),
        ("파이썬 특강 수강신청 안내", "학사공지"),
        ("졸업 후 진로 특강 신청 안내", "학사공지"),
        ("2027학년도 새내기 모집 안내", "학사공지"),
    ],
)
def test_must_know_rule_stays_narrow(title, board):
    assert readers(post(title, board=board), "철학과", "봉사") == []


def test_the_ai_cannot_hold_back_a_must_know_notice(monkeypatch):
    """AI는 관심 분야와 맞는지를 본다. 등록금 안내는 묻지 않고 보낸다."""
    monkeypatch.setenv("GEMINI_API_KEY", "dummy")
    with connect(":memory:") as db:
        for chat, topic in ((1, "봉사"), (2, "수강신청")):
            profile = json.dumps(person("철학과", "2학년", "재학", topic), ensure_ascii=False)
            db.execute("insert into people(chat,profile) values(?,?)", (chat, profile))
        n = post("2026학년도 2학기 등록금 납부(등록) 안내", "수강신청 전에 확인하세요.")
        http = MagicMock()
        verdicts = asyncio.run(judge_notice(db, http, n, Facts("")))
        assert verdicts == {} and not http.post.called
        assert publish(db, n, Facts(""), verdicts=verdicts) == 2


@pytest.mark.parametrize("word", ["재학생, ", "조기졸업자, ", "신입생부터 ", "4학년 2학기 재학생, "])
def test_a_long_list_of_people_does_not_hold_up_the_bot(word):
    """글 하나를 읽는 동안 봇 전체가 멈춘다."""
    n = post("안내", (word * 10_000)[:20_000])
    started = time.perf_counter()
    match(person("철학과", "2학년", "재학", "봉사"), n, Facts(""))
    assert time.perf_counter() - started < 1
