"""받을 사람을 줄여 쓴 말. "재·휴학생"을 "휴학생"으로만 읽으면 재학생이 공지를 받지 못한다."""

import time
from itertools import permutations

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
    "1휴234예졸": [
        "학부생 및 일반인",
        "학부생 및 졸업생",
        "대학생 누구나, 휴학생 환영",
        "1학년 과정을 마친 학생",
        "재·휴·졸업생",
        "재학(휴학)생 및 졸업생",
        "재/휴/졸업생",
    ],
    "1234예": [
        "재학생(휴학/졸업/수료생 제외)",
        "재학생, 휴·졸업생 불가",
        "재학생(휴·졸업생 제외)",
        "재학생(4학년 우대)",
        "재학생, 3학년 이상 우대",
        "재학생, 졸업예정자 우대",
        "신입생 및 재학생",
    ],
    "1휴23": ["1~3학년 학생, 졸업예정자 제외"],
    "1휴2": ["1~2학년, 휴학생"],
    "234예졸": ["재학생, 졸업생 (1학년 제외)"],
    "234예": ["2~4학년 재학생(4학년 우선 선발)"],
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


@pytest.mark.parametrize("said", ["교직원 및 재학생", "교직원\n- 재학생", "학부생·교직원", "학생 및 교직원 누구나"])
def test_a_notice_for_staff_and_students_goes_to_students(said):
    assert readers(f"대상: {said}").startswith("1")


@pytest.mark.parametrize("said", ["3~4학년", "1학년", "학부생", "전학년", "신입생"])
def test_a_notice_for_a_grade_does_not_go_to_graduates(said):
    assert "졸" not in readers(f"대상: {said}")


# 부르는 말마다 (꼭 받아야 하는 사람, 받아도 되는 사람)
GROUPS = {
    "1학년": ("1", ""),
    "3학년": ("3", ""),
    "4학년": ("4예", ""),
    "3~4학년": ("34예", ""),
    "학부생": ("1234예", "휴"),
    "전학년": ("1234예", "휴"),
    "재학생": ("1234예", ""),
    "휴학생": ("휴", ""),
    "졸업예정자": ("4예", ""),
    "졸업생": ("졸", ""),
    "대학원생": ("", "졸"),
}


@pytest.mark.parametrize("mark", [" 및 ", "·", "/", " 또는 ", " 그리고 "])
def test_one_of_the_groups_called_together_is_enough(mark):
    """학년과 학적을 따로 모아 둘 다 맞는지 보면 "4학년 및 졸업생"에 맞는 사람이 없다."""
    three = permutations(("3~4학년", "재학생", "휴학생", "졸업생", "대학원생"), 3)
    for said in (*permutations(GROUPS, 2), *three):
        must = {who for name in said for who in GROUPS[name][0]}
        may = {who for name in said for who in GROUPS[name][1]}
        got = set(readers(f"대상: {mark.join(said)}"))
        assert must <= got <= must | may, mark.join(said)


@pytest.mark.parametrize("line", ["{0}({1} 제외)", "{1}을 제외한 {0}", "{0} ※ {1} 신청 불가", "{0}, 단 {1} 제외"])
@pytest.mark.parametrize("everyone", ["재학생", "학부생", "전학년"])
def test_only_the_excluded_people_are_left_out(everyone, line):
    for name in ("1학년", "3학년", "3~4학년", "휴학생", "졸업생", "대학원생"):
        must = set("1234예") - set(GROUPS[name][0])
        got = set(readers("대상: " + line.format(everyone, name)))
        assert must <= got <= must | (set("휴") - set(GROUPS[name][0])), (everyone, name)


@pytest.mark.parametrize("line", ["{0}({1} 우대)", "{0} ※ {1} 우대", "{0}({1} 우선 선발)", "{0}, {1} 환영"])
def test_people_who_are_only_favoured_do_not_shut_out_the_rest(line):
    for name in GROUPS:
        assert set(readers("대상: " + line.format("재학생", name))) >= set("1234예"), name


@pytest.mark.parametrize("mark", [", ", "·", " 및 "])
@pytest.mark.parametrize("line", ["재학생({} 우대)", "재학생 ※ {} 우대", "재학생(단, {} 우선 선발)", "{} 우대, 재학생"])
def test_a_list_of_favoured_people_does_not_shut_out_the_rest(line, mark):
    for said in (*permutations(("1학년", "3학년", "4학년", "졸업예정자", "휴학생"), 2), ("2학년", "3학년", "4학년")):
        if mark == ", " and line.startswith("{"):
            continue  # "3학년, 휴학생 우대, 재학생"은 어디까지 우대하는지 알 수 없다.
        assert set(readers("대상: " + line.format(mark.join(said)))) >= set("1234예"), said


@pytest.mark.parametrize(
    "said,expected",
    [
        ("재학생 우선 선발, 휴학생 지원 가능", "1휴234예"),
        ("재학생 우선 선발, 1학년 지원 가능", "1234예"),
        ("재학생 우선, 휴학생도 가능", "1휴234예"),
        ("4학년 우선 선발, 3학년도 신청 가능", "34예"),
        ("1~2학년 및 졸업생 (3학년 재학생도 지원 가능)", "1휴23졸"),
        ("1~2학년 및 휴학생, 3학년도 신청 가능", "1휴23"),
        ("졸업생 (3학년도 지원 가능)", "3졸"),
        ("재학생(3학년 재학생 포함)", "1234예"),
        ("재학생 ※ 졸업생도 참여 가능", "1234예졸"),
        ("재학생\n- 휴학생도 신청할 수 있음", "1휴234예"),
        ("재학생 (휴학생 및 졸업생도 지원 가능)", "1휴234예졸"),
        ("재학생\n- 휴학생도 신청할 수 없음", "1234예"),
        ("1~2학년\n- 3~4학년 재학생도 지원 가능", "1휴234예"),
        ("학부생 및 대학원생(3학년 이상)", "34예"),
        ("재학생, 대학원생 (단, 2학년 이상)", "234예"),
        ("재학생 및 졸업생 ※ 3학년 이상", "34예졸"),
        ("3~4학년\n- 1학년·3학년 가산점 부여", "134예"),
    ],
)
def test_people_who_are_welcome_too(said, expected):
    """"우대"와 "~도 가능"은 앞에 적은 사람에 더해 부르는 말이다."""
    assert readers(f"대상: {said}") == expected


@pytest.mark.parametrize("school", ["대학원", "일반대학원", "대학원 석사과정", "석·박사과정"])
@pytest.mark.parametrize("mark", [" 및 ", ", ", "·"])
def test_a_list_after_the_graduate_school_is_about_its_students(school, mark):
    for said in permutations(("신입생", "재학생", "휴학생", "수료생"), 2):
        assert set(readers(f"대상: {school} {mark.join(said)}")) <= {"졸"}, said
    assert readers(f"대상: 3~4학년{mark}{school} 재학생") == "34예"
    assert readers(f"대상: {school} 휴학생{mark}학부 재학생") == "1234예"


@pytest.mark.parametrize(
    "title", ["신입생 환영 오리엔테이션 봉사 안내", "[신입생 환영] 봉사 안내", "신입생을 환영합니다! 봉사 안내"]
)
def test_a_welcome_event_is_for_newcomers(title):
    notice = Notice("238:1", title, "학생생활", "2026-02-25", "https://www.konkuk.ac.kr/1", "")
    sophomore = {"major": "철학과", "college": "문과대학", "interests": ["봉사"], "bio": "", "year_of": 2025}
    assert not match(sophomore | {"year": "2학년", "status": "재학"}, notice, Facts(""))


@pytest.mark.parametrize("said", ["3, 4학년 재학생, 휴학생", "재학생 및 휴학생, 3학년 이상"])
def test_the_grade_applies_to_students_on_leave_too(said):
    assert readers(f"대상: {said}") == "34예"


@pytest.mark.parametrize("said", ["신·편입생, 재학생", "재학생(1차 신청 필수), 신입생, 편입생, 복학생"])
def test_newcomers_called_with_the_others_do_not_shut_them_out(said):
    assert set(readers(f"대상: {said}")) >= set("1234예")


@pytest.mark.parametrize("piece", ["4학년, ", "1~", "재·", "컴퓨터공학부, ", "컴퓨터공학부", "재학생 및 ", "졸업"])
def test_a_long_list_of_people_is_read_quickly(piece):
    started = time.perf_counter()
    readers("대상: " + piece * (20000 // len(piece)))
    assert time.perf_counter() - started < 5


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
        ("컴퓨터공학부에서 재학 중인 학생", "컴"),
        ("재학생 (단, 공과대학 재학생 제외)", "영경수"),
        ("재학생(컴퓨터공학부 3학년 우대)", "컴전영경수"),
        ("경영학과 학생(4학년 우대)", "경"),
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


@pytest.mark.parametrize("who", ["대상: 재학생", "지원자격\n- 재학생 및 휴학생", "모집대상: 본교 학생 누구나", ""])
@pytest.mark.parametrize(
    "past",
    ["지난해 경영학과 학생을 대상으로 시범 운영했습니다.", "작년에는 경영학과 재학생을 대상으로 진행했습니다."],
)
def test_a_department_in_last_years_story_is_not_a_limit(who, past):
    assert departments(f"{who}\n{past}") == departments(f"{past}\n{who}") == "컴전영경수"


def test_and_is_not_a_department():
    assert departments("대상: 영어교육과 상담에 관심 있는 학생") == "컴전영경수"
    assert departments("대상: 영어교육과, 음악교육과 학생") == ""


def test_a_sentence_names_the_departments_or_the_host():
    assert departments("컴퓨터공학부 학생을 대상으로 봉사단을 모집합니다.") == "컴"
    assert departments("컴퓨터공학부에서 재학생을 대상으로 봉사단을 모집합니다.") == "컴전영경수"
