"""All Telegram, OpenAI and feed interactions are local fakes."""

import asyncio
import json
import sqlite3
import time
from unittest.mock import AsyncMock, patch

import pytest

from ku_notice_monitor import service
from ku_notice_monitor.bot import Bot
from ku_notice_monitor.config import load_config
from ku_notice_monitor.feeds import FeedBatch, FeedStatus
from ku_notice_monitor.followups import notice_ref, track_notices
from ku_notice_monitor.matcher import keyword_fallback
from ku_notice_monitor.notifier import TelegramDeliveryError, _error_from_response
from ku_notice_monitor.openai_classifier import AnalysisOutcome
from ku_notice_monitor.profile import ProfileResolutionError
from ku_notice_monitor.profile_models import ProfileSnapshot
from ku_notice_monitor.state import _initial_state, enqueue_delivery, mark_as_seen
from ku_notice_monitor.storage import SCHEMA_VERSION, SQLiteStorage, User, migrate, open_storage
from ku_notice_monitor.transport import Transport
from ku_notice_monitor.util import now_kst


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


def add(db, cid=1, **kwargs):
    user = User(chat_id=cid, boards={234}, **kwargs)
    with db.transaction():
        db.save(user)
    return user


def update(uid, text="", cid=1, callback=None):
    message = {"chat": {"id": cid, "type": "private"}, "message_id": 23, "text": text, "from": {"id": cid}}
    if callback:
        return {
            "update_id": uid,
            "callback_query": {"id": "q", "data": callback, "message": message, "from": {"id": cid}},
        }
    return {"update_id": uid, "message": message}


def test_storage_version_restart_lock_and_rollback(tmp_path, monkeypatch):
    path = tmp_path / "private" / "state.sqlite3"
    monkeypatch.setenv("DATABASE_PATH", str(path))
    with open_storage() as db:
        assert db.db.execute("pragma user_version").fetchone()[0] == SCHEMA_VERSION
        add(db)
        with pytest.raises(BlockingIOError), open_storage():
            pass
        with pytest.raises(RuntimeError), db.transaction():
            db.delete(1)
            raise RuntimeError()
        with db.transaction():
            assert db.enqueue(1, "article", "urgent", {"text": "one"})
            assert not db.enqueue(1, "article", "urgent", {"text": "two"})
    with open_storage() as db:
        assert db.next_message().payload["text"] == "one"
        db.finish(db.next_message(), time.time())
        assert not db.enqueue(1, "article", "urgent", {})
        assert db.enqueue(1, "article", "reminder", {})
        db.db.execute("pragma user_version=100")
        with pytest.raises(ValueError):
            migrate(db.db)
    assert path.stat().st_mode & 0o077 == 0
    assert path.with_name(path.name + ".lockfile").stat().st_mode & 0o777 == 0o600


def test_consent_commands_and_stop(db, config, caplog):
    bot = Bot(db, config, set())

    def send(uid, text="", **kwargs):
        return asyncio.run(bot.handle(update(uid, text, **kwargs)))

    assert "OpenAI" in send(1, "/start").payload["text"]
    assert send(2, "/profile secret").payload["reply_markup"]
    assert not db.user(1)
    assert send(3, callback="consent").callback == "q"
    assert db.user(1).consent_at
    send(4, "/profile")
    assert db.user(1).awaiting_profile
    with patch(
        "ku_notice_monitor.bot.resolve_profile_snapshot",
        new_callable=AsyncMock,
        return_value=ProfileSnapshot(summary="테스트"),
    ) as resolve:
        send(5, "테스트학과 2학년")
        send(6, "/profile 테스트학과 2학년")
        resolve.assert_awaited_once()
        resolve.side_effect = ProfileResolutionError()
        send(7, "/profile changed")
    assert db.user(1).profile_text == "테스트학과 2학년"
    assert db.user(1).profile.summary == "테스트"
    assert "테스트학과" not in caplog.text
    send(8, "/boards")
    send(9, callback="board:234")
    send(9, callback="board:234")
    assert 234 not in db.user(1).boards
    send(10, "/keywords +AI")
    assert db.user(1).keywords == ["ai"]
    send(11, "/keywords -ai")
    assert not db.user(1).keywords
    send(12, "/pause")
    assert not db.active_ids()
    send(13, "/resume")
    assert db.active_ids() == [1]
    send(14, "/status")
    send(15, "/help")
    assert "삭제" in send(16, "/stop").payload["text"]
    for table in ("users", "deliveries", "outbox"):
        assert not db.db.execute(f"SELECT * FROM {table}").fetchall()
    assert db.get("offset") == 17


def test_admin_and_private_scope(db, config):
    bot = Bot(db, config, {999})
    add(db, profile_text="private-profile")
    add(db, 2, status="paused")
    forged = update(1, "/broadcast no", 999)
    forged["message"]["from"]["id"] = 2
    assert asyncio.run(bot.handle(forged)) is None
    assert "전용" in asyncio.run(bot.handle(update(2, "/broadcast no", 3))).payload["text"]
    assert not db.next_message()
    assert "전용" in asyncio.run(bot.handle(update(3, "/admin_stats", 3))).payload["text"]
    text = asyncio.run(bot.handle(update(4, "/admin_stats", 999))).payload["text"]
    assert "구독 1" in text and "private-profile" not in text
    asyncio.run(bot.handle(update(5, "/broadcast <hello>", 999)))
    assert db.stats()["pending"] == 1
    assert db.next_message().chat_id == 1
    assert "parse_mode" not in db.next_message().payload


def test_feedback_separate(db, config, make_classified):
    bot = Bot(db, config, set())
    item = make_classified(deadline="2030-01-01")
    ref = notice_ref(item.article.key)
    for cid in (1, 2):
        user = add(db, cid)
        track_notices(user.followups, [item], now_kst())
        db.save(user)
    for i, action in enumerate(("u", "n", "d"), 1):
        asyncio.run(bot.handle(update(i, callback=f"{action}:{ref}")))
    record = db.user(1).followups["tracked_notices"][ref]
    assert record["done_at"] and record["feedback"] == "not_relevant"
    assert not db.user(2).followups["tracked_notices"][ref]["done_at"]


def test_limits_and_budget(db, monkeypatch):
    clock = [1000.0]

    async def sleep(seconds):
        clock[0] += seconds

    sent = []

    async def api(method, payload):
        sent.append((payload["chat_id"], clock[0]))

    monkeypatch.setattr(time, "time", lambda: clock[0])
    monkeypatch.setattr(time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(asyncio, "sleep", sleep)
    for cid in (1, 2):
        add(db, cid)
        db.enqueue(cid, "a", "test", {})
        db.enqueue(cid, "b", "test", {})
    asyncio.run(Transport(db, api, 1000.5).drain())
    assert len(sent) == 2 and db.stats()["pending"] == 2
    asyncio.run(Transport(db, api, 1002).drain())
    assert len(sent) == 4 and db.next_message() is None
    assert sent[1][1] - sent[0][1] >= 0.03999
    assert sent[2][1] - sent[0][1] >= 1
    assert sent[3][1] - sent[1][1] >= 1


def test_429_retry_after_and_403(db):
    for cid in (1, 2):
        add(db, cid)
        db.enqueue(cid, "a", "test", {})
    limited = _error_from_response(429, {"parameters": {"retry_after": 90}})
    api = AsyncMock(side_effect=limited)
    start = time.time()
    asyncio.run(Transport(db, api, time.monotonic() + 1).drain())
    assert db.get("retry_after") >= start + 90 and db.stats()["failed"] == 1
    asyncio.run(Transport(db, api, time.monotonic() + 5).drain())
    api.assert_awaited_once()
    db.put("retry_after", 0)
    api.side_effect = _error_from_response(403, {"description": "Forbidden: bot was blocked by the user"})
    asyncio.run(Transport(db, api, time.monotonic() + 2).drain())
    assert db.user(2).status == "blocked" and db.user(1).status == "active"
    assert db.stats()["pending"] == 1


def test_transient_failure_and_poll(db, config):
    api = AsyncMock(side_effect=[[update(1, "/start"), update(2, callback="consent")], None, None])
    pump = Transport(db, api, time.monotonic() + 5)
    asyncio.run(pump.poll(Bot(db, config, set())))
    assert [c.args[0] for c in api.await_args_list] == ["getUpdates", "sendMessage", "answerCallbackQuery"]
    assert db.get("offset") == 3
    api.side_effect = TelegramDeliveryError("network")
    pump.next_chat.clear()
    asyncio.run(pump.drain())
    assert db.next_message().attempts == 1
    assert db.next_message().ready > time.time()


def test_migration_keeps_pending_and_never_replays(db, config, tmp_path, monkeypatch, make_article):
    from scripts.migrate_state import migrate_state

    monkeypatch.setenv("TELEGRAM_CHAT_ID", "123")
    config["profile_text"] = "테스트"
    state = _initial_state()
    article = make_article()
    mark_as_seen([article], state)
    sent, pending = enqueue_delivery(["sent", "pending"], state, kind="urgent", dedup_key="msg")
    state["delivery_history"][sent] = now_kst().isoformat()
    state["telegram_update_offset"] = 53
    path = tmp_path / "state.json"
    original = json.dumps(state)
    path.write_text(original)
    with patch("scripts.migrate_state.resolve_profile_snapshot", return_value=ProfileSnapshot(summary="테스트")) as llm:
        assert asyncio.run(migrate_state(path, db, config))
        assert not asyncio.run(migrate_state(path, db, config))
        llm.assert_awaited_once()
    assert db.user(123).profile_text == "테스트" and db.get("offset") == 53
    assert db.next_message().payload["text"] == "pending"
    with (
        patch.object(service, "_collect_feeds", return_value=batch(article)),
        patch.object(service, "analyze_with_openai", new_callable=AsyncMock) as analyze,
    ):
        asyncio.run(service.collect(db, config, 3600))
        analyze.assert_not_awaited()
    assert db.stats()["pending"] == 1
    assert path.read_text() == original


def batch(article):
    return FeedBatch([article], [FeedStatus("학사", 234, True, 1, 0)])


def test_collection_one_analysis_per_version(db, config, make_article):
    add(db, profile_text="private")
    add(db, 2)
    add(db, 3, status="paused")
    article = make_article(title="필수 등록금 납부")
    config["settings"]["seed_on_first_run"] = False
    config["profile_text"] = "private"
    result = AnalysisOutcome(keyword_fallback(article, {}))
    with (
        patch.object(service, "_collect_feeds", return_value=batch(article)),
        patch.object(service, "enrich_articles_with_body", return_value=set()),
        patch.object(service, "analyze_with_openai", return_value={article.key: result}) as analyze,
    ):
        asyncio.run(service.collect(db, config, 3600))
        asyncio.run(service.collect(db, config, 3600))
        assert asyncio.run(service.shared_facts(db, [article], config))[article.key]
        analyze.assert_awaited_once()
        assert "private" not in str(analyze.await_args)
        assert db.stats()["pending"] == 2
        assert "reply_markup" in db.next_message().payload
        article.title += " 수정됨"
        asyncio.run(service.collect(db, config, 3600))
        assert analyze.await_count == 2 and db.stats()["pending"] == 4


def test_keyword_match_is_local(db, config, make_article):
    article = make_article(title="창업 교류회")
    user = add(db, keywords=["창업"])
    assert service.personalize(article, None, user, config).delivery == "digest"
    assert service.personalize(article, None, add(db, 2), config).delivery == "suppress"


def test_service_entrypoint(tmp_path, monkeypatch, config, make_article):
    monkeypatch.setenv("DATABASE_PATH", str(tmp_path / "run.db"))
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "fake")
    with (
        patch.object(service, "call_telegram", new_callable=AsyncMock, return_value=[]) as api,
        patch.object(service, "_collect_feeds", return_value=batch(make_article())) as fetch,
        patch("ku_notice_monitor.config.load_dotenv"),
    ):
        asyncio.run(service.run_service())
        asyncio.run(service.run_service())
        fetch.assert_awaited_once()
        assert api.await_count == 2
    with open_storage() as store:
        assert store.db.execute("SELECT count(*) FROM runs").fetchone()[0] == 2
        assert "234:1" in store.get("crawl")["seen_ids"]


def test_resumable_fanout_at_scale(db, config, make_article):
    article = make_article(title="필수 등록금 납부")
    with db.transaction():
        for cid in range(1, 1001):
            db.save(User(chat_id=cid, boards={234}))
        db.put("batch", {"at": time.time(), "articles": [article.to_dict()]})
    with patch.object(asyncio, "sleep", side_effect=TimeoutError), pytest.raises(TimeoutError):
        asyncio.run(service.distribute(db, config))
    assert db.stats()["pending"] == 50
    add(db, 1001)
    with db.transaction():
        db.delete(80)
    asyncio.run(service.distribute(db, config))
    assert db.stats()["pending"] == 999
    assert db.get("batch") is None
    assert not db.user(1001).last_batch
    assert db.db.execute("SELECT COUNT(DISTINCT chat_id) FROM deliveries").fetchone()[0] == 999


def test_unsubscribe_cancels_queued_digest_and_done_cancels_reminder(db, config, make_article, make_classified):
    from datetime import timedelta

    user = add(db, keywords=["창업"])
    now = now_kst()
    config["notifications"].update(digest_hour_kst=0, reminder_hour_kst=0)
    item = make_classified(article=make_article(id="2"), deadline=(now.date() + timedelta(days=1)).isoformat())
    track_notices(user.followups, [item], now - timedelta(days=4))
    service.queue_for_user(db, user, [make_article(title="창업")], {}, config, {})
    assert db.stats()["pending"] == 2
    bot = Bot(db, config, set())
    asyncio.run(bot.handle(update(1, callback="d:" + notice_ref(item.article.key))))
    asyncio.run(bot.handle(update(2, callback="board:234")))
    assert [r[0] for r in db.db.execute("SELECT kind FROM deliveries WHERE status='pending'")] == ["reply", "reply"]


def test_same_notice_different_eligibility(db, config, make_article):
    from ku_notice_monitor.analysis_models import NoticeAssessment

    article = make_article(title="2학년 필수 등록금 납부")
    data = keyword_fallback(article, {}).model_dump()
    data["uncertainties"] = []
    data["eligibility_paths"] = [
        {
            "label": "학년",
            "conditions": [
                {"fact_key": "academic_year", "operator": "equals", "expected_values": ["2학년"], "evidence": "2학년"}
            ],
        }
    ]
    assessment = NoticeAssessment.model_validate(data)
    for cid, year, expected in [(1, "2학년", "immediate"), (2, "3학년", "suppress")]:
        profile = ProfileSnapshot.model_validate(
            {
                "summary": year,
                "facts": [{"key": "academic_year", "value": year, "certainty": "explicit", "source_quote": year}],
            }
        )
        result = service.personalize(article, assessment, add(db, cid, profile=profile), config)
        assert result.delivery == expected
    assert assessment.audience_fit == "unknown"


def test_shared_prompt_one_call_with_media(config, make_article):
    from ku_notice_monitor import openai_classifier as classifier

    article = make_article(title="안내")
    config.update(shared_analysis=True, profile_text="private", profile_snapshot={"summary": "private"})
    with (
        patch.object(classifier, "_download_media", return_value=classifier.MediaDownloadResult([], [])),
        patch.object(classifier, "_call_openai_api", return_value=keyword_fallback(article, {})) as api,
    ):
        asyncio.run(classifier._classify_one(object(), article, config, asyncio.Semaphore(1)))
    api.assert_awaited_once()
    assert "private" not in str(api.await_args.args[2])


@pytest.mark.parametrize("stage", ["poll", "callback", "intro"])
def test_poll_rate_limit_persists(db, config, stage):
    limited = _error_from_response(429, {"parameters": {"retry_after": 60}})
    responses = {
        "poll": [limited],
        "callback": [[update(1, callback="consent")], limited],
        "intro": [[update(1, "/start")], limited],
    }
    api = AsyncMock(side_effect=responses[stage])
    pump = Transport(db, api, time.monotonic() + 2)
    bot = Bot(db, config, set())
    start = time.time()
    if stage == "poll":
        with pytest.raises(TelegramDeliveryError):
            asyncio.run(pump.poll(bot))
    else:
        asyncio.run(pump.poll(bot))
    assert db.get("retry_after") >= start + 60
    asyncio.run(pump.poll(bot))
    assert api.await_count == len(responses[stage])


def test_telegram_edit_and_api_configuration_error(db):
    add(db)
    db.enqueue(1, "button", "reply", {"message_id": 1, "reply_markup": {}})
    db.enqueue(1, "board", "reply", {"message_id": 2, "text": "선택"})
    api = AsyncMock(
        side_effect=[
            _error_from_response(400, {"description": "message is not modified"}),
            _error_from_response(401, {}),
        ]
    )
    pump = Transport(db, api, time.monotonic() + 4)
    asyncio.run(pump.drain())
    assert [call.args[0] for call in api.await_args_list] == ["editMessageReplyMarkup", "editMessageText"]
    assert db.stats()["failed"] == 1 and db.user(1).status == "active"


def test_reject_bad_migration_without_modifying_db(tmp_path, config, db):
    from ku_notice_monitor.state import StateCorruptionError
    from scripts.migrate_state import migrate_state

    path = tmp_path / "state.json"
    with pytest.raises(FileNotFoundError):
        asyncio.run(migrate_state(path, db, config))
    path.write_text('{"schema_version": 999}')
    with pytest.raises(StateCorruptionError):
        asyncio.run(migrate_state(path, db, config))
    assert not db.get("v1_imported")
    add(db)
    with pytest.raises(ValueError):
        asyncio.run(migrate_state(path, db, config))
    assert db.active_ids() == [1]


def test_feed_outage_does_not_block_existing_outbox(tmp_path, monkeypatch, config):
    from ku_notice_monitor.main import FeedCollectionError

    monkeypatch.setenv("DATABASE_PATH", str(tmp_path / "run.db"))
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "fake")
    with open_storage() as store, store.transaction():
        add(store)
        store.enqueue(1, "test", "notice", {"text": "ok"})
    with (
        patch.object(service, "call_telegram", new_callable=AsyncMock, return_value=[]) as api,
        patch.object(service, "_collect_feeds", side_effect=FeedCollectionError()),
        patch("ku_notice_monitor.config.load_dotenv"),
    ):
        with pytest.raises(FeedCollectionError):
            asyncio.run(service.run_service())
        assert api.await_args.args[2] == "sendMessage"
    with open_storage() as store:
        assert not store.next_message()


@pytest.mark.parametrize("reason", ["chat not found", "user is deactivated", "bot was blocked by the user"])
def test_bad_recipient_does_not_stop_drain(db, reason):
    for cid in (1, 2):
        add(db, cid)
        db.enqueue(cid, "item", "notice", {"text": "ok"})
    api = AsyncMock(side_effect=[_error_from_response(400, {"description": reason}), None])
    asyncio.run(Transport(db, api, time.monotonic() + 3).drain())
    assert db.user(1).status == "blocked"
    assert api.await_args.args[1]["chat_id"] == 2
    assert db.stats()["pending"] == 0


@pytest.mark.parametrize("code", [401, 404])
def test_token_error_stops_drain(db, code):
    for cid in (1, 2):
        add(db, cid)
        db.enqueue(cid, "item", "notice", {"text": "ok"})
    api = AsyncMock(side_effect=_error_from_response(code, {}))
    asyncio.run(Transport(db, api, time.monotonic() + 3).drain())
    api.assert_awaited_once()
    assert db.stats()["pending"] == 2 and len(db.active_ids()) == 2


@pytest.mark.parametrize("reason", ["message to edit not found", "message is too long"])
def test_permanent_failure_leaves_only_receipt(db, reason):
    add(db)
    db.enqueue(1, "a", "notice", {"text": "ok"})
    api = AsyncMock(side_effect=_error_from_response(400, {"description": reason}))
    asyncio.run(Transport(db, api, time.monotonic() + 3).drain())
    assert not db.next_message()
    assert tuple(db.db.execute("SELECT status,sent_at FROM deliveries").fetchone()) == ("failed", None)


@pytest.mark.parametrize("remaining", [0, 1])
def test_exhausted_delivery_is_terminal(db, remaining):
    from ku_notice_monitor.state import MAX_DELIVERY_ATTEMPTS

    add(db)
    db.enqueue(1, "a", "notice", {})
    db.db.execute("UPDATE outbox SET attempts=?", (MAX_DELIVERY_ATTEMPTS - remaining,))
    api = AsyncMock(side_effect=TelegramDeliveryError("network"))
    asyncio.run(Transport(db, api, time.monotonic() + 3).drain())
    assert api.await_count == remaining
    assert not db.next_message()
    assert db.db.execute("SELECT status FROM deliveries").fetchone()[0] == "failed"


@pytest.mark.parametrize("again", [True, False])
def test_parse_fallback_survives_restart_and_only_runs_once(db, again):
    add(db)
    db.enqueue(1, "a", "notice", service.html_payload("<b>A &amp; B</b>"))
    err = _error_from_response(400, {"description": "can't parse entities"})
    api = AsyncMock(side_effect=[err, err if again else None])
    asyncio.run(Transport(db, api, time.monotonic() + 0.5).drain())
    assert db.next_message().payload["text"] == "A & B"
    assert "parse_mode" not in db.next_message().payload
    asyncio.run(Transport(db, api, time.monotonic() + 3).drain())
    assert not db.next_message() and api.await_count == 2
    assert db.db.execute("SELECT status FROM deliveries").fetchone()[0] == ("failed" if again else "sent")


def test_evicted_updated_refs_do_not_wedge_batch(db, config, make_article, make_classified):
    from datetime import timedelta

    user = add(db, keywords=["창업"])
    existing = [make_classified(article=make_article(id=str(i))) for i in range(300)]
    track_notices(user.followups, existing, now_kst() - timedelta(days=1))
    db.save(user)
    articles = [make_article(id=str(i), title="창업" if i == 0 else "필수 등록금 납부") for i in (0, 1, 300, 301)]
    config["notifications"]["digest_hour_kst"] = 0
    db.put("batch", {"at": time.time(), "articles": [a.to_dict() for a in articles]})
    with patch.object(service, "build_urgent_messages", return_value=["first", "second"]):
        asyncio.run(service.distribute(db, config))
    assert not db.get("batch")
    assert len(db.user(1).followups["tracked_notices"]) == 300
    payloads = [json.loads(r[0]) for r in db.db.execute("SELECT payload FROM outbox ORDER BY delivery_id")]
    assert len(payloads) == 7
    assert [i for i, p in enumerate(payloads) if "reply_markup" in p] == [3, 5]
    assert "창업" in payloads[-1]["text"]


def test_multiline_commands_utf16_and_incomplete_updates(db, config):
    bot = Bot(db, config, {2})
    add(db)
    asyncio.run(bot.handle(update(1, "/PROFILE@KuBot")))
    missing = update(2)
    del missing["message"]["text"]
    asyncio.run(bot.handle(missing))
    missing = update(3, callback="board:234")
    del missing["callback_query"]["message"]["message_id"]
    asyncio.run(bot.handle(missing))
    assert db.get("offset") == 4 and db.user(1).boards == {234}
    asyncio.run(bot.handle(update(4, "/KEYWORDS@KuBot\n +AI")))
    assert not db.user(1).awaiting_profile and db.user(1).keywords == ["ai"]
    for uid, n in [(5, 1750), (6, 1751)]:
        asyncio.run(bot.handle(update(uid, "/BroadCast@KuBot\n" + "🙂" * n, 2)))
    assert db.db.execute("SELECT count(*) FROM deliveries WHERE kind='broadcast'").fetchone()[0] == 1


def test_profile_quota_per_user_and_kst_midnight(db, config):
    from datetime import timedelta

    add(db)
    add(db, 2)
    bot = Bot(db, config, set())
    start = now_kst().replace(hour=12, minute=0, second=0, microsecond=0)
    with (
        patch("ku_notice_monitor.bot.now_kst") as clock,
        patch("ku_notice_monitor.bot.resolve_profile_snapshot", return_value=ProfileSnapshot(summary="test")) as parse,
    ):
        clock.return_value = start
        asyncio.run(bot.handle(update(1, "/profile\nfirst")))
        clock.return_value = start + timedelta(seconds=59)
        asyncio.run(bot.handle(update(2, "/profile changed")))
        assert parse.await_count == 1 and db.user(1).profile_text == "first"
        for i in range(1, 11):
            clock.return_value = start + timedelta(minutes=i)
            asyncio.run(bot.handle(update(2 + i, f"/profile test{i}")))
        assert parse.await_count == 10 and db.user(1).profile_text == "test9"
        asyncio.run(bot.handle(update(13, "/profile first", 2)))
        clock.return_value = start + timedelta(hours=12)
        parse.side_effect = ProfileResolutionError()
        asyncio.run(bot.handle(update(14, "/profile changed")))
        assert parse.await_count == 12 and db.user(1).followups["profile_quota"]["count"] == 1


def test_outage_backoff_recovery_and_crawl_expiry(db, config, make_article):
    from datetime import datetime, timedelta

    from ku_notice_monitor.main import SourceOutageError

    outage = FeedBatch([], [FeedStatus("학사", 234, False, 0, 0, server_unavailable=True)])
    old = (datetime.now() - timedelta(days=91)).isoformat()
    db.put(
        "crawl",
        {
            "seen_ids": {"234:old": old},
            "article_fingerprints": {"234:old": "a"},
            "enriched_fingerprints": {"234:old": "b"},
            "known_boards": [234],
        },
    )
    with (
        patch("ku_notice_monitor.main.fetch_all_feeds_detailed", return_value=outage) as fetch,
        patch("ku_notice_monitor.main.asyncio.sleep", new_callable=AsyncMock) as sleep,
    ):
        for i, delay in enumerate([300, 600, 900, 900], 1):
            before = time.time()
            with pytest.raises(SourceOutageError):
                asyncio.run(service.collect(db, config, 3600))
            assert fetch.await_count == i
            assert before + delay <= db.get("next_feed") <= time.time() + delay
        sleep.assert_not_awaited()
        fetch.return_value = batch(make_article())
        with patch.object(service, "enrich_articles_with_body", return_value=set()):
            asyncio.run(service.collect(db, config, 3600))
    assert db.get("feed_backoff") == 0
    for k in ("seen_ids", "article_fingerprints", "enriched_fingerprints"):
        assert "234:old" not in db.get("crawl")[k]


def test_expire_runs_and_reject_negative_version(db):
    db.db.executemany("INSERT INTO runs VALUES(?,?)", [(time.time() - d * 86400, "{}") for d in (29, 31)])
    db.record_run({"sent": 1})
    assert db.db.execute("SELECT count(*) FROM runs").fetchone()[0] == 2
    db.db.execute("PRAGMA user_version=-1")
    with pytest.raises(ValueError):
        migrate(db.db)


def test_blank_interests_ignored(db, config, make_article):
    article = make_article(title="창업 정보")
    for kind in ("priority", "exclude"):
        user = add(
            db,
            profile=ProfileSnapshot.model_validate(
                {"summary": "test", "preferences": [{"kind": kind, "statement": " ", "source_quote": "test"}]}
            ),
            keywords=["창업"] if kind == "exclude" else [],
        )
        result = service.personalize(article, None, user, config)
        assert result.interest_fit == ("high" if kind == "exclude" else "low")


def test_migrate_reminder_utc_and_done(db, config, make_classified, tmp_path, monkeypatch):
    from datetime import UTC, datetime

    from scripts.migrate_state import migrate_state

    monkeypatch.setenv("TELEGRAM_CHAT_ID", "1")
    state = _initial_state()
    item = make_classified(deadline="2030-01-01")
    ref = notice_ref(item.article.key)
    track_notices(state, [item], now_kst())
    key = f"reminder:{ref}:2030-01-01:3"
    ids = enqueue_delivery(["test"], state, kind="reminder", dedup_key=key)
    state["pending_deliveries"][0]["next_attempt_at"] = "2029-12-29T00:00:00"
    path = tmp_path / "state.json"
    path.write_text(json.dumps(state))
    asyncio.run(migrate_state(path, db, config))
    assert db.next_message().ready == datetime(2029, 12, 29, tzinfo=UTC).timestamp()
    assert tuple(db.db.execute("SELECT notice,kind,board FROM deliveries").fetchone()) == (
        ref,
        "reminder:" + ids[0],
        234,
    )
    asyncio.run(Bot(db, config, set()).handle(update(1, callback="d:" + ref)))
    assert db.next_message().payload["message_id"] == 23
    assert db.stats()["pending"] == 1


def test_collect_wires_feed_state_and_file_content_cache(tmp_path, monkeypatch, config):
    from ku_notice_monitor.net import FileContentCache

    db_path = tmp_path / "service.sqlite3"
    monkeypatch.setenv("DATABASE_PATH", str(db_path))
    config["settings"]["seed_on_first_run"] = False
    config["feeds"] = {"학사공지": config["feeds"]["학사공지"]}
    pub_date = now_kst().strftime("%Y-%m-%d %H:%M:%S.0")
    rss_xml = (
        '<?xml version="1.0" encoding="UTF-8"?><rss version="2.0"><channel><title>학사</title>'
        "<item><title>필수 등록금 납부</title>"
        "<link>https://www.konkuk.ac.kr/bbs/konkuk/234/90001/artclView.do</link>"
        f"<description>요약</description><pubDate>{pub_date}</pubDate></item>"
        "</channel></rss>"
    ).encode()
    detail_html = '<html><body><div class="view-con">상세 본문 내용입니다.</div></body></html>'.encode()
    calls: list[tuple[str, dict | None]] = []

    async def fake_download(session, url, *, headers=None, response_meta=None, **kwargs):
        calls.append((url, headers))
        if "rssList.do" in url:
            if headers and headers.get("If-None-Match") == '"rss-v1"':
                if response_meta is not None:
                    response_meta["not_modified"] = True
                return None
            if response_meta is not None:
                response_meta["etag"] = '"rss-v1"'
            return rss_xml
        if headers and headers.get("If-None-Match") == '"html-v1"':
            if response_meta is not None:
                response_meta["not_modified"] = True
            return None
        if response_meta is not None:
            response_meta["etag"] = '"html-v1"'
            response_meta["content_type"] = "text/html"
        return detail_html

    with open_storage() as store:
        assert store.cache_dir == tmp_path / "service.sqlite3.cache"
        add(store)
        with (
            patch("ku_notice_monitor.feeds.download_bytes", side_effect=fake_download),
            patch.object(service, "analyze_with_openai", new_callable=AsyncMock, return_value={}) as analyze,
        ):
            asyncio.run(service.collect(store, config, 3600))
            assert isinstance(analyze.await_args.kwargs["content_cache"], FileContentCache)
            assert analyze.await_args.kwargs["content_cache"].cache_dir == store.cache_dir
            assert store.get("feed_state")["234"]["etag"] == '"rss-v1"'
            assert (store.cache_dir / "index.json").is_file()

            # Second run hits 304 Not Modified on RSS and triggers 6h conditional detail refresh.
            crawl = store.get("crawl")
            crawl["last_detail_refresh_at"] = "2000-01-01T00:00:00+09:00"
            store.put("crawl", crawl)
            asyncio.run(service.collect(store, config, 3600))

    rss_calls = [hdrs for url, hdrs in calls if "rssList.do" in url]
    detail_calls = [hdrs for url, hdrs in calls if "artclView.do" in url]
    assert rss_calls == [None, {"If-None-Match": '"rss-v1"'}]
    assert detail_calls == [None, {"If-None-Match": '"html-v1"'}]


def test_broadcast_spacing_across_commands(db, config):
    bot = Bot(db, config, {999})
    for cid in range(1, 31):
        add(db, cid)
    for uid in (1, 2):
        asyncio.run(bot.handle(update(uid, "/broadcast test", 999)))
    due = [row[0] for row in db.db.execute("SELECT due FROM outbox ORDER BY due")]
    assert len(due) == 60
    assert all(b - a >= 0.049 for a, b in zip(due, due[1:], strict=False))


def test_ops_incident_once_until_recovery(db, capsys):
    from ku_notice_monitor.ops import notify, observe

    sent = []

    async def api(method, data):
        sent.append(data)

    for status in ["failed"] * 5 + ["ok"] + ["partial"] * 3:
        observe(db, "crawl", status, failed=2)
        asyncio.run(notify(Transport(db, api, time.monotonic() + 5), {999}))
    assert len(sent) == 3
    assert "3회 연속 실패" in sent[0]["text"]
    assert "정상화" in sent[1]["text"]
    assert "3회 연속 실패" in sent[2]["text"]

    events = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
    assert [e["streak"] for e in events] == [1, 2, 3, 4, 5, 0, 1, 2, 3]
    assert set(events[0]) == {"stage", "at", "status", "streak", "failed"}


def test_alert_retry_only_unsent_admins(db):
    from ku_notice_monitor.ops import notify, observe

    for _ in range(3):
        observe(db, "delivery", "failed")
    limited = _error_from_response(429, {"parameters": {"retry_after": 90}})
    api = AsyncMock(side_effect=[None, limited, None])
    transport = Transport(db, api, time.monotonic() + 5)
    asyncio.run(notify(transport, {1, 2}))
    asyncio.run(notify(transport, {1, 2}))
    assert api.await_count == 2 and db.get("retry_after") > time.time()
    db.put("retry_after", 0)
    asyncio.run(notify(Transport(db, api, time.monotonic() + 5), {1, 2}))
    assert [call.args[1]["chat_id"] for call in api.await_args_list] == [1, 2, 2]
    assert not db.get("ops:delivery:pending")


def test_ops_incident_and_recovery_preserved_across_rate_limit(db, monkeypatch):
    from ku_notice_monitor.ops import notify, observe

    clock = [1000.0]

    async def sleep(seconds):
        clock[0] += seconds

    sent: list[dict] = []

    async def api(method, data):
        sent.append(data)

    monkeypatch.setattr(time, "time", lambda: clock[0])
    monkeypatch.setattr(time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(asyncio, "sleep", sleep)

    for _ in range(3):
        observe(db, "crawl", "failed", failed=1)
    with db.transaction():
        db.put("retry_after", clock[0] + 90)

    asyncio.run(notify(Transport(db, api, clock[0] + 30), {999}))
    assert sent == []

    # Recovery happens while Telegram rate limit is still active, followed by another ok.
    observe(db, "crawl", "ok", failed=0)
    observe(db, "crawl", "ok", failed=0)
    asyncio.run(notify(Transport(db, api, clock[0] + 30), {999}))
    assert sent == []

    # Once rate limit lifts, both the incident and recovery alerts are delivered in order, once each.
    clock[0] += 91
    asyncio.run(notify(Transport(db, api, clock[0] + 30), {999}))
    asyncio.run(notify(Transport(db, api, clock[0] + 30), {999}))

    assert len(sent) == 2
    assert "3회 연속 실패" in sent[0]["text"]
    assert "정상화" in sent[1]["text"]
    assert not db.get("ops:crawl:pending")


def test_ops_partial_admin_delivery_then_recovery_during_rate_limit(db, monkeypatch):
    from ku_notice_monitor.ops import notify, observe

    clock = [2000.0]

    async def sleep(seconds):
        clock[0] += seconds

    monkeypatch.setattr(time, "time", lambda: clock[0])
    monkeypatch.setattr(time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(asyncio, "sleep", sleep)

    for _ in range(3):
        observe(db, "delivery", "failed")

    limited = _error_from_response(429, {"parameters": {"retry_after": 60}})
    delivered: list[tuple[int, str]] = []
    outcomes = [None, limited, None, None, None]

    async def api(method, data):
        outcome = outcomes.pop(0)
        if outcome is not None:
            raise outcome
        delivered.append((data["chat_id"], data["text"]))

    asyncio.run(notify(Transport(db, api, clock[0] + 30), {1, 2}))
    assert len(delivered) == 1 and delivered[0][0] == 1 and "3회 연속 실패" in delivered[0][1]

    # Recovers while admin 2 is still waiting on retry_after.
    observe(db, "delivery", "ok")
    asyncio.run(notify(Transport(db, api, clock[0] + 30), {1, 2}))
    assert len(delivered) == 1

    # Rate limit clears: admin 2 gets incident (admin 1 not duplicated), then both get recovery.
    clock[0] += 61
    asyncio.run(notify(Transport(db, api, clock[0] + 30), {1, 2}))
    asyncio.run(notify(Transport(db, api, clock[0] + 30), {1, 2}))

    admin1_msgs = [text for cid, text in delivered if cid == 1]
    admin2_msgs = [text for cid, text in delivered if cid == 2]
    assert len(admin1_msgs) == 2 and "3회 연속 실패" in admin1_msgs[0] and "정상화" in admin1_msgs[1]
    assert len(admin2_msgs) == 2 and "3회 연속 실패" in admin2_msgs[0] and "정상화" in admin2_msgs[1]
    assert not db.get("ops:delivery:pending")


def test_ops_multiple_incidents_and_recoveries_during_rate_limit(db, monkeypatch):
    from ku_notice_monitor.ops import notify, observe

    clock = [3000.0]

    async def sleep(seconds):
        clock[0] += seconds

    sent: list[str] = []

    async def api(method, data):
        sent.append(data["text"])

    monkeypatch.setattr(time, "time", lambda: clock[0])
    monkeypatch.setattr(time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(asyncio, "sleep", sleep)

    with db.transaction():
        db.put("retry_after", clock[0] + 120)

    for status in ["failed"] * 3 + ["ok"] + ["failed", "failed", "ok"] + ["partial"] * 3 + ["ok"]:
        observe(db, "ai", status)
    asyncio.run(notify(Transport(db, api, clock[0] + 30), {10}))
    assert sent == []

    clock[0] += 121
    asyncio.run(notify(Transport(db, api, clock[0] + 30), {10}))
    assert len(sent) == 4
    assert ["실패" in t for t in sent] == [True, False, True, False]
    assert ["정상화" in t for t in sent] == [False, True, False, True]
    assert not db.get("ops:ai:pending")


def test_ops_state_survives_restart_and_admin_removal(tmp_path, monkeypatch):
    from ku_notice_monitor.ops import notify, observe

    clock = [4000.0]

    async def sleep(seconds):
        clock[0] += seconds

    monkeypatch.setattr(time, "time", lambda: clock[0])
    monkeypatch.setattr(time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(asyncio, "sleep", sleep)
    monkeypatch.setenv("DATABASE_PATH", str(tmp_path / "ops.sqlite3"))

    # Run 1: two failures persisted before process restart.
    with open_storage() as store:
        observe(store, "crawl", "failed")
        observe(store, "crawl", "failed")

    # Run 2: third failure triggers incident; admin 1 succeeds, admin 2 hits 429.
    sent: list[tuple[int, str]] = []
    limited = _error_from_response(429, {"parameters": {"retry_after": 60}})

    async def api_run2(method, data):
        if data["chat_id"] == 2:
            raise limited
        sent.append((data["chat_id"], data["text"]))

    with open_storage() as store:
        observe(store, "crawl", "failed")
        asyncio.run(notify(Transport(store, api_run2, clock[0] + 30), {1, 2}))
    assert len(sent) == 1 and sent[0][0] == 1

    # Run 3: recovers during rate limit before restart.
    with open_storage() as store:
        observe(store, "crawl", "ok")

    # Run 4: rate limit clears, admin 2 was removed; incident is not duplicated to admin 1 and recovery is sent.
    clock[0] += 61

    async def api_run4(method, data):
        sent.append((data["chat_id"], data["text"]))

    with open_storage() as store:
        asyncio.run(notify(Transport(store, api_run4, clock[0] + 30), {1}))
        assert not store.get("ops:crawl:pending")

    assert len(sent) == 2
    assert sent[0][0] == 1 and "3회 연속 실패" in sent[0][1]
    assert sent[1][0] == 1 and "정상화" in sent[1][1]


def test_ops_concurrent_observe_not_clobbered_during_notify(db, monkeypatch):
    from ku_notice_monitor.ops import notify, observe

    clock = [5000.0]

    async def sleep(seconds):
        clock[0] += seconds

    monkeypatch.setattr(time, "time", lambda: clock[0])
    monkeypatch.setattr(time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(asyncio, "sleep", sleep)

    for _ in range(3):
        observe(db, "crawl", "failed")

    sent: list[str] = []

    async def api(method, data):
        sent.append(data["text"])
        if len(sent) == 1:
            # Recovery observed while incident send is in flight.
            observe(db, "crawl", "ok")

    asyncio.run(notify(Transport(db, api, clock[0] + 30), {1}))
    assert len(sent) == 2
    assert "3회 연속 실패" in sent[0]
    assert "정상화" in sent[1]
    assert not db.get("ops:crawl:pending")


def test_ops_legacy_pending_and_delivery_error_paths(db, monkeypatch):
    from ku_notice_monitor.ops import notify, observe

    clock = [6000.0]

    async def sleep(seconds):
        clock[0] += seconds

    monkeypatch.setattr(time, "time", lambda: clock[0])
    monkeypatch.setattr(time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(asyncio, "sleep", sleep)

    # Legacy list[int] remaining value preserves unsent admin 2 and appends recovery after it.
    with db.transaction():
        db.put("ops:crawl", {"stage": "crawl", "at": clock[0], "status": "failed", "streak": 3})
        db.put("ops:crawl:pending", [2])
        db.put("ops:ai:pending", True)

    observe(db, "crawl", "ok")

    # Empty admins never drops pending alerts.
    sent: list[tuple[int, str]] = []

    async def noop_api(method, data):
        sent.append((data["chat_id"], data["text"]))

    asyncio.run(notify(Transport(db, noop_api, clock[0] + 30), set()))
    assert db.get("ops:crawl:pending") and db.get("ops:ai:pending")

    # Transient error stops without marking delivered; blocked admin is skipped so next admin receives it.
    outcomes = [
        TelegramDeliveryError("network"),
        _error_from_response(403, {"description": "Forbidden: bot was blocked by the user"}),
        None,
        None,
        None,
        None,
    ]

    async def api(method, data):
        outcome = outcomes.pop(0)
        if outcome is not None:
            raise outcome
        sent.append((data["chat_id"], data["text"]))

    asyncio.run(notify(Transport(db, api, clock[0] + 30), {1, 2}))
    assert sent == []
    # Retry: crawl incident skips blocked admin 2, then crawl recovery and ai incident reach both admins.
    asyncio.run(notify(Transport(db, api, clock[0] + 30), {1, 2}))
    assert [(cid, "정상화" in text) for cid, text in sent] == [
        (1, True),
        (2, True),
        (1, False),
        (2, False),
    ]
    assert not db.get("ops:crawl:pending") and not db.get("ops:ai:pending")


def test_ops_queue_bounded_and_does_not_delay_user_delivery(db, config, monkeypatch):
    from ku_notice_monitor.ops import MAX_PENDING_ALERTS, MAX_SENDS_PER_RUN, notify, observe

    clock = [7000.0]

    async def sleep(seconds):
        clock[0] += seconds

    monkeypatch.setattr(time, "time", lambda: clock[0])
    monkeypatch.setattr(time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(asyncio, "sleep", sleep)

    # 60 incident+recovery flaps (120 events) while no admin is configured must stay bounded.
    for _ in range(60):
        for status in ("failed", "failed", "failed", "ok"):
            observe(db, "crawl", status)

    queued = db.get("ops:crawl:pending")
    assert len(queued) <= MAX_PENDING_ALERTS
    assert queued[0]["kind"] == "incident"
    assert queued[-1]["kind"] == "recovery"

    # Enqueue a normal subscriber delivery, then register admin 999 and run one service cycle.
    add(db, 101)
    with db.transaction():
        db.enqueue(101, "notice:urgent", "notice:0", {"text": "일반 공지"})
        db.put("next_feed", clock[0] + 3600)

    sent: list[tuple[int, float, str]] = []

    async def api(method, data):
        sent.append((data["chat_id"], clock[0], data["text"]))

    start = clock[0]
    asyncio.run(service._cycle(Transport(db, api, clock[0] + 120), config, 3600, 120, admins={999}))

    # Normal user delivery runs first without waiting for accumulated admin alerts.
    assert sent[0][0] == 101
    assert sent[0][1] - start < 1.0
    admin_first_run = [entry for entry in sent if entry[0] == 999]
    assert len(admin_first_run) == MAX_SENDS_PER_RUN
    assert db.get("ops:crawl:pending")

    # Subsequent run drains the remaining bounded alerts with no duplicates.
    asyncio.run(notify(Transport(db, api, clock[0] + 120), {999}))
    admin_all = [text for cid, _, text in sent if cid == 999]
    assert len(admin_all) == len(queued)
    assert ["실패" in t for t in admin_all] == [i % 2 == 0 for i in range(len(queued))]
    assert not db.get("ops:crawl:pending")

    # Pre-existing oversized checkpoint (e.g. 120 entries from an older build) is also capped safely.
    bloated = [
        {"id": i, "kind": "incident" if i % 2 else "recovery", "done": []}
        for i in range(1, 121)
    ]
    with db.transaction():
        db.put("ops:ai:pending", bloated)
    sent.clear()
    asyncio.run(notify(Transport(db, api, clock[0] + 120), {999}))
    assert len(sent) == MAX_SENDS_PER_RUN
    assert len(db.get("ops:ai:pending")) <= MAX_PENDING_ALERTS - MAX_SENDS_PER_RUN


def test_ops_notify_concurrent_calls_dedup(db, tmp_path):
    from ku_notice_monitor.ops import notify, observe

    for status in ("failed", "failed", "failed", "ok"):
        observe(db, "crawl", status)

    sent: list[tuple[int, str]] = []

    async def slow_api(method, data):
        await asyncio.sleep(0.02)
        sent.append((data["chat_id"], data["text"]))

    async def run_same_db():
        t1 = Transport(db, slow_api, time.monotonic() + 10)
        t2 = Transport(db, slow_api, time.monotonic() + 10)
        await asyncio.gather(notify(t1, {1}), notify(t2, {1}))

    asyncio.run(run_same_db())
    assert len(sent) == 2
    assert "3회 연속 실패" in sent[0][1]
    assert "정상화" in sent[1][1]
    assert not db.get("ops:crawl:pending")

    # Separate SQLite connections to the same DB file also must not double-send.
    db_path = tmp_path / "shared_ops.sqlite3"
    conn1 = sqlite3.connect(db_path)
    conn2 = sqlite3.connect(db_path)
    try:
        store1 = SQLiteStorage(conn1)
        store2 = SQLiteStorage(conn2)
        for status in ("failed", "failed", "failed", "ok"):
            observe(store1, "delivery", status)
        sent.clear()

        async def run_two_connections():
            t1 = Transport(store1, slow_api, time.monotonic() + 10)
            t2 = Transport(store2, slow_api, time.monotonic() + 10)
            await asyncio.gather(notify(t1, {1}), notify(t2, {1}))

        asyncio.run(run_two_connections())
        assert len(sent) == 2
        assert "3회 연속 실패" in sent[0][1]
        assert "정상화" in sent[1][1]
        assert not store1.get("ops:delivery:pending")
    finally:
        conn1.close()
        conn2.close()


def test_decision_group_consent_cache_and_quota(db, config, make_article, monkeypatch):
    from ku_notice_monitor import decision

    monkeypatch.setenv("NOTICE_ENGINE", "gemini")
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    a = make_article(title="장학생 모집")
    with patch.object(service, "analyze_with_openai", return_value={}) as old:
        asyncio.run(service.shared_facts(db, [a], config))
        old.assert_awaited_once()
    monkeypatch.setenv("GEMINI_API_KEY", "mock")
    monkeypatch.setenv("DECISION_DAILY_LIMIT", "1")
    for i in range(1, 5):
        year = "3학년" if i == 3 else "2학년"
        profile = ProfileSnapshot.model_validate(
            {
                "summary": "학생",
                "facts": [{"key": "academic_year", "value": year, "certainty": "explicit", "source_quote": year}],
            }
        )
        add(db, i, keywords=["장학"], profile_text=f"학생{i}", profile=profile, followups={"google_consent": i != 4})

    async def fake(db, path, body):
        if path != "decisions":
            return {"candidates": [{"content": {"parts": [{"text": "장학금 안내"}]}}]}
        if "category" in body["questions"]:
            assert "학생1" not in str(body)
            return {
                "answers": {
                    k: {"choice": {"academic_year": "2학년", "category": "scholarship"}.get(k, "any"), "noul": 0.7}
                    for k in body["questions"]
                }
            }
        assert "학생1" in str(body) and "학생2" in str(body)
        assert "학생3" not in str(body) and "학생4" not in str(body)
        assert "학생1" not in body["input"]
        return {
            "answers": {
                "reason0": {"choice": "year"},
                "reason1": {"choice": "general"},
                "notify0": {"noul": 0.99},
                "importance0": {"score": 2},
                "notify1": {"noul": 0.1},
                "importance1": {"score": 1},
            }
        }

    with patch.object(decision, "post", side_effect=fake) as post:
        asyncio.run(service.shared_facts(db, [a], config))
        facts = asyncio.run(service.shared_facts(db, [a], config))
        args = (db, (1, 2, 3, 4), [a], facts, time.time() + 1)
        results = asyncio.run(service.personal_batch(*args))
        assert set(results) == {1, 2}
        assert not asyncio.run(service.personal_batch(*args))
        assert post.await_count == 3
        from ku_notice_monitor.personalization import personalize

        m = personalize(a, facts[a.key], db.user(1), config)
        assert results[1][1][a.key].apply(m).delivery == "immediate"
        assert results[2][1][a.key].apply(m).delivery == "suppress"
        assert m.delivery == "digest"
        assert not decision.candidate(db.user(4), a, facts[a.key])
        assert "학년" in results[1][1][a.key].apply(m).reason
        assert m.summary == "장학금 안내"
        assert decision.profile_for(User(chat_id=5, boards=set())) == decision.DecisionProfile()


def test_decision_budget(db, monkeypatch):
    from ku_notice_monitor import decision

    monkeypatch.setenv("GEMINI_DAILY_LIMIT", "1")
    decision.reserve(db, "decisions", {})
    with pytest.raises(ValueError):
        decision.reserve(db, "decisions", {})
    monkeypatch.setenv("GEMINI_DAILY_LIMIT", "10")
    monkeypatch.setenv("GEMINI_MONTHLY_USD", "0")
    with pytest.raises(ValueError):
        decision.reserve(db, "summary", {})
    assert db.get("gemini_usage")["calls"] == 1
