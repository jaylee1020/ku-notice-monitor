"""Stage 2 tests: paged college/department board picker (/start & /boards) and v3->v4 DB migration."""

from __future__ import annotations

import asyncio
import sqlite3
import time
from unittest.mock import patch

import pytest

from ku_notice_monitor.boards import default_board_ids, group_boards_by_college
from ku_notice_monitor.bot import BOARDS_PER_PAGE, COLLEGES_PER_PAGE, Bot
from ku_notice_monitor.config import load_config
from ku_notice_monitor.profile import empty_profile_snapshot
from ku_notice_monitor.storage import SCHEMA_VERSION, SQLiteStorage, User
from ku_notice_monitor.transport import Transport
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


def _assert_callback_data_under_telegram_limit(payload: dict) -> None:
    for cb in _callbacks(payload):
        assert len(cb.encode("utf-8")) <= 64, f"callback_data exceeds 64 bytes: {cb!r}"


def test_onboarding_paged_college_and_department_picker(db, config, monkeypatch):
    clock = VirtualClock()
    tg = FakeTelegramClient(clock=clock.time)
    bot = Bot(db, config, set())
    groups = group_boards_by_college(config["feeds"], enabled_only=True)
    assert len(groups) > COLLEGES_PER_PAGE
    eng_group = next(g for g in groups if g.name == "공과대학")
    uni_group = next(g for g in groups if g.name == "대학 공통")
    assert len(uni_group.boards) > BOARDS_PER_PAGE

    # Consent starts with default university boards (not every department board)
    tg.push_callback(101, "consent")
    _pump(db, bot, tg, clock, monkeypatch)
    user = db.user(101)
    assert user is not None
    assert user.boards == default_board_ids(config["feeds"])
    assert 407 not in user.boards  # 전기전자공학부 is opt-in

    page0 = tg.last_message(101)
    assert page0 is not None
    _assert_callback_data_under_telegram_limit(page0)
    assert "1/3단계" in page0["text"]
    assert "페이지 1/" in page0["text"]
    assert "ob:gp:1" in _callbacks(page0)
    assert any("대학 공통" in t and t.startswith("✅ ") for t in _texts(page0))

    # Navigate to page 2 and page 3 of colleges
    tg.push_callback(101, "ob:gp:1")
    _pump(db, bot, tg, clock, monkeypatch)
    page1 = tg.last_message(101)
    assert page1 is not None
    _assert_callback_data_under_telegram_limit(page1)
    assert "페이지 2/" in page1["text"]
    assert "ob:gp:0" in _callbacks(page1)

    # Pressing page indicator (noop) acknowledges callback without sending/editing an empty message
    sent_before = len(tg.sent)
    tg.push_callback(101, "ob:noop")
    _pump(db, bot, tg, clock, monkeypatch)
    assert len(tg.sent) == sent_before

    # Open 공과대학 department list, toggle 전기전자공학부 (407) and 컴퓨터공학부 (775)
    tg.push_callback(101, f"ob:g:{eng_group.index}:0")
    _pump(db, bot, tg, clock, monkeypatch)
    eng_msg = tg.last_message(101)
    assert eng_msg is not None
    _assert_callback_data_under_telegram_limit(eng_msg)
    assert "공과대학" in eng_msg["text"]
    assert f"ob:bt:{eng_group.index}:0:407" in _callbacks(eng_msg)

    tg.push_callback(101, f"ob:bt:{eng_group.index}:0:407")
    _pump(db, bot, tg, clock, monkeypatch)
    tg.push_callback(101, f"ob:bt:{eng_group.index}:0:775")
    _pump(db, bot, tg, clock, monkeypatch)
    eng_after = tg.last_message(101)
    assert eng_after is not None
    assert {407, 775}.issubset(db.user(101).boards)
    assert "✅ 전기전자공학부" in _texts(eng_after)
    assert "✅ 컴퓨터공학부" in _texts(eng_after)

    # Return to college overview and confirm count badge updated for 공과대학
    back_cb = f"ob:gp:{eng_group.index // COLLEGES_PER_PAGE}"
    assert back_cb in _callbacks(eng_after)
    tg.push_callback(101, back_cb)
    _pump(db, bot, tg, clock, monkeypatch)
    overview_after = tg.last_message(101)
    assert overview_after is not None
    assert f"✅ 공과대학 (2/{len(eng_group.boards)})" in _texts(overview_after)

    # Open 대학 공통 and verify board-level pagination (page 0 -> page 1)
    tg.push_callback(101, f"ob:g:{uni_group.index}:0")
    _pump(db, bot, tg, clock, monkeypatch)
    uni_p0 = tg.last_message(101)
    assert uni_p0 is not None
    assert f"ob:g:{uni_group.index}:1" in _callbacks(uni_p0)
    tg.push_callback(101, f"ob:g:{uni_group.index}:1")
    _pump(db, bot, tg, clock, monkeypatch)
    uni_p1 = tg.last_message(101)
    assert uni_p1 is not None
    _assert_callback_data_under_telegram_limit(uni_p1)
    assert "페이지 2/2" in uni_p1["text"]
    assert f"ob:g:{uni_group.index}:0" in _callbacks(uni_p1)

    # Bulk select / deselect within a college and restore defaults
    tg.push_callback(101, f"ob:ga:{eng_group.index}:0")
    _pump(db, bot, tg, clock, monkeypatch)
    assert eng_group.board_ids.issubset(db.user(101).boards)

    tg.push_callback(101, f"ob:gn:{eng_group.index}:0")
    _pump(db, bot, tg, clock, monkeypatch)
    assert db.user(101).boards.isdisjoint(eng_group.board_ids)

    tg.push_callback(101, "ob:boards:default")
    _pump(db, bot, tg, clock, monkeypatch)
    assert db.user(101).boards == default_board_ids(config["feeds"])


def test_boards_command_allows_changing_department_subscriptions_later(db, config, monkeypatch):
    clock = VirtualClock()
    tg = FakeTelegramClient(clock=clock.time)
    bot = Bot(db, config, set())
    groups = group_boards_by_college(config["feeds"], enabled_only=True)
    social_group = next(g for g in groups if g.name == "사회과학대학")

    # Existing user starts with original subscriptions and a pending queued notice for 235
    with db.transaction():
        db.save(User(chat_id=202, boards={234, 235, 775}))
        db.enqueue(202, "n-235", "notice:0", {"text": "장학"}, due=clock.time() + 3600, board=235)

    # /boards opens paged college picker
    tg.push_message(202, "/boards")
    _pump(db, bot, tg, clock, monkeypatch)
    menu = tg.last_message(202)
    assert menu is not None
    assert "구독 게시판 관리" in menu["text"]
    assert "br:gp:1" in _callbacks(menu)

    # Open 사회과학대학, enable 경제학과 (423)
    tg.push_callback(202, f"br:g:{social_group.index}:0")
    _pump(db, bot, tg, clock, monkeypatch)
    tg.push_callback(202, f"br:bt:{social_group.index}:0:423")
    _pump(db, bot, tg, clock, monkeypatch)
    assert db.user(202).boards == {234, 235, 775, 423}

    # Bulk enable all 사회과학대학 boards, then disable them
    tg.push_callback(202, f"br:ga:{social_group.index}:0")
    _pump(db, bot, tg, clock, monkeypatch)
    assert social_group.board_ids.issubset(db.user(202).boards)
    tg.push_callback(202, f"br:gn:{social_group.index}:0")
    _pump(db, bot, tg, clock, monkeypatch)
    assert db.user(202).boards == {234, 235, 775}

    # Unsubscribe board 235 via /boards -> pending delivery for 235 is cancelled
    tg.push_callback(202, "br:bt:0:0:235")
    _pump(db, bot, tg, clock, monkeypatch)
    assert db.user(202).boards == {234, 775}
    status = db.db.execute("SELECT status FROM deliveries WHERE notice='n-235'").fetchone()[0]
    assert status == "cancelled"

    # Malformed board picker callbacks degrade gracefully
    for bad in ("br:gp:abc", "br:g:999:0", "br:bt:0:0:notint", "br:ga:999:0"):
        tg.push_callback(202, bad)
        _pump(db, bot, tg, clock, monkeypatch)
        msg = tg.last_message(202)
        assert msg is not None and "만료" in msg["text"]


@pytest.mark.parametrize("with_original_due", [False, True])
def test_schema_migration_v3_to_v4_preserves_all_rows_and_subscriptions(
    tmp_path, config, monkeypatch, with_original_due
):
    """Migrate a real v3 DB (with and without outbox.original_due) to v4 preserving every row."""
    path = tmp_path / f"v3_{with_original_due}.sqlite3"
    conn = sqlite3.connect(path)
    try:
        outbox_cols = (
            "delivery_id INTEGER PRIMARY KEY REFERENCES deliveries ON DELETE CASCADE, "
            "payload TEXT NOT NULL, due REAL NOT NULL, attempts INTEGER NOT NULL DEFAULT 0"
            + (", original_due REAL" if with_original_due else "")
        )
        conn.executescript(
            f"""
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
            CREATE TABLE outbox ({outbox_cols});
            CREATE INDEX ready ON outbox(due, delivery_id);
            CREATE TABLE checkpoint (key TEXT PRIMARY KEY, value TEXT NOT NULL);
            CREATE TABLE runs (at REAL NOT NULL, counts TEXT NOT NULL);
            CREATE INDEX users_active_batch ON users(status, consent_at, last_batch);
            CREATE INDEX notices_board ON notices(board);
            CREATE INDEX deliveries_sent_at ON deliveries(status, sent_at);
            PRAGMA user_version=3;
            """
        )

        profile_json = empty_profile_snapshot().model_dump_json()
        orig_eight = "[234, 235, 237, 238, 240, 247, 775, 4083]"
        conn.execute(
            "INSERT INTO users VALUES (10,'active','컴공 3학년',?,?,?,0,"
            '\'{"onboarding":{"done":true}}\',100.0,50.0,100.0,100.0,0,23,7)',
            (profile_json, orig_eight, '["장학","인턴"]'),
        )
        conn.execute(
            "INSERT INTO users VALUES (20,'paused','',?,?,?,0,'{}',200.0,60.0,200.0,200.0,10.0,NULL,NULL)",
            (profile_json, "[234, 775]", "[]"),
        )
        conn.execute(
            "INSERT INTO users VALUES (30,'blocked','',?,?,?,0,"
            '\'{"deactivated_reason":"blocked"}\',300.0,0,300.0,300.0,0,NULL,NULL)',
            (profile_json, "[240]", '["취업"]'),
        )
        conn.execute("INSERT INTO notices VALUES ('234:1:h1',234,'https://www.konkuk.ac.kr/1','학사 공지','h1','{}')")
        conn.execute("INSERT INTO notices VALUES ('775:2:h2',775,'https://cse.konkuk.ac.kr/2','컴공 공지','h2','{}')")
        conn.execute("INSERT INTO deliveries VALUES (1,10,'234:1:h1','notice:0',234,'pending',NULL)")
        conn.execute("INSERT INTO deliveries VALUES (2,20,'775:2:h2','notice:0',775,'sent',555.0)")
        if with_original_due:
            conn.execute('INSERT INTO outbox VALUES (1,\'{"text":"hello"}\',999.0,1,900.0)')
        else:
            conn.execute('INSERT INTO outbox VALUES (1,\'{"text":"hello"}\',999.0,1)')
        conn.execute("INSERT INTO checkpoint VALUES ('offset','77')")
        conn.execute('INSERT INTO checkpoint VALUES (\'crawl\',\'{"seen_ids":{"234:1":"2026-12-01"}}\')')
        conn.execute('INSERT INTO runs VALUES (500.0,\'{"sent":3,"failed":0}\')')
        conn.commit()

        tables = ("users", "notices", "deliveries", "outbox", "checkpoint", "runs")
        before = {t: conn.execute(f"SELECT * FROM {t} ORDER BY rowid").fetchall() for t in tables}

        # Open twice to confirm idempotent migration and full row preservation
        for _ in range(2):
            conn.close()
            conn = sqlite3.connect(path)
            store = SQLiteStorage(conn)
            assert conn.execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION
            assert not conn.execute("PRAGMA foreign_key_check").fetchall()
            for table, rows in before.items():
                after = conn.execute(f"SELECT * FROM {table} ORDER BY rowid").fetchall()
                assert len(after) == len(rows)
                assert [tuple(r[: len(rows[0])]) for r in after] == rows

        # Verify existing users kept their exact subscriptions & attributes
        u10 = store.user(10)
        u20 = store.user(20)
        u30 = store.user(30)
        assert u10 is not None and u10.boards == {234, 235, 237, 238, 240, 247, 775, 4083}
        assert u10.keywords == ["장학", "인턴"]
        assert (u10.quiet_start, u10.quiet_end) == (23, 7)
        assert u20 is not None and u20.boards == {234, 775} and u20.status == "paused"
        assert u30 is not None and u30.boards == {240} and u30.status == "blocked"
        assert store.get("offset") == 77

        # Verify processed_updates table works and existing user can add new board via /boards without losing old ones
        with store.transaction():
            assert store.mark_update_processed(100) is True
            assert store.mark_update_processed(100) is False
            assert store.is_update_processed(100) is True

        bot = Bot(store, config, set())
        groups = group_boards_by_college(config["feeds"], enabled_only=True)
        eng_group = next(g for g in groups if g.name == "공과대학")
        asyncio.run(
            bot.handle(
                {
                    "update_id": 78,
                    "callback_query": {
                        "id": "cb1",
                        "data": f"br:bt:{eng_group.index}:0:407",
                        "from": {"id": 10},
                        "message": {"chat": {"id": 10, "type": "private"}, "message_id": 10},
                    },
                }
            )
        )
        u10_after = store.user(10)
        assert u10_after is not None
        assert u10_after.boards == {234, 235, 237, 238, 240, 247, 775, 4083, 407}
    finally:
        conn.close()
