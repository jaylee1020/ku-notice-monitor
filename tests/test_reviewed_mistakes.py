"""전체 코드 검토에서 찾은 실수. 하나하나 실제로 재현한 뒤 고쳤다."""

import asyncio
import json
import time
from unittest.mock import AsyncMock, MagicMock

import pytest
from test_gap_and_reposts import LONG, send
from test_scenarios import Phone

from ku_notice_monitor import crawl
from ku_notice_monitor.deadline import conflict, find_deadline
from ku_notice_monitor.onboarding import _normalize_major
from ku_notice_monitor.ops import health_check, write_heartbeat
from ku_notice_monitor.revise import what_changed
from ku_notice_monitor.select import Facts, Notice, analyze, match, publish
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


# 위의 실수를 고친 코드를 다시 검토해 찾은 것.


def gemini(monkeypatch, db, body: str, deadline: str) -> str:
    monkeypatch.setenv("GEMINI_API_KEY", "dummy")
    data = {"candidates": [{"content": {"parts": [{"text": json.dumps({"deadline": deadline})}]}}]}
    http = MagicMock()
    http.post.return_value.__aenter__ = AsyncMock(
        return_value=MagicMock(status=200, json=AsyncMock(return_value=data))
    )
    http.post.return_value.__aexit__ = AsyncMock(return_value=False)
    n = Notice("235:1", "장학생 모집", "장학공지", "2026-12-15", "", body)
    return asyncio.run(analyze(db, http, n)).deadline


def test_a_migrated_row_without_a_deadline_does_not_stop_the_board(phone):
    """이관은 글 번호만 넣는다. 첫 수집이 제목을 채워도 마감은 비어 있다."""
    title = "2027학년도 동문 장학생 모집 안내"
    with phone.db:
        phone.db.execute(
            "insert into posts(key,title,published,body) values('407:1',?,'2026-12-14',?)", (title, LONG)
        )
    assert send(phone.db, "235:1", title, LONG) == 1


@pytest.mark.parametrize(
    "said,shown",
    [
        ("2026. 12. 28. 10:00부터 2027. 1. 5. 17:00까지", "2027년 1월 5일(화) 17:00"),
        ("2026. 12. 28. ~ 2027. 1. 5.", "2027년 1월 5일(화)"),
        ("1차 12. 31.까지, 2차 2027. 1. 15.까지", "1차 12. 31.까지, 2차 2027. 1. 15.까지"),
        ("예산 소진 시까지", "예산 소진 시까지"),
        ("1월 5일(화)", "2027년 1월 5일(화)"),
        ("마감일: 2026. 12. 31.(목) 18:00", "12월 31일(목) 18:00"),
        ("모집기간: 2026. 12. 21. ~ 12. 31.", "12월 31일(목)"),
        ("2026. 12. 31.(목) 18:00까지 제출", "12월 31일(목) 18:00"),
        ("2026. 12. 28. ~ 31.", "12월 31일(목)"),
        ("2026. 12. 28.(월) 10:00 ~ 17:00", "12월 28일(월) 17:00"),
        # 다 읽지 못했거나 조건이 붙었으면 원문을 그대로 보여 준다.
        ("2026. 12. 28.(월) 10:00부터 선착순", "2026. 12. 28.(월) 10:00부터 선착순"),
        ("2026. 12. 28.(월) 10:00부터", "2026. 12. 28.(월) 10:00부터"),
        ("1차 ~ 12. 31., 2차 ~ 2027. 1. 15.까지", "1차 ~ 12. 31., 2차 ~ 2027. 1. 15.까지"),
        ("~ 12. 31., ~ 2027. 1. 15.까지", "~ 12. 31., ~ 2027. 1. 15.까지"),
        ("2026. 12. 31.(목)까지 (예산 소진 시 조기 마감)", "2026. 12. 31.(목)까지 (예산 소진 시 조기 마감)"),
    ],
)
def test_gemini_deadline_keeps_its_meaning(db, monkeypatch, said, shown):
    body = f"신청은 {said} 받습니다. 그리고 12월 31일까지 결과를 확인하세요."
    assert gemini(monkeypatch, db, body, said) == shown


@pytest.mark.parametrize(
    "body",
    [
        "지원자격: 2007. 12. 31.까지 출생한 자",
        "2019년 12월 31일까지 졸업한 자",
        "1999. 12. 31.까지 출생한 자",
        "’18. 12. 31.까지 입학한 자",
    ],
)
def test_an_old_year_is_not_this_year(body):
    assert find_deadline("장학생 모집", body, "2026-12-15") == ""


def test_a_different_correction_is_sent_even_after_another_one(phone):
    title = "2027학년도 동문 장학생 모집 안내"
    first, second = LONG + " 추천서 1부를 더 내야 합니다.", LONG + " 추천서를 내야 하며 4학년은 신청할 수 없습니다."
    assert send(phone.db, "407:1", title, LONG, board="전기전자공학부") == 1
    assert send(phone.db, "407:1#rev:a", f"[수정] {title}", first, board="전기전자공학부") == 1
    assert send(phone.db, "235:9", title, LONG) == 0
    assert send(phone.db, "235:9#rev:b", f"[수정] {title}", second) == 1


@pytest.mark.parametrize("mark", ["[모집 취소]", "[마감 연장]", "[추가]", "[신청마감]", "[모집종료]", "(마감)"])
@pytest.mark.parametrize("body", [LONG, ""])
def test_news_in_the_title_alone_reaches_everyone(phone, mark, body):
    title = "2027학년도 동문 장학생 모집 안내"
    assert send(phone.db, "407:1", title, body, board="전기전자공학부") == 1
    assert send(phone.db, "235:9", title, body) == 0
    assert send(phone.db, "235:9#rev:a", f"[수정] {mark} {title}", body) == 1
    # 학과가 취소·연장 소식을 새 글로 올릴 때도 같다.
    assert send(phone.db, "775:3", f"{mark} {title}", body, board="컴퓨터공학부") == 0


def test_spacing_in_the_title_is_not_news(phone):
    assert send(phone.db, "235:1", "2027학년도 동문 장학생 추가모집 안내", LONG) == 1
    assert send(phone.db, "407:1", "2027학년도 동문 장학생 추가 모집 안내", LONG, board="전기전자공학부") == 0


def test_a_deadline_note_in_the_copied_title_is_not_news(phone):
    title = "2027학년도 동문 장학생 모집 안내"
    assert send(phone.db, "235:1", title, LONG) == 1
    assert send(phone.db, "407:1", f"{title} (12/31 마감)", LONG, board="전기전자공학부") == 0


def test_a_correction_beyond_the_stored_part_of_the_copy_is_sent(phone):
    """긴 중단 뒤에는 앞 300자만 저장한 사본이 있다. 고친 곳이 그 뒤라면 사본을 받은 학생은 모른다."""
    title, intro = "2027학년도 동문 장학생 모집 안내", LONG * 4
    copy = Notice("407:1", title, "전기전자공학부", "2026-12-15", "", intro[:290], cut=True)
    assert publish(phone.db, copy, Facts("")) == 1
    assert send(phone.db, "235:9", title, intro + "\n신청기간: 12. 20. ~ 2027. 1. 15.") == 0
    fixed = intro + "\n신청기간: 12. 20. ~ 2027. 1. 22."
    assert send(phone.db, "235:9#rev:a", f"[수정] {title}", fixed) == 1


@pytest.mark.parametrize(
    "a,b,different",
    [
        ("12월 31일(목) 밤 12시", "12월 31일(목) 24:00", False),
        ("12월 31일(목) 밤 23:59", "12월 31일(목) 23:59", False),
        ("12월 31일(목) 자정", "12월 31일(목) 24:00", False),
        ("12월 31일(목) 낮 12시", "12월 31일(목) 밤 12시", True),
        ("12월 31일(목) 오후 6시", "12월 31일(목) 18:00", False),
        ("12월 31일(목) 오후 6시", "12월 31일(목) 17:00", True),
        ("12월 31일(목)", "", False),
    ],
)
def test_times_written_differently(a, b, different):
    assert conflict((a, "2026-12-15"), (b, "2026-12-15")) is different


def test_a_college_board_copy_is_sent_once(db):
    """사범대학 게시판은 여러 학과가 함께 쓰는 공통 게시판이다."""
    student = Phone(db)
    student.join("교육공학과", "2학년", "재학", "장학")
    title = "2027학년도 사범대학 장학생 모집 안내"
    assert send(db, "495:1", title, board="사범대학") == 1
    assert send(db, "4092:1", title, board="교육공학과") == 0


def test_whether_a_text_was_cut_is_remembered():
    complete, cut = "대상: 재학생. " + "가나다라 " * 53, "대상: 재학생. " + "가나다라 " * 48
    assert 270 <= len(complete) <= 310 and len(cut) < 270
    cancelled = complete + "\n※ 모집이 취소되었습니다."
    assert "취소" in what_changed("안내", complete, "안내", cancelled, "2026-12-15", old_cut=False)
    full = cut + "마감과 문의처를 적은 뒤쪽 글 " * 9
    assert what_changed("안내", cut, "안내", full, "2026-12-15", old_cut=True) == ""


def test_a_text_kept_before_cuts_were_recorded_is_not_news():
    """기록이 없는 옛 글이 새 글보다 훨씬 짧으면 잘린 글로 본다. 조금 덧붙인 말은 알린다."""
    old = "대상: 재학생. " + "가나다라 " * 28
    assert what_changed("안내", old, "안내", old + "예전부터 있던 뒤쪽 글 " * 60, "2026-12-15") == ""
    assert "취소" in what_changed("안내", old, "안내", old + "모집이 취소되었습니다.", "2026-12-15")
    long = old * 6
    assert 310 < len(long) < 2000
    assert what_changed("안내", long, "안내", long + "모집이 취소되었습니다. 환불은 " * 9, "2026-12-15")


def test_a_deletion_seen_only_through_the_first_300_characters():
    paragraph = "지워질 문단에는 현장 접수 장소와 준비물이 적혀 있습니다. " * 9
    head, tail = "가나다라 마바사 " * 5, "".join(f"{i}번째 문장은 그대로 남습니다. " for i in range(50))
    old, new = head + paragraph + tail, (head + tail)[:290]
    change = what_changed("안내", old, "안내", new, "2026-12-15", old_cut=False, new_cut=True)
    assert change.startswith("본문에서 빠졌어요")


def test_a_paragraph_removed_from_a_long_notice_does_not_show_old_text_as_new():
    middle = "아홉째 문단은 곧 지워질 안내이며 현장 접수를 받지 않습니다. " * 5
    full = "가나다라 마바사 " * 100 + middle + "아자차카 타파하 " * 114
    assert 2000 < len(full) < 2000 + len(middle)
    change = what_changed("안내", full[:2000], "안내", full.replace(middle, ""), "2026-12-15", old_cut=True)
    assert change.startswith("본문에서 빠졌어요") and "현장 접수" in change


@pytest.mark.parametrize(
    "target",
    [
        "재학생, 4학년 2학기 제외",
        "1~4학년 재학생, 4학년 2학기 제외",
        "재학생, 4학년 2학기 재학생 제외",
        "2학년, 3학년, 4학년 2학기 제외",
        # 누가 제외인지 알 수 없는 목록은 아무도 막지 않는다.
        "전체 학생 (졸업예정자, 4학년 2학기 제외)",
        "재학생 (1학년, 4학년 2학기 재학생 제외)",
        "학부생 (휴학생, 4학년 2학기 제외)",
    ],
)
def test_the_people_before_an_excluded_semester_are_still_invited(target):
    n = Notice("235:1", "장학생 모집", "장학공지", "2026-12-15", "", f"지원대상: {target}")
    person = dict(major="", college="", year="2학년", status="재학", interests=["장학"], bio="")
    assert match(person, n, Facts(""))


def test_an_existing_database_gains_the_column_without_losing_anything(tmp_path):
    path = str(tmp_path / "ku.sqlite3")
    old = connect(path)
    student = Phone(old)
    student.join("컴퓨터공학부", "2학년", "재학", "장학")
    assert send(old, "235:1", "재단 장학생 모집", LONG) == 1
    student.receive()
    with old:
        old.execute("alter table posts drop column cut")
    count = """select (select count(*) from people), (select count(*) from mail where sent is not null),
               count(*) from posts"""
    before = tuple(old.execute(count).fetchone())
    old.close()
    db = connect(path)
    assert tuple(db.execute(count).fetchone()) == before == (1, 1, 1)
    assert db.execute("select cut from posts").fetchone()[0] is None
    # 이미 보낸 공지는 다시 보내지 않고, 옛 글과의 비교도 그대로 된다.
    assert send(db, "235:1", "재단 장학생 모집", LONG) == 0
    assert send(db, "407:1", "재단 장학생 모집", LONG, board="전기전자공학부") == 0
    db.close()


def test_the_full_text_is_read_even_when_tags_made_the_rss_text_short(db):
    """RSS는 태그까지 세어 300자에서 자른다. 태그를 지우면 짧아져서 온전한 글처럼 보인다."""
    raw = "<p><b>장학생 모집</b></p>" * 20
    feed = f"""<rss><channel><item><title>장학생 모집</title><pubDate>2026-12-15 10:00:00</pubDate>
<link>https://www.konkuk.ac.kr/bbs/konkuk/235/1/artclView.do</link><description><![CDATA[{raw[:300]}]]></description>
</item></channel></rss>"""
    board = {"id": 235, "name": "장학공지", "parser": "k2web_rss", "college": "대학 공통",
             "rss_url": "https://www.konkuk.ac.kr/bbs/konkuk/235/rssList.do"}
    [n] = crawl.parse(board, feed.encode())
    assert len(n.body) < 200 and n.cut
    page = b'<div class="artclView">' + ("장학생 모집\n" * 40 + "지원대상: 휴학생").encode() + b"</div>"
    asyncio.run(crawl._enrich_body(MagicMock(fetch=AsyncMock(return_value=(page, "", ""))), n))
    assert "휴학생" in n.body and not n.cut


@pytest.mark.parametrize(
    "limit",
    [
        "4학년 2학기 재학생, 졸업예정자 제외",
        "졸업예정자, 4학년 2학기 재학생 제외",
        "3학년 2학기 ~ 4학년 2학기 재학생 제외",
        "4학년 1학기, 2학기 재학생 제외",
        "4학년 2학기 재학생은 신청 불가",
    ],
)
def test_excluding_a_semester_in_a_list_keeps_everyone_else(limit):
    n = Notice("235:1", "장학생 모집", "장학공지", "2026-12-15", "", f"지원대상: 재학생 ({limit})")
    person = dict(major="", college="", year="2학년", status="재학", interests=["장학"], bio="")
    assert match(person, n, Facts(""))
    graduate = {**person, "year": "4학년", "status": "졸업예정"}
    assert bool(match(graduate, n, Facts(""))) == ("졸업예정자" not in limit)
