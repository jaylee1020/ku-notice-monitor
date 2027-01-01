import asyncio
import json
import sqlite3
from datetime import date, datetime
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest

from ku_notice_monitor import __main__ as service
from ku_notice_monitor import crawl, select
from ku_notice_monitor.dialog import handle
from ku_notice_monitor.search import SearchQuery, parse_query, resolve_period, run_search
from ku_notice_monitor.select import Facts, Notice, candidate, judge_notice, match, profile_hash, publish, reserve
from ku_notice_monitor.store import KST, SCHEMA_VERSION, connect, migrate, next_digest_due

fixtures = Path("tests/fixtures/boards")
boards = {b["id"]: b for b in crawl.catalog()}


@pytest.fixture
def db():
    conn = connect(":memory:")
    yield conn
    conn.close()


@pytest.fixture(autouse=True)
def clear_burst():
    select._burst_log.clear()
    yield
    select._burst_log.clear()


def msg(text: str, *, button: bool = False, uid: int = 1, mid: int | None = None) -> dict:
    chat = {"type": "private", "id": uid}
    m: dict[str, object] = {"chat": chat, "text": text}
    if mid is not None:
        m["message_id"] = mid
    if button:
        return {"callback_query": {"from": chat, "message": m, "data": text, "id": "cb1"}}
    return {"message": m}


def fake_resp(status: int = 200, data: object = None):
    r = MagicMock(status=status, headers={})
    r.json = AsyncMock(return_value=data)
    r.__aenter__.return_value = r
    return r


# ---------------------------------------------------------------------------
# 1. Notice search (/search)
# ---------------------------------------------------------------------------


def test_search_command_filters_escaping_pagination_and_callbacks(db, monkeypatch):
    # Seed diverse posts including body/topic matches, wildcards, legacy rows, and >50 hits
    with db:
        db.executemany(
            "insert into posts(key,title,board,published,url,summary,deadline,body,topic) values(?,?,?,?,?,?,?,?,?)",
            [
                (
                    "234:1",
                    "2026 국가장학금 100% 신청",
                    "장학공지",
                    "2026-12-18",
                    "https://www.konkuk.ac.kr/1",
                    "국가장학 안내",
                    "12월 25일",
                    "소득분위 기준",
                    "장학",
                ),
                (
                    "234:2",
                    "동계 계절학기 수강신청",
                    "학사공지",
                    "2026-12-15",
                    "https://www.konkuk.ac.kr/2",
                    "수강신청 일정",
                    "",
                    "포털에서 본수강 신청",
                    "학사",
                ),
                (
                    "407:3",
                    "전기전자공학부 인턴십 모집",
                    "전기전자공학부",
                    "2026-11-10",
                    "https://www.konkuk.ac.kr/3",
                    "동계 인턴",
                    "",
                    "산학협력 기업 현장실습",
                    "취업",
                ),
                (
                    "234:4",
                    "특수문자_테스트 공지",
                    "일반공지",
                    "2026-12-19",
                    "https://www.konkuk.ac.kr/4",
                    "요약",
                    "",
                    "본문에 Python_3 포함",
                    "",
                ),
                (
                    "legacy:delivery:9",
                    "장학금 레거시",
                    "장학공지",
                    "2026-12-19",
                    "https://www.konkuk.ac.kr/9",
                    "레거시",
                    "",
                    "",
                    "",
                ),
                ("234:5", "", "학사공지", "2026-12-19", "https://www.konkuk.ac.kr/5", "", "", "", ""),
            ],
        )

    class FixedDT(datetime):
        @classmethod
        def now(cls, tz=None):
            return datetime(2026, 12, 20, 12, 0, tzinfo=tz or KST)

    monkeypatch.setattr("ku_notice_monitor.dialog.datetime", FixedDT)

    # Empty /search shows usage guide and quick buttons
    res_help = handle(db, msg("/search"))
    assert res_help is not None
    assert "/search 장학금" in res_help[1]["text"]
    quick_cb = res_help[1]["reply_markup"]["inline_keyboard"][0][0]["callback_data"]
    assert quick_cb.startswith("srch:q:")

    # Quick browse button works and edits in place when message_id is provided
    res_q = handle(db, msg(quick_cb, button=True, mid=55))
    assert res_q is not None
    assert res_q[1]["message_id"] == 55
    assert "국가장학금" in res_q[1]["text"]
    assert "레거시" not in res_q[1]["text"]
    assert "전기전자공학부 인턴십" not in res_q[1]["text"]

    # Keyword + board + period filters (including body search & quoted phrase)
    res_kw = handle(db, msg('/search "소득분위 기준" 게시판:장학 기간:7일'))
    assert res_kw is not None
    assert "국가장학금" in res_kw[1]["text"]
    assert "총 1건" in res_kw[1]["text"]

    # SQL LIKE wildcard characters (% and _) are escaped literally
    res_pct = handle(db, msg("/search 100%"))
    assert res_pct is not None
    assert "국가장학금" in res_pct[1]["text"] and "총 1건" in res_pct[1]["text"]
    res_us = handle(db, msg("/search Python_3"))
    assert res_us is not None
    assert "특수문자_테스트" in res_us[1]["text"] and "총 1건" in res_us[1]["text"]

    # Date range filter & single date & relative weeks/months & board ID
    q_range, err = parse_query("인턴 게시판:407 기간:2026-11-01~2026-11-30", crawl.catalog(), date(2026, 12, 20), "s1")
    assert err is None and q_range is not None
    rows, total, _ = run_search(db, q_range)
    assert total == 1 and rows[0]["title"] == "전기전자공학부 인턴십 모집"

    for expr in ("기간:2주", "기간:2개월", "기간:오늘", "기간:어제", "기간:2026-12-01", "기간:전체"):
        q_ok, q_err = parse_query(f"장학 {expr}", crawl.catalog(), date(2026, 12, 20), "s2")
        assert q_err is None and q_ok is not None

    # Invalid inputs return clear Korean errors
    assert "찾지 못했어요" in (handle(db, msg("/search 게시판:없는게시판")) or (0, {}))[1]["text"]
    assert "이해하지 못했어요" in (handle(db, msg("/search 기간:2026-12-20~2026-12-01")) or (0, {}))[1]["text"]
    assert "이해하지 못했어요" in (handle(db, msg("/search 기간:0일")) or (0, {}))[1]["text"]
    assert "너무 길어요" in (handle(db, msg("/search " + "가" * 185)) or (0, {}))[1]["text"]
    assert "최대 6개" in (handle(db, msg("/search a b c d e f g")) or (0, {}))[1]["text"]

    # Empty result offers relaxation buttons and applying them clears filters
    res_empty = handle(db, msg("/search 인턴 게시판:학사공지 기간:7일"))
    assert res_empty is not None
    assert "공지가 없어요" in res_empty[1]["text"]
    relax_btns = res_empty[1]["reply_markup"]["inline_keyboard"][0]
    cb_all_period = relax_btns[0]["callback_data"]
    cb_all_boards = relax_btns[1]["callback_data"]
    assert handle(db, msg(cb_all_period, button=True)) is not None
    res_relaxed = handle(db, msg(cb_all_boards, button=True))
    assert res_relaxed is not None and "전기전자공학부 인턴십" in res_relaxed[1]["text"]

    # Pagination & >50 result cap
    with db:
        db.executemany(
            "insert into posts(key,title,board,published,url,summary) values(?,?,?,?,?,?)",
            [
                (
                    f"234:10{i}",
                    f"장학 공지 번호 {i}",
                    "장학공지",
                    "2026-12-19",
                    f"https://www.konkuk.ac.kr/p/{i}",
                    "요약",
                )
                for i in range(55)
            ],
        )
    res_p0 = handle(db, msg("/search 장학"))
    assert res_p0 is not None
    assert "상위 50건 표시" in res_p0[1]["text"]
    assert "1/10쪽" in res_p0[1]["text"]
    nav_row = res_p0[1]["reply_markup"]["inline_keyboard"][0]
    next_cb = nav_row[-1]["callback_data"]
    res_p1 = handle(db, msg(next_cb, button=True, mid=88))
    assert res_p1 is not None and "2/10쪽" in res_p1[1]["text"] and res_p1[1]["message_id"] == 88

    # srch:noop returns empty dict; stale/malformed callbacks return friendly error
    assert handle(db, msg("srch:noop", button=True)) == (1, {})
    assert "만료된" in (handle(db, msg("srch:p:oldsid:1", button=True)) or (0, {}))[1]["text"]
    assert "알 수 없는" in (handle(db, msg("srch:bad", button=True)) or (0, {}))[1]["text"]
    assert resolve_period("invalid", date(2026, 12, 20)) is None
    assert SearchQuery.from_dict("bad") is None


def test_poll_edits_message_and_skips_noop(db):
    with db:
        db.execute(
            "insert into posts(key,title,board,published,url,summary) values"
            "('234:1','장학 안내','장학공지','2026-12-19','https://www.konkuk.ac.kr/1','요약')"
        )
    api = AsyncMock()
    # First getUpdates returns a quick-search callback with message_id, plus a noop callback
    api.call.side_effect = [
        [
            {"update_id": 1, **msg("srch:q:1:30d", button=True, uid=5, mid=77)},
            {"update_id": 2, **msg("srch:noop", button=True, uid=5, mid=77)},
        ],
        True,  # editMessageText #1
        True,  # answerCallbackQuery #1
        True,  # answerCallbackQuery #2 (no sendMessage/editMessageText for noop!)
    ]
    asyncio.run(service.poll(db, api))
    methods = [call.args[0] for call in api.call.await_args_list]
    assert methods == ["getUpdates", "editMessageText", "answerCallbackQuery", "answerCallbackQuery"]


# ---------------------------------------------------------------------------
# 2. Daily & Weekly Digest Settings and Delivery
# ---------------------------------------------------------------------------


def test_next_digest_due_kst_calculations():
    # Sunday 2026-12-20 14:00 KST (weekday=6)
    now = datetime(2026, 12, 20, 14, 0, tzinfo=KST).timestamp()
    assert next_digest_due(now, "immediate") == 0.0
    # Daily before target hour -> today 21:00
    assert next_digest_due(now, "daily", 21) == datetime(2026, 12, 20, 21, 0, tzinfo=KST).timestamp()
    # Daily at/after target hour -> tomorrow 08:00
    assert next_digest_due(now, "daily", 8) == datetime(2026, 12, 21, 8, 0, tzinfo=KST).timestamp()
    assert next_digest_due(now, "daily", 14) == datetime(2026, 12, 21, 14, 0, tzinfo=KST).timestamp()
    # Weekly Monday 09:00 -> next day (Mon 2026-12-21 09:00)
    assert next_digest_due(now, "weekly", 9, 0) == datetime(2026, 12, 21, 9, 0, tzinfo=KST).timestamp()
    # Weekly Sunday 20:00 -> today 20:00; Sunday 10:00 -> next Sunday 10:00
    assert next_digest_due(now, "weekly", 20, 6) == datetime(2026, 12, 20, 20, 0, tzinfo=KST).timestamp()
    assert next_digest_due(now, "weekly", 10, 6) == datetime(2026, 12, 27, 10, 0, tzinfo=KST).timestamp()


def test_digest_commands_callbacks_and_rescheduling(db, monkeypatch):
    base_ts = datetime(2026, 12, 20, 14, 0, tzinfo=KST).timestamp()
    monkeypatch.setattr("ku_notice_monitor.dialog.time.time", lambda: base_ts)
    monkeypatch.setattr("ku_notice_monitor.select.time.time", lambda: base_ts)

    prof = json.dumps({"major": "수학과", "year": "2학년", "status": "재학", "interests": ["장학"], "bio": ""})
    with db:
        db.execute("insert into people(chat,profile) values(1,?)", (prof,))
    # Queue one immediate pending notice and one legacy payload row
    publish(db, Notice("234:1", "장학 1", "장학공지", "2026-12-20", "https://www.konkuk.ac.kr/1"), Facts("요약1"))
    with db:
        db.execute("insert into posts(key,title) values('legacy:delivery:1','')")
        pid = db.execute("select id from posts where key='legacy:delivery:1'").fetchone()[0]
        db.execute("insert into mail(chat,post,reason,due,payload) values(1,?,'',0,?)", (pid, '{"text":"legacy"}'))

    # /settings shows current delivery mode & digest button
    res_set = handle(db, msg("/settings"))
    assert res_set is not None and "즉시 알림" in res_set[1]["text"]

    # Open digest menu via button
    res_menu = handle(db, msg("digest:menu", button=True, mid=10))
    assert res_menu is not None and res_menu[1]["message_id"] == 10

    # Switch to daily 21:00 -> pending non-payload mail rescheduled, legacy untouched
    res_d = handle(db, msg("/digest 21"))
    assert res_d is not None and "매일 21시" in res_d[1]["text"]
    due_normal = db.execute("select due from mail where payload is null").fetchone()[0]
    due_legacy = db.execute("select due from mail where payload is not null").fetchone()[0]
    assert due_normal == datetime(2026, 12, 20, 21, 0, tzinfo=KST).timestamp()
    assert due_legacy == 0.0

    # Switch to weekly Monday 09:00 via command
    res_w = handle(db, msg("/digest weekly 월 9"))
    assert res_w is not None and "매주 월요일 09시" in res_w[1]["text"]
    row_u = db.execute("select mode, digest_hour, digest_day from people where chat=1").fetchone()
    assert (row_u["mode"], row_u["digest_hour"], row_u["digest_day"]) == ("weekly", 9, 0)
    due_w = db.execute("select due from mail where payload is null").fetchone()[0]
    assert due_w == datetime(2026, 12, 21, 9, 0, tzinfo=KST).timestamp()

    # Button updates: hour & weekday & mode back to immediate
    handle(db, msg("digest:hour:18", button=True, mid=10))
    handle(db, msg("digest:day:4", button=True, mid=10))
    row_u = db.execute("select mode, digest_hour, digest_day from people where chat=1").fetchone()
    assert (row_u["mode"], row_u["digest_hour"], row_u["digest_day"]) == ("weekly", 18, 4)

    res_off = handle(db, msg("/digest off"))
    assert res_off is not None and "즉시 알림" in res_off[1]["text"]
    assert db.execute("select due from mail where payload is null").fetchone()[0] == 0.0

    # Additional command forms & error messages
    assert "매일" in (handle(db, msg("/digest daily 08:00")) or (0, {}))[1]["text"]
    assert "매일 00시" in (handle(db, msg("/digest 자정")) or (0, {}))[1]["text"]
    assert "형식" in (handle(db, msg("/digest daily 1 2")) or (0, {}))[1]["text"]
    assert "0~23시" in (handle(db, msg("/digest daily 99")) or (0, {}))[1]["text"]
    assert "이해하지 못했어요" in (handle(db, msg("/digest weekly foo")) or (0, {}))[1]["text"]
    assert "이해하지 못했어요" in (handle(db, msg("/digest ???")) or (0, {}))[1]["text"]
    assert "알 수 없는" in (handle(db, msg("digest:unknown", button=True)) or (0, {}))[1]["text"]


def test_digest_bundling_chunking_and_error_handling(db, monkeypatch):
    t_morning = datetime(2026, 12, 20, 10, 0, tzinfo=KST).timestamp()
    t_due = datetime(2026, 12, 20, 21, 0, tzinfo=KST).timestamp()
    monkeypatch.setattr("ku_notice_monitor.select.time.time", lambda: t_morning)

    prof = json.dumps({"major": "수학과", "year": "2학년", "status": "재학", "interests": ["장학"], "bio": ""})
    with db:
        db.execute("insert into people(chat,profile,mode,digest_hour,digest_day) values(1,?,'daily',21,0)", (prof,))
        db.execute("insert into people(chat,profile,mode,digest_hour,digest_day) values(2,?,'weekly',9,0)", (prof,))

    for i in range(3):
        publish(
            db,
            Notice(f"234:{i}", f"장학 공지 {i}", "장학공지", "2026-12-20", f"https://www.konkuk.ac.kr/{i}"),
            Facts(f"핵심 요약 {i}", "12월 31일"),
        )

    api = AsyncMock()
    # Before 21:00 KST: nothing sent!
    monkeypatch.setattr(service.time, "time", lambda: t_morning)
    assert not asyncio.run(service.drain(db, api))

    # At 21:00 KST: daily user (chat=1) gets all 3 bundled in 1 message; weekly user (chat=2) waits until Monday 09:00
    monkeypatch.setattr(service.time, "time", lambda: t_due)
    assert asyncio.run(service.drain(db, api))
    assert not asyncio.run(service.drain(db, api))
    assert api.call.await_count == 1
    sent_text = api.call.call_args.kwargs["text"]
    assert "오늘의 건대 맞춤 공지 (3건)" in sent_text
    assert all(f"장학 공지 {i}" in sent_text for i in range(3))
    assert db.execute("select count(*) from mail where chat=1 and sent is not null").fetchone()[0] == 3

    # At Monday 09:00 KST: weekly user (chat=2) receives bundled weekly digest
    t_mon = datetime(2026, 12, 21, 9, 0, tzinfo=KST).timestamp()
    monkeypatch.setattr(service.time, "time", lambda: t_mon)
    assert asyncio.run(service.drain(db, api))
    assert "이번 주 건대 맞춤 공지 (3건)" in api.call.call_args.kwargs["text"]
    assert db.execute("select count(*) from mail where chat=2 and sent is not null").fetchone()[0] == 3

    # Oversized digest (>4000 chars) splits safely across multiple messages without dropping items
    with db:
        db.execute("insert into people(chat,profile,mode,digest_hour) values(3,?,'daily',21)", (prof,))
    for i in range(20):
        publish(
            db,
            Notice(f"234:5{i}", f"긴 장학 공지 {i} " + "가" * 90, "장학공지", "2026-12-20", f"https://www.konkuk.ac.kr/l/{i}"),
            Facts("상세 안내 내용 " + "나" * 100, "12월 31일"),
        )
    api_big = AsyncMock()
    t_next = datetime(2026, 12, 22, 21, 0, tzinfo=KST).timestamp()
    monkeypatch.setattr(service.time, "time", lambda: t_next)
    calls = 0
    while asyncio.run(service.drain(db, api_big)):
        calls += 1
        with db:
            db.execute("update mail set due=? where chat=3 and sent is null", (t_next,))
    assert calls >= 2
    assert all(len(c.kwargs["text"]) <= 4096 for c in api_big.call.await_args_list)
    assert "이어서" in api_big.call.await_args_list[0].kwargs["text"]
    assert db.execute("select count(*) from mail where chat=3 and sent is null").fetchone()[0] == 0

    # Digest send errors: 429 retries, 403 blocks user
    with db:
        db.execute("update people set state='paused' where chat in (1,2,3)")
        db.execute("insert into people(chat,profile,mode,digest_hour) values(4,?,'daily',21)", (prof,))
    err_n = Notice("234:900", "장학 에러 테스트", "장학공지", "2026-12-20", "https://www.konkuk.ac.kr/e")
    publish(db, err_n, Facts("요약"))
    api_err = AsyncMock()
    api_err.call.side_effect = service.Failure(429, 30)
    t_err = datetime(2026, 12, 23, 21, 0, tzinfo=KST).timestamp()
    monkeypatch.setattr(service.time, "time", lambda: t_err)
    assert asyncio.run(service.drain(db, api_err))
    assert db.execute("select attempts from mail where chat=4").fetchone()[0] == 1
    api_err.call.side_effect = service.Failure(403)
    with db:
        db.execute("update mail set due=0 where chat=4")
    assert asyncio.run(service.drain(db, api_err))
    assert db.execute("select state from people where chat=4").fetchone()[0] == "blocked"
    assert db.execute("select attempts from mail where chat=4").fetchone()[0] == 8


# ---------------------------------------------------------------------------
# 3. Two-Stage Gemini Personalization Engine (Filter -> Gemini -> Fallback)
# ---------------------------------------------------------------------------


def test_stage1_candidate_and_profile_hash():
    n = Notice(
        "234:10", "교내 장학생 모집", "장학공지", "2026-12-20", "https://www.konkuk.ac.kr/1", "대상: 2학년 재학생"
    )
    f = Facts("2학년 재학생 대상 장학금", "12월 30일", "장학", "2학년 재학생")

    # Semantic family match ("학비 지원" -> 장학 family) becomes candidate even when literal match() is empty
    p_sem = {"major": "컴퓨터공학부", "year": "2학년", "status": "재학", "interests": ["학비 지원"], "bio": ""}
    assert not match(p_sem, n, f)
    assert candidate(p_sem, n, f)

    # Hard-ineligible users (wrong year, excluded keyword) are filtered out at Stage 1
    assert not candidate(p_sem | {"year": "3학년"}, n, f)
    assert not candidate(p_sem | {"excludes": ["장학"]}, n, f)

    # Unrelated user is filtered out at Stage 1
    p_unrel = {"major": "철학과", "year": "2학년", "status": "재학", "interests": ["기숙사"], "bio": "생활관 관심"}
    assert not candidate(p_unrel, n, f)

    # Profile hash canonicalizes order and ignores non-profile keys
    h1 = profile_hash({"major": "수학과", "interests": ["장학", "인턴"], "chat_id": 1})
    h2 = profile_hash({"major": "수학과", "interests": ["인턴", "장학"], "chat_id": 999})
    assert h1 == h2


def test_gemini_personalization_dedup_cache_and_end_to_end_collect(db, monkeypatch):
    monkeypatch.setattr(crawl, "_FULL_READ_SEC", 0)
    monkeypatch.setenv("GEMINI_API_KEY", "dummy")
    monkeypatch.setenv("GEMINI_DAILY_LIMIT", "10")
    monkeypatch.setenv("GEMINI_DECISION_DAILY_LIMIT", "10")
    monkeypatch.setenv("GEMINI_MONTHLY_USD", "10")

    # 5 users:
    # - 1 & 2: identical semantic-candidate profiles ("학비 지원", 2학년) -> deduped to 1 question, both approved!
    # - 3: rule-matched ("수강신청") -> Gemini suppresses false positive (noul=0.1)
    # - 4: wrong year (4학년) -> filtered out at Stage 1 (never sent to Gemini)
    # - 5: unrelated ("기숙사") -> filtered out at Stage 1 (never sent to Gemini)
    profiles = {
        1: {"major": "컴퓨터공학부", "year": "2학년", "status": "재학", "interests": ["학비 지원"], "bio": ""},
        2: {"major": "컴퓨터공학부", "year": "2학년", "status": "재학", "interests": ["학비 지원"], "bio": ""},
        3: {"major": "경영학과", "year": "2학년", "status": "재학", "interests": ["비교과"], "bio": "비교과 관심"},
        4: {"major": "컴퓨터공학부", "year": "4학년", "status": "재학", "interests": ["비교과"], "bio": ""},
        5: {"major": "철학과", "year": "2학년", "status": "재학", "interests": ["기숙사"], "bio": ""},
    }
    with db:
        for cid, prof in profiles.items():
            db.execute("insert into people(chat,profile) values(?,?)", (cid, json.dumps(prof, ensure_ascii=False)))

    summary_calls = 0
    decision_calls = 0

    def fake_post(url, data=None, headers=None, allow_redirects=False):
        nonlocal summary_calls, decision_calls
        body = json.loads(data.decode())
        if url.endswith(":generateContent"):
            summary_calls += 1
            part = {
                "text": json.dumps(
                    {
                        "summary": "2학년 대상 동계 비교과 및 장학 안내",
                        "topic": "비교과 장학",
                        "deadline": "",
                        "audience": "2학년",
                    },
                    ensure_ascii=False,
                )
            }
            return fake_resp(200, {"candidates": [{"content": {"parts": [part]}}]})
        assert url.endswith("/v1beta/decisions")
        decision_calls += 1
        qs = body["questions"]
        # Only 2 unique candidate profiles (group(1,2) and user 3); users 4 & 5 excluded; no chat IDs leaked
        assert len(qs) == 4  # notify0, reason0, notify1, reason1
        raw_qs = json.dumps(qs, ensure_ascii=False)
        assert "4학년" not in raw_qs and "기숙사" not in raw_qs and "chat" not in raw_qs
        answers = {}
        for i in range(2):
            instr = qs[f"notify{i}"]["instructions"]
            if "학비 지원" in instr:
                answers[f"notify{i}"] = {"noul": 0.92}
                answers[f"reason{i}"] = {"choice": "interest"}
            else:
                answers[f"notify{i}"] = {"noul": 0.12}
                answers[f"reason{i}"] = {"choice": "general"}
        return fake_resp(200, {"answers": answers})

    http = MagicMock()
    http.post.side_effect = fake_post

    rss_base = (fixtures / "k2web_rss.xml").read_bytes()
    rss_new = rss_base.replace(b"1214900", b"1214999").replace(
        "2026학년도 동계 계절학기 본수강신청 안내".encode(),
        "2026학년도 2학년 동계 비교과 및 장학 안내".encode(),
    )
    reader = AsyncMock(body_waits={}, unread_pages={}, full_reads={}, wasted_probes={})
    reader.http = http
    reader.fetch.side_effect = [(rss_base, "e1", ""), (rss_new, "e2", "")]

    # Baseline crawl -> 0 Gemini calls
    asyncio.run(crawl.collect(db, reader, boards[234]))
    assert summary_calls == 0 and decision_calls == 0

    # New notice -> 1 summary call + 1 batched decision call!
    asyncio.run(crawl.collect(db, reader, boards[234]))
    assert summary_calls == 1 and decision_calls == 1

    queued = {r["chat"]: r["reason"] for r in db.execute("select chat,reason from mail")}
    assert set(queued) == {1, 2}
    assert "관심 분야" in queued[1] and queued[1] == queued[2]

    # Cache hit: re-running judge_notice on same notice makes 0 extra Gemini calls!
    n_same = Notice(
        "234:1214999", "2026학년도 2학년 동계 비교과 및 장학 안내", "학사공지", "2026-12-15", ""
    )
    f_same = Facts("요약", "", "비교과 장학", "2학년")
    cached_verdicts = asyncio.run(judge_notice(db, http, n_same, f_same))
    assert decision_calls == 1
    assert cached_verdicts[1][0] is True and cached_verdicts[3][0] is False


def test_gemini_personalization_fallbacks_on_quota_burst_and_errors(db, monkeypatch):
    prof_a = {"major": "수학과", "year": "2학년", "status": "재학", "interests": ["장학"], "bio": ""}
    prof_b = {"major": "물리학과", "year": "2학년", "status": "재학", "interests": ["장학"], "bio": ""}
    with db:
        db.execute("insert into people(chat,profile) values(1,?),(2,?)", (json.dumps(prof_a), json.dumps(prof_b)))

    n1 = Notice("234:1", "장학 모집 1", "장학공지", "2026-12-20", "https://www.konkuk.ac.kr/1")
    n2 = Notice("234:2", "장학 모집 2", "장학공지", "2026-12-20", "https://www.konkuk.ac.kr/2")
    f = Facts("장학 안내")
    http = MagicMock()

    # 1) No GEMINI_API_KEY -> 0 calls, publish falls back to rules
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    v0 = asyncio.run(judge_notice(db, http, n1, f))
    assert v0 == {}
    http.post.assert_not_called()

    # 2) GEMINI_PERSONALIZE=0 -> disabled cleanly
    monkeypatch.setenv("GEMINI_API_KEY", "dummy")
    monkeypatch.setenv("GEMINI_PERSONALIZE", "0")
    assert asyncio.run(judge_notice(db, http, n1, f)) == {}
    http.post.assert_not_called()
    monkeypatch.setenv("GEMINI_PERSONALIZE", "1")

    # 3) Per-user daily quota=1 -> 1st notice uses Gemini, 2nd falls back to rules
    monkeypatch.setenv("DECISION_USER_DAILY_LIMIT", "1")
    monkeypatch.setenv("GEMINI_DECISION_DAILY_LIMIT", "10")
    monkeypatch.setenv("GEMINI_MONTHLY_USD", "10")
    http.post.return_value = fake_resp(
        200,
        {
            "answers": {
                "notify0": {"noul": 0.9},
                "reason0": {"choice": "interest"},
                "notify1": {"noul": True},  # invalid bool -> ignored, chat 2 falls back to rules!
                "reason1": {"choice": "interest"},
            }
        },
    )
    v1 = asyncio.run(judge_notice(db, http, n1, f))
    assert len(v1) == 1 and http.post.call_count == 1
    # 2nd notice exceeds per-user quota=1 -> 0 HTTP calls -> falls back cleanly to rules
    v2 = asyncio.run(judge_notice(db, http, n2, f))
    assert v2 == {} and http.post.call_count == 1
    assert publish(db, n2, f, verdicts=v2) == 2

    # 4) Global decision daily limit=0 -> reserve denies, 0 HTTP calls
    monkeypatch.setenv("DECISION_USER_DAILY_LIMIT", "10")
    monkeypatch.setenv("GEMINI_DECISION_DAILY_LIMIT", "0")
    assert not reserve(db, "dec:x:y", 500, kind="decision")
    n3 = Notice("234:3", "장학 모집 3", "장학공지", "2026-12-20", "https://www.konkuk.ac.kr/3")
    assert asyncio.run(judge_notice(db, http, n3, f)) == {}
    assert http.post.call_count == 1

    # 5) Burst guard full -> stops calling without sleeping
    monkeypatch.setenv("GEMINI_DECISION_DAILY_LIMIT", "10")
    for _ in range(select._BURST_MAX_CALLS):
        select._burst_allow(10)
    assert not select._burst_allow(10)
    assert asyncio.run(judge_notice(db, http, n3, f)) == {}
    assert http.post.call_count == 1

    # 6) HTTP 503 / Timeout -> falls back gracefully
    select._burst_log.clear()
    http.post.side_effect = TimeoutError
    assert asyncio.run(judge_notice(db, http, n3, f)) == {}
    assert publish(db, n3, f, verdicts={}) == 2


# ---------------------------------------------------------------------------
# 4. DB Schema Migration Survival Tests (v200 -> v201 & Legacy v5 -> v201)
# ---------------------------------------------------------------------------


V200_DDL = """
CREATE TABLE people(
 chat INTEGER PRIMARY KEY, state TEXT DEFAULT 'active', profile TEXT, draft TEXT,
 start INTEGER, end INTEGER);
CREATE TABLE posts(
 id INTEGER PRIMARY KEY, key TEXT UNIQUE, title TEXT, board TEXT, published TEXT,
 url TEXT, summary TEXT, deadline TEXT, fingerprint TEXT DEFAULT '');
CREATE TABLE mail(
 chat INTEGER, post INTEGER, reason TEXT, due REAL DEFAULT 0, attempts INTEGER DEFAULT 0,
 sent REAL, vote TEXT, payload TEXT, PRIMARY KEY(chat,post));
CREATE INDEX mail_ready ON mail(due) WHERE sent IS NULL;
CREATE TABLE receipts(chat INTEGER, key TEXT, PRIMARY KEY(chat,key));
CREATE TABLE cache(url TEXT PRIMARY KEY, etag TEXT, modified TEXT);
CREATE TABLE reservations(key TEXT PRIMARY KEY, day TEXT, micros INTEGER);
CREATE INDEX usage ON reservations(day);
CREATE TABLE cursor_state(id INTEGER PRIMARY KEY, offset INTEGER);
INSERT INTO cursor_state VALUES(1, 77);
PRAGMA user_version=200;
"""


def test_migration_v200_to_v201_preserves_all_users_posts_mail_and_receipts(tmp_path):
    path = tmp_path / "prod_v200.sqlite3"
    raw = sqlite3.connect(path)
    raw.executescript(V200_DDL)
    p1 = json.dumps({"major": "컴퓨터공학부", "year": "3학년", "status": "재학", "interests": ["장학"], "bio": ""})
    p2 = json.dumps({"major": "경영학과", "year": "2학년", "status": "휴학", "interests": ["인턴"], "bio": ""})
    raw.execute("insert into people values(10,'active',?,null,23,7)", (p1,))
    raw.execute("insert into people values(11,'paused',?,'{\"major\":\"경영학과\"}',22,8)", (p2,))
    raw.execute("insert into people values(12,'blocked',null,null,null,null)")
    raw.executemany(
        "insert into posts(id,key,title,board,published,url,summary,deadline,fingerprint) values(?,?,?,?,?,?,?,?,?)",
        [
            (
                1,
                "234:10",
                "기존 장학 공지",
                "장학공지",
                "2026-12-10",
                "https://www.konkuk.ac.kr/10",
                "요약10",
                "12월 20일",
                "fp10",
            ),
            (
                2,
                "234:11",
                "기존 인턴 공지",
                "취창업공지",
                "2026-12-12",
                "https://www.konkuk.ac.kr/11",
                "요약11",
                "",
                "fp11",
            ),
        ],
    )
    raw.execute("insert into mail values(10,1,'관심 장학',0,1,1700000000.0,'up',null)")
    raw.execute("insert into mail values(10,2,'관심 인턴',0,0,null,null,null)")
    raw.execute("insert into receipts values(10,'234:10'),(11,'234:99')")
    raw.execute("insert into cache values('https://www.konkuk.ac.kr/rss','e1','m1')")
    raw.execute("insert into reservations values('234:10','2026-12-10',5000)")
    raw.commit()
    raw.close()

    # Connect triggers atomic in-place migration v200 -> v201
    db = connect(str(path))
    assert db.execute("pragma user_version").fetchone()[0] == SCHEMA_VERSION
    assert db.execute("pragma integrity_check").fetchone()[0] == "ok"
    assert not db.execute("pragma foreign_key_check").fetchall()

    # Every user, profile, quiet hours, draft, and default digest columns preserved
    u10 = db.execute("select * from people where chat=10").fetchone()
    assert (u10["state"], u10["start"], u10["end"]) == ("active", 23, 7)
    assert (u10["mode"], u10["digest_hour"], u10["digest_day"]) == ("immediate", 21, 0)
    assert db.execute("select draft from people where chat=11").fetchone()[0] == '{"major":"경영학과"}'
    assert db.execute("select state from people where chat=12").fetchone()[0] == "blocked"

    # Existing sent/unsent mail, votes, receipts, cache, reservations, cursor_state preserved
    assert db.execute("select vote, sent from mail where chat=10 and post=1").fetchone()[:] == ("up", 1700000000.0)
    assert db.execute("select sent from mail where chat=10 and post=2").fetchone()[0] is None
    assert db.execute("select count(*) from receipts").fetchone()[0] == 2
    assert db.execute("select etag from cache").fetchone()[0] == "e1"
    assert db.execute("select micros from reservations").fetchone()[0] == 5000
    assert db.execute("select offset from cursor_state").fetchone()[0] == 77

    # Pre-migration posts are immediately searchable via /search
    res = handle(db, msg("/search 장학", uid=10))
    assert res is not None and "기존 장학 공지" in res[1]["text"]

    # Already-receipted post is never duplicated on publish; unsent mail is still deliverable
    dup_n = Notice("234:10", "기존 장학 공지", "장학공지", "2026-12-10", "https://www.konkuk.ac.kr/10")
    assert publish(db, dup_n, Facts("요약")) == 0
    api = AsyncMock()
    t_day = datetime(2026, 12, 20, 12, 0, tzinfo=KST).timestamp()
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(service.time, "time", lambda: t_day)
        assert asyncio.run(service.drain(db, api))
    assert "기존 인턴 공지" in api.call.call_args.kwargs["text"]
    db.close()

    # Re-opening migrated v201 DB is idempotent
    db2 = connect(str(path))
    assert db2.execute("pragma user_version").fetchone()[0] == SCHEMA_VERSION
    assert db2.execute("select count(*) from people").fetchone()[0] == 3
    # /stop removes user_quota & search_state & all user records cleanly
    with db2:
        db2.execute("insert into user_quota values(10,'2026-12-20',3)")
    assert "삭제" in (handle(db2, msg("/stop", uid=10)) or (0, {}))[1]["text"]
    assert db2.execute("select count(*) from user_quota where chat=10").fetchone()[0] == 0
    assert db2.execute("select count(*) from people where chat=10").fetchone()[0] == 0
    db2.close()


def test_migration_legacy_v5_digest_columns_and_v200_target_upgrade(tmp_path):
    # Legacy v5 DB with PR #49's delivery_mode & digest_hour columns
    src = tmp_path / "legacy_v5.sqlite3"
    dst = tmp_path / "out_v201.sqlite3"
    old = sqlite3.connect(src)
    old.executescript("""
        PRAGMA user_version=5;
        CREATE TABLE users (
          chat_id INTEGER PRIMARY KEY, status TEXT NOT NULL,
          profile_text TEXT NOT NULL, profile TEXT NOT NULL, boards TEXT NOT NULL, keywords TEXT NOT NULL,
          quiet_start INTEGER, quiet_end INTEGER, delivery_mode TEXT DEFAULT 'immediate', digest_hour INTEGER);
        CREATE TABLE deliveries (
          id INTEGER PRIMARY KEY, chat_id INTEGER NOT NULL,
          notice TEXT NOT NULL, kind TEXT NOT NULL, board INTEGER, status TEXT NOT NULL, sent_at REAL);
        CREATE TABLE checkpoint (key TEXT PRIMARY KEY, value TEXT NOT NULL);
        INSERT INTO users VALUES(1,'active','소개','{}','[234]','["장학"]',22,8,'digest',9);
        INSERT INTO users VALUES(2,'active','소개','{}','[234]','["인턴"]',null,null,'immediate',null);
        INSERT INTO deliveries VALUES(1,1,'234:10:abc','notice:0',234,'sent',1000.0);
        INSERT INTO checkpoint VALUES('offset','55');
    """)
    old.commit()
    old.close()

    assert migrate(src, dst) == (2, 1)
    assert migrate(src, dst) == (2, 1)  # idempotent re-run on v201 target

    db = connect(str(dst))
    assert db.execute("pragma user_version").fetchone()[0] == SCHEMA_VERSION
    assert db.execute("select mode, digest_hour from people where chat=1").fetchone()[:] == ("daily", 9)
    assert db.execute("select mode, digest_hour from people where chat=2").fetchone()[:] == ("immediate", 21)
    assert db.execute("select count(*) from receipts").fetchone()[0] == 1
    db.close()

    # Re-importing legacy into an existing v200 target upgrades it cleanly to v201
    v200_target = tmp_path / "existing_v200.sqlite3"
    tconn = sqlite3.connect(v200_target)
    tconn.executescript(V200_DDL)
    tconn.execute("insert into people values(99,'active','{}',null,null,null)")
    tconn.commit()
    tconn.close()
    assert migrate(src, v200_target) == (3, 1)
    tdb = connect(str(v200_target))
    assert tdb.execute("pragma user_version").fetchone()[0] == SCHEMA_VERSION
    assert {r[0] for r in tdb.execute("select chat from people")} == {1, 2, 99}
    tdb.close()
