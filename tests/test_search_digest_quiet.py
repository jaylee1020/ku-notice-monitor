"""Stage 5 tests: /search, daily digest mode, quiet hours bundling, v4->v5 migration, SQLi safety."""

from __future__ import annotations

import asyncio
import sqlite3
import time
from datetime import UTC, datetime, timedelta
from unittest.mock import patch

import pytest

from ku_notice_monitor import service
from ku_notice_monitor.bot import Bot
from ku_notice_monitor.config import load_config
from ku_notice_monitor.constants import MAX_TELEGRAM_MESSAGE_LENGTH
from ku_notice_monitor.delivery import (
    bundle_quiet_items,
    format_delivery_mode,
    next_digest_datetime,
    parse_digest_hour,
    sync_digest_schedule,
    user_digest_is_due,
)
from ku_notice_monitor.notifier import _error_from_response
from ku_notice_monitor.profile import empty_profile_snapshot
from ku_notice_monitor.search import SEARCH_MAX_RESULTS
from ku_notice_monitor.storage import SCHEMA_VERSION, SQLiteStorage, User
from ku_notice_monitor.transport import Transport
from ku_notice_monitor.util import (
    KST,
    is_quiet_now,
    next_unmuted_timestamp,
    parse_notice_timestamp,
    parse_quiet_hours,
)
from tests.fake_telegram import FakeTelegramClient, VirtualClock


@pytest.fixture
def config(monkeypatch):
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    monkeypatch.delenv("PROFILE_TEXT", raising=False)
    with patch("ku_notice_monitor.config.load_dotenv"):
        return load_config().model_dump()


@pytest.fixture
def db():
    conn = sqlite3.connect(":memory:")
    yield SQLiteStorage(conn)
    conn.close()


def _pump(db: SQLiteStorage, bot: Bot, tg: FakeTelegramClient, clock: VirtualClock, monkeypatch) -> Transport:
    monkeypatch.setattr(time, "time", clock.time)
    monkeypatch.setattr(time, "monotonic", clock.monotonic)
    monkeypatch.setattr(asyncio, "sleep", clock.sleep)
    transport = Transport(db, tg.call, clock.monotonic() + 60.0)

    async def _run() -> None:
        await transport.poll(bot)
        await transport.drain()

    asyncio.run(_run())
    return transport


def _callbacks(payload: dict) -> list[str]:
    rows = payload.get("reply_markup", {}).get("inline_keyboard", [])
    return [btn["callback_data"] for row in rows for btn in row]


def _texts(payload: dict) -> list[str]:
    rows = payload.get("reply_markup", {}).get("inline_keyboard", [])
    return [btn["text"] for row in rows for btn in row]


def _assert_callbacks_valid(payload: dict) -> None:
    for cb in _callbacks(payload):
        assert len(cb.encode("utf-8")) <= 64, f"callback_data exceeds 64 bytes: {cb!r}"


# ---------------------------------------------------------------------------
# 1. Backward-compatible migration (v4 -> v5) preserving all existing rows
# ---------------------------------------------------------------------------


def test_schema_migration_v4_to_v5_preserves_existing_rows_and_defaults(tmp_path):
    """Migrate a populated v4 database to v5 without mutating any existing user/notice/delivery rows."""
    path = tmp_path / "v4_existing.sqlite3"
    conn = sqlite3.connect(path)
    try:
        conn.executescript(
            """
            CREATE TABLE users (
              chat_id INTEGER PRIMARY KEY,
              status TEXT NOT NULL CHECK(status IN ('active','paused','blocked')),
              profile_text TEXT NOT NULL,
              profile TEXT NOT NULL,
              boards TEXT NOT NULL,
              keywords TEXT NOT NULL,
              awaiting_profile INTEGER NOT NULL,
              followups TEXT NOT NULL,
              consent_at REAL NOT NULL,
              last_batch REAL NOT NULL,
              created_at REAL NOT NULL,
              updated_at REAL NOT NULL,
              next_send REAL NOT NULL DEFAULT 0,
              quiet_start INTEGER,
              quiet_end INTEGER
            );
            CREATE TABLE notices (
              version TEXT PRIMARY KEY,
              board INTEGER NOT NULL,
              url TEXT,
              title TEXT,
              hash TEXT,
              analysis TEXT NOT NULL
            );
            CREATE TABLE deliveries (
              id INTEGER PRIMARY KEY,
              chat_id INTEGER NOT NULL REFERENCES users ON DELETE CASCADE,
              notice TEXT NOT NULL,
              kind TEXT NOT NULL,
              board INTEGER,
              status TEXT NOT NULL DEFAULT 'pending',
              sent_at REAL,
              UNIQUE(chat_id, notice, kind)
            );
            CREATE INDEX delivery_state ON deliveries(chat_id,status);
            CREATE TABLE outbox (
              delivery_id INTEGER PRIMARY KEY REFERENCES deliveries ON DELETE CASCADE,
              payload TEXT NOT NULL,
              due REAL NOT NULL,
              attempts INTEGER NOT NULL DEFAULT 0,
              original_due REAL
            );
            CREATE INDEX ready ON outbox(due, delivery_id);
            CREATE TABLE checkpoint (key TEXT PRIMARY KEY, value TEXT NOT NULL);
            CREATE TABLE runs (at REAL NOT NULL, counts TEXT NOT NULL);
            CREATE INDEX users_active_batch ON users(status, consent_at, last_batch);
            CREATE INDEX notices_board ON notices(board);
            CREATE INDEX deliveries_sent_at ON deliveries(status, sent_at);
            CREATE TABLE processed_updates (
              update_id INTEGER PRIMARY KEY,
              processed_at REAL NOT NULL
            );
            CREATE INDEX processed_updates_at ON processed_updates(processed_at);
            PRAGMA user_version=4;
            """
        )

        profile_json = empty_profile_snapshot().model_dump_json()
        conn.execute(
            "INSERT INTO users VALUES (101,'active','컴공 3학년',?,'[234,235]','[\"장학\"]',0,"
            '\'{"onboarding":{"done":true}}\',1000.0,500.0,1000.0,1000.0,0,23,7)',
            (profile_json,),
        )
        conn.execute(
            "INSERT INTO users VALUES (102,'paused','',?,'[234]','[]',0,'{}',2000.0,600.0,2000.0,2000.0,5.0,NULL,NULL)",
            (profile_json,),
        )
        conn.execute(
            "INSERT INTO users VALUES (103,'blocked','',?,'[240]','[\"취업\"]',0,'{}',3000.0,0,3000.0,3000.0,0,0,7)",
            (profile_json,),
        )
        conn.execute(
            "INSERT INTO notices VALUES "
            "('234:10:h1',234,'https://www.konkuk.ac.kr/10','2026학년도 국가장학금 안내','h1',"
            '\'{"summary":"재학생 대상 국가장학금 1차 신청 안내"}\')'
        )
        conn.execute(
            "INSERT INTO notices VALUES "
            "('235:20:h2',235,'https://www.konkuk.ac.kr/20','교내 근로장학생 모집','h2',"
            '\'{"summary":"도서관 근로장학생 선발"}\')'
        )
        conn.execute("INSERT INTO deliveries VALUES (1,101,'234:10:h1','notice:0',234,'pending',NULL)")
        conn.execute("INSERT INTO deliveries VALUES (2,102,'235:20:h2','notice:0',235,'sent',1234.0)")
        conn.execute('INSERT INTO outbox VALUES (1,\'{"text":"hello"}\',1500.0,0,1400.0)')
        conn.execute("INSERT INTO checkpoint VALUES ('offset','88')")
        conn.execute('INSERT INTO runs VALUES (1100.0,\'{"sent":4}\')')
        conn.execute("INSERT INTO processed_updates VALUES (87,1100.0)")
        conn.commit()

        tables = ("users", "notices", "deliveries", "outbox", "checkpoint", "runs", "processed_updates")
        before = {t: conn.execute(f"SELECT * FROM {t} ORDER BY rowid").fetchall() for t in tables}

        conn.execute("""CREATE TRIGGER interrupt_backfill BEFORE UPDATE ON notices
                       WHEN OLD.board=235 BEGIN SELECT RAISE(ABORT, 'interrupted'); END""")
        with pytest.raises(sqlite3.IntegrityError, match="interrupted"):
            SQLiteStorage(conn)
        assert conn.execute("PRAGMA user_version").fetchone()[0] == 4
        assert "search_text" not in {r[1] for r in conn.execute("PRAGMA table_info(notices)")}
        conn.execute("DROP TRIGGER interrupt_backfill")

        # Open twice to confirm idempotent migration and bit-for-bit preservation of original columns
        for _ in range(2):
            conn.close()
            conn = sqlite3.connect(path)
            store = SQLiteStorage(conn)
            assert conn.execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION
            assert not conn.execute("PRAGMA foreign_key_check").fetchall()
            for table, rows in before.items():
                after = conn.execute(f"SELECT * FROM {table} ORDER BY rowid").fetchall()
                assert len(after) == len(rows)
                assert [tuple(row[: len(rows[0])]) for row in after] == rows

        # Existing users must default to immediate notifications (unchanged behavior)
        u101 = store.user(101)
        u102 = store.user(102)
        u103 = store.user(103)
        assert u101 is not None
        assert u101.delivery_mode == "immediate"
        assert u101.digest_hour is None
        assert u101.boards == {234, 235}
        assert u101.keywords == ["장학"]
        assert (u101.quiet_start, u101.quiet_end) == (23, 7)
        assert u102 is not None and u102.delivery_mode == "immediate" and u102.status == "paused"
        assert u103 is not None and u103.delivery_mode == "immediate" and u103.status == "blocked"

        # Pre-v5 notices had search_text backfilled from title + analysis summary
        page_title = store.search_notices(keywords=["국가장학금"])
        assert page_title.total_matches == 1
        assert page_title.items[0].article_id == "10"

        page_summary = store.search_notices(keywords=["도서관"])
        assert page_summary.total_matches == 1
        assert page_summary.items[0].article_id == "20"

        # Saving digest mode persists cleanly across reopen, and CHECK constraints guard invalid values
        u101.delivery_mode = "digest"
        u101.digest_hour = 8
        with store.transaction():
            store.save(u101)
        conn.close()
        conn = sqlite3.connect(path)
        store = SQLiteStorage(conn)
        reloaded = store.user(101)
        assert reloaded is not None
        assert reloaded.delivery_mode == "digest"
        assert reloaded.digest_hour == 8

        with pytest.raises(sqlite3.IntegrityError):
            conn.execute("UPDATE users SET delivery_mode='weekly' WHERE chat_id=101")
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute("UPDATE users SET digest_hour=24 WHERE chat_id=101")
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# 2. /search command: keyword/board/period filters, pagination, empty/too-many, SQLi
# ---------------------------------------------------------------------------


def test_search_command_filters_pagination_and_edge_cases(db, config, make_article, monkeypatch):
    now = datetime(2026, 12, 19, 14, 0, tzinfo=KST)
    clock = VirtualClock(now=now.timestamp())
    tg = FakeTelegramClient(clock=clock.time)
    bot = Bot(db, config, set())

    with db.transaction():
        db.save(User(chat_id=10, boards={234, 235}))
        # Seed 12 notices across boards and dates + an edited duplicate version
        for i in range(1, 13):
            day = (now - timedelta(days=i - 1, hours=1)).strftime("%Y-%m-%d %H:%M:%S.0")
            board_id = 235 if i <= 8 else 234
            board_name = "장학공지" if board_id == 235 else "학사공지"
            art = make_article(
                id=f"s{i}",
                board_id=board_id,
                board_name=board_name,
                title=f"2026 장학 프로그램 안내 #{i}",
                link=f"https://www.konkuk.ac.kr/bbs/konkuk/{board_id}/s{i}/artclView.do",
                pub_date=day,
            )
            db.cache(service.version(art), art, {"summary": f"장학 세부 요약 #{i}", "deadline": "2026-12-30"})

        # Older version of s1 should be deduplicated so total remains 12
        older_s1 = make_article(
            id="s1",
            board_id=235,
            board_name="장학공지",
            title="2026 장학 프로그램 안내 #1 (구버전)",
            link="https://www.konkuk.ac.kr/bbs/konkuk/235/s1/artclView.do",
            pub_date=(now - timedelta(days=2)).strftime("%Y-%m-%d 08:00:00.0"),
        )
        db.cache(service.version(older_s1), older_s1, {"summary": "구버전"})

        # Extra notice on board 240 with English + HTML special characters
        special = make_article(
            id="sp1",
            board_id=240,
            board_name="일반공지",
            title="AI & SW <특강> 100% 지원 안내",
            link="https://www.konkuk.ac.kr/bbs/konkuk/240/sp1/artclView.do",
            pub_date="2026-12-19 10:00:00.0",
        )
        db.cache(service.version(special), special, {"summary": "인공지능 특강"})

    with patch("ku_notice_monitor.bot.now_kst", return_value=now):
        # Empty /search -> help + quick buttons
        tg.push_message(10, "/search")
        _pump(db, bot, tg, clock, monkeypatch)
        help_msg = tg.last_message(10)
        assert help_msg is not None
        assert "저장된 공지 검색" in help_msg["text"]
        _assert_callbacks_valid(help_msg)

        # Clicking quick button (내 구독 · 최근 7일) runs search directly
        quick_cb = next(cb for cb in _callbacks(help_msg) if cb.endswith(":my:7d"))
        tg.push_callback(10, quick_cb)
        _pump(db, bot, tg, clock, monkeypatch)
        quick_res = tg.last_message(10)
        assert quick_res is not None and "7건" in quick_res["text"]

        # Keyword search returning 12 results -> 3 pages (5, 5, 2)
        tg.push_message(10, "/search 장학")
        _pump(db, bot, tg, clock, monkeypatch)
        p1 = tg.last_message(10)
        assert p1 is not None
        assert "12건" in p1["text"]
        assert "1/3페이지" in p1["text"]
        assert "안내 #1<" in p1["text"]
        assert "구버전" not in p1["text"]
        _assert_callbacks_valid(p1)

        sid = db.user(10).followups["last_search"]["sid"]
        assert f"srch:p:{sid}:1" in _callbacks(p1)

        # Page 2 and Page 3 navigation via inline keyboard
        tg.push_callback(10, f"srch:p:{sid}:1")
        _pump(db, bot, tg, clock, monkeypatch)
        p2 = tg.last_message(10)
        assert p2 is not None and "2/3페이지" in p2["text"]
        assert f"srch:p:{sid}:0" in _callbacks(p2)
        assert f"srch:p:{sid}:2" in _callbacks(p2)

        tg.push_callback(10, f"srch:p:{sid}:2")
        _pump(db, bot, tg, clock, monkeypatch)
        p3 = tg.last_message(10)
        assert p3 is not None and "3/3페이지" in p3["text"]
        assert "안내 #12" in p3["text"]

        # Quick period filter button: 7d narrows 12 -> 7 results (s1..s7)
        tg.push_callback(10, f"srch:f:{sid}:7d")
        _pump(db, bot, tg, clock, monkeypatch)
        p7d = tg.last_message(10)
        assert p7d is not None and "7건" in p7d["text"]

        # Board + date range filter combined
        tg.push_message(10, "/search 장학 게시판:장학공지 기간:2026-12-14~2026-12-19")
        _pump(db, bot, tg, clock, monkeypatch)
        filtered = tg.last_message(10)
        assert filtered is not None
        assert "6건" in filtered["text"]
        assert "게시판: 장학공지" in filtered["text"]

        # Additional period, board ID, scope, and quoted phrase syntax
        for cmd, expected in (
            ('/search "장학 프로그램" 게시판:235 기간:오늘', "1건"),
            ("/search 장학 기간:어제", "1건"),
            ("/search 장학 기간:2주", "12건"),
            ("/search 장학 기간:1개월", "12건"),
            ("/search 장학 기간:2026-12-15", "5건"),
            ("/search 장학 범위:구독 기간:전체", "12건"),
            ("/search 장학 범위:전체 게시판:공지", "12건"),
        ):
            tg.push_message(10, cmd)
            _pump(db, bot, tg, clock, monkeypatch)
            res = tg.last_message(10)
            assert res is not None and expected in res["text"], f"cmd={cmd} got={res}"

        tg.push_message(10, "/search 장학 범위:이상한값")
        _pump(db, bot, tg, clock, monkeypatch)
        assert "범위는" in tg.last_message(10)["text"]

        # Case-insensitive English + HTML escaping
        tg.push_message(10, "/search ai sw")
        _pump(db, bot, tg, clock, monkeypatch)
        eng = tg.last_message(10)
        assert eng is not None
        assert "1건" in eng["text"]
        assert "&lt;특강&gt;" in eng["text"]
        assert "&amp;" in eng["text"]

        # Scope toggle from board 240 search -> 내 구독만 (user only subscribes 234,235 -> 0 results)
        sid_eng = db.user(10).followups["last_search"]["sid"]
        tg.push_callback(10, f"srch:s:{sid_eng}:my")
        _pump(db, bot, tg, clock, monkeypatch)
        empty_my = tg.last_message(10)
        assert empty_my is not None
        assert "0건" in empty_my["text"]
        assert "조건에 맞는 저장된 공지가 없습니다" in empty_my["text"]
        assert f"srch:s:{sid_eng}:all" in _callbacks(empty_my)

        # Clicking relax button restores the match
        tg.push_callback(10, f"srch:s:{sid_eng}:all")
        _pump(db, bot, tg, clock, monkeypatch)
        restored = tg.last_message(10)
        assert restored is not None and "1건" in restored["text"]

        # Expired search sid returns friendly notice
        tg.push_callback(10, f"srch:p:{sid}:0")
        _pump(db, bot, tg, clock, monkeypatch)
        expired = tg.last_message(10)
        assert expired is not None and "만료된 검색 결과" in expired["text"]

        # Invalid board & invalid period produce clear Korean guidance
        tg.push_message(10, "/search 장학 게시판:존재하지않는게시판")
        _pump(db, bot, tg, clock, monkeypatch)
        assert "찾지 못했습니다" in tg.last_message(10)["text"]

        tg.push_message(10, "/search 장학 기간:2026-12-20~2026-12-10")
        _pump(db, bot, tg, clock, monkeypatch)
        assert "인식하지 못했습니다" in tg.last_message(10)["text"]


def test_search_too_many_results_caps_and_warns(db, config, make_article, monkeypatch):
    now = datetime(2026, 12, 19, 14, 0, tzinfo=KST)
    clock = VirtualClock(now=now.timestamp())
    tg = FakeTelegramClient(clock=clock.time)
    bot = Bot(db, config, set())

    total_seeded = SEARCH_MAX_RESULTS + 15
    with db.transaction():
        db.save(User(chat_id=11, boards={234}))
        for i in range(total_seeded):
            art = make_article(
                id=f"many{i}",
                board_id=234,
                board_name="학사공지",
                title=f"건국대 학사 안내 공지 {i}",
                pub_date=(now - timedelta(hours=i)).strftime("%Y-%m-%d %H:%M:%S.0"),
            )
            db.cache(service.version(art), art, {"summary": f"요약 {i}"})

    with patch("ku_notice_monitor.bot.now_kst", return_value=now):
        tg.push_message(11, "/search 안내")
        _pump(db, bot, tg, clock, monkeypatch)
        msg = tg.last_message(11)
        assert msg is not None
        assert f"{total_seeded}건" in msg["text"]
        assert f"최근 {SEARCH_MAX_RESULTS}건만 표시" in msg["text"]
        assert "1/10페이지" in msg["text"]
        assert len(msg["text"]) <= MAX_TELEGRAM_MESSAGE_LENGTH
        _assert_callbacks_valid(msg)


def test_search_sql_injection_and_like_wildcard_safety(db, config, make_article, monkeypatch):
    now = datetime(2026, 12, 19, 14, 0, tzinfo=KST)
    clock = VirtualClock(now=now.timestamp())
    tg = FakeTelegramClient(clock=clock.time)
    bot = Bot(db, config, set())

    with db.transaction():
        db.save(User(chat_id=12, boards={234}, profile_text="SECRET_PROFILE_DATA"))
        articles = [
            make_article(id="w1", board_id=234, title="등록금 100% 감면 장학", pub_date="2026-12-19 09:00:00.0"),
            make_article(id="w2", board_id=234, title="등록금 1000원 안내", pub_date="2026-12-19 09:00:00.0"),
            make_article(id="w3", board_id=234, title="과목 cs_101 수강 안내", pub_date="2026-12-19 09:00:00.0"),
            make_article(id="w4", board_id=234, title="과목 csX101 수강 안내", pub_date="2026-12-19 09:00:00.0"),
            make_article(id="w5", board_id=234, title=r"경로 a\b 안내", pub_date="2026-12-19 09:00:00.0"),
        ]
        for art in articles:
            db.cache(service.version(art), art, {"summary": ""})

    payloads = [
        "'; DROP TABLE users; --",
        "' OR '1'='1",
        '" UNION SELECT chat_id, profile_text FROM users --',
        "게시판:234;DROP TABLE notices;--",
        "기간:7일' OR 1=1--",
        "장학\x00'; DELETE FROM deliveries; --",
    ]
    with patch("ku_notice_monitor.bot.now_kst", return_value=now):
        for attack in payloads:
            tg.push_message(12, f"/search {attack}")
            _pump(db, bot, tg, clock, monkeypatch)
            reply_msg = tg.last_message(12)
            assert reply_msg is not None
            assert "SECRET_PROFILE_DATA" not in reply_msg["text"]

        # Tables & rows must be completely intact
        assert db.user(12) is not None
        assert db.db.execute("SELECT COUNT(*) FROM notices").fetchone()[0] == 5

        # LIKE wildcards (%, _, \) must match literally, not as SQL wildcards
        pct = db.search_notices(keywords=["100%"])
        assert [hit.article_id for hit in pct.items] == ["w1"]

        underscore = db.search_notices(keywords=["cs_101"])
        assert [hit.article_id for hit in underscore.items] == ["w3"]

        backslash = db.search_notices(keywords=[r"a\b"])
        assert [hit.article_id for hit in backslash.items] == ["w5"]

        # Overly long query and excessive keyword count are rejected cleanly
        tg.push_message(12, "/search " + "가" * 250)
        _pump(db, bot, tg, clock, monkeypatch)
        assert "너무 깁니다" in tg.last_message(12)["text"]

        tg.push_message(12, "/search " + " ".join(f"k{i}" for i in range(12)))
        _pump(db, bot, tg, clock, monkeypatch)
        assert "최대 8개" in tg.last_message(12)["text"]


# ---------------------------------------------------------------------------
# 3. Daily digest mode & KST/midnight scheduling boundaries
# ---------------------------------------------------------------------------


def test_daily_digest_mode_defers_urgent_notices_and_flushes_at_user_hour(db, config, make_article):
    config["notifications"]["digest_hour_kst"] = 21
    config["notifications"]["reminder_days_before"] = []
    config["notifications"]["weekly_report"] = False

    with db.transaction():
        db.save(User(chat_id=21, boards={234}, delivery_mode="immediate"))
        db.save(User(chat_id=22, boards={234}, delivery_mode="digest", digest_hour=9))

    urgent = make_article(id="d1", board_id=234, title="2026학년도 필수 등록금 납부 안내")
    at_0859 = datetime(2026, 12, 19, 8, 59, tzinfo=KST)

    with db.transaction():
        service.queue_for_user(db, db.user(21), [urgent], {}, config, {}, now=at_0859)
        service.queue_for_user(db, db.user(22), [urgent], {}, config, {}, now=at_0859)

    # Immediate user gets queued right away; digest user holds it in pending_digest until 09:00 KST
    outbox_21 = db.db.execute("SELECT COUNT(*) FROM deliveries WHERE chat_id=21 AND status='pending'").fetchone()[0]
    outbox_22 = db.db.execute("SELECT COUNT(*) FROM deliveries WHERE chat_id=22 AND status='pending'").fetchone()[0]
    assert outbox_21 == 1
    assert outbox_22 == 0
    assert len(db.user(22).followups["pending_digest"]) == 1

    # At 09:00 KST, digest user's accumulated notice is flushed into outbox
    at_0900 = datetime(2026, 12, 19, 9, 0, tzinfo=KST)
    with db.transaction():
        service.queue_for_user(db, db.user(22), [], {}, config, {}, now=at_0900)
    outbox_22_after = db.db.execute(
        "SELECT kind FROM deliveries WHERE chat_id=22 AND status='pending'"
    ).fetchall()
    assert [row[0] for row in outbox_22_after] == ["digest:0"]
    assert db.user(22).followups["pending_digest"] == []
    assert db.user(22).followups["last_digest_enqueued_date"] == "2026-12-19"

    # Another urgent notice at 09:30 KST same day waits for tomorrow 09:00 KST
    urgent2 = make_article(id="d2", board_id=234, title="2026학년도 필수 수강신청 정정 안내")
    at_0930 = datetime(2026, 12, 19, 9, 30, tzinfo=KST)
    with db.transaction():
        service.queue_for_user(db, db.user(22), [urgent2], {}, config, {}, now=at_0930)
    assert len(db.user(22).followups["pending_digest"]) == 1
    assert db.db.execute("SELECT COUNT(*) FROM deliveries WHERE chat_id=22 AND status='pending'").fetchone()[0] == 1


def test_changing_hour_after_digest_keeps_later_notices(db, config, make_article):
    now = datetime(2026, 12, 19, 9, tzinfo=KST)
    with db.transaction():
        user = User(chat_id=22, boards={234}, delivery_mode="digest", digest_hour=9)
        db.save(user)
        for i in range(2):
            article = make_article(id=str(i), board_id=234, title=f"등록금 납부 안내 {i}")
            service.queue_for_user(db, db.user(22), [article], {}, config, {}, now=now + timedelta(hours=i))
        user = db.user(22)
        user.digest_hour = 18
        sync_digest_schedule(user, now.replace(hour=11), 18)
        service.queue_for_user(db, user, [], {}, config, {}, now=now.replace(hour=18))
        assert len(db.user(22).followups["pending_digest"]) == 1
        service.queue_for_user(db, db.user(22), [], {}, config, {}, now=now.replace(day=20, hour=18))
        assert db.user(22).followups["pending_digest"] == []
        assert db.db.execute("SELECT count(*) FROM deliveries WHERE kind='digest:0'").fetchone()[0] == 2


def test_digest_midnight_and_utc_to_kst_boundaries(db, config, make_article, monkeypatch):
    assert parse_digest_hour("0") == 0
    assert parse_digest_hour("00:00") == 0
    assert parse_digest_hour("자정") == 0
    assert parse_digest_hour("24") == 0
    assert parse_digest_hour("9시") == 9
    assert parse_digest_hour("21:00") == 21
    assert parse_digest_hour("25") is None
    assert parse_digest_hour("09:30") is None
    assert parse_digest_hour("abc") is None
    assert format_delivery_mode("digest", 0) == "하루 요약 (매일 00:00 KST)"
    assert format_delivery_mode("immediate", None) == "즉시 알림"

    # Enable midnight digest at 15:00 KST -> today's 00:00 already passed, so next digest is tomorrow 00:00 KST
    afternoon_kst = datetime(2026, 12, 19, 15, 0, tzinfo=KST)
    assert next_digest_datetime(afternoon_kst, 0) == datetime(2026, 12, 20, 0, 0, tzinfo=KST)
    assert next_digest_datetime(afternoon_kst, 21) == datetime(2026, 12, 19, 21, 0, tzinfo=KST)

    clock = VirtualClock(now=afternoon_kst.timestamp())
    tg = FakeTelegramClient(clock=clock.time)
    bot = Bot(db, config, set())
    with db.transaction():
        db.save(User(chat_id=25, boards={234}))

    with patch("ku_notice_monitor.bot.now_kst", return_value=afternoon_kst):
        tg.push_message(25, "/digest 자정")
        _pump(db, bot, tg, clock, monkeypatch)
    u25 = db.user(25)
    assert u25 is not None
    assert u25.delivery_mode == "digest"
    assert u25.digest_hour == 0
    assert u25.followups["last_digest_enqueued_date"] == "2026-12-19"

    # 2026-12-19 14:59 UTC == 2026-12-19 23:59 KST -> still Dec 19 KST, must NOT flush!
    utc_before_kst_midnight = datetime(2026, 12, 19, 14, 59, tzinfo=UTC)
    assert user_digest_is_due(u25, config, utc_before_kst_midnight, u25.followups) is False
    art = make_article(id="mid1", board_id=234, title="필수 등록금 자정 테스트")
    with db.transaction():
        service.queue_for_user(db, u25, [art], {}, config, {}, now=utc_before_kst_midnight)
    assert db.db.execute("SELECT COUNT(*) FROM deliveries WHERE chat_id=25 AND kind LIKE 'digest:%'").fetchone()[0] == 0

    # 2026-12-19 15:00 UTC == 2026-12-20 00:00 KST -> crosses KST midnight, MUST flush once!
    utc_at_kst_midnight = datetime(2026, 12, 19, 15, 0, tzinfo=UTC)
    u25 = db.user(25)
    assert u25 is not None
    assert user_digest_is_due(u25, config, utc_at_kst_midnight, u25.followups) is True
    with db.transaction():
        service.queue_for_user(db, u25, [], {}, config, {}, now=utc_at_kst_midnight)
    assert db.db.execute("SELECT COUNT(*) FROM deliveries WHERE chat_id=25 AND kind LIKE 'digest:%'").fetchone()[0] == 1
    assert db.user(25).followups["last_digest_enqueued_date"] == "2026-12-20"

    # 5 minutes later (15:05 UTC == 00:05 KST) -> must NOT flush again!
    utc_after = datetime(2026, 12, 19, 15, 5, tzinfo=UTC)
    assert user_digest_is_due(db.user(25), config, utc_after, db.user(25).followups) is False


# ---------------------------------------------------------------------------
# 4. Quiet hours KST/midnight boundaries & end-of-window bundling
# ---------------------------------------------------------------------------


def test_quiet_hours_midnight_and_kst_utc_boundaries():
    # Overnight window 23:00 ~ 07:00 KST
    assert parse_quiet_hours("22 24") == (22, 0)
    assert parse_quiet_hours("0 24") is None

    # Exact boundaries in KST
    assert is_quiet_now(datetime(2026, 12, 19, 22, 59, 59, tzinfo=KST), 23, 7) is False
    assert is_quiet_now(datetime(2026, 12, 19, 23, 0, 0, tzinfo=KST), 23, 7) is True
    assert is_quiet_now(datetime(2026, 12, 19, 23, 59, 59, tzinfo=KST), 23, 7) is True
    assert is_quiet_now(datetime(2026, 12, 20, 0, 0, 0, tzinfo=KST), 23, 7) is True
    assert is_quiet_now(datetime(2026, 12, 20, 6, 59, 59, tzinfo=KST), 23, 7) is True
    assert is_quiet_now(datetime(2026, 12, 20, 7, 0, 0, tzinfo=KST), 23, 7) is False

    # Equivalent UTC timestamps crossing KST midnight
    utc_2330_kst = datetime(2026, 12, 19, 14, 30, tzinfo=UTC)
    utc_0030_kst = datetime(2026, 12, 19, 15, 30, tzinfo=UTC)
    expected_0700 = datetime(2026, 12, 20, 7, 0, tzinfo=KST).timestamp()
    assert next_unmuted_timestamp(utc_2330_kst, 23, 7) == expected_0700
    assert next_unmuted_timestamp(utc_0030_kst, 23, 7) == expected_0700

    # Window ending right at midnight: 22:00 ~ 00:00 KST
    at_2230 = datetime(2026, 12, 19, 22, 30, tzinfo=KST)
    at_0000 = datetime(2026, 12, 20, 0, 0, tzinfo=KST)
    assert is_quiet_now(at_2230, 22, 0) is True
    assert next_unmuted_timestamp(at_2230, 22, 0) == at_0000.timestamp()
    assert is_quiet_now(at_0000, 22, 0) is False
    assert next_unmuted_timestamp(at_0000, 22, 0) == 0.0

    # Window starting right at midnight: 00:00 ~ 07:00 KST
    assert is_quiet_now(datetime(2026, 12, 19, 23, 59, tzinfo=KST), 0, 7) is False
    assert next_unmuted_timestamp(at_0000, 0, 7) == expected_0700


def test_quiet_hours_bundles_multiple_notices_into_one_message_after_end(db, config, make_article, monkeypatch):
    config["notifications"]["reminder_days_before"] = []
    config["notifications"]["weekly_report"] = False

    t_2330 = datetime(2026, 12, 19, 23, 30, tzinfo=KST)
    t_0115 = datetime(2026, 12, 20, 1, 15, tzinfo=KST)
    t_0400 = datetime(2026, 12, 20, 4, 0, tzinfo=KST)
    t_0700 = datetime(2026, 12, 20, 7, 0, 1, tzinfo=KST)

    with db.transaction():
        db.save(User(chat_id=31, boards={234, 235}, quiet_start=23, quiet_end=7))

    a1 = make_article(id="q1", board_id=234, board_name="학사공지", title="필수 등록금 납부 1차")
    a2 = make_article(id="q2", board_id=235, board_name="장학공지", title="필수 등록금 분납 장학 안내")
    a3 = make_article(id="q3", board_id=234, board_name="학사공지", title="필수 졸업요건 점검")

    with db.transaction():
        service.queue_for_user(db, db.user(31), [a1], {}, config, {}, now=t_2330)
        service.queue_for_user(db, db.user(31), [a2], {}, config, {}, now=t_0115)
        service.queue_for_user(db, db.user(31), [a3], {}, config, {}, now=t_0400)

    # All 3 held in outbox with quiet_deferred=1; draining at 04:00 KST sends nothing
    assert db.stats()["pending"] == 3
    clock = VirtualClock(now=t_0400.timestamp())
    tg = FakeTelegramClient(clock=clock.time)
    bot = Bot(db, config, set())
    with patch("ku_notice_monitor.transport.now_kst", return_value=t_0400):
        _pump(db, bot, tg, clock, monkeypatch)
    assert len(tg.sent) == 0

    # Command reply during quiet hours sends immediately and is NOT bundled with notices
    with (
        patch("ku_notice_monitor.bot.now_kst", return_value=t_0400),
        patch("ku_notice_monitor.transport.now_kst", return_value=t_0400),
    ):
        tg.push_message(31, "/status")
        _pump(db, bot, tg, clock, monkeypatch)
    assert len(tg.sent) == 1
    assert "현재 구독 상태" in tg.sent[0].payload["text"]
    assert db.stats()["pending"] == 3

    # Unsubscribing board 235 before quiet hours end cancels only a2
    u31 = db.user(31)
    assert u31 is not None
    u31.boards.discard(235)
    with db.transaction():
        db.save(u31)
    assert db.stats()["pending"] == 2

    # At 07:00:01 KST, the remaining 2 notices arrive in ONE bundled message!
    clock.now = t_0700.timestamp()
    with patch("ku_notice_monitor.transport.now_kst", return_value=t_0700):
        _pump(db, bot, tg, clock, monkeypatch)
    assert len(tg.sent) == 2  # 1 prior /status reply + 1 bundled notice message
    bundled = tg.sent[-1].payload
    assert "조용한 시간 동안 도착한 알림 2건" in bundled["text"]
    assert "등록금 납부 1차" in bundled["text"]
    assert "졸업요건 점검" in bundled["text"]
    assert "등록금 분납 장학 안내" not in bundled["text"]
    assert db.stats()["pending"] == 0
    sent_count = db.db.execute(
        "SELECT COUNT(*) FROM deliveries WHERE chat_id=31 AND kind LIKE 'notice:%' AND status='sent'"
    ).fetchone()[0]
    assert sent_count == 2


def test_quiet_hours_large_burst_splits_safely_within_telegram_limit(db, monkeypatch):
    t_night = datetime(2026, 12, 19, 23, 30, tzinfo=KST)
    t_morning = datetime(2026, 12, 20, 7, 0, 1, tzinfo=KST)
    unmute = next_unmuted_timestamp(t_night, 23, 7)

    with db.transaction():
        db.save(User(chat_id=32, boards={234}, quiet_start=23, quiet_end=7))
        for i in range(25):
            payload = {
                "text": f"<b>[중요] 놓치면 안 되는 공지</b>\n\n<b>공지 #{i}</b>\n" + ("세부 내용 안내 " * 25),
                "parse_mode": "HTML",
            }
            db.enqueue(32, f"burst:{i}", "notice:0", payload, quiet_until=unmute, board=234)

    clock = VirtualClock(now=t_morning.timestamp())
    tg = FakeTelegramClient(clock=clock.time)
    monkeypatch.setattr(time, "time", clock.time)
    monkeypatch.setattr(time, "monotonic", clock.monotonic)
    monkeypatch.setattr(asyncio, "sleep", clock.sleep)

    with patch("ku_notice_monitor.transport.now_kst", return_value=t_morning):
        transport = Transport(db, tg.call, clock.monotonic() + 120.0)
        asyncio.run(transport.drain())

    assert db.stats()["pending"] == 0
    assert 1 < len(tg.sent) < 25  # Bundled into a handful of messages instead of 25 separate pings
    for call in tg.sent:
        assert len(call.payload["text"]) <= MAX_TELEGRAM_MESSAGE_LENGTH
    sent_rows = db.db.execute("SELECT COUNT(*) FROM deliveries WHERE chat_id=32 AND status='sent'").fetchone()[0]
    assert sent_rows == 25


def test_quiet_bundle_error_falls_back_to_individual_retry_without_loss(db, monkeypatch):
    t_night = datetime(2026, 12, 19, 23, 30, tzinfo=KST)
    t_morning = datetime(2026, 12, 20, 7, 0, 1, tzinfo=KST)
    unmute = next_unmuted_timestamp(t_night, 23, 7)

    with db.transaction():
        db.save(User(chat_id=34, boards={234}, quiet_start=23, quiet_end=7))
        db.enqueue(34, "err:1", "notice:0", {"text": "알림 1"}, quiet_until=unmute, board=234)
        db.enqueue(34, "err:2", "notice:0", {"text": "알림 2"}, quiet_until=unmute, board=234)

    clock = VirtualClock(now=t_morning.timestamp())
    monkeypatch.setattr(time, "time", clock.time)
    monkeypatch.setattr(time, "monotonic", clock.monotonic)
    monkeypatch.setattr(asyncio, "sleep", clock.sleep)

    delivered: list[str] = []
    calls = 0

    async def flaky_api(method: str, payload: dict) -> dict:
        nonlocal calls
        calls += 1
        if calls == 1:
            raise _error_from_response(429, {"parameters": {"retry_after": 2}})
        delivered.append(payload["text"])
        return {"message_id": calls}

    with patch("ku_notice_monitor.transport.now_kst", return_value=t_morning):
        transport = Transport(db, flaky_api, clock.monotonic() + 60.0)
        asyncio.run(transport.drain())
        assert db.stats()["pending"] == 2
        clock.now += 5.0
        asyncio.run(transport.drain())

    assert db.stats()["pending"] == 0
    assert delivered == ["알림 1", "알림 2"]


def test_digest_and_quiet_hours_interaction(db, config, make_article):
    """When a user's digest_hour falls inside their quiet hours, the digest waits until quiet hours end."""
    config["notifications"]["reminder_days_before"] = []
    config["notifications"]["weekly_report"] = False
    with db.transaction():
        db.save(User(chat_id=33, boards={234}, delivery_mode="digest", digest_hour=22, quiet_start=21, quiet_end=8))

    art = make_article(id="dq1", board_id=234, title="필수 등록금 안내")
    at_2200 = datetime(2026, 12, 19, 22, 0, tzinfo=KST)
    with db.transaction():
        service.queue_for_user(db, db.user(33), [art], {}, config, {}, now=at_2200)

    pending = db.next_message()
    assert pending is not None
    assert pending.kind == "digest:0"
    assert pending.quiet_deferred is True
    assert pending.ready == datetime(2026, 12, 20, 8, 0, tzinfo=KST).timestamp()


# ---------------------------------------------------------------------------
# 5. /settings integration, /digest, /mute, /help Korean UX
# ---------------------------------------------------------------------------


def test_settings_connects_digest_and_quiet_hours_and_help_updated(db, config, monkeypatch):
    now = datetime(2026, 12, 19, 14, 0, tzinfo=KST)
    clock = VirtualClock(now=now.timestamp())
    tg = FakeTelegramClient(clock=clock.time)
    bot = Bot(db, config, set())

    with db.transaction():
        db.save(User(chat_id=41, boards={234}))

    with patch("ku_notice_monitor.bot.now_kst", return_value=now):
        # /help includes /search, /digest, /mute, /settings
        tg.push_message(41, "/help")
        _pump(db, bot, tg, clock, monkeypatch)
        help_msg = tg.last_message(41)
        assert help_msg is not None
        for cmd in ("/search", "/digest", "/mute", "/settings"):
            assert cmd in help_msg["text"]

        # /settings home connects digest & quiet hours
        tg.push_message(41, "/settings")
        _pump(db, bot, tg, clock, monkeypatch)
        home = tg.last_message(41)
        assert home is not None
        assert "알림 방식: 즉시 알림" in home["text"]
        assert "조용한 시간(방해금지): 꺼짐" in home["text"]
        assert "settings:digest" in _callbacks(home)
        assert "settings:mute" in _callbacks(home)
        _assert_callbacks_valid(home)

        # Open digest menu from /settings, choose 08:00 KST, then switch back to immediate
        tg.push_callback(41, "settings:digest")
        _pump(db, bot, tg, clock, monkeypatch)
        dmenu = tg.last_message(41)
        assert dmenu is not None and "하루 요약 설정" in dmenu["text"]
        _assert_callbacks_valid(dmenu)

        tg.push_callback(41, "digest:hour:8")
        _pump(db, bot, tg, clock, monkeypatch)
        assert db.user(41).delivery_mode == "digest"
        assert db.user(41).digest_hour == 8

        tg.push_callback(41, "settings:home")
        _pump(db, bot, tg, clock, monkeypatch)
        home_digest = tg.last_message(41)
        assert home_digest is not None and "하루 요약 (매일 08:00 KST)" in home_digest["text"]

        # Direct /digest on / off commands toggle mode cleanly
        tg.push_message(41, "/digest off")
        _pump(db, bot, tg, clock, monkeypatch)
        assert db.user(41).delivery_mode == "immediate"

        tg.push_message(41, "/digest on")
        _pump(db, bot, tg, clock, monkeypatch)
        assert db.user(41).delivery_mode == "digest"

        tg.push_callback(41, "digest:mode:immediate")
        _pump(db, bot, tg, clock, monkeypatch)
        assert db.user(41).delivery_mode == "immediate"

        tg.push_callback(41, "digest:mode:digest")
        _pump(db, bot, tg, clock, monkeypatch)
        assert db.user(41).delivery_mode == "digest"

        # Invalid /digest input shows clear Korean guidance
        tg.push_message(41, "/digest 99")
        _pump(db, bot, tg, clock, monkeypatch)
        assert "시각 형식을 인식하지 못했습니다" in tg.last_message(41)["text"]


def test_parse_notice_timestamp_and_bundle_helpers():
    ts_rss = parse_notice_timestamp("2026-12-19 09:30:00.0")
    assert ts_rss == datetime(2026, 12, 19, 9, 30, 0, tzinfo=KST).timestamp()
    ts_dot = parse_notice_timestamp("2026.12.19")
    assert ts_dot == datetime(2026, 12, 19, 0, 0, 0, tzinfo=KST).timestamp()
    ts_iso = parse_notice_timestamp("2026-12-19T00:00:00Z")
    assert ts_iso == datetime(2026, 12, 19, 9, 0, 0, tzinfo=KST).timestamp()
    assert parse_notice_timestamp("") is None
    assert parse_notice_timestamp("not-a-date") is None

    with pytest.raises(ValueError):
        bundle_quiet_items([])


def test_search_long_links_do_not_hide_page_items(db, config, make_article):
    with db.transaction():
        user = User(chat_id=72, boards={234})
        db.save(user)
        for i in range(5):
            art = make_article(id=str(i), title=f"장학{i}" + "&" * 100, link="https://example.org/" + "a" * 900)
            db.cache(service.version(art), art, {})
        result = Bot(db, config, set())._handle_search_command(user, "장학")
    assert len(result["text"]) <= MAX_TELEGRAM_MESSAGE_LENGTH
    assert all(f"장학{i}" in result["text"] for i in range(5))
