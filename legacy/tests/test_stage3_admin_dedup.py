"""Stage 3 tests: enhanced /admin_stats reporting and per-notice dedup under concurrency."""

import asyncio
import sqlite3
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import patch

import pytest

from ku_notice_monitor import service
from ku_notice_monitor.bot import Bot
from ku_notice_monitor.config import load_config
from ku_notice_monitor.matcher import keyword_fallback
from ku_notice_monitor.openai_classifier import AnalysisOutcome
from ku_notice_monitor.storage import SQLiteStorage, User


@pytest.fixture
def config(monkeypatch):
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    monkeypatch.delenv("PROFILE_TEXT", raising=False)
    with patch("ku_notice_monitor.config.load_dotenv"):
        return load_config().model_dump()


def _update(uid: int, text: str, cid: int) -> dict:
    return {
        "update_id": uid,
        "message": {
            "chat": {"id": cid, "type": "private"},
            "message_id": uid,
            "text": text,
            "from": {"id": cid},
        },
    }


def test_admin_stats_rich_summary_and_privacy(config, make_article):
    conn = sqlite3.connect(":memory:")
    try:
        db = SQLiteStorage(conn)
        now = time.time()
        with db.transaction():
            db.save(
                User(
                    chat_id=101,
                    status="active",
                    profile_text="비밀프로필원문123",
                    boards={234, 235},
                    keywords=["비밀키워드"],
                    quiet_start=23,
                    quiet_end=7,
                )
            )
            db.save(User(chat_id=102, status="active", boards={234}, keywords=["장학"]))
            db.save(User(chat_id=103, status="paused", boards={235}))
            db.save(User(chat_id=104, status="blocked", boards={234}))

            art = make_article(id="501", board_id=234, title="등록금 안내")
            db.cache(service.version(art), art, keyword_fallback(art, {}).model_dump(mode="json"))

            # Enqueue 1 immediate pending, 1 delayed (quiet hours), 1 retrying, and 2 historical sends (1 recent, 1 old)
            db.enqueue(101, "n-ready", "notice:0", {"text": "ready"}, due=0, board=234)
            db.enqueue(101, "n-delayed", "notice:0", {"text": "delayed"}, due=now + 3600, board=234)
            db.enqueue(102, "n-retry", "notice:0", {"text": "retry"}, due=0, board=234)
            conn.execute(
                "UPDATE outbox SET attempts=2 WHERE delivery_id IN (SELECT id FROM deliveries WHERE notice='n-retry')"
            )
            db.imported(102, "n-sent-recent", "notice:0", now - 600)
            db.imported(102, "n-sent-old", "notice:0", now - 2 * 86400)
            db.record_run({"sent": 5, "failed": 1, "blocked": 2, "deferred": 1})

        summary = db.admin_summary(now=now)
        assert summary["active"] == 2
        assert summary["paused"] == 1
        assert summary["blocked"] == 1
        assert summary["total_users"] == 4
        assert summary["with_profile"] == 1
        assert summary["with_keywords"] == 2
        assert summary["with_quiet_hours"] == 1
        assert summary["pending"] == 3
        assert summary["delayed"] == 1
        assert summary["failed"] == 1
        assert summary["sent_24h"] == 1
        assert summary["cached_notices"] == 1
        assert summary["board_subscribers"] == {234: 2, 235: 1}
        assert summary["runs_24h"] == 1
        assert summary["runs_blocked_24h"] == 2
        assert summary["runs_deferred_24h"] == 1
        assert summary["last_run_at"] is not None

        bot = Bot(db, config, {999})
        res = asyncio.run(bot.handle(_update(1, "/admin_stats", 999)))
        assert res is not None
        text = res.payload["text"]
        assert "운영 현황" in text
        assert "구독 2 · 정지 1 · 차단 1 (전체 4명)" in text
        assert "프로필 1명 · 키워드 2명 · 방해금지 1명" in text
        assert "대기 3 · 지연 1 · 실패 대기 1" in text
        assert "발송 1건 · 실행 1회" in text
        assert "캐시된 공지 분석: 1건" in text
        assert "학사공지 2명" in text
        assert "16.7%" in text and "크롤링: 기록 없음" in text
        assert "최근 실행:" in text
        # Strict PII protection
        assert "비밀프로필원문123" not in text
        assert "비밀키워드" not in text
        assert "101" not in text
    finally:
        conn.close()


def test_shared_facts_dedup_under_concurrent_coroutines(config, make_article):
    conn = sqlite3.connect(":memory:")
    try:
        db = SQLiteStorage(conn)
        a1 = make_article(id="701", title="필수 등록금 납부")
        a2 = make_article(id="702", title="국가장학금 신청")
        call_keys: list[list[str]] = []

        async def slow_analyze(group, cfg, **kwargs):
            call_keys.append([a.key for a in group])
            await asyncio.sleep(0.03)
            return {a.key: AnalysisOutcome(keyword_fallback(a, {})) for a in group}

        async def run_concurrent():
            with patch.object(service, "analyze_with_openai", side_effect=slow_analyze):
                return await asyncio.gather(
                    service.shared_facts(db, [a1, a2], config),
                    service.shared_facts(db, [a1, a2], config),
                    service.shared_facts(db, [a1], config),
                    service.shared_facts(db, [a2], config),
                    service.shared_facts(db, [a1, a2], config),
                )

        results = asyncio.run(run_concurrent())
        assert len(call_keys) == 1
        assert set(call_keys[0]) == {a1.key, a2.key}
        assert len(results[0]) == 2
        assert len(results[1]) == 2
        assert set(results[2].keys()) == {a1.key}
        assert set(results[3].keys()) == {a2.key}
        assert len(results[4]) == 2
        assert not service._inflight_analyses

        # Verify failed analysis cleans up inflight registry so a retry works
        a3 = make_article(id="703", title="실패 후 재시도 공지")

        async def fail_once(group, cfg, **kwargs):
            await asyncio.sleep(0.01)
            raise RuntimeError("transient error")

        async def run_failing():
            with patch.object(service, "analyze_with_openai", side_effect=fail_once):
                return await asyncio.gather(
                    service.shared_facts(db, [a3], config),
                    service.shared_facts(db, [a3], config),
                    return_exceptions=True,
                )

        outcomes = asyncio.run(run_failing())
        assert all(isinstance(o, RuntimeError) for o in outcomes)
        assert not service._inflight_analyses
    finally:
        conn.close()


def test_per_notice_delivery_dedup_under_multithreaded_sqlite_concurrency(tmp_path):
    db_path = tmp_path / "concurrent_dedup.sqlite3"
    init_conn = sqlite3.connect(db_path)
    try:
        init_store = SQLiteStorage(init_conn)
        with init_store.transaction():
            for cid in range(1, 21):
                init_store.save(User(chat_id=cid, boards={234}))
    finally:
        init_conn.close()

    workers = 8
    barrier = threading.Barrier(workers)
    notices = [f"234:{i}:hash{i}" for i in range(1, 11)]

    def worker(_worker_id: int) -> tuple[int, int]:
        conn = sqlite3.connect(db_path, timeout=10.0)
        try:
            store = SQLiteStorage(conn)
            barrier.wait()
            won = 0
            skipped = 0
            for notice in notices:
                with store.transaction():
                    for cid in range(1, 21):
                        if store.enqueue(cid, notice, "notice:0", {"text": notice}, board=234):
                            won += 1
                        else:
                            skipped += 1
            return won, skipped
        finally:
            conn.close()

    with ThreadPoolExecutor(max_workers=workers) as pool:
        results = list(pool.map(worker, range(workers)))

    total_won = sum(w for w, _ in results)
    total_skipped = sum(s for _, s in results)
    expected_unique = 20 * len(notices)
    assert total_won == expected_unique
    assert total_skipped == expected_unique * (workers - 1)

    verify_conn = sqlite3.connect(db_path)
    try:
        assert verify_conn.execute("SELECT COUNT(*) FROM deliveries").fetchone()[0] == expected_unique
        assert verify_conn.execute("SELECT COUNT(*) FROM outbox").fetchone()[0] == expected_unique
    finally:
        verify_conn.close()


def test_concurrent_distribute_calls_dedup_deliveries(config, make_article):
    conn = sqlite3.connect(":memory:")
    try:
        db = SQLiteStorage(conn)
        article = make_article(id="801", board_id=234, title="필수 등록금 납부")
        with db.transaction():
            for cid in range(1, 101):
                db.save(User(chat_id=cid, boards={234}))
            db.put("batch", {"at": time.time(), "articles": [article.to_dict()]})

        async def run_two():
            await asyncio.gather(
                service.distribute(db, config),
                service.distribute(db, config),
            )

        asyncio.run(run_two())
        assert conn.execute("SELECT COUNT(*) FROM deliveries").fetchone()[0] == 100
        assert conn.execute("SELECT COUNT(*) FROM outbox").fetchone()[0] == 100
    finally:
        conn.close()
