"""Stage 1 unit tests: guided onboarding, /settings, /mute, /help, unknown commands, 403/deleted chats."""

import asyncio
import sqlite3
import time
from datetime import datetime
from unittest.mock import AsyncMock, patch

import pytest

from ku_notice_monitor import service
from ku_notice_monitor.bot import Bot
from ku_notice_monitor.config import load_config
from ku_notice_monitor.matcher import keyword_fallback
from ku_notice_monitor.profile import ProfileResolutionError, empty_profile_snapshot
from ku_notice_monitor.profile_models import ProfileSnapshot
from ku_notice_monitor.storage import SCHEMA_VERSION, SQLiteStorage, User
from ku_notice_monitor.transport import Transport
from ku_notice_monitor.util import (
    KST,
    format_quiet_hours,
    is_quiet_now,
    next_unmuted_timestamp,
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


def _pump_once(db: SQLiteStorage, bot: Bot, tg: FakeTelegramClient, clock: VirtualClock, monkeypatch) -> Transport:
    monkeypatch.setattr(time, "time", clock.time)
    monkeypatch.setattr(time, "monotonic", clock.monotonic)
    monkeypatch.setattr(asyncio, "sleep", clock.sleep)
    transport = Transport(db, tg.call, clock.monotonic() + 60.0)

    async def _run() -> None:
        await transport.poll(bot)
        await transport.drain()

    asyncio.run(_run())
    return transport


def _button_callbacks(payload: dict) -> list[str]:
    rows = payload.get("reply_markup", {}).get("inline_keyboard", [])
    return [btn["callback_data"] for row in rows for btn in row]


def _button_texts(payload: dict) -> list[str]:
    rows = payload.get("reply_markup", {}).get("inline_keyboard", [])
    return [btn["text"] for row in rows for btn in row]


def test_guided_onboarding_flow_end_to_end(db, config, make_article, monkeypatch):
    clock = VirtualClock()
    tg = FakeTelegramClient(clock=clock.time)
    bot = Bot(db, config, set())

    # Seed cached recent notices across two boards for Step 3 preview
    art_urgent = make_article(id="101", board_id=234, board_name="학사공지", title="2026학년도 필수 등록금 납부 안내")
    art_scholar = make_article(id="102", board_id=235, board_name="장학공지", title="국가장학금 및 인턴 장학 신청 안내")
    art_other = make_article(id="103", board_id=240, board_name="일반공지", title="캠퍼스 행사 안내")
    with db.transaction():
        for art in (art_urgent, art_scholar, art_other):
            db.cache(service.version(art), art, keyword_fallback(art, {}).model_dump(mode="json"))

    # Step 0: /start -> privacy intro + consent button
    tg.push_message(10, "/start")
    _pump_once(db, bot, tg, clock, monkeypatch)
    intro = tg.last_message(10)
    assert intro is not None
    assert "OpenAI" in intro["text"]
    assert "consent" in _button_callbacks(intro)
    assert db.user(10) is None

    # Click consent -> Step 1: board multi-select with checkmarks
    tg.push_callback(10, "consent")
    _pump_once(db, bot, tg, clock, monkeypatch)
    step1 = tg.last_message(10)
    assert step1 is not None
    assert "1/3단계" in step1["text"]
    assert any(text.startswith("✅ ") for text in _button_texts(step1))

    # Clear all boards, attempt next -> blocked with Korean warning
    tg.push_callback(10, "ob:boards:none")
    _pump_once(db, bot, tg, clock, monkeypatch)
    assert db.user(10).boards == set()
    tg.push_callback(10, "ob:step:interests")
    _pump_once(db, bot, tg, clock, monkeypatch)
    warn = tg.last_message(10)
    assert warn is not None and "최소 1개 이상" in warn["text"]

    # Pick specific boards (234 학사공지, 235 장학공지) and verify checkmark toggles
    tg.push_callback(10, "ob:board:234")
    _pump_once(db, bot, tg, clock, monkeypatch)
    tg.push_callback(10, "ob:board:235")
    _pump_once(db, bot, tg, clock, monkeypatch)
    step1_updated = tg.last_message(10)
    assert step1_updated is not None
    assert db.user(10).boards == {234, 235}
    assert "✅ 학사공지" in _button_texts(step1_updated)
    assert "✅ 장학공지" in _button_texts(step1_updated)
    assert "▫️ 일반공지" in _button_texts(step1_updated)

    # Proceed to Step 2: keywords + short profile
    tg.push_callback(10, "ob:step:interests")
    _pump_once(db, bot, tg, clock, monkeypatch)
    step2 = tg.last_message(10)
    assert step2 is not None and "2/3단계" in step2["text"]

    # Toggle preset keyword + enter custom keywords
    tg.push_callback(10, "ob:kw:장학")
    _pump_once(db, bot, tg, clock, monkeypatch)
    assert "장학" in db.user(10).keywords

    tg.push_callback(10, "ob:input:keywords")
    _pump_once(db, bot, tg, clock, monkeypatch)
    tg.push_message(10, "인턴, 현장실습")
    _pump_once(db, bot, tg, clock, monkeypatch)
    assert set(db.user(10).keywords) == {"장학", "인턴", "현장실습"}

    # Enter short profile during onboarding
    tg.push_callback(10, "ob:input:profile")
    _pump_once(db, bot, tg, clock, monkeypatch)
    with patch(
        "ku_notice_monitor.bot.resolve_profile_snapshot",
        new_callable=AsyncMock,
        return_value=ProfileSnapshot(summary="컴퓨터공학부 3학년 재학"),
    ):
        tg.push_message(10, "컴퓨터공학부 3학년 재학, 장학금 관심")
        _pump_once(db, bot, tg, clock, monkeypatch)
    assert db.user(10).profile.summary == "컴퓨터공학부 3학년 재학"

    # Proceed to Step 3: preview matching recent notices
    tg.push_callback(10, "ob:step:preview")
    _pump_once(db, bot, tg, clock, monkeypatch)
    step3 = tg.last_message(10)
    assert step3 is not None
    assert "3/3단계" in step3["text"]
    assert "등록금 납부 안내" in step3["text"]
    assert "국가장학금" in step3["text"]
    assert "캠퍼스 행사 안내" not in step3["text"]  # unselected board 240 excluded
    assert "ob:confirm" in _button_callbacks(step3)

    # Step 4: confirm onboarding
    tg.push_callback(10, "ob:confirm")
    _pump_once(db, bot, tg, clock, monkeypatch)
    done = tg.last_message(10)
    assert done is not None
    assert "설정이 완료되었습니다" in done["text"]
    assert "/settings" in done["text"]
    user = db.user(10)
    assert user is not None
    assert user.status == "active"
    assert user.followups["onboarding"]["done"] is True
    assert tg.callback_answers  # every callback acknowledged


def test_onboarding_preview_empty_and_zero_matches(db, config, make_article, monkeypatch):
    clock = VirtualClock()
    tg = FakeTelegramClient(clock=clock.time)
    bot = Bot(db, config, set())

    with db.transaction():
        db.save(User(chat_id=20, boards={240}))

    # Empty DB preview
    tg.push_message(20, "/start")
    _pump_once(db, bot, tg, clock, monkeypatch)
    tg.push_callback(20, "ob:step:preview")
    _pump_once(db, bot, tg, clock, monkeypatch)
    empty_preview = tg.last_message(20)
    assert empty_preview is not None
    assert "아직 수집된 최근 공지가 없어" in empty_preview["text"]

    # Add a notice on board 240 that doesn't match user's keywords -> zero-match message with sample title
    art = make_article(id="201", board_id=240, board_name="일반공지", title="교내 동아리 홍보 행사")
    with db.transaction():
        db.cache(service.version(art), art, keyword_fallback(art, {}).model_dump(mode="json"))

    tg.push_callback(20, "ob:step:preview")
    _pump_once(db, bot, tg, clock, monkeypatch)
    zero_preview = tg.last_message(20)
    assert zero_preview is not None
    assert "직접 일치한 공지는 없습니다" in zero_preview["text"]
    assert "교내 동아리 홍보 행사" in zero_preview["text"]


def test_settings_hub_and_editing_later(db, config, monkeypatch):
    clock = VirtualClock()
    tg = FakeTelegramClient(clock=clock.time)
    bot = Bot(db, config, set())

    with db.transaction():
        db.save(User(chat_id=30, boards={234, 235}, keywords=["장학"]))

    tg.push_message(30, "/settings")
    _pump_once(db, bot, tg, clock, monkeypatch)
    home = tg.last_message(30)
    assert home is not None
    assert "구독 설정" in home["text"]
    assert "settings:boards" in _button_callbacks(home)
    assert "settings:mute" in _button_callbacks(home)

    # Toggle board via settings
    tg.push_callback(30, "settings:boards")
    _pump_once(db, bot, tg, clock, monkeypatch)
    tg.push_callback(30, "board:235")
    _pump_once(db, bot, tg, clock, monkeypatch)
    assert db.user(30).boards == {234}

    # Toggle preset keyword, add custom, clear all
    tg.push_callback(30, "settings:keywords")
    _pump_once(db, bot, tg, clock, monkeypatch)
    tg.push_callback(30, "skw:취업")
    _pump_once(db, bot, tg, clock, monkeypatch)
    assert set(db.user(30).keywords) == {"장학", "취업"}

    tg.push_callback(30, "settings:input:keywords")
    _pump_once(db, bot, tg, clock, monkeypatch)
    tg.push_message(30, "인공지능, -장학")
    _pump_once(db, bot, tg, clock, monkeypatch)
    assert set(db.user(30).keywords) == {"취업", "인공지능"}

    tg.push_callback(30, "settings:kw:clear")
    _pump_once(db, bot, tg, clock, monkeypatch)
    assert db.user(30).keywords == []

    # Toggle pause/resume from settings
    tg.push_callback(30, "settings:toggle_pause")
    _pump_once(db, bot, tg, clock, monkeypatch)
    assert db.user(30).status == "paused"
    tg.push_callback(30, "settings:toggle_pause")
    _pump_once(db, bot, tg, clock, monkeypatch)
    assert db.user(30).status == "active"

    # Settings mute preset and off
    tg.push_callback(30, "settings:mute")
    _pump_once(db, bot, tg, clock, monkeypatch)
    tg.push_callback(30, "mute:23:7")
    _pump_once(db, bot, tg, clock, monkeypatch)
    assert (db.user(30).quiet_start, db.user(30).quiet_end) == (23, 7)

    tg.push_callback(30, "mute:off")
    _pump_once(db, bot, tg, clock, monkeypatch)
    assert (db.user(30).quiet_start, db.user(30).quiet_end) == (None, None)


def test_mute_command_parsing_and_quiet_hours_delivery(db, config, make_article, monkeypatch):
    # Pure helper checks
    assert parse_quiet_hours("23 07") == (23, 7)
    assert parse_quiet_hours("23:00-07:00") == (23, 7)
    assert parse_quiet_hours("22시 ~ 8시") == (22, 8)
    assert parse_quiet_hours("10 10") is None
    assert parse_quiet_hours("25 7") is None
    assert parse_quiet_hours("abc") is None
    assert format_quiet_hours(23, 7) == "23:00 ~ 07:00 (KST)"
    assert format_quiet_hours(None, None) == "꺼짐"

    late_night = datetime(2026, 12, 19, 23, 30, tzinfo=KST)
    early_morning = datetime(2026, 12, 20, 6, 15, tzinfo=KST)
    daytime = datetime(2026, 12, 20, 14, 0, tzinfo=KST)
    assert is_quiet_now(late_night, 23, 7) is True
    assert is_quiet_now(early_morning, 23, 7) is True
    assert is_quiet_now(daytime, 23, 7) is False
    expected_unmute = datetime(2026, 12, 20, 7, 0, tzinfo=KST).timestamp()
    assert next_unmuted_timestamp(late_night, 23, 7) == expected_unmute
    assert next_unmuted_timestamp(early_morning, 23, 7) == expected_unmute
    assert next_unmuted_timestamp(daytime, 23, 7) == 0.0

    # Same-day quiet window (09~18)
    work_hour = datetime(2026, 12, 20, 11, 0, tzinfo=KST)
    assert next_unmuted_timestamp(work_hour, 9, 18) == datetime(2026, 12, 20, 18, 0, tzinfo=KST).timestamp()

    # Bot /mute command + notice scheduling during quiet hours
    clock = VirtualClock(now=late_night.timestamp())
    tg = FakeTelegramClient(clock=clock.time)
    bot = Bot(db, config, set())
    with db.transaction():
        db.save(User(chat_id=40, boards={234}))

    with patch("ku_notice_monitor.bot.now_kst", return_value=late_night):
        tg.push_message(40, "/mute 23 07")
        _pump_once(db, bot, tg, clock, monkeypatch)
    assert (db.user(40).quiet_start, db.user(40).quiet_end) == (23, 7)
    # Reply to /mute was delivered immediately despite quiet hours
    assert tg.sent and "23:00 ~ 07:00" in tg.sent[-1].payload["text"]

    # Invalid /mute format gives clear guidance without clearing existing quiet hours
    with patch("ku_notice_monitor.bot.now_kst", return_value=late_night):
        tg.push_message(40, "/mute invalid")
        _pump_once(db, bot, tg, clock, monkeypatch)
    assert (db.user(40).quiet_start, db.user(40).quiet_end) == (23, 7)
    assert "형식을 인식하지 못했습니다" in tg.last_message(40)["text"]

    # Enqueue an urgent notice during quiet hours -> held until 07:00 KST, plus a future reminder
    article = make_article(id="401", board_id=234, title="필수 등록금 납부")
    future_reminder_due = datetime(2026, 12, 25, 9, 0, tzinfo=KST).timestamp()
    with patch("ku_notice_monitor.service.now_kst", return_value=late_night):
        with db.transaction():
            service.queue_for_user(db, db.user(40), [article], {}, config, {})
            db.enqueue(40, "rem-1", "reminder:1", {"text": "future reminder"}, due=future_reminder_due, board=234)

    pending = db.next_message()
    assert pending is not None
    assert pending.ready == expected_unmute

    # Turning mute off releases the held notice immediately while preserving future reminder due
    with patch("ku_notice_monitor.bot.now_kst", return_value=late_night):
        tg.push_message(40, "/mute off")
        _pump_once(db, bot, tg, clock, monkeypatch)
    assert (db.user(40).quiet_start, db.user(40).quiet_end) == (None, None)
    # The held notice should have been drained during _pump_once, leaving only the future reminder!
    remaining = db.next_message()
    assert remaining is not None
    assert remaining.ready == future_reminder_due
    assert any("등록금 납부" in call.payload.get("text", "") for call in tg.sent)


def test_unknown_commands_free_text_and_expired_callbacks(db, config, monkeypatch):
    clock = VirtualClock()
    tg = FakeTelegramClient(clock=clock.time)
    bot = Bot(db, config, set())
    with db.transaction():
        db.save(User(chat_id=50, boards={234}))

    tg.push_message(50, "/unknown_cmd")
    _pump_once(db, bot, tg, clock, monkeypatch)
    msg = tg.last_message(50)
    assert msg is not None
    assert "알 수 없는 명령어" in msg["text"]
    assert "/unknown_cmd" in msg["text"]
    assert "settings:home" in _button_callbacks(msg)

    tg.push_message(50, "그냥 아무 말이나 입력")
    _pump_once(db, bot, tg, clock, monkeypatch)
    free = tg.last_message(50)
    assert free is not None
    assert "/settings" in free["text"]

    tg.push_callback(50, "expired:button:xyz")
    _pump_once(db, bot, tg, clock, monkeypatch)
    exp = tg.last_message(50)
    assert exp is not None
    assert "만료" in exp["text"]

    # Profile error during onboarding offers skip-to-preview button
    tg.push_message(50, "/start")
    _pump_once(db, bot, tg, clock, monkeypatch)
    tg.push_callback(50, "ob:input:profile")
    _pump_once(db, bot, tg, clock, monkeypatch)
    with patch("ku_notice_monitor.bot.resolve_profile_snapshot", side_effect=ProfileResolutionError()):
        tg.push_message(50, "컴퓨터공학부 2학년")
        _pump_once(db, bot, tg, clock, monkeypatch)
    err = tg.last_message(50)
    assert err is not None
    assert "분석에 실패" in err["text"]
    assert "ob:step:preview" in _button_callbacks(err)


def test_blocked_403_and_deleted_chats_auto_deactivate(db, config, monkeypatch):
    clock = VirtualClock()
    tg = FakeTelegramClient(clock=clock.time)
    bot = Bot(db, config, set())

    with db.transaction():
        db.save(User(chat_id=61, boards={234}))
        db.save(User(chat_id=62, boards={234}))
        db.save(User(chat_id=63, boards={234}))
        db.save(User(chat_id=64, boards={234}))
        for cid in (61, 62, 63, 64):
            db.enqueue(cid, "n1", "notice:0", {"text": "공지 1"}, board=234)
            db.enqueue(cid, "n2", "notice:0", {"text": "공지 2"}, board=234)

    tg.mark_blocked(61)
    tg.mark_deleted(62, code=400, description="Bad Request: chat not found")
    tg.mark_deleted(63, code=403, description="Forbidden: user is deactivated")

    transport = _pump_once(db, bot, tg, clock, monkeypatch)

    u61 = db.user(61)
    u62 = db.user(62)
    u63 = db.user(63)
    u64 = db.user(64)
    assert u61.status == "blocked" and u61.followups["deactivated_reason"] == "blocked"
    assert u62.status == "blocked" and u62.followups["deactivated_reason"] == "deleted_chat"
    assert u63.status == "blocked" and u63.followups["deactivated_reason"] == "deleted_chat"
    assert u64.status == "active"
    assert transport.counts["blocked"] == 3
    assert transport.counts["sent"] == 2  # both notices delivered to active user 64
    assert db.stats()["pending"] == 0  # cancelled remaining queued notices for deactivated users

    # Also test auto-deactivation during poll() when sending a transient reply to a deleted chat
    with db.transaction():
        db.save(User(chat_id=65, boards={234}))
    tg.mark_deleted(65, code=400, description="Bad Request: chat was deleted")
    tg.push_message(65, "/help")
    _pump_once(db, bot, tg, clock, monkeypatch)
    assert db.user(65).status == "blocked"
    assert db.user(65).followups["deactivated_reason"] == "deleted_chat"

    # Returning previously blocked user can re-onboard to active
    tg.blocked_chats.discard(61)
    tg.push_message(61, "/start")
    _pump_once(db, bot, tg, clock, monkeypatch)
    assert db.user(61).status == "paused"
    tg.push_callback(61, "ob:confirm")
    _pump_once(db, bot, tg, clock, monkeypatch)
    assert db.user(61).status == "active"


def test_schema_migration_v1_to_v3(tmp_path):
    path = tmp_path / "v1.sqlite"
    conn = sqlite3.connect(path)
    try:
        conn.executescript(
            """
            CREATE TABLE users (
              chat_id INTEGER PRIMARY KEY, status TEXT NOT NULL CHECK(status IN ('active','paused','blocked')),
              profile_text TEXT NOT NULL, profile TEXT NOT NULL, boards TEXT NOT NULL, keywords TEXT NOT NULL,
              awaiting_profile INTEGER NOT NULL, followups TEXT NOT NULL, consent_at REAL NOT NULL,
              last_batch REAL NOT NULL, created_at REAL NOT NULL, updated_at REAL NOT NULL,
              next_send REAL NOT NULL DEFAULT 0);
            CREATE TABLE notices (
              version TEXT PRIMARY KEY, board INTEGER NOT NULL, url TEXT,
              title TEXT, hash TEXT, analysis TEXT NOT NULL);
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
            PRAGMA user_version=1;
            """
        )
        conn.execute(
            "INSERT INTO users VALUES (1,'active','',?,'[234]','[]',0,'{}',1.0,0,1.0,1.0,0)",
            (empty_profile_snapshot().model_dump_json(),),
        )
        conn.executescript("""
            INSERT INTO users SELECT 2,'paused','sample',profile,'[234,235]','["grant"]',1,'{}',2,3,4,5,6
                FROM users WHERE chat_id=1;
            INSERT INTO notices VALUES ('234:1:h',234,'url','title','h','{}');
            INSERT INTO deliveries VALUES (11,1,'234:1:h','notice:0',234,'pending',NULL);
            INSERT INTO deliveries VALUES (12,2,'234:1:h','notice:0',234,'sent',123);
            INSERT INTO outbox VALUES (11,'{"text":"sample"}',123,2);
            INSERT INTO checkpoint VALUES ('offset','42');
            INSERT INTO runs VALUES (10,'{"sent":1}');
        """)
        tables = ("users", "notices", "deliveries", "outbox", "checkpoint", "runs")
        before = {t: conn.execute(f"SELECT * FROM {t} ORDER BY rowid").fetchall() for t in tables}
        for _ in range(2):
            conn.close()
            conn = sqlite3.connect(path)
            store = SQLiteStorage(conn)
            assert conn.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
            assert conn.execute("PRAGMA busy_timeout").fetchone()[0] == 5000
            assert not conn.execute("PRAGMA foreign_key_check").fetchall()
            for table, rows in before.items():
                after = conn.execute(f"SELECT * FROM {table} ORDER BY rowid")
                assert [tuple(row[:len(rows[0])]) for row in after] == rows
            assert store.user(2).boards == {234, 235}
        store = SQLiteStorage(conn)
        assert conn.execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION
        user = store.user(1)
        assert user is not None
        assert user.quiet_start is None and user.quiet_end is None
    finally:
        conn.close()


def test_concurrent_drains_send_once_and_defer_at_dispatch(db):
    from ku_notice_monitor.transport import Transport

    sent = []

    async def send(method, payload):
        await asyncio.sleep(0)
        sent.append(payload["chat_id"])

    async def run():
        await asyncio.gather(*(Transport(db, send, time.monotonic() + 3).drain() for _ in range(2)))

    with db.transaction():
        db.save(User(chat_id=1, boards={234}))
        db.save(User(chat_id=2, boards={234}, quiet_start=23, quiet_end=7))
        for cid in (1, 2):
            db.enqueue(cid, "a", "notice:0", {"text": "a"})
    night = datetime.fromtimestamp(time.time(), KST).replace(hour=23, minute=30)
    with patch("ku_notice_monitor.transport.now_kst", return_value=night):
        asyncio.run(run())
    assert sent == [1]
    assert db.next_message().ready == next_unmuted_timestamp(night, 23, 7)
    assert db.stats()["pending"] == 1


def test_mute_change_preserves_retry_and_reminder(db):
    with db.transaction():
        db.save(User(chat_id=1, boards={234}))
        db.enqueue(1, "a", "notice:0", {})
        db.finish(db.next_message(), 10, retry=100)
        db.enqueue(1, "b", "reminder:1", {}, due=150)
        db.reschedule_quiet(1, 20, 300)
        db.reschedule_quiet(1, 21, 200)
        assert db.next_message().ready == 200
        db.reschedule_quiet(1, 22, 0)
        assert [r[0] for r in db.db.execute("SELECT due FROM outbox ORDER BY due")] == [100, 150]


def test_ambiguous_and_transient_errors_do_not_deactivate():
    from ku_notice_monitor.notifier import _error_from_response

    assert not _error_from_response(403, {}).blocked
    assert not _error_from_response(400, {"description": "not enough rights"}).blocked
    for status in (429, 503):
        assert not _error_from_response(status, {"error_code": 403, "description": "bot was blocked"}).blocked
