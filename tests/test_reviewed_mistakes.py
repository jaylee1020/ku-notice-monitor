"""전체 코드 검토에서 찾은 실수. 하나하나 실제로 재현한 뒤 고쳤다."""

import asyncio
import json
import time
from unittest.mock import AsyncMock, MagicMock

import pytest
from test_gap_and_reposts import LONG, send
from test_scenarios import Phone

from ku_notice_monitor.deadline import find_deadline
from ku_notice_monitor.onboarding import _normalize_major
from ku_notice_monitor.ops import health_check, write_heartbeat
from ku_notice_monitor.revise import what_changed
from ku_notice_monitor.select import Facts, Notice, analyze, match
from ku_notice_monitor.store import connect


@pytest.fixture
def db(monkeypatch):
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    conn = connect(":memory:")
    yield conn
    conn.close()


@pytest.fixture
def phone(db):
    student = Phone(db)
    student.join("컴퓨터공학부, 전기전자공학부", "2학년", "재학", "장학")
    return student


def test_text_added_at_the_end_of_a_notice_is_reported():
    old = "대상: 재학생\n" + "장학금 신청 방법을 설명하는 글이에요. " * 18
    new = old + "\n※ 추가 안내: 신청 대상이 4학년으로 변경되었습니다. 기존 신청자는 취소 처리됩니다."
    assert 270 < len(old) < 1900
    assert "4학년으로 변경" in what_changed("장학 안내", old, "장학 안내", new, "2026-12-15")


@pytest.mark.parametrize(
    "body,expected",
    [
        ("접수기간: 11. 2. ~ 11. 6. 18:00", "11월 6일(금) 18:00"),
        ("신청 마감: 11. 6. 18:00", "11월 6일(금) 18:00"),
        ("신청기간: 2026. 11. 2. ~ 11. 6. 18:00", "11월 6일(금) 18:00"),
        ("신청기간: 10. 05. ~ 10. 12. 17시", "10월 12일(월) 17시"),
        ("신청기간: 26. 11. 2. ~ 26. 11. 6.", "11월 6일(금)"),
        ("신청기간: 11. 2. ~ 11. 6. 3명 선발", "11월 6일(금)"),
        ("신청기간: 11. 2. ~ 11. 6. 18시까지", "11월 6일(금) 18시"),
    ],
)
def test_month_is_not_mistaken_for_a_year(body, expected):
    assert find_deadline("장학생 모집", body, "2026-10-01") == expected


def test_a_deadline_past_the_stored_part_is_not_a_change():
    head = "결과는 12월 31일까지 확인하세요. " + "행사를 설명하는 글이에요. " * 150
    full = head + "\n신청기간: 2026. 12. 20. ~ 2027. 1. 15."
    assert len(head) > 2000
    known = find_deadline("행사 안내", full, "2026-12-15")
    edited = full.replace("결과는", "결과를", 1)
    assert "마감" not in what_changed("행사 안내", full[:2000], "행사 안내", edited, "2026-12-15", known)
    moved = full.replace("1. 15.", "1. 22.")
    assert "1월 22일" in what_changed("행사 안내", full[:2000], "행사 안내", moved, "2026-12-15", known)


def test_correction_of_the_original_reaches_a_student_who_only_got_the_copy(phone):
    title = "2027학년도 동문 장학생 모집 안내"
    assert send(phone.db, "407:1", title, LONG, board="전기전자공학부") == 1
    assert send(phone.db, "235:9", title, LONG) == 0
    assert send(phone.db, "235:9#rev:a", f"[수정] {title}", LONG + " 추천서 1부를 더 내야 합니다.") == 1
    # 학과가 같은 수정본을 또 옮겨 올리면 한 번으로 충분하다.
    copied = LONG + " 추천서 1부를 더 내야 합니다."
    assert send(phone.db, "407:1#rev:b", f"[수정] {title}", copied, board="전기전자공학부") == 0


def test_two_departments_with_the_same_title_are_not_copies(phone):
    title = "2027학년도 1학기 수강신청 안내"
    assert send(phone.db, "407:1", title, LONG, board="전기전자공학부") == 1
    assert send(phone.db, "775:1", title, "", board="컴퓨터공학부") == 1


def test_gemini_deadline_is_shown_in_the_same_form(db, monkeypatch):
    monkeypatch.setenv("GEMINI_API_KEY", "dummy")
    raw = json.dumps({"summary": "장학생 모집", "deadline": "2027. 1. 5.(화) 18:00까지"}, ensure_ascii=False)
    data = {"candidates": [{"content": {"parts": [{"text": raw}]}}]}
    response = MagicMock(status=200, json=AsyncMock(return_value=data))
    http = MagicMock()
    http.post.return_value.__aenter__ = AsyncMock(return_value=response)
    http.post.return_value.__aexit__ = AsyncMock(return_value=False)
    n = Notice("235:1", "장학생 모집", "장학공지", "2026-12-15", "", "접수는 2027. 1. 5.(화) 18:00까지 합니다.")
    assert asyncio.run(analyze(db, http, n)).deadline == "2027년 1월 5일(화) 18:00"


def test_copy_across_new_year_is_still_a_copy(phone):
    """같은 날도 게시한 해에 따라 "2027년 1월 5일"과 "1월 5일"로 다르게 저장된다."""
    title = "2027학년도 동문 장학생 모집 안내"
    body = LONG + " 신청기간: 2026. 12. 20. ~ 2027. 1. 5."
    assert send(phone.db, "235:1", title, body, "2026-12-30") == 1
    assert send(phone.db, "407:1", title, body, "2027-01-02", board="전기전자공학부") == 0


def test_a_copy_that_already_had_the_correction_is_not_repeated(phone):
    title = "2027학년도 동문 장학생 모집 안내"
    fixed = LONG + " 추천서 1부를 더 내야 합니다."
    assert send(phone.db, "407:1", title, fixed, board="전기전자공학부") == 1
    assert send(phone.db, "235:9", title, LONG) == 0
    assert send(phone.db, "235:9#rev:a", f"[수정] {title}", fixed) == 0


@pytest.mark.parametrize("known", ["", "~ 2026. 12. 31. 까지", "상시"])
def test_deadlines_stored_by_an_older_version_do_not_look_like_changes(known):
    body = "대상: 재학생\n신청기간: 2026. 12. 20. ~ 12. 31.\n장소: 학생회관"
    assert what_changed("안내", body, "안내", body + " 감사합니다.", "2026-12-15", known) == ""


def test_a_shortened_first_visit_copy_is_not_a_change():
    """첫 방문 때는 RSS의 앞 300자만 저장한다. 전체 본문을 읽은 것만으로 알리지 않는다."""
    head = "12월 31일까지 결과를 확인하세요. " + "행사를 설명하는 글이에요. " * 30
    full = head + "\n신청기간: 12. 20. ~ 2027. 1. 15."
    assert what_changed("안내", full[:295], "안내", full, "2026-12-15") == ""


def test_same_day_with_and_without_a_time_is_the_same_deadline(phone):
    title = "2027학년도 동문 장학생 모집 안내"
    assert send(phone.db, "235:1", title, LONG + " 신청기간: 12. 20. ~ 2027. 1. 5.(화) 18:00") == 1
    assert send(phone.db, "407:1", title, LONG + " 신청기간: 12. 20. ~ 2027. 1. 5.(화)", board="전기전자공학부") == 0


@pytest.mark.parametrize(
    "typed,major",
    [
        ("경영대학 기술경영학과", "기술경영학과"),
        ("수의과대학 수의학과", "수의학과"),
        ("공대 컴퓨터공학부", "컴퓨터공학부"),
        ("경영대학", "경영학과"),
        ("경영학과, 수학과", "경영학과, 수학과"),
        ("경영대학, 기술경영학과", "기술경영학과"),
        ("경영대학, 수학과", "경영학과, 수학과"),
        ("수의대 수의예과", "수의예과"),
    ],
)
def test_college_before_the_department_is_not_a_second_major(typed, major):
    assert _normalize_major(typed)[0] == major


def test_excluding_the_last_semester_keeps_everyone_else():
    n = Notice("235:1", "장학생 모집", "장학공지", "2026-12-15", "", "지원대상: 재학생 (4학년 2학기 재학생 제외)")
    for year in ("1학년", "3학년", "4학년"):
        person = dict(major="", college="", year=year, status="재학", interests=["장학"], bio="")
        assert match(person, n, Facts(""))


def test_health_reports_half_of_the_boards(tmp_path):
    path, beat = tmp_path / "ku.sqlite3", tmp_path / "beat.json"
    connect(str(path)).close()
    write_heartbeat(beat, {"status": "degraded", "boards_ok": 22, "boards_failed": 22, "ts": time.time()})
    assert not health_check(path, heartbeat_path=beat)["ok"]
    write_heartbeat(beat, {"status": "starting", "boards_ok": 0, "boards_failed": 0, "ts": time.time()})
    assert health_check(path, heartbeat_path=beat)["ok"]
