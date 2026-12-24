"""받을 사람을 줄여 쓴 말. "재·휴학생"을 "휴학생"으로만 읽으면 재학생이 공지를 받지 못한다."""

import pytest

from ku_notice_monitor import majors
from ku_notice_monitor.select import Facts, Notice, match

PEOPLE = {
    "1": ("1학년", "재학"),
    "휴": ("2학년", "휴학"),
    "2": ("2학년", "재학"),
    "3": ("3학년", "재학"),
    "4": ("4학년", "재학"),
    "예": ("4학년", "졸업예정"),
    "졸": ("", "졸업"),
}
WHO = {
    "1휴234예": [
        *(f"재{mark}휴학생" for mark in ("·", "/", ",", "ㆍ", "∙", "・", "•", "‧", "")),
        "재(휴)학생",
        "재학(휴학)생",
        "재학/휴학생",
        "휴·재학생",
        "본교 학부 재·휴학생 누구나",
        "서울 소재 대학 재·휴학생",
        "학부생(재·휴학 무관)",
        "재학생 및 휴학생(졸업생 제외)",
    ],
    "1휴234예졸": ["1학년 과정을 마친 학생", "재·휴·졸업생", "재학(휴학)생 및 졸업생", "재/휴/졸업생"],
    "1234예": [
        "재학생(휴학/졸업/수료생 제외)",
        "재학생, 휴·졸업생 불가",
        "재학생(휴·졸업생 제외)",
        "재학생(4학년 우대)",
        "재학생, 3학년 이상 우대",
    ],
    "1234예졸": ["재·졸업생", "재학/졸업생"],
    "4예졸": ["4학년 및 졸업 후 2년 이내 미취업자", "졸업(예정)자", "졸업생(예정자 포함)", "졸업생 및 4학년"],
    "4예": ["졸업 예정자", "예비 졸업생", "2027년 2월 졸업(예정)자", "4학년(졸업 예정자)"],
    "34예졸": ["3~4학년, 일반인", "3학년, 4학년, 졸업생"],
    "34예": [
        "본교 재학생(3~4학년, 졸업예정자)",
        "3~4학년, 석·박사 재학생",
        "3∙4학년 재학생",
        "3・4학년 재학생",
        "3학년 이상 재학생",
    ],
    "휴234예": ["2~4학년 재·휴학생", "2학년 이상 재(휴)학생"],
    "휴3": ["재학생 중 3학년 또는 휴학생"],
    "휴34예": ["3~4학년 및 휴학생"],
}


def readers(line: str) -> str:
    notice = Notice("238:1", "2026 겨울 봉사단 모집 안내", "학생생활", "2026-10-20", "https://www.konkuk.ac.kr/1", line)
    base = {"major": "철학과", "college": "문과대학", "interests": ["봉사"], "bio": "", "year_of": 2026}
    return "".join(k for k, (y, s) in PEOPLE.items() if match(base | {"year": y, "status": s}, notice, Facts("")))


@pytest.mark.parametrize("line", ["모집대상: {}", "지원자격\n- {}", "1. 대상 : {}\n2. 기간: 11. 2. ~ 11. 9."])
@pytest.mark.parametrize("said,expected", [(said, who) for who, lines in WHO.items() for said in lines])
def test_people_written_in_short(said, expected, line):
    assert readers(line.format(said)) == expected


@pytest.mark.parametrize("said", ["석·박사 재학생", "일반대학원 석사과정 재학생", "석/박사과정생", "대학원 재학생"])
def test_students_of_the_graduate_school_are_not_undergraduates(said):
    assert set(readers(f"대상: {said}")) <= {"졸"}


@pytest.mark.parametrize("said", ["교직원", "전 교직원", "본교 교원"])
def test_a_notice_for_the_staff_goes_to_no_student(said):
    assert readers(f"대상: {said}") == ""


@pytest.mark.parametrize("said", ["교직원 및 재학생", "교직원\n- 재학생", "학부생·대학원생·교직원", "학생 및 교직원 누구나"])
def test_a_notice_for_staff_and_students_goes_to_students(said):
    assert readers(f"대상: {said}").startswith("1")


@pytest.mark.parametrize("said", ["3~4학년", "1학년", "학부생", "전학년", "신입생"])
def test_a_notice_for_a_grade_does_not_go_to_graduates(said):
    assert "졸" not in readers(f"대상: {said}")


DEPARTMENTS = ["컴퓨터공학부", "전기전자공학부", "영어영문학과", "경영학과", "수의예과"]


def departments(line: str) -> str:
    notice = Notice("238:1", "2026 겨울 봉사단 모집 안내", "학생생활", "2026-10-20", "https://www.konkuk.ac.kr/1", line)
    base = {"year": "3학년", "status": "재학", "interests": ["봉사"], "bio": "", "year_of": 2026}
    people = [base | {"major": name, "college": majors.find(name).college} for name in DEPARTMENTS]
    return "".join(p["major"][0] for p in people if match(p, notice, Facts("")))


@pytest.mark.parametrize(
    "said,expected",
    [
        ("재학생 ※ 컴퓨터공학부 우대", "컴전영경수"),
        ("재학생(컴퓨터공학부 학생 우대)", "컴전영경수"),
        ("재학생, 영어영문학과 학생 가산점", "컴전영경수"),
        ("재학생(문과대학 우선 선발)", "컴전영경수"),
        ("재학생 (단, 공과대학 학생 제외)", "영경수"),
        ("공과대학 제외 전 학과 재학생", "영경수"),
        ("수의예과를 제외한 재학생", "컴전영경"),
        ("재학생(수의예과, 전기전자공학부 제외)", "컴영경"),
        ("수의예과 재학생", "수"),
        ("공대생", "컴전"),
        ("문과대·공과대 재학생", "컴전영"),
        ("컴퓨터공학부/전기전자공학부 학생", "컴전"),
        ("영어영문학과 재학생(타 학과 신청 불가)", "영"),
        ("컴퓨터공학부 재학생 중 성적 우수자 우선 선발", "컴"),
        ("공과대학 재학생 중 봉사 경험자 우대", "컴전"),
        ("공과대학 컴퓨터공학부 제외 재학생", "전영경수"),
    ],
)
@pytest.mark.parametrize("line", ["모집대상: {}", "지원자격\n- {}"])
def test_departments_that_may_apply(said, expected, line):
    assert departments(line.format(said)) == expected


def test_a_college_that_is_being_renamed_can_be_left_out():
    body = "대상: 재학생(융합과학기술원 제외)"
    notice = Notice("238:1", "겨울 봉사단 모집 안내", "학생생활", "2026-10-20", "https://www.konkuk.ac.kr/1", body)
    person = {"year": "3학년", "status": "재학", "interests": ["봉사"], "bio": "", "year_of": 2026}
    for name, expected in (("시스템생명공학과", False), ("철학과", True)):
        student = person | {"major": name, "college": majors.find(name).college}
        assert bool(match(student, notice, Facts(""))) == expected


def test_a_sentence_names_the_departments_or_the_host():
    assert departments("컴퓨터공학부 학생을 대상으로 봉사단을 모집합니다.") == "컴"
    assert departments("컴퓨터공학부에서 재학생을 대상으로 봉사단을 모집합니다.") == "컴전영경수"
