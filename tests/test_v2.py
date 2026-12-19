import asyncio
import json
import sqlite3
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest

from ku_notice_monitor import crawl
from ku_notice_monitor.__main__ import Failure, Telegram, drain, poll
from ku_notice_monitor.dialog import handle
from ku_notice_monitor.select import Facts, Notice, analyze, match, publish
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
    with pytest.raises(FileExistsError):
        migrate(source, target)
    assert source.read_bytes() == before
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
    assert asyncio.run(analyze(db, http, Notice("1:3", "제목", "", "", ""))).summary == "제목"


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
    reader = AsyncMock()
    data = (fixtures / "itsp_list_startup.html").read_bytes()
    detail = (fixtures / "itsp_detail_startup.html").read_bytes()
    reader.fetch.side_effect = [
        (data, "one", "date"),
        (data.replace(b"332275", b"332276"), "two", ""),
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
    "target,allowed", [("3학년 이상", False), ("1~3학년", True), ("3~4학년", False), ("재학생 제외", False)]
)
def test_target(target, allowed):
    assert bool(match(profile, notice, Facts("", audience=target))) == allowed
