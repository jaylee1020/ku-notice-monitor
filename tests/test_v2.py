import asyncio
import json
import sqlite3
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest

from ku_notice_monitor import crawl
from ku_notice_monitor.__main__ import Failure, Telegram, drain, poll
from ku_notice_monitor.dialog import handle
from ku_notice_monitor.select import Facts, Notice, analyze, local_facts, match, publish
from ku_notice_monitor.store import connect, migrate

fixtures = Path("tests/fixtures/boards")
boards = {b["id"]: b for b in crawl.catalog()}
notice = Notice(
    "234:10", "장학 모집", "학사공지", "2026-01-01", "https://www.konkuk.ac.kr/", "대상: 2학년 재학생\n마감: 3월 1일"
)
facts = Facts("모집", "3월 1일")
profile = dict(major="수학과", year="2학년", status="재학", interests=["장학"], bio="")


@pytest.fixture
def db():
    conn = connect(":memory:")
    yield conn
    conn.close()


def test_migration(tmp_path):
    source = tmp_path / "old"
    target = tmp_path / "new"
    old = sqlite3.connect(source)
    old.executescript("""pragma user_version=4;
 create table users(chat_id,status,profile_text,profile,boards,keywords,quiet_start,quiet_end);
 create table checkpoint(key,value);
 insert into checkpoint values('offset','17');
 create table deliveries(chat_id,notice,status);
 insert into deliveries values(1,'234:10:hash','sent'),(2,'234:10:hash','pending');
 create index ready on deliveries(status);""")
    for i, state in enumerate(["active", "active", "paused", "blocked"], 1):
        old.execute(
            "insert into users values(?,?,?,?,?,?,22,8)",
            (
                i,
                state,
                "bio",
                json.dumps(dict(facts=[dict(key="major", certainty="explicit", value="수학과")])),
                "[234]",
                json.dumps(["장학"]),
            ),
        )
    old.commit()
    old.close()
    before = source.read_bytes()
    with pytest.raises(ValueError):
        connect(str(source))
    assert migrate(source, target) == (4, 1)
    # Idempotent re-run on the same v2 target produces identical counts and no duplicates.
    assert migrate(source, target) == (4, 1)
    assert source.read_bytes() == before
    non_v2 = tmp_path / "non_v2"
    non_v2.write_text("not a db")
    with pytest.raises(ValueError):
        migrate(source, non_v2)
    with pytest.raises(ValueError):
        migrate(source, source)
    new = connect(str(target))
    assert new.execute("select offset from cursor_state").fetchone()[0] == 17
    assert new.execute("select count(*) from deliveries").fetchone()[0] == 2
    assert new.execute("select count(*) from people where start=22").fetchone()[0] == 4
    assert publish(new, notice, facts) == 1
    assert new.execute("select chat from mail").fetchone()[0] == 2
    new.close()
    with pytest.raises(ValueError):
        migrate(target, tmp_path / "bad")
    assert not (tmp_path / "bad").exists()


def test_migration_realistic_v1_and_v5_fixtures(tmp_path):
    # --- Realistic v1 fixture (no quiet_start/quiet_end, full legacy tables) ---
    v1_src = tmp_path / "v1_service.sqlite3"
    v1_dst = tmp_path / "v1_out.sqlite3"
    conn = sqlite3.connect(v1_src)
    conn.executescript("""
        PRAGMA user_version=1;
        CREATE TABLE users (
          chat_id INTEGER PRIMARY KEY, status TEXT NOT NULL,
          profile_text TEXT NOT NULL, profile TEXT NOT NULL, boards TEXT NOT NULL, keywords TEXT NOT NULL,
          awaiting_profile INTEGER NOT NULL, followups TEXT NOT NULL, consent_at REAL NOT NULL,
          last_batch REAL NOT NULL, created_at REAL NOT NULL, updated_at REAL NOT NULL,
          next_send REAL NOT NULL DEFAULT 0);
        CREATE TABLE notices (
          version TEXT PRIMARY KEY, board INTEGER NOT NULL, url TEXT, title TEXT, hash TEXT, analysis TEXT NOT NULL);
        CREATE TABLE deliveries (
          id INTEGER PRIMARY KEY, chat_id INTEGER NOT NULL,
          notice TEXT NOT NULL, kind TEXT NOT NULL, board INTEGER,
          status TEXT NOT NULL DEFAULT 'pending', sent_at REAL, UNIQUE(chat_id, notice, kind));
        CREATE TABLE outbox (
          delivery_id INTEGER PRIMARY KEY, payload TEXT NOT NULL,
          due REAL NOT NULL, attempts INTEGER NOT NULL DEFAULT 0);
        CREATE TABLE checkpoint (key TEXT PRIMARY KEY, value TEXT NOT NULL);
    """)
    v1_users = [
        (
            101,
            "active",
            "컴공 3학년 장학금 관심",
            json.dumps(
                {
                    "schema_version": 1,
                    "summary": "컴공 3학년",
                    "facts": [
                        {"key": "major", "value": "컴퓨터공학부", "certainty": "explicit", "source_quote": "컴공"},
                        {"key": "academic_year", "value": "3", "certainty": "explicit", "source_quote": "3학년"},
                        {
                            "key": "enrollment_status",
                            "value": "재학생",
                            "certainty": "explicit",
                            "source_quote": "재학",
                        },
                    ],
                    "preferences": [
                        {"kind": "priority", "statement": "장학", "source_quote": "장학금"},
                        {"kind": "exclude", "statement": "봉사", "source_quote": "봉사 제외"},
                    ],
                },
                ensure_ascii=False,
            ),
            json.dumps([234, 775]),
            json.dumps(["인턴"]),
        ),
        (
            102,
            "paused",
            "",
            json.dumps({"schema_version": 1, "summary": "프로필 없음", "facts": [], "preferences": []}),
            json.dumps([234, 235]),
            json.dumps([]),
        ),
    ]
    for cid, st, ptext, prof, bds, kws in v1_users:
        conn.execute(
            "INSERT INTO users VALUES(?,?,?,?,?,?,0,'{}',100,100,100,100,0)",
            (cid, st, ptext, prof, bds, kws),
        )
    conn.execute(
        "INSERT INTO notices VALUES("
        "'234:100:abc', 234, 'https://www.konkuk.ac.kr/bbs/konkuk/234/100/artclView.do', '기존공지', 'abc', '{}')"
    )
    v1_sent = [
        (1, 101, "234:100:abc", "notice:0", 234, "sent", 1000.0),
        (2, 101, "digest:234:2026-12-01", "digest:0", 234, "sent", 1001.0),
        (3, 101, "digest:234:2026-12-02", "digest:0", 234, "sent", 1002.0),
        (4, 102, "235:200:def", "notice:0", 235, "sent", 1003.0),
    ]
    for row in v1_sent:
        conn.execute("INSERT INTO deliveries VALUES(?,?,?,?,?,?,?)", row)
    # Pending notice in outbox (must be carried over) and pending reply (must NOT be carried over).
    conn.execute("INSERT INTO deliveries VALUES(5, 101, '234:101:xyz', 'notice:0', 234, 'pending', NULL)")
    conn.execute(
        "INSERT INTO outbox VALUES(5, ?, 0, 1)",
        (json.dumps({"text": "대기중 알림", "parse_mode": "HTML"}, ensure_ascii=False),),
    )
    conn.execute("INSERT INTO deliveries VALUES(6, 101, 'update:99', 'reply', NULL, 'pending', NULL)")
    conn.execute("INSERT INTO outbox VALUES(6, ?, 0, 0)", (json.dumps({"text": "답장"}),))
    conn.execute("INSERT INTO checkpoint VALUES('offset', '42')")
    conn.execute("INSERT INTO checkpoint VALUES('crawl', ?)", (json.dumps({"seen_ids": {"234:100": "2026-12-01"}}),))
    conn.execute(
        "INSERT INTO checkpoint VALUES('feed_state', ?)",
        (json.dumps({"https://www.konkuk.ac.kr/bbs/konkuk/234/rssList.do": {"etag": "e1", "last_modified": "m1"}}),),
    )
    conn.commit()
    conn.close()

    v1_before = v1_src.read_bytes()
    assert migrate(v1_src, v1_dst) == (2, 4)
    assert v1_src.read_bytes() == v1_before

    db1 = connect(str(v1_dst))
    assert db1.execute("select offset from cursor_state").fetchone()[0] == 42
    # Every user survived with normalized fields, college derived, excludes preserved.
    u101 = db1.execute("select * from people where chat=101").fetchone()
    p101 = json.loads(u101["profile"])
    assert p101["major"] == "컴퓨터공학부"
    assert p101["college"] == "공과대학"
    assert p101["year"] == "3학년"
    assert p101["status"] == "재학"
    assert p101["interests"] == ["인턴", "장학"]
    assert p101["excludes"] == ["봉사"]
    assert u101["start"] is None and u101["end"] is None
    assert db1.execute("select state from people where chat=102").fetchone()[0] == "paused"
    # Every sent row survived in both deliveries and receipts.
    assert db1.execute("select count(*) from deliveries where status='sent'").fetchone()[0] == 4
    receipts = {(r["chat"], r["key"]) for r in db1.execute("select chat,key from receipts")}
    assert receipts == {
        (101, "234:100"),
        (101, "digest:234:2026-12-01"),
        (101, "digest:234:2026-12-02"),
        (102, "235:200"),
    }
    # Baseline post & feed cache seeded so cutover notices are not dropped.
    assert db1.execute("select 1 from posts where key='234:100'").fetchone() is not None
    assert db1.execute("select etag from cache where url like '%/234/rssList.do'").fetchone()[0] == "e1"
    # Pending non-reply outbox item carried over and deliverable by drain().
    assert db1.execute("select count(*) from mail where sent is null").fetchone()[0] == 1
    api = AsyncMock()
    assert asyncio.run(drain(db1, api))
    assert api.call.call_args.kwargs["text"] == "대기중 알림"
    assert not asyncio.run(drain(db1, api))
    db1.close()

    # Idempotent re-run AFTER drain does not re-queue sent legacy mail or lose anything.
    assert migrate(v1_src, v1_dst) == (2, 4)
    db1 = connect(str(v1_dst))
    assert db1.execute("select count(*) from mail where sent is null").fetchone()[0] == 0
    assert db1.execute("select count(*) from mail where sent is not null").fetchone()[0] == 1
    db1.close()

    # --- Realistic v5 WAL fixture (quiet hours, double major, blocked/paused/active, extra v5 column) ---
    v5_src = tmp_path / "v5_service.sqlite3"
    v5_dst = tmp_path / "v5_out.sqlite3"
    c5 = sqlite3.connect(v5_src)
    c5.execute("PRAGMA journal_mode=WAL")
    c5.executescript("""
        PRAGMA user_version=5;
        CREATE TABLE users (
          chat_id INTEGER PRIMARY KEY, status TEXT NOT NULL,
          profile_text TEXT NOT NULL, profile TEXT NOT NULL, boards TEXT NOT NULL, keywords TEXT NOT NULL,
          awaiting_profile INTEGER NOT NULL, followups TEXT NOT NULL, consent_at REAL NOT NULL,
          last_batch REAL NOT NULL, created_at REAL NOT NULL, updated_at REAL NOT NULL,
          next_send REAL NOT NULL DEFAULT 0, quiet_start INTEGER, quiet_end INTEGER, v5_flag INTEGER DEFAULT 0);
        CREATE TABLE deliveries (
          id INTEGER PRIMARY KEY, chat_id INTEGER NOT NULL,
          notice TEXT NOT NULL, kind TEXT NOT NULL, board INTEGER,
          status TEXT NOT NULL DEFAULT 'pending', sent_at REAL, UNIQUE(chat_id, notice, kind));
        CREATE TABLE checkpoint (key TEXT PRIMARY KEY, value TEXT NOT NULL);
    """)
    double_major_profile = json.dumps(
        {
            "schema_version": 1,
            "summary": "복수전공",
            "facts": [
                {"key": "major", "value": "수학과", "certainty": "explicit", "source_quote": "수학과"},
                {"key": "major", "value": "컴퓨터공학부", "certainty": "explicit", "source_quote": "컴공"},
                {"key": "enrollment_status", "value": "졸업예정자", "certainty": "explicit", "source_quote": "졸예"},
            ],
            "preferences": [],
        },
        ensure_ascii=False,
    )
    for cid, st, qs, qe in [(201, "active", 23, 7), (202, "blocked", None, None), (203, "paused", 22, 8)]:
        c5.execute(
            "INSERT INTO users VALUES(?,?,?,?,?,?,0,'{}',1,1,1,1,0,?,?,1)",
            (cid, st, "복수전공", double_major_profile, "[234,727,775]", '["장학"]', qs, qe),
        )
    for did, cid, nkey in [(1, 201, "727:10:h1"), (2, 201, "775:20:h2"), (3, 202, "234:30:h3")]:
        c5.execute("INSERT INTO deliveries VALUES(?,?,?,'notice:0',234,'sent',999.0)", (did, cid, nkey))
    c5.execute("INSERT INTO checkpoint VALUES('offset', '128')")
    c5.commit()
    # Keep c5 open in WAL mode while migrating to verify uncheckpointed WAL snapshot safety.
    assert migrate(v5_src, v5_dst) == (3, 3)
    assert migrate(v5_src, v5_dst) == (3, 3)
    c5.close()

    db5 = connect(str(v5_dst))
    assert db5.execute("select offset from cursor_state").fetchone()[0] == 128
    assert db5.execute("select count(*) from people").fetchone()[0] == 3
    p201 = json.loads(db5.execute("select profile from people where chat=201").fetchone()[0])
    assert p201["major"] == "수학과, 컴퓨터공학부"
    assert p201["status"] == "졸업예정"
    assert db5.execute("select start,end from people where chat=201").fetchone()[:] == (23, 7)
    assert db5.execute("select count(*) from receipts").fetchone()[0] == 3
    assert db5.execute("select count(*) from deliveries where status='sent'").fetchone()[0] == 3
    db5.close()


@pytest.mark.parametrize(
    "board,file",
    [
        (234, "k2web_rss.xml"),
        (407, "k2web_list_ee.html"),
        (437, "k2web_list_kbs.html"),
        (51095, "itsp_list_startup.html"),
    ],
)
def test_boards(board, file):
    assert len(boards) == 44
    items = crawl.parse(boards[board], (fixtures / file).read_bytes())
    assert len(items) >= 2 and len(set(n.key for n in items)) == len(items)
    assert all("layout=" not in n.url and n.url.startswith("https://") for n in items)
    assert crawl.parse(boards[407], (fixtures / "k2web_list_empty.html").read_bytes()) == []
    with pytest.raises(ValueError):
        crawl.parse(boards[407], b"<html/>")


def test_match():
    assert match(profile, notice, facts)
    for changes in [dict(status="휴학"), dict(year="1"), dict(interests=[]), dict(boards=[1])]:
        assert not match(profile | changes, notice, facts)
    assert match(profile | dict(bio="장학", interests=[]), notice, facts)
    assert not match(profile, notice, Facts("", audience="화학과"))
    assert not match(profile, Notice("1:2", "장학", "화학과", "", "", college="이과대학"), facts)
    assert match(profile, Notice("1:2", "모집", "수학과", "", "", college="이과대학"), facts)


def message(text, button=False, uid=1):
    chat = dict(type="private", id=uid)
    msg = dict(chat=chat, text=text)
    return dict(callback_query={"from": chat, "message": msg, "data": text, "id": "a"}) if button else dict(message=msg)


def test_dialog(db):
    def talk(text, b=False):
        return handle(db, message(text, b))[1]["text"]

    assert handle(db, {"message": {"chat": {"type": "group"}}}) is None
    assert "안녕" in talk("/start")
    assert "학과" in talk("edit", True)
    assert "학년" in talk("수학과")
    assert "이전" in talk("major:미정", True)
    assert "학적" in talk("year:2학년", True)
    assert "관심" in talk("재학")
    assert "한 줄" in talk("장학, 인턴")
    assert "저장" in talk("교환학생")
    assert "수학과" in talk("/profile")
    assert "예시" in talk("/preview")
    assert "/start" in talk("/help")
    assert "일시정지" in talk("pause", True)
    assert "22시" in talk("night", True)
    assert "꺼짐" in talk("off", True)
    assert "수신 중" in talk("resume", True)
    assert publish(db, notice, facts) == 1
    api = AsyncMock()
    assert asyncio.run(drain(db, api))
    assert not asyncio.run(drain(db, api))
    assert "왜 나에게" in api.call.call_args.kwargs["text"]
    assert "기록" in talk("up:1", True)
    handle(db, message("down:1", True, 2))
    assert db.execute("select vote from mail").fetchone()[0] == "up"


def response(status=200, data=None):
    r = MagicMock(status=status, headers={"ETag": "v1"})
    r.json = AsyncMock(return_value=data)
    r.__aenter__.return_value = r
    r.content.iter_chunked.return_value.__aiter__.return_value = [b"User-agent: *\nDisallow: /secret"]
    return r


def test_ai(db, monkeypatch):
    http = MagicMock()
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    assert "3월" in asyncio.run(analyze(db, http, notice)).deadline
    monkeypatch.setenv("GEMINI_API_KEY", "dummy")
    monkeypatch.setenv("GEMINI_DAILY_LIMIT", "1")
    monkeypatch.setenv("GEMINI_MONTHLY_USD", "0")
    asyncio.run(analyze(db, http, notice))
    http.post.assert_not_called()
    monkeypatch.setenv("GEMINI_MONTHLY_USD", "1")
    part = dict(text=json.dumps(dict(summary="요약", topic="장학", deadline="가짜", audience="재학")))
    http.post.return_value = response(data=dict(candidates=[dict(content=dict(parts=[part]))]))
    result = asyncio.run(analyze(db, http, notice))
    assert result.summary == "요약" and result.deadline != "가짜"
    for key in ("234:10", "234:11"):
        asyncio.run(analyze(db, http, Notice(key, "", "", "", "")))
    assert http.post.call_count == 1
    monkeypatch.setenv("GEMINI_DAILY_LIMIT", "5")
    http.post.return_value = response(429)
    assert asyncio.run(analyze(db, http, Notice("1:3", "제목", "", "", ""))).summary == ""


def test_reader():
    http = MagicMock()
    reader = crawl.Reader(http)
    url = "https://www.konkuk.ac.kr/"
    http.get.side_effect = [response(), response(304), response(503)]
    with pytest.raises(PermissionError):
        asyncio.run(reader.fetch(url + "secret", {}))
    with pytest.raises(ValueError):
        asyncio.run(reader.fetch("https://example.org/", {}))
    reader.next.clear()
    assert asyncio.run(reader.fetch(url, {}))[0] is None
    reader.next.clear()
    with pytest.raises(OSError):
        asyncio.run(reader.fetch(url, {}))
    assert reader.failures["www.konkuk.ac.kr"] == 1


def test_collect(db, monkeypatch):
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    reader = AsyncMock(body_waits={}, unread_pages={}, full_reads={}, wasted_probes={})
    data = (fixtures / "itsp_list_startup.html").read_bytes()
    detail = (fixtures / "itsp_detail_startup.html").read_bytes()
    reader.fetch.side_effect = [
        (data, "one", "date"),
        (data.replace(b"332275", b"332276").replace(b"2024-12-17", b"2026-03-25"), "two", ""),
        (detail, "", ""),
        (None, "", ""),
    ]
    for _ in range(3):
        asyncio.run(crawl.collect(db, reader, boards[51095]))
    assert reader.fetch.call_args_list[1].args[1] == {"If-None-Match": "one", "If-Modified-Since": "date"}
    assert "4월" in db.execute("select deadline from posts where key='51095:332276'").fetchone()[0]


def test_delivery(db, monkeypatch):
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "dummy")
    http = MagicMock()
    api = Telegram(http)
    http.post.side_effect = [
        response(data=dict(ok=True, result=[dict(update_id=9, **message("/help"))])),
        response(data=dict(ok=True, result=True)),
    ]
    asyncio.run(poll(db, api))
    assert db.execute("select offset from cursor_state").fetchone()[0] == 10
    db.execute("update people set profile=?", (json.dumps(profile),))
    publish(db, notice, facts)
    api = AsyncMock()
    for code in (429, 403):
        api.call.side_effect = Failure(code, 30)
        db.execute("update mail set due=0")
        asyncio.run(drain(db, api))
        assert db.execute("select due from mail").fetchone()[0] > 0
    assert db.execute("select state from people").fetchone()[0] == "blocked"


def test_quiet(db, monkeypatch):
    from datetime import datetime
    from zoneinfo import ZoneInfo

    from ku_notice_monitor import __main__ as service

    handle(db, message("/settings 23-7"))
    db.execute("update people set profile=?", (json.dumps(profile),))
    publish(db, notice, facts)
    api = AsyncMock()
    for hour in (23, 0, 6, 7):
        instant = datetime(2026, 12, 1, hour, tzinfo=ZoneInfo("Asia/Seoul")).timestamp()
        monkeypatch.setattr(service.time, "time", lambda t=instant: t)
        assert asyncio.run(drain(db, api)) == (hour == 7)
    assert api.call.call_count == 1


def test_reservation_restart(tmp_path, monkeypatch):
    from ku_notice_monitor.select import reserve

    path = str(tmp_path / "db")
    monkeypatch.setenv("GEMINI_DAILY_LIMIT", "10")
    monkeypatch.setenv("GEMINI_MONTHLY_USD", "0.009")
    db = connect(path)
    assert reserve(db, "first", 100)
    db.close()
    db = connect(path)
    assert not reserve(db, "first", 100)
    assert reserve(db, "second", 100)
    assert not reserve(db, "third", 100)
    db.close()


@pytest.mark.parametrize(
    "target,allowed",
    [
        ("3학년 이상", False),
        ("3학년 이상, 재학생", False),
        ("2학년 이상 4학년 이하", True),
        ("3학년 이상 4학년 이하", False),
        ("1~3학년", True),
        ("3~4학년", False),
        ("2, 3학년", True),
        ("3·4학년", False),
        ("1학년 제외", True),
        ("2학년 제외", False),
        ("전학년", True),
        ("재학생 제외", False),
        ("휴학생 제외", True),
        ("재학생 (휴학생 제외)", True),
        ("화학과 제외", True),
        ("수학과 제외", False),
        ("대학원생 석사 과정", False),
    ],
)
def test_target(target, allowed):
    assert bool(match(profile, notice, Facts("", audience=target))) == allowed


def test_complex_eligibility_and_bio_stopwords():
    # Status exclusion + positive status together must exclude 졸업예정 when only 재학생 is eligible.
    grad_soon = profile | dict(status="졸업예정")
    assert not match(grad_soon, notice, Facts("", audience="재학생 (휴학생 제외)"))
    assert not match(grad_soon, notice, Facts("", audience="휴학, 졸업예정자 제외"))
    # Substring collision: 화학과 must not match 생화학과.
    chem = profile | dict(major="화학과")
    assert not match(chem, Notice("1:9", "모집", "생화학과", "", "", college="생명과학대학"), facts)
    # Double major matches either department.
    dbl = profile | dict(major="수학과, 컴퓨터공학부")
    assert match(dbl, Notice("775:1", "특강", "컴퓨터공학부", "", "", college="공과대학"), facts)
    # Exclude preference blocks matching notice.
    assert not match(profile | dict(excludes=["장학"]), notice, facts)
    # Generic Korean bio stopwords must not trigger unrelated notices.
    generic_bio = dict(
        major="",
        year="",
        status="",
        interests=[],
        bio="안녕하세요 건국대 학생입니다 공지 안내 받고 싶어요",
    )
    unrelated = Notice("240:99", "건국대학교 캠퍼스 주차장 공사 안내", "일반공지", "", "", "학생 여러분께 공지합니다")
    assert not match(generic_bio, unrelated, Facts("공사 안내"))
    # "2026학년도" must NOT be misparsed as "6학년".
    ay_notice = Notice("234:55", "2026학년도 1학기 장학금 신청 안내", "장학공지", "", "", "장학금 안내")
    assert match(profile, ay_notice, Facts("장학금 안내"))


def test_edited_notice_resend(db, monkeypatch):
    monkeypatch.setattr(crawl, "_FULL_READ_SEC", 0)
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    with db:
        db.execute(
            "insert into people(chat,profile) values(1,?)",
            (json.dumps(profile | dict(interests=["수강신청"])),),
        )
    rss_v1 = (fixtures / "k2web_rss.xml").read_bytes()
    rss_v2 = rss_v1.replace(b"1214900", b"1214999")
    rss_v2_edited = rss_v2.replace(
        "2026학년도 동계 계절학기 본수강신청 안내".encode(),
        "2026학년도 동계 계절학기 본수강신청 일정 연장 안내".encode(),
    )
    reader = AsyncMock(body_waits={}, unread_pages={}, full_reads={}, wasted_probes={})
    reader.fetch.side_effect = [
        (rss_v1, "e1", ""),
        (rss_v2, "e2", ""),
        (rss_v2, "e2b", ""),
        (rss_v2_edited, "e3", ""),
        (rss_v2_edited, "e3b", ""),
        (rss_v2, "rollback", ""),
    ]
    # 1) baseline
    asyncio.run(crawl.collect(db, reader, boards[234]))
    assert db.execute("select count(*) from mail").fetchone()[0] == 0
    # 2) new notice -> queued once
    asyncio.run(crawl.collect(db, reader, boards[234]))
    assert db.execute("select count(*) from mail").fetchone()[0] == 1
    # 3) unchanged -> not duplicated
    asyncio.run(crawl.collect(db, reader, boards[234]))
    assert db.execute("select count(*) from mail").fetchone()[0] == 1
    # 4) edited title -> [수정] revision queued
    asyncio.run(crawl.collect(db, reader, boards[234]))
    titles = [r[0] for r in db.execute("select p.title from mail m join posts p on p.id=m.post order by m.rowid")]
    assert len(titles) == 2 and titles[1].startswith("[수정] ")
    # The same edit is not queued again. A rollback leaves one waiting card, with the restored text.
    asyncio.run(crawl.collect(db, reader, boards[234]))
    assert db.execute("select count(*) from mail").fetchone()[0] == 2
    asyncio.run(crawl.collect(db, reader, boards[234]))
    waiting = db.execute("select p.title from mail m join posts p on p.id=m.post where m.bundled is null").fetchall()
    assert [row[0] for row in waiting] == ["[수정] " + titles[0]]


def test_gemini_caps_and_malformed_env_and_json(db, monkeypatch):
    http = MagicMock()
    # Whitespace-only API key skips HTTP cleanly.
    monkeypatch.setenv("GEMINI_API_KEY", "   ")
    assert asyncio.run(analyze(db, http, notice)).summary
    http.post.assert_not_called()

    # Invalid budget env fails closed without crashing (e.g. Decimal InvalidOperation).
    monkeypatch.setenv("GEMINI_API_KEY", "dummy")
    monkeypatch.setenv("GEMINI_DAILY_LIMIT", "not-an-int")
    monkeypatch.setenv("GEMINI_MONTHLY_USD", "not-a-decimal")
    assert asyncio.run(analyze(db, http, notice)).summary
    http.post.assert_not_called()

    # Empty env falls back to defaults and partial null JSON preserves valid summary + normalized grounding.
    monkeypatch.setenv("GEMINI_DAILY_LIMIT", "")
    monkeypatch.setenv("GEMINI_MONTHLY_USD", "")
    part = dict(text=json.dumps({"summary": "핵심 요약", "deadline": "3월  1일", "topic": None}))
    http.post.return_value = response(data=dict(candidates=[dict(content=dict(parts=[part]))]))
    res = asyncio.run(analyze(db, http, notice))
    assert res.summary == "핵심 요약"
    assert res.deadline == "3월 1일(일)"
    assert res.topic == "" and res.audience == ""


def test_dialog_and_delivery_edge_cases(db, monkeypatch):
    monkeypatch.setattr(asyncio, "sleep", AsyncMock())
    from ku_notice_monitor.dialog import card

    # Empty or non-HTTPS URL must not emit an invalid callback_data button.
    c_empty = card(1, "제목", "일반공지", "2026-12-01", "", "요약", "", "이유")
    btns = [b for row in c_empty["reply_markup"]["inline_keyboard"] for b in row]
    assert all("url" not in b and b["callback_data"] for b in btns)

    # Blocked user reactivates on /start, and @botname suffix is stripped.
    with db:
        db.execute(
            "insert into people(chat,state,profile) values(10,'blocked',?)",
            (json.dumps(dict(major="", year="", status="", interests=[], bio="", boards=[234, 235])),),
        )
    res = handle(db, message("/start@ku_notice_bot", uid=10))
    assert res is not None
    assert "구독 게시판 2개" in res[1]["text"]
    assert "·  ·" not in res[1]["text"]
    assert db.execute("select state from people where chat=10").fetchone()[0] == "active"

    # Telegram.call handles parameters=None cleanly without AttributeError.
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "dummy")
    http = MagicMock()
    api = Telegram(http)
    http.post.return_value = response(data={"ok": False, "error_code": 429, "parameters": None})
    with pytest.raises(Failure) as exc:
        asyncio.run(api.call("sendMessage", chat_id=10, text="hi"))
    assert exc.value.code == 429 and exc.value.retry == 0

    # poll() marks 403 chat blocked and still processes subsequent updates in the same batch.
    api_mock = AsyncMock()
    api_mock.call.side_effect = [
        [dict(update_id=1, **message("/help", uid=20)), dict(update_id=2, **message("/help", uid=21))],
        Failure(403),
        True,
    ]
    asyncio.run(poll(db, api_mock))
    assert db.execute("select offset from cursor_state").fetchone()[0] == 3
    assert db.execute("select state from people where chat=20").fetchone()[0] == "blocked"
    assert db.execute("select state from people where chat=21").fetchone()[0] == "active"

    # Partial-NULL quiet hours (start=22, end=None) does not silence user; permanent 400 stops retries.
    with db:
        db.execute("update people set profile=?, start=22, end=null where chat=21", (json.dumps(profile),))
    publish(db, notice, facts)
    api_bad = AsyncMock()
    api_bad.call.side_effect = Failure(400)
    assert asyncio.run(drain(db, api_bad))
    assert db.execute("select attempts from mail where chat=21").fetchone()[0] == 8
    assert not asyncio.run(drain(db, api_bad))

    # Reader treats 403 on /robots.txt as allow-all per RFC 9309.
    http2 = MagicMock()
    reader = crawl.Reader(http2)
    http2.get.side_effect = [response(403), response(200)]
    reader.next.clear()
    data, _, _ = asyncio.run(reader.fetch("https://www.konkuk.ac.kr/bbs/konkuk/234/rssList.do", {}))
    assert data is not None


def test_stale_pinned_notice_and_revision_cap(db, monkeypatch):
    monkeypatch.setattr(crawl, "_FULL_READ_SEC", 0)
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    me = json.dumps(profile | dict(interests=["수강신청"]))
    with db:
        db.execute("insert into people(chat,profile) values(1,?)", (me,))
    rss = (fixtures / "k2web_rss.xml").read_bytes()
    # An old pinned notice we never recorded (published >30 days before the newest item) must not be sent.
    stale = rss.replace(b"1214900", b"1214999").replace(b"2026-12-15 09:00", b"2026-10-01 09:00")
    fresh = rss.replace(b"1214900", b"1214998")
    edits = [
        fresh.replace("본수강신청 안내".encode(), f"본수강신청 안내 {i}차 수정".encode()) for i in range(1, 5)
    ]
    reader = AsyncMock(body_waits={}, unread_pages={}, full_reads={}, wasted_probes={})
    reader.fetch.side_effect = [(rss, "e", ""), (stale, "e", ""), (fresh, "e", ""), *[(e, "e", "") for e in edits]]
    for _ in range(3):
        asyncio.run(crawl.collect(db, reader, boards[234]))
    keys = [r[0] for r in db.execute("select p.key from mail m join posts p on p.id=m.post")]
    assert keys == ["234:1214998"]
    assert db.execute("select 1 from posts where key='234:1214999'").fetchone() is not None
    for _ in edits:
        with db:
            db.execute("update mail set sent=1 where sent is null")
        asyncio.run(crawl.collect(db, reader, boards[234]))
    # Repeated edits produce at most MAX_REVISIONS resends per notice.
    assert db.execute("select count(*) from mail").fetchone()[0] == 1 + crawl.MAX_REVISIONS


def test_poll_skips_poison_update_and_legacy_payloads(db, monkeypatch):
    api = AsyncMock()
    api.call.return_value = [{"update_id": 7, "message": {"chat": {"type": "private", "id": 5}, "text": "/help"}}]
    monkeypatch.setattr("ku_notice_monitor.__main__.handle", MagicMock(side_effect=KeyError("boom")))
    asyncio.run(poll(db, api))
    assert db.execute("select offset from cursor_state").fetchone()[0] == 8
    assert api.call.await_count == 1

    with db:
        db.execute("insert into people(chat,profile) values(9,'{}')")
        db.execute("insert into posts(id,key) values(1,'legacy:delivery:1'),(2,'legacy:delivery:2')")
        db.execute(
            "insert into mail(chat,post,reason,payload) values(9,1,'',?),(9,2,'',?)",
            (json.dumps({"chat_id": 123, "text": "대기"}), json.dumps({"message_id": 4, "text": "수정"})),
        )
    api = AsyncMock()
    while asyncio.run(drain(db, api)):
        with db:
            db.execute("update mail set due=0")
    assert api.call.await_count == 1
    assert api.call.call_args.kwargs == {"chat_id": 9, "text": "대기"}


LEGACY_V4_DDL = """
CREATE TABLE users (
  chat_id INTEGER PRIMARY KEY, status TEXT NOT NULL CHECK(status IN ('active','paused','blocked')),
  profile_text TEXT NOT NULL, profile TEXT NOT NULL, boards TEXT NOT NULL, keywords TEXT NOT NULL,
  awaiting_profile INTEGER NOT NULL, followups TEXT NOT NULL, consent_at REAL NOT NULL,
  last_batch REAL NOT NULL, created_at REAL NOT NULL, updated_at REAL NOT NULL,
  next_send REAL NOT NULL DEFAULT 0);
CREATE TABLE notices (
  version TEXT PRIMARY KEY, board INTEGER NOT NULL, url TEXT, title TEXT, hash TEXT, analysis TEXT NOT NULL);
CREATE TABLE deliveries (
  id INTEGER PRIMARY KEY, chat_id INTEGER NOT NULL REFERENCES users ON DELETE CASCADE,
  notice TEXT NOT NULL, kind TEXT NOT NULL, board INTEGER,
  status TEXT NOT NULL DEFAULT 'pending', sent_at REAL, UNIQUE(chat_id, notice, kind));
CREATE INDEX delivery_state ON deliveries(chat_id,status);
CREATE TABLE outbox (
  delivery_id INTEGER PRIMARY KEY REFERENCES deliveries ON DELETE CASCADE, payload TEXT NOT NULL,
  due REAL NOT NULL, attempts INTEGER NOT NULL DEFAULT 0);
CREATE INDEX ready ON outbox(due, delivery_id);
CREATE TABLE checkpoint (key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE runs (at REAL NOT NULL, counts TEXT NOT NULL);
ALTER TABLE users ADD COLUMN quiet_start INTEGER;
ALTER TABLE users ADD COLUMN quiet_end INTEGER;
CREATE INDEX IF NOT EXISTS users_active_batch ON users(status, consent_at, last_batch);
CREATE INDEX IF NOT EXISTS notices_board ON notices(board);
CREATE INDEX IF NOT EXISTS deliveries_sent_at ON deliveries(status, sent_at);
ALTER TABLE outbox ADD COLUMN original_due REAL;
CREATE TABLE IF NOT EXISTS processed_updates (update_id INTEGER PRIMARY KEY, processed_at REAL NOT NULL);
PRAGMA user_version=4;
"""


def test_migration_production_v4_schema_keeps_every_user_and_sent_row(tmp_path):
    # DDL copied verbatim from legacy storage._migrate_locked (v0 -> v4), the schema production runs.
    src, dst = tmp_path / "service.sqlite3", tmp_path / "v2.sqlite3"
    old = sqlite3.connect(src)
    old.execute("PRAGMA journal_mode=WAL")
    old.executescript(LEGACY_V4_DDL)
    states = ["active", "paused", "blocked"]
    users = range(1000, 1060)
    for i, chat in enumerate(users):
        old.execute(
            "insert into users values(?,?,?,?,?,?,0,'{}',1,1,1,1,0,?,?)",
            (chat, states[i % 3], f"자기소개 {i}", "{}", "[234,235]", '["장학"]', 22 if i % 2 else None, 8),
        )
    sent = set()
    did = 0
    for chat in users:
        for seq in range(5):
            did += 1
            token = f"23{4 + seq % 2}:{chat * 10 + seq}:hash{seq}"
            kind = "notice:0" if seq < 4 else "digest:0"
            old.execute(
                "insert into deliveries values(?,?,?,?,?, 'sent', ?)", (did, chat, token, kind, 234, 1000.0 + did)
            )
            sent.add((chat, ":".join(token.split(":")[:2])))
        # A failed delivery and a cancelled one must not become receipts.
        did += 1
        old.execute("insert into deliveries values(?,?,'234:9:x','notice:0',234,'failed',NULL)", (did, chat))
    old.execute("insert into checkpoint values('offset','991')")
    old.commit()
    old.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    before = src.read_bytes()
    try:
        assert migrate(src, dst) == (60, len(sent))
        assert migrate(src, dst) == (60, len(sent))  # idempotent re-run
    finally:
        old.close()
    assert src.read_bytes() == before
    new = connect(str(dst))
    people = {r["chat"]: r["state"] for r in new.execute("select chat,state from people")}
    assert people == {chat: states[i % 3] for i, chat in enumerate(users)}
    assert {(r["chat"], r["key"]) for r in new.execute("select chat,key from receipts")} == sent
    assert new.execute("select offset from cursor_state").fetchone()[0] == 991
    # A previously sent notice is never re-sent after cutover.
    first = Notice("234:10000", "장학 안내", "학사공지", "2026-12-01", "https://www.konkuk.ac.kr/", "")
    publish(new, first, Facts("요약"))
    assert new.execute("select count(*) from mail where chat=1000").fetchone()[0] == 0
    new.close()


def test_v4_wal_cutover_multipart_and_stop(tmp_path):
    src, dst = tmp_path / "service.db", tmp_path / "cutover.db"
    old = sqlite3.connect(src)
    old.execute("pragma journal_mode=wal")
    old.executescript(LEGACY_V4_DDL)
    old.execute("pragma wal_checkpoint(truncate)")
    before = src.read_bytes()
    with old:
        for chat in (7, 8):
            old.execute(
                """insert into users values(?, 'active','소개','{}','[234]','["장학"]',
                0,'{}',1,1,1,1,0,null,null)""", (chat,)
            )
        old.executescript("""
            insert into deliveries values(1,7,'234:11:a','notice:0',234,'sent',100);
            insert into deliveries values(2,7,'234:11:a','notice:1',234,'sent',101);
            insert into deliveries values(3,7,'234:10:b','notice:0',234,'pending',null);
            insert into deliveries values(4,7,'234:10:b','notice:1',234,'pending',null);
            insert into outbox values(3,'{"text":"A"}',0,1,0),(4,'{"text":"B"}',0,0,0);
            insert into checkpoint values('crawl','{"known_boards":[234]}');
        """)
    assert src.read_bytes() == before
    assert migrate(src, dst) == (2, 1)
    assert src.read_bytes() == before
    new = connect(str(dst))
    for table in ("users", "deliveries", "outbox", "checkpoint"):
        assert [tuple(r) for r in new.execute(f"select * from {table}")] == old.execute(
            f"select * from {table}"
        ).fetchall()
    assert new.execute("pragma integrity_check").fetchone()[0] == "ok"
    assert not new.execute("pragma foreign_key_check").fetchall()
    assert publish(new, notice, facts) == 0
    api = AsyncMock()
    assert asyncio.run(drain(new, api))
    new.close()
    assert migrate(src, dst) == (2, 1)
    new = connect(str(dst))
    new.execute("update mail set due=0")
    assert asyncio.run(drain(new, api))
    assert not asyncio.run(drain(new, api))
    assert [call.kwargs["text"] for call in api.call.await_args_list] == ["A", "B"]
    assert "삭제" in handle(new, message("/stop", uid=7))[1]["text"]
    for table in ("mail", "receipts", "outbox", "deliveries"):
        assert not new.execute(f"select * from {table}").fetchall()
    assert [r[0] for r in new.execute("select chat from people")] == [8]
    assert [r[0] for r in new.execute("select chat_id from users")] == [8]
    new.close()
    with pytest.raises(ValueError, match="탈퇴"):
        migrate(src, dst)
    assert old.execute("select count(*) from users").fetchone()[0] == 2
    old.close()


def test_poll_retries_database_failure(db, monkeypatch):
    api = AsyncMock()
    api.call.return_value = [dict(update_id=9, **message("/stop"))]
    monkeypatch.setattr("ku_notice_monitor.__main__.handle", MagicMock(side_effect=sqlite3.OperationalError("locked")))
    with pytest.raises(sqlite3.OperationalError):
        asyncio.run(poll(db, api))
    assert db.execute("select offset from cursor_state").fetchone()[0] == 0


@pytest.mark.parametrize("budget", ["Infinity", "NaN", "1e9999999", "5"])
def test_budget_overflow_fails_closed(db, monkeypatch, budget):
    monkeypatch.setenv("GEMINI_API_KEY", "dummy")
    monkeypatch.setenv("GEMINI_MONTHLY_USD", budget)
    monkeypatch.setenv("GEMINI_DAILY_LIMIT", "9" * 30 if budget == "5" else "10")
    http = MagicMock()
    assert asyncio.run(analyze(db, http, notice)).summary
    http.post.assert_not_called()


def test_api_timeouts_are_bounded(db, monkeypatch):
    monkeypatch.setattr(asyncio, "sleep", AsyncMock())
    monkeypatch.setenv("GEMINI_API_KEY", "dummy")
    monkeypatch.setenv("GEMINI_DAILY_LIMIT", "1")
    monkeypatch.setenv("GEMINI_MONTHLY_USD", "5")
    http = MagicMock()
    http.post.side_effect = TimeoutError
    for item in (notice, notice, Notice("234:2", "제목", "", "", "")):
        assert asyncio.run(analyze(db, http, item)) == local_facts(item)
    assert http.post.call_count == 1

    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "dummy")
    http.reset_mock()
    db.execute("insert into people(chat, profile) values(1,?)", (json.dumps(profile),))
    assert publish(db, notice, facts) == 1
    api = Telegram(http)
    for attempt in range(1, 9):
        db.execute("update mail set due=0")
        assert asyncio.run(drain(db, api))
        row = db.execute("select sent,attempts,due from mail").fetchone()
        assert row["sent"] is None and row["attempts"] == attempt and row["due"] > 0
    db.execute("update mail set due=0")
    assert not asyncio.run(drain(db, api))
    assert http.post.call_count == 8
