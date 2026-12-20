import asyncio
import json
import time
from pathlib import Path
from unittest.mock import MagicMock

import pytest
from bs4 import BeautifulSoup

from ku_notice_monitor import crawl, select
from ku_notice_monitor.select import (
    Facts,
    Notice,
    _parse_statuses,
    _parse_years,
    analyze,
    candidate,
    judge_notice,
    match,
    publish,
)
from ku_notice_monitor.store import connect

FIXTURES = Path("tests/fixtures/boards")
BOARDS = {b["id"]: b for b in crawl.catalog()}


@pytest.fixture
def db():
    conn = connect(":memory:")
    yield conn
    conn.close()


@pytest.fixture(autouse=True)
def reset_guards():
    select._burst_log.clear()
    select._summary_burst_log.clear()
    select._api_cooldown.clear()
    select._api_cooldown_dbs.clear()
    yield
    select._burst_log.clear()
    select._summary_burst_log.clear()
    select._api_cooldown.clear()
    select._api_cooldown_dbs.clear()


def fake_resp(status: int = 200, data: object = None, headers: dict[str, str] | None = None):
    r = MagicMock(status=status, headers=headers or {})

    async def _json():
        return data

    r.json = _json
    r.__aenter__.return_value = r
    return r


def _startup_detail_body() -> str:
    soup = BeautifulSoup((FIXTURES / "itsp_detail_startup.html").read_bytes(), "lxml")
    el = soup.select_one(".post_view_body")
    return " ".join(el.get_text(" ", strip=True).split()) if el else ""


# ---------------------------------------------------------------------------
# 1. Real fixtures from tests/fixtures/boards/
# ---------------------------------------------------------------------------


def test_real_fixture_notices_matching_and_detail_deadline(db, monkeypatch):
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)

    rss_items = crawl.parse(BOARDS[234], (FIXTURES / "k2web_rss.xml").read_bytes())
    ee_items = crawl.parse(BOARDS[407], (FIXTURES / "k2web_list_ee.html").read_bytes())
    kbs_items = crawl.parse(BOARDS[437], (FIXTURES / "k2web_list_kbs.html").read_bytes())
    startup_items = crawl.parse(BOARDS[51095], (FIXTURES / "itsp_list_startup.html").read_bytes())

    # Enrich startup CES notice with its real detail fixture body.
    ces = next(n for n in startup_items if "CES 2026" in n.title)
    ces.body = _startup_detail_body()
    ces_facts = asyncio.run(analyze(db, MagicMock(), ces))
    assert "4월 10일" in ces_facts.deadline

    # Personas
    p_leave = {"major": "컴공", "year": "2학년", "status": "군휴학", "interests": ["복학"], "bio": ""}
    p_ee = {"major": "전기전자공학부", "year": "3학년", "status": "재학", "interests": [], "bio": ""}
    p_biz = {"major": "경영학과", "year": "2학년", "status": "재학", "interests": [], "bio": ""}
    p_math = {"major": "수학과", "year": "2학년", "status": "재학", "interests": ["장학"], "bio": ""}
    p_startup = {"major": "산업공학과", "year": "3학년", "status": "재학", "interests": ["창업지원단"], "bio": ""}

    # k2web_rss.xml: 휴학 및 복학 신청 안내 matches 군휴학 student; 계절학기 matches 수강신청 interest
    leave_notice = next(n for n in rss_items if "휴학 및 복학" in n.title)
    seasonal_notice = next(n for n in rss_items if "계절학기" in n.title)
    assert match(p_leave, leave_notice, Facts(leave_notice.title))
    assert not match(p_biz, leave_notice, Facts(leave_notice.title))
    assert match(p_ee | {"interests": ["수강신청"]}, seasonal_notice, Facts(seasonal_notice.title))
    assert not match(p_ee, seasonal_notice, Facts(seasonal_notice.title))

    # k2web_list_ee.html: 전기전자공학부 matches EE student, NOT biz or math
    ee_lab = next(n for n in ee_items if "학부연구생" in n.title)
    assert match(p_ee, ee_lab, Facts(ee_lab.title))
    assert not match(p_biz, ee_lab, Facts(ee_lab.title))
    assert not match(p_math, ee_lab, Facts(ee_lab.title))

    # k2web_list_kbs.html: 경영대학 장학생 matches 경영학과 alias -> 경영대학, NOT EE or math
    kbs_schol = next(n for n in kbs_items if "장학생" in n.title)
    assert "경영학과" in match(p_biz, kbs_schol, Facts(kbs_schol.title))
    assert not match(p_ee, kbs_schol, Facts(kbs_schol.title))
    assert not match(p_math, kbs_schol, Facts(kbs_schol.title))

    # itsp_list_startup.html: CES startup notice is a semantic candidate for 창업지원단 interest
    assert candidate(p_startup, ces, ces_facts)
    assert not candidate(p_biz, ces, ces_facts)


# ---------------------------------------------------------------------------
# 2. Authentic Konkuk Univ notice corpus (19 notices) across diverse personas
# ---------------------------------------------------------------------------


CORPUS: list[Notice] = [
    Notice(
        "234:101",
        "2027학년도 1학기 신·편입생 수강신청 안내",
        "학사공지",
        "2027-02-01",
        "https://www.konkuk.ac.kr/101",
        "대상: 신·편입생\n신청기간: 2027.02.10 ~ 2027.02.14",
    ),
    Notice(
        "234:102",
        "2027학년도 1학기 복학생 및 휴학생 학적변동 안내",
        "학사공지",
        "2027-01-10",
        "https://www.konkuk.ac.kr/102",
        "대상: 복학생, 휴학생\n제출기한: 2027.01.31(일) 17:00",
    ),
    Notice(
        "234:103",
        "2027학년도 1학기 전과 및 다전공(복수전공·부전공·연계전공) 신청 안내",
        "학사공지",
        "2027-01-05",
        "https://www.konkuk.ac.kr/103",
        "대상: 2학년 이상 재학생\n접수기간: 2027.01.15 ~ 2027.01.20",
    ),
    Notice(
        "234:104",
        "2026학년도 2학기 성적 공시 및 이의신청 안내",
        "학사공지",
        "2026-12-28",
        "https://www.konkuk.ac.kr/104",
        "대상: 학부 재학생\n기간: 12.28(월) ~ 12.30(수)",
    ),
    Notice(
        "234:105",
        "2027학년도 1학기 졸업신청 및 졸업요건 안내",
        "학사공지",
        "2027-01-12",
        "https://www.konkuk.ac.kr/105",
        "대상: 4학년 재학생, 졸업유예생\n제출기한: 2027.01.25",
    ),
    Notice(
        "234:106",
        "2026학년도 동계 계절수업 등록금 납부 안내",
        "학사공지",
        "2026-12-16",
        "https://www.konkuk.ac.kr/106",
        "대상: 재학생 (휴학생 제외)\n납부: 2026.12.20 ~ 2026.12.23",
    ),
    Notice(
        "235:201",
        "2026학년도 동계 국가근로 및 교내근로 장학생 모집",
        "장학공지",
        "2026-12-18",
        "https://www.konkuk.ac.kr/201",
        "대상: 학부 재학생\n제출기한: 2026.12.28(월) 17:00",
    ),
    Notice(
        "237:301",
        "2027학년도 1학기 해외 어학연수 및 교환학생 선발 안내",
        "국제교류",
        "2026-12-19",
        "https://www.konkuk.ac.kr/301",
        "토익스피킹 또는 오픽 성적 소지자 우대. 모집기간: 2026.12.20 ~ 2027.01.05",
    ),
    Notice(
        "238:401",
        "2027학년도 1학기 쿨하우스 기숙사 입사 및 건강검진 안내",
        "학생생활",
        "2026-12-19",
        "https://www.konkuk.ac.kr/401",
        "입사 신청: 12.21(월) ~ 12.29(화)",
    ),
    Notice(
        "533:402",
        "겨울방학 무료 심리상담 프로그램 안내",
        "학생상담센터",
        "2026-12-19",
        "https://counsel.konkuk.ac.kr/402",
        "대상: 학부 재학생 ~ 1.15.(금) 18:00",
    ),
    Notice(
        "4083:501",
        "2026 하반기 IPP 장기현장실습 및 LINC 연계 인턴십 참여자 모집",
        "대학일자리플러스",
        "2026-12-10",
        "https://kuinc.konkuk.ac.kr/501",
        "대상: 3학년 이상 재학생. 지원기간: 2026-12-10 ~ 2026-12-24",
    ),
    Notice(
        "51095:601",
        "창업지원단 SW중심대학 AI 해커톤 및 경진대회 참가자 모집",
        "창업지원본부",
        "2026-12-17",
        "https://startup.konkuk.ac.kr/601",
        "위인전 비교과 마일리지 지급. 대상: 전학년 재학생",
    ),
    Notice(
        "775:701",
        "2027학년도 1학기 컴퓨터공학부 졸업논문 지도교수 배정 안내",
        "컴퓨터공학부",
        "2026-12-18",
        "https://cse.konkuk.ac.kr/701",
        "대상: 4학년 재학생",
        college="공과대학",
    ),
    Notice(
        "407:702",
        "전기전자 회로설계 산학협력 특강 안내",
        "전기전자공학부",
        "2026-12-18",
        "https://ee.konkuk.ac.kr/702",
        "대상: 전기전자공학부 재학생",
        college="공과대학",
    ),
    Notice(
        "437:703",
        "경영대학 회계·재무 직무 채용설명회 안내",
        "경영대학",
        "2026-12-18",
        "https://kbs.konkuk.ac.kr/703",
        "대상: 고학년 재학생",
        college="경영대학",
    ),
    Notice(
        "727:704",
        "수학과 학부연구생 및 튜터링 멘토 모집",
        "수학과",
        "2026-12-18",
        "https://math.konkuk.ac.kr/704",
        "대상: 2학년 이상",
        college="이과대학",
    ),
    Notice(
        "262:801",
        "2027학년도 전기 일반대학원 석사·박사 학위논문 제출 안내",
        "일반대학원",
        "2026-12-15",
        "https://grad.konkuk.ac.kr/801",
        "대상: 대학원생, 석사, 박사",
    ),
    Notice(
        "909:901",
        "생화학과 실험실 안전교육 안내",
        "생화학과",
        "2026-12-15",
        "https://biology.konkuk.ac.kr/901",
        "대상: 생화학과 학생",
        college="생명과학대학",
    ),
    Notice(
        "593:950",
        "위인전 비교과 마일리지 우수학생 시상 안내",
        "교수학습센터",
        "2026-12-16",
        "https://ctl.konkuk.ac.kr/950",
        "대상: 학부 재학생",
    ),
]
BY_KEY = {n.key: n for n in CORPUS}


def test_personas_recall_and_precision_on_real_corpus():
    freshman = {
        "major": "국어국문학과",
        "year": "1학년",
        "status": "재학",
        "interests": ["기숙사", "위인전"],
        "bio": "",
    }
    cs_junior = {"major": "컴공", "year": "3학년", "status": "재학", "interests": ["현장실습", "해커톤"], "bio": ""}
    cs_senior = {
        "major": "컴퓨터공학",
        "year": "4학년",
        "status": "졸업예정",
        "interests": ["졸업요건", "취업"],
        "bio": "",
    }
    leave_student = {"major": "경제학과", "year": "2학년", "status": "군휴학", "interests": [], "bio": ""}
    double_major = {
        "major": "경영학과, 컴퓨터공학부",
        "year": "3학년",
        "status": "재학",
        "interests": ["다전공"],
        "bio": "",
    }
    excl_user = {
        "major": "컴공",
        "year": "3학년",
        "status": "재학",
        "interests": ["장학", "해커톤", "마일리지"],
        "excludes": ["근로", "위인전"],
        "bio": "",
    }
    empty_undergrad = {"major": "", "year": "2학년", "status": "재학", "interests": [], "bio": ""}
    chem_student = {"major": "화학과", "year": "2학년", "status": "재학", "interests": [], "bio": ""}
    ee_student = {"major": "전기전자공학부", "year": "2학년", "status": "재학", "interests": [], "bio": ""}

    # 1학년 신입생: matches 신·편입생 수강신청, 쿨하우스 기숙사, 위인전, 성적, 계절수업; NOT 2학년+/고학년/대학원/타학과
    assert match(freshman, BY_KEY["234:101"], Facts(""))
    assert match(freshman, BY_KEY["238:401"], Facts(""))
    assert match(freshman, BY_KEY["593:950"], Facts(""))
    assert match(freshman, BY_KEY["234:104"], Facts(""))
    assert not match(freshman, BY_KEY["234:103"], Facts(""))  # 2학년 이상
    assert not match(freshman, BY_KEY["4083:501"], Facts(""))  # 3학년 이상
    assert not match(freshman, BY_KEY["234:105"], Facts(""))  # 4학년
    assert not match(freshman, BY_KEY["437:703"], Facts(""))  # 타학과 + 고학년
    assert not match(freshman, BY_KEY["262:801"], Facts(""))  # 대학원

    # 3학년 컴공 재학생: 컴공 alias, 전과/다전공, 성적, 현장실습, 해커톤; NOT 4학년 전용
    assert match(cs_junior, BY_KEY["234:101"], Facts(""))  # 편입생(3학년) 포함
    assert match(cs_junior, BY_KEY["234:103"], Facts(""))
    assert match(cs_junior, BY_KEY["234:104"], Facts(""))
    assert match(cs_junior, BY_KEY["4083:501"], Facts(""))
    assert match(cs_junior, BY_KEY["51095:601"], Facts(""))
    assert not match(cs_junior, BY_KEY["775:701"], Facts(""))  # 4학년 전용
    assert not match(cs_junior, BY_KEY["262:801"], Facts(""))  # 대학원
    assert not match(cs_junior, BY_KEY["407:702"], Facts(""))  # 타학과(전기전자)

    # 4학년: 졸업예정자 vs 재학생 strict status check & 대학원 차단
    cs_senior_active = cs_senior | {"status": "재학"}
    assert "컴퓨터공학" in match(cs_senior_active, BY_KEY["775:701"], Facts(""))
    assert match(cs_senior_active, BY_KEY["234:105"], Facts(""))
    assert not match(cs_senior_active, BY_KEY["262:801"], Facts(""))  # 대학원 석사·박사 차단

    # 휴학생/군휴학: matches 복학생/휴학생 핵심 학사공지; NOT 재학생 전용 / 휴학생 제외 공지
    assert match(leave_student, BY_KEY["234:102"], Facts(""))
    assert not match(leave_student, BY_KEY["234:104"], Facts(""))  # 학부 재학생
    assert not match(leave_student, BY_KEY["234:106"], Facts(""))  # 휴학생 제외
    assert not match(leave_student, BY_KEY["235:201"], Facts(""))  # 학부 재학생

    # 복수전공생 (경영학과, 컴퓨터공학부): matches 경영대학 AND 컴퓨터공학부 notices, NOT 수학과
    assert "경영학과" in match(double_major, BY_KEY["437:703"], Facts(""))
    assert match(double_major, BY_KEY["234:103"], Facts(""))
    assert not match(double_major, BY_KEY["727:704"], Facts(""))

    # 제외 키워드 설정자: excludes block matching notices even if interests overlap
    assert not match(excl_user, BY_KEY["235:201"], Facts(""))  # 근로 excluded
    assert not match(excl_user, BY_KEY["51095:601"], Facts(""))  # 위인전 excluded
    assert not match(excl_user, BY_KEY["593:950"], Facts(""))  # 위인전 excluded

    # 빈 프로필 학부생: core academic notices only when eligibility matches, never spams department/grad/other
    assert not match(empty_undergrad, BY_KEY["262:801"], Facts(""))  # 대학원
    assert not match(empty_undergrad, BY_KEY["775:701"], Facts(""))  # 타학과
    assert not match(empty_undergrad, BY_KEY["235:201"], Facts(""))  # 장학 (no interest)
    assert not match(empty_undergrad, BY_KEY["237:301"], Facts(""))  # 국제교류 (no interest)
    assert match(empty_undergrad, BY_KEY["234:104"], Facts(""))  # 핵심 학사공지 성적 (학부 재학생)

    # 화학과 must NOT match 생화학과 OR 화학공학부 (strict negative substring protection)
    assert not match(chem_student, BY_KEY["909:901"], Facts(""))
    chemeng = Notice("409:1", "화학공학부 특강", "화학공학부", "", "", college="공과대학")
    assert not match(chem_student, chemeng, Facts(""))

    # 전기전자공학부 matches title containing "전기전자" on a common board too
    common_ee = Notice("240:99", "2027 전기전자 산학 세미나 안내", "일반공지", "", "")
    assert "전기전자공학부" in match(ee_student, common_ee, Facts(""))
    assert not match(chem_student, common_ee, Facts(""))


def test_major_alias_and_korean_reason_messages():
    # 컴공 / 컴퓨터공학 -> 컴퓨터공학부
    n_cse = Notice("775:1", "컴퓨터공학부 콜로퀴엄", "컴퓨터공학부", "", "", college="공과대학")
    for alias in ("컴공", "컴퓨터공학", "컴퓨터공학부"):
        prof = {"major": alias, "year": "3학년", "status": "재학", "interests": [], "bio": ""}
        reason = match(prof, n_cse, Facts(""))
        assert reason and alias in reason and "학과" in reason

    # 컴공 passes audience restriction "컴퓨터공학부 학생" and is blocked by "컴퓨터공학부 제외"
    n_common = Notice("240:1", "SW 특강", "일반공지", "", "", "대상: 컴퓨터공학부 학생")
    p_cs = {"major": "컴공", "year": "3학년", "status": "재학", "interests": ["SW"], "bio": ""}
    assert "SW" in match(p_cs, n_common, Facts("", audience="컴퓨터공학부"))
    assert not match(p_cs, n_common, Facts("", audience="컴퓨터공학부 제외"))

    # Reason strings for bio & core academic
    n_bio = Notice("240:2", "해외 어학연수 설명회", "일반공지", "", "", "어학연수 안내")
    r_bio = match({"major": "", "year": "", "status": "", "interests": [], "bio": "어학연수 준비중"}, n_bio, Facts(""))
    assert "자기소개" in r_bio and "어학연수" in r_bio
    n_acad = Notice("234:3", "2027학년도 1학기 등록금 분할납부", "학사공지", "", "", "대상: 재학생")
    r_acad = match({"major": "", "year": "2학년", "status": "재학", "interests": [], "bio": ""}, n_acad, Facts(""))
    assert "학사" in r_acad


def test_parse_years_and_statuses_extended():
    assert _parse_years("신·편입생") == ({1, 3}, set())
    assert _parse_years("신·편입생 제외") == (set(), {1, 3})
    assert _parse_years("신입생 및 편입생 제외") == (set(), {1, 3})
    assert _parse_years("고학년") == ({3, 4}, set())
    assert _parse_years("고학년 불가") == (set(), {3, 4})
    assert _parse_years("저학년") == ({1, 2}, set())
    assert _parse_years("2026학년도 1학기 안내") == (set(), set())
    assert _parse_years("2026 학년도 안내") == (set(), set())

    assert _parse_statuses("복학생") == ({"복학", "휴학"}, set())
    assert _parse_statuses("재학생 및 휴학생") == ({"재학", "휴학"}, set())
    assert _parse_statuses("학부 재학생") == ({"재학"}, set())
    assert _parse_statuses("졸업유예") == ({"졸업유예"}, set())
    assert _parse_statuses("졸업유예자 제외") == (set(), {"졸업유예"})
    assert _parse_statuses("수료생") == ({"수료"}, set())
    assert _parse_statuses("재학생 (수료생 제외)") == ({"재학"}, {"수료"})

    # Check end-to-end eligibility for 졸업유예 and 수료생
    n_defer = Notice("234:50", "졸업유예 신청 안내", "학사공지", "", "", "대상: 졸업유예생")
    p_defer = {"major": "", "year": "4학년", "status": "졸업유예", "interests": ["졸업유예"], "bio": ""}
    assert match(p_defer, n_defer, Facts(""))
    assert not match(p_defer | {"status": "재학"}, n_defer, Facts(""))
    n_comp = Notice("234:51", "수료생 도서관 이용 안내", "일반공지", "", "", "대상: 수료생")
    assert match({"major": "", "year": "", "status": "수료", "interests": ["도서관"], "bio": ""}, n_comp, Facts(""))
    assert not match({"major": "", "year": "", "status": "재학", "interests": ["도서관"], "bio": ""}, n_comp, Facts(""))


@pytest.mark.parametrize(
    "interest,notice_title,board",
    [
        ("장학", "교내근로 장학생 모집", "장학공지"),
        ("국가근로", "학비 지원 안내", "장학공지"),
        ("인턴", "2026 IPP 장기현장실습 참여자 모집", "대학일자리플러스"),
        ("취업", "LINC 연계 현장실습 안내", "대학일자리플러스"),
        ("창업", "SW중심대학 AI 해커톤 안내", "창업지원본부"),
        ("창업지원단", "스타트업 경진대회", "창업지원본부"),
        ("어학연수", "토익스피킹·오픽 특강", "언어교육원"),
        ("교환", "해외 글로벌 프로그램", "국제교류"),
        ("계절수업", "2026 동계 계절학기 안내", "학사공지"),
        ("연계전공", "다전공 및 부전공 이수 안내", "학사공지"),
        ("졸업요건", "졸업논문 제출 안내", "컴퓨터공학부"),
        ("위인전", "비교과 마일리지 프로그램", "교수학습센터"),
        ("기숙사", "쿨하우스 입사 신청", "학생생활"),
        ("건강검진", "신입생 건강 안내", "학생생활"),
        ("심리상담", "학생 복지 상담 프로그램", "학생상담센터"),
    ],
)
def test_expanded_semantic_families(interest, notice_title, board):
    p = {"major": "", "year": "", "status": "", "interests": [interest], "bio": ""}
    n = Notice("240:1", notice_title, board, "2026-12-20", "https://www.konkuk.ac.kr/1")
    assert candidate(p, n, Facts(""))


# ---------------------------------------------------------------------------
# 3. Korean deadline regex fallback in analyze()
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "body,expected_substr",
    [
        ("제출기한: 2026.12.28(월) 17:00", "제출기한: 2026.12.28(월) 17:00"),
        ("모집기간: 2026.12.20 ~ 2027.01.05", "모집기간: 2026.12.20 ~ 2027.01.05"),
        ("지원기간 2026-12-10 ~ 2026-12-24", "지원기간 2026-12-10 ~ 2026-12-24"),
        ("일정: 2026.12.20 ~ 2026.12.31", "2026.12.20 ~ 2026.12.31"),
        ("접수: 12.21(월) ~ 12.29(화)", "12.21(월) ~ 12.29(화)"),
        ("신청 ~ 1.15.(금) 18:00", "~ 1.15.(금) 18:00"),
        ("신청 마감: 2026년 4월 10일 18:00까지", "마감: 2026년 4월 10일 18:00까지"),
        ("12월 31일 23:59까지", "12월 31일 23:59까지"),
        ("작성일: 2026.12.18 / 문의: 02-450-3114", ""),
    ],
)
def test_deadline_regex_fallback(db, monkeypatch, body, expected_substr):
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    n = Notice("234:1", "공지 제목", "학사공지", "2026-12-18", "https://www.konkuk.ac.kr/1", body)
    facts = asyncio.run(analyze(db, MagicMock(), n))
    if expected_substr:
        assert expected_substr in facts.deadline
    else:
        assert facts.deadline == ""


# ---------------------------------------------------------------------------
# 4. Cost control: RPM guard, 429/401/403 circuit breaker, fenced JSON
# ---------------------------------------------------------------------------


def test_markdown_fenced_json_parsing(db, monkeypatch):
    monkeypatch.setenv("GEMINI_API_KEY", "dummy-fence")
    monkeypatch.setenv("GEMINI_DAILY_LIMIT", "10")
    monkeypatch.setenv("GEMINI_MONTHLY_USD", "10")
    http = MagicMock()
    n = Notice("234:1", "제목", "학사공지", "2026-12-18", "", "마감: 12월 31일")

    fenced = '```json\n{"summary": "펜스 요약", "topic": "장학", "deadline": "12월 31일", "audience": ""}\n```'
    http.post.return_value = fake_resp(200, {"candidates": [{"content": {"parts": [{"text": fenced}]}}]})
    res = asyncio.run(analyze(db, http, n))
    assert res.summary == "펜스 요약" and res.topic == "장학" and res.deadline == "12월 31일"

    # Plain ``` fence without json language tag
    plain_fenced = '```\n{"summary": "무태그 요약", "topic": "학사"}\n```'
    http.post.return_value = fake_resp(200, {"candidates": [{"content": {"parts": [{"text": plain_fenced}]}}]})
    res2 = asyncio.run(analyze(db, http, Notice("234:2", "제목2", "학사공지", "", "", "본문")))
    assert res2.summary == "무태그 요약" and res2.topic == "학사"

    # Malformed fenced output falls back cleanly without crashing
    bad_fenced = "```json\n{not json}\n```"
    http.post.return_value = fake_resp(200, {"candidates": [{"content": {"parts": [{"text": bad_fenced}]}}]})
    res3 = asyncio.run(analyze(db, http, Notice("234:3", "제목3", "학사공지", "", "", "원문 본문")))
    assert res3.summary == "원문 본문"


def test_summary_rpm_burst_guard(db, monkeypatch):
    monkeypatch.setenv("GEMINI_API_KEY", "dummy-rpm")
    monkeypatch.setenv("GEMINI_DAILY_LIMIT", "50")
    monkeypatch.setenv("GEMINI_MONTHLY_USD", "10")
    monkeypatch.setenv("GEMINI_SUMMARY_RPM", "2")
    http = MagicMock()
    part = {"text": json.dumps({"summary": "요약"})}
    http.post.return_value = fake_resp(200, {"candidates": [{"content": {"parts": [part]}}]})

    for i in range(4):
        asyncio.run(analyze(db, http, Notice(f"234:{i}", f"제목{i}", "학사공지", "", "", f"본문{i}")))
    # Only 2 HTTP calls AND only 2 DB reservations (RPM guard runs before burning reservations)
    assert http.post.call_count == 2
    assert db.execute("select count(*) from reservations").fetchone()[0] == 2

    # Invalid / zero RPM fails closed (0 HTTP calls, 0 reservations)
    select._summary_burst_log.clear()
    monkeypatch.setenv("GEMINI_SUMMARY_RPM", "0")
    asyncio.run(analyze(db, http, Notice("234:99", "차단", "학사공지", "", "", "본문")))
    assert http.post.call_count == 2
    assert db.execute("select count(*) from reservations").fetchone()[0] == 2


def test_circuit_breaker_429_and_retry_after_and_isolation(monkeypatch):
    monkeypatch.setenv("GEMINI_API_KEY", "cb-key")
    monkeypatch.setenv("GEMINI_DAILY_LIMIT", "50")
    monkeypatch.setenv("GEMINI_DECISION_DAILY_LIMIT", "50")
    monkeypatch.setenv("GEMINI_MONTHLY_USD", "10")

    db1 = connect(":memory:")
    db2 = connect(":memory:")
    try:
        prof = json.dumps({"major": "수학과", "year": "2학년", "status": "재학", "interests": ["장학"], "bio": ""})
        with db1:
            db1.execute("insert into people(chat,profile) values(1,?)", (prof,))

        # 1) HTTP 429 without Retry-After -> default 300s cooldown
        http = MagicMock()
        http.post.return_value = fake_resp(429, headers={})
        t0 = time.monotonic()
        res1 = asyncio.run(analyze(db1, http, Notice("234:1", "공지1", "장학공지", "", "", "본문1")))
        assert res1.summary == "본문1"
        assert http.post.call_count == 1
        assert db1.execute("select count(*) from reservations").fetchone()[0] == 1
        until = select._api_cooldown[(id(db1), "cb-key")]
        assert 295.0 <= until - t0 <= 305.0

        # Subsequent analyze() & judge_notice() on db1 skip HTTP, DB reservations, and user_quota!
        res2 = asyncio.run(analyze(db1, http, Notice("234:2", "공지2", "장학공지", "", "", "본문2")))
        assert res2.summary == "본문2"
        verdicts = asyncio.run(
            judge_notice(db1, http, Notice("234:2", "장학 공지2", "장학공지", "", "", "장학 안내"), Facts("요약"))
        )
        assert verdicts == {}
        assert http.post.call_count == 1
        assert db1.execute("select count(*) from reservations").fetchone()[0] == 1
        assert db1.execute("select count(*) from user_quota").fetchone()[0] == 0
        # publish falls back cleanly to local rules
        assert publish(db1, Notice("234:2", "장학 공지2", "장학공지", "", "", "장학 안내"), Facts("요약")) == 1

        # 2) Independent db2 with same key is NOT polluted by db1's cooldown
        ok_part = {"text": json.dumps({"summary": "정상 요약"})}
        http.post.return_value = fake_resp(200, {"candidates": [{"content": {"parts": [ok_part]}}]})
        res_other = asyncio.run(analyze(db2, http, Notice("234:10", "공지10", "장학공지", "", "", "본문10")))
        assert res_other.summary == "정상 요약"
        assert http.post.call_count == 2

        # 3) Numeric Retry-After header is respected
        http.post.return_value = fake_resp(429, headers={"Retry-After": "120"})
        t1 = time.monotonic()
        asyncio.run(analyze(db2, http, Notice("234:11", "공지11", "장학공지", "", "", "본문11")))
        assert 115.0 <= select._api_cooldown[(id(db2), "cb-key")] - t1 <= 125.0

        # 4) Non-numeric Retry-After falls back to 300s default
        db3 = connect(":memory:")
        try:
            http.post.return_value = fake_resp(429, headers={"Retry-After": "Wed, 21 Oct 2026 07:28:00 GMT"})
            t2 = time.monotonic()
            asyncio.run(analyze(db3, http, Notice("234:12", "공지12", "장학공지", "", "", "본문12")))
            assert 295.0 <= select._api_cooldown[(id(db3), "cb-key")] - t2 <= 305.0
        finally:
            db3.close()
    finally:
        db1.close()
        db2.close()


@pytest.mark.parametrize("status", [401, 403])
def test_circuit_breaker_auth_errors_and_decision_break(db, monkeypatch, status):
    monkeypatch.setenv("GEMINI_API_KEY", f"auth-{status}")
    monkeypatch.setenv("GEMINI_DECISION_DAILY_LIMIT", "50")
    monkeypatch.setenv("GEMINI_MONTHLY_USD", "10")
    monkeypatch.setenv("DECISION_GROUP_SIZE", "1")

    with db:
        for cid, major in ((1, "수학과"), (2, "물리학과")):
            prof = json.dumps({"major": major, "year": "2학년", "status": "재학", "interests": ["장학"], "bio": ""})
            db.execute("insert into people(chat,profile) values(?,?)", (cid, prof))

    http = MagicMock()
    http.post.return_value = fake_resp(status)
    t0 = time.monotonic()
    n = Notice("234:90", "장학 모집", "장학공지", "2026-12-20", "", "장학 안내")
    verdicts = asyncio.run(judge_notice(db, http, n, Facts("장학 안내")))
    assert verdicts == {}
    # Stopped after the FIRST chunk (did not hammer Gemini for chunk #2!)
    assert http.post.call_count == 1
    assert 3595.0 <= select._api_cooldown[(id(db), f"auth-{status}")] - t0 <= 3605.0

    # Follow-up analyze() is also short-circuited with 0 new reservations
    before_res = db.execute("select count(*) from reservations").fetchone()[0]
    res = asyncio.run(analyze(db, http, Notice("234:91", "제목", "장학공지", "", "", "본문")))
    assert res.summary == "본문"
    assert http.post.call_count == 1
    assert db.execute("select count(*) from reservations").fetchone()[0] == before_res


def test_env_cost_caps_and_decision_threshold_and_group_size(db, monkeypatch):
    monkeypatch.setenv("GEMINI_API_KEY", "cap-key")
    monkeypatch.setenv("GEMINI_DECISION_DAILY_LIMIT", "10")
    monkeypatch.setenv("GEMINI_MONTHLY_USD", "10")
    monkeypatch.setenv("DECISION_GROUP_SIZE", "1")
    monkeypatch.setenv("DECISION_THRESHOLD", "0.8")

    with db:
        for cid, major in ((1, "수학과"), (2, "물리학과")):
            prof = json.dumps({"major": major, "year": "2학년", "status": "재학", "interests": ["장학"], "bio": ""})
            db.execute("insert into people(chat,profile) values(?,?)", (cid, prof))

    # DECISION_GROUP_SIZE=1 splits 2 unique profiles into 2 separate decision calls,
    # and DECISION_THRESHOLD=0.8 rejects noul=0.7 while approving noul=0.85.
    http = MagicMock()
    http.post.side_effect = [
        fake_resp(200, {"answers": {"notify0": {"noul": 0.70}, "reason0": {"choice": "interest"}}}),
        fake_resp(200, {"answers": {"notify0": {"noul": 0.85}, "reason0": {"choice": "interest"}}}),
    ]
    n = Notice("234:95", "장학 모집", "장학공지", "2026-12-20", "", "장학 안내")
    verdicts = asyncio.run(judge_notice(db, http, n, Facts("장학 안내")))
    assert http.post.call_count == 2
    assert verdicts[1][0] is False
    assert verdicts[2][0] is True

    # Closing a cooled-down DB and opening a fresh :memory: DB never pollutes the new DB.
    cooled = connect(":memory:")
    http.post.side_effect = None
    http.post.return_value = fake_resp(429)
    asyncio.run(analyze(cooled, http, Notice("234:96", "제목", "학사공지", "", "", "본문")))
    cooled.close()

    fresh = connect(":memory:")
    try:
        ok = {"text": json.dumps({"summary": "새 DB 정상"})}
        http.post.return_value = fake_resp(200, {"candidates": [{"content": {"parts": [ok]}}]})
        assert asyncio.run(analyze(fresh, http, Notice("234:97", "제목", "학사공지", "", "", "본문"))).summary == (
            "새 DB 정상"
        )
    finally:
        fresh.close()

    # GEMINI_MONTHLY_USD=0 and invalid strings fail closed (0 HTTP calls).
    http.reset_mock()
    monkeypatch.setenv("GEMINI_MONTHLY_USD", "0")
    assert asyncio.run(analyze(db, http, Notice("234:98", "제목", "학사공지", "", "", "본문"))).summary == "본문"
    monkeypatch.setenv("GEMINI_MONTHLY_USD", "invalid")
    assert asyncio.run(analyze(db, http, Notice("234:99", "제목", "학사공지", "", "", "본문"))).summary == "본문"
    http.post.assert_not_called()


def test_setup_change_or_stop_while_decisions_are_in_flight(db, monkeypatch):
    from ku_notice_monitor.dialog import handle

    monkeypatch.setenv("GEMINI_API_KEY", "in-flight-test")
    monkeypatch.setenv("DECISION_GROUP_SIZE", "1")
    monkeypatch.setenv("GEMINI_PERSONALIZE", "1")
    with db:
        for cid in (1, 2, 3):
            p = json.dumps({"interests": ["장학"], "bio": f"개인소개{cid}"})
            db.execute("insert into people(chat,profile) values(?,?)", (cid, p))

    def send(cid, text):
        handle(db, {"message": {"chat": {"type": "private", "id": cid}, "text": text}})

    async def during_request():
        send(1, "/exclude 장학")
        send(2, "/stop")
        return {"answers": {"notify0": {"noul": 0.99}, "reason0": {"choice": "interest"}}}

    first = fake_resp()
    first.json = during_request
    http = MagicMock()
    http.post.side_effect = [
        first,
        fake_resp(200, {"answers": {"notify0": {"noul": 0.98}, "reason0": {"choice": "interest"}}}),
    ]
    notice = Notice("235:99", "장학 모집", "장학공지", "2026-12-20", "")
    facts = Facts("장학 안내")
    verdicts = asyncio.run(judge_notice(db, http, notice, facts))
    assert list(verdicts) == [3]
    assert http.post.call_count == 2
    assert all("개인소개2" not in call.kwargs["data"].decode() for call in http.post.call_args_list)
    assert db.execute("select count(*) from user_quota where chat=2").fetchone()[0] == 0
    assert publish(db, notice, facts, verdicts=verdicts) == 1
    assert db.execute("select chat from mail").fetchone()[0] == 3
