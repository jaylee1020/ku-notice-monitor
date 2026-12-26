from __future__ import annotations

import asyncio
import json
import os
import signal
from datetime import datetime
from unittest.mock import AsyncMock, MagicMock, patch

from ku_notice_monitor import __main__ as runtime
from ku_notice_monitor import crawl
from ku_notice_monitor.catchup import (
    CatchupSession,
    catchup_enabled,
    catchup_stale_hours,
    catchup_window_hours,
    format_missed_summary,
    get_last_crawl_at,
    is_cursor_stale,
    touch_crawl_cursor,
)
from ku_notice_monitor.search import SearchQuery, run_search
from ku_notice_monitor.select import Notice
from ku_notice_monitor.store import KST, connect

BOARDS = {b["id"]: b for b in crawl.catalog()}


def _rss_xml(board_id: int, items: list[tuple[int, str, str, str]]) -> bytes:
    """Build a minimal K2Web RSS feed with (seq, title, pubDate, description) items."""
    chunks = ['<?xml version="1.0" encoding="UTF-8"?><rss><channel><title>KU</title>']
    for seq, title, pub_date, desc in items:
        chunks.append(
            f"<item>"
            f"<title>{title}</title>"
            f"<link>https://www.konkuk.ac.kr/bbs/konkuk/{board_id}/{seq}/artclView.do</link>"
            f"<pubDate>{pub_date}</pubDate>"
            f"<description>{desc}</description>"
            f"</item>"
        )
    chunks.append("</channel></rss>")
    return "".join(chunks).encode("utf-8")


def _html_list(board_id: int, items: list[tuple[int, str, str]]) -> bytes:
    """Build a minimal K2Web HTML list page with (seq, title, date_str) items."""
    rows = []
    for seq, title, dt in items:
        rows.append(
            f'<tr><td><a href="/bbs/ee/{board_id}/{seq}/artclView.do"><strong>{title}</strong></a></td>'
            f'<td class="td-date">{dt}</td></tr>'
        )
    return ("<html><body><table>" + "".join(rows) + "</table></body></html>").encode("utf-8")


def _seed_user(db, chat: int, *, major: str = "컴퓨터공학부", interests: list[str] | None = None) -> None:
    profile = {
        "major": major,
        "college": "공과대학" if major == "컴퓨터공학부" else "",
        "year": "3학년",
        "status": "재학",
        "interests": interests if interests is not None else ["장학", "인턴"],
        "bio": "",
    }
    with db:
        db.execute(
            "INSERT INTO people(chat,state,profile) VALUES(?,?,?)",
            (chat, "active", json.dumps(profile, ensure_ascii=False)),
        )


def test_catchup_env_defaults_and_cursor_staleness(monkeypatch) -> None:
    monkeypatch.delenv("CATCHUP_GUARD", raising=False)
    monkeypatch.delenv("CATCHUP_WINDOW_HOURS", raising=False)
    monkeypatch.delenv("CATCHUP_STALE_HOURS", raising=False)
    assert catchup_enabled() is True
    assert catchup_window_hours() == 24.0
    assert catchup_stale_hours() == 24.0

    monkeypatch.setenv("CATCHUP_GUARD", "0")
    assert catchup_enabled() is False
    monkeypatch.setenv("CATCHUP_GUARD", "off")
    assert catchup_enabled() is False
    monkeypatch.setenv("CATCHUP_GUARD", "1")
    assert catchup_enabled() is True

    monkeypatch.setenv("CATCHUP_WINDOW_HOURS", "12")
    assert catchup_window_hours() == 12.0
    assert catchup_stale_hours() == 12.0
    monkeypatch.setenv("CATCHUP_STALE_HOURS", "48")
    assert catchup_stale_hours() == 48.0
    monkeypatch.setenv("CATCHUP_WINDOW_HOURS", "invalid")
    assert catchup_window_hours() == 24.0

    db = connect(":memory:")
    now = datetime(2026, 12, 20, 12, 0, 0, tzinfo=KST).timestamp()
    # Brand-new DB with empty cache is NOT stale (collect baselines silently).
    assert is_cursor_stale(db, now=now, stale_hours=24.0) is False

    # Existing cache + NULL last_crawl_at -> stale.
    with db:
        db.execute("INSERT INTO cache VALUES('https://www.konkuk.ac.kr/bbs/konkuk/234/rssList.do','','')")
    assert get_last_crawl_at(db) is None
    assert is_cursor_stale(db, now=now, stale_hours=24.0) is True

    # Fresh cursor (2 hours ago) -> not stale.
    touch_crawl_cursor(db, now=now - 2 * 3600)
    assert is_cursor_stale(db, now=now, stale_hours=24.0) is False

    # Stale cursor (30 hours ago) -> stale.
    touch_crawl_cursor(db, now=now - 30 * 3600)
    assert is_cursor_stale(db, now=now, stale_hours=24.0) is True
    db.close()


def test_catchup_sends_recent_only_and_bundles_older_across_boards(monkeypatch) -> None:
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    db = connect(":memory:")
    _seed_user(db, 101, interests=["장학", "인턴"])
    _seed_user(db, 102, major="수학과", interests=["교환학생"])

    board_rss = BOARDS[234]  # 학사공지 (k2web_rss)
    board_html = BOARDS[407]  # 전기전자공학부 (k2web_list)
    with db:
        db.execute("INSERT INTO cache VALUES(?, '', '')", (crawl.listing(board_rss),))
        db.execute("INSERT INTO cache VALUES(?, '', '')", (crawl.listing(board_html),))
    now = datetime(2026, 12, 20, 12, 0, 0, tzinfo=KST).timestamp()
    touch_crawl_cursor(db, now=now - 72 * 3600)  # 3 days stale

    rss_data = _rss_xml(
        234,
        [
            # Recent (3 hours ago) -> normal individual alert
            (501, "2026 겨울 장학금 추가 신청 안내", "Sun, 20 Dec 2026 09:00:00 +0900", "대상: 전학년 재학생"),
            # Older (36 hours ago) -> bundled into '놓친 공지 n건'
            (498, "국가장학금 1차 마감 안내", "Fri, 18 Dec 2026 18:00:00 +0900", "대상: 재학생"),
            # Older (4 days ago) -> bundled into '놓친 공지 n건'
            (495, "동계 인턴 모집 공고", "Wed, 16 Dec 2026 10:00:00 +0900", "대상: 3학년 재학생"),
            # Older (3 days ago) matching user 102 only
            (496, "2027 교환학생 선발 안내", "Thu, 17 Dec 2026 11:00:00 +0900", "대상: 재학생"),
        ],
    )
    html_data = _html_list(
        407,
        [
            # Date-only older notice (2026-12-17, >24h before 2026-12-20 12:00) matching user 101 via major/interest
            (801, "컴퓨터공학부 인턴 설명회 안내", "2026.12.17"),
        ],
    )

    reader = AsyncMock(body_waits={}, unread_pages={}, full_reads={})
    reader.http = MagicMock()
    reader.fetch.side_effect = [
        (rss_data, "e2", ""),
        (html_data, "e3", ""),
    ]

    session = CatchupSession(now=now, window_hours=24.0)
    asyncio.run(crawl.collect(db, reader, board_rss, catchup=session))
    asyncio.run(crawl.collect(db, reader, board_html, catchup=session))
    summarized = session.flush(db)
    assert summarized == 2  # both user 101 and user 102 had missed older notices

    # Drain all queued messages and inspect what each user actually receives.
    sent_by_chat: dict[int, list[str]] = {}

    async def fake_send(method: str, **payload):
        if method == "sendMessage":
            sent_by_chat.setdefault(int(payload["chat_id"]), []).append(str(payload["text"]))
        return True

    api = MagicMock()
    api.call = AsyncMock(side_effect=fake_send)
    with patch("time.time", side_effect=iter(range(int(now), int(now) + 100))):
        while asyncio.run(runtime.drain(db, api)):
            pass

    # User 101 gets: 1 individual recent card + 1 single bundled summary for 3 older notices (498, 495, 801)
    assert len(sent_by_chat[101]) == 2
    assert any("2026 겨울 장학금 추가 신청 안내" in msg and "📌" in msg for msg in sent_by_chat[101])
    summary_101 = next(msg for msg in sent_by_chat[101] if "놓친 공지 3건" in msg)
    assert "국가장학금 1차 마감 안내" in summary_101
    assert "동계 인턴 모집 공고" in summary_101
    assert "컴퓨터공학부 인턴 설명회 안내" in summary_101
    assert "교환학생" not in summary_101

    # User 102 gets: 0 individual cards + 1 single bundled summary for 1 older notice (496)
    assert len(sent_by_chat[102]) == 1
    assert "놓친 공지 1건" in sent_by_chat[102][0]
    assert "교환학생 선발 안내" in sent_by_chat[102][0]

    # Missed notices are stored in posts and searchable via /search, while synthetic catchup post is excluded.
    rows, total, _ = run_search(db, SearchQuery(sid="1", keywords=["국가장학금"]))
    assert total == 1 and rows[0]["title"] == "국가장학금 1차 마감 안내"
    catchup_rows, catchup_total, _ = run_search(db, SearchQuery(sid="2", keywords=["놓친"]))
    assert catchup_total == 0

    # Bundled notices are recorded in receipts so they cannot be re-sent later.
    receipts_101 = {r[0] for r in db.execute("SELECT key FROM receipts WHERE chat=101")}
    assert {"234:498", "234:495", "407:801"}.issubset(receipts_101)
    db.close()


def test_catchup_disabled_sends_all_individually(monkeypatch) -> None:
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    monkeypatch.setenv("CATCHUP_GUARD", "0")
    assert catchup_enabled() is False

    db = connect(":memory:")
    _seed_user(db, 101, interests=["장학"])
    board = BOARDS[234]
    with db:
        db.execute("INSERT INTO cache VALUES(?, '', '')", (crawl.listing(board),))

    rss_data = _rss_xml(
        234,
        [
            (601, "최근 장학 안내", "Sun, 20 Dec 2026 10:00:00 +0900", "대상: 재학생"),
            (600, "사흘 전 장학 안내", "Thu, 17 Dec 2026 10:00:00 +0900", "대상: 재학생"),
        ],
    )
    reader = AsyncMock(body_waits={}, unread_pages={}, full_reads={})
    reader.http = MagicMock()
    reader.fetch.return_value = (rss_data, "e1", "")

    # Without catchup session (guard disabled), both are queued individually.
    asyncio.run(crawl.collect(db, reader, board, catchup=None))
    assert db.execute("SELECT COUNT(*) FROM mail WHERE chat=101 AND payload IS NULL").fetchone()[0] == 2
    db.close()


def test_runtime_run_activates_catchup_guard_on_stale_restart(tmp_path, monkeypatch) -> None:
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    monkeypatch.setenv("CATCHUP_GUARD", "1")
    monkeypatch.setenv("CATCHUP_WINDOW_HOURS", "24")
    monkeypatch.setenv("CRAWL_INTERVAL_SEC", "3600")
    monkeypatch.setenv("HEARTBEAT_PATH", "")

    db = connect(str(tmp_path / "restart.sqlite3"))
    _seed_user(db, 101, interests=["장학"])
    board = BOARDS[234]
    with db:
        db.execute("INSERT INTO cache VALUES(?, '', '')", (crawl.listing(board),))
    now = datetime(2026, 12, 20, 12, 0, 0, tzinfo=KST).timestamp()
    touch_crawl_cursor(db, now=now - 50 * 3600)

    rss_data = _rss_xml(
        234,
        [
            (701, "최근 장학 공지", "Sun, 20 Dec 2026 11:00:00 +0900", "대상: 재학생"),
            (700, "오래된 장학 공지 1", "Fri, 18 Dec 2026 10:00:00 +0900", "대상: 재학생"),
            (699, "오래된 장학 공지 2", "Thu, 17 Dec 2026 10:00:00 +0900", "대상: 재학생"),
        ],
    )
    fake_reader = AsyncMock(body_waits={}, unread_pages={}, full_reads={})
    fake_reader.http = MagicMock()
    fake_reader.fetch.return_value = (rss_data, "e9", "")

    fake_api = MagicMock()
    fake_api.call = AsyncMock(return_value=True)

    async def fake_poll(_db, _api):
        await asyncio.sleep(0.05)
        return False

    async def fake_drain(_db, _api):
        await asyncio.sleep(0.05)
        return False

    async def scenario():
        task = asyncio.create_task(runtime.run(db))
        await asyncio.sleep(0.2)
        os.kill(os.getpid(), signal.SIGTERM)
        await asyncio.wait_for(task, timeout=3.0)

    with (
        patch.object(runtime, "Telegram", return_value=fake_api),
        patch.object(runtime, "Reader", return_value=fake_reader),
        patch.object(runtime, "catalog", return_value=[board]),
        patch.object(runtime, "poll", side_effect=fake_poll),
        patch.object(runtime, "drain", side_effect=fake_drain),
        patch("ku_notice_monitor.catchup.time.time", return_value=now),
    ):
        asyncio.run(scenario())

    # 1 individual card (701) + 1 catchup summary payload (for 700 & 699)
    mails = db.execute("SELECT post, payload FROM mail WHERE chat=101 AND bundled IS NULL ORDER BY rowid").fetchall()
    assert len(mails) == 2
    assert mails[0]["payload"] is None
    summary_payload = json.loads(mails[1]["payload"])
    assert "놓친 공지 2건" in summary_payload["text"]
    # Cursor timestamp was updated at end of cycle so next restart won't be stale.
    assert get_last_crawl_at(db) == now
    db.close()


def test_format_missed_summary_splits_a_large_backlog() -> None:
    notices = [
        Notice(
            f"234:{i}",
            f"긴 제목 공지사항 테스트 {i} " + "가" * 40,
            "학사공지",
            f"2026-12-{10 + (i % 9):02d}",
            f"https://www.konkuk.ac.kr/bbs/konkuk/234/{i}/artclView.do",
        )
        for i in range(300)
    ]
    messages = format_missed_summary([(n, "") for n in notices[:25]])
    assert len(messages) == 1 and "놓친 공지 25건 요약\n" in messages[0]["text"]
    assert all(f"공지사항 테스트 {i} " in messages[0]["text"] for i in range(25))
    assert "/search" not in messages[0]["text"]

    messages = format_missed_summary([(n, "") for n in notices])
    assert len(messages) == 5
    shown = sum(m["text"].count("https://") for m in messages)
    assert f"나머지 {300 - shown}건은 /search 로 찾아보세요." in messages[-1]["text"]
    for m in messages:
        assert len(m["text"]) <= 4000 and m["link_preview_options"] == {"is_disabled": True}


def test_reserved_mail_survives_restart_and_digest_drain(tmp_path):
    path = str(tmp_path / "restart.db")
    db = connect(path)
    _seed_user(db, 101)
    with db:
        db.execute("UPDATE people SET mode='daily'")
        db.execute("CREATE TABLE deliveries(id INTEGER PRIMARY KEY, chat_id INTEGER, notice TEXT, kind TEXT)")
        for i in range(1, 4):
            db.execute("INSERT INTO deliveries VALUES(?,101,'234:77:hash',?)", (i, f"notice:{i}"))
            db.execute("INSERT INTO posts(id,key) VALUES(?,?)", (i, f"legacy:delivery:{i}"))
            db.execute("INSERT INTO mail(chat,post,payload) VALUES(101,?,?)", (i, json.dumps({"text": "장학"})))
        db.execute("INSERT INTO posts(id,key,title,published) VALUES(4,'234:98','공지','2020-01-01')")
        db.execute("INSERT INTO mail(chat,post) VALUES(101,4)")
    assert is_cursor_stale(db)
    CatchupSession().hold_backlog(db)
    db.close()
    db = connect(path)
    api = MagicMock()
    api.call = AsyncMock()
    assert not asyncio.run(runtime.drain(db, api))
    assert CatchupSession().flush(db) == 1
    assert CatchupSession().flush(db) == 0
    assert asyncio.run(runtime.drain(db, api))
    assert "놓친 공지 2건" in api.call.call_args.kwargs["text"]
    assert db.execute("SELECT COUNT(*) FROM mail WHERE bundled>0 AND sent IS NULL").fetchone()[0] == 4
    assert db.execute("SELECT COUNT(*) FROM receipts").fetchone()[0] == 2
    assert not asyncio.run(runtime.drain(db, api))
    db.close()


def test_exact_cutoff_unknown_and_date_only():
    now = datetime(2026, 12, 20, 12, tzinfo=KST).timestamp()
    guard = CatchupSession(now=now, window_hours=24)
    assert guard.is_recent(Notice("1", "", "", "", "", published_at=now - 86400))
    assert not guard.is_recent(Notice("2", "", "", "", "", published_at=now - 86401))
    assert not guard.is_recent(Notice("3", "", "", "2026-12-19", ""))
    assert not guard.is_recent(Notice("4", "", "", "", ""))
    assert crawl._parse_published_ts("2026-12-20T03:00:00Z") == now
