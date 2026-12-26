"""Regressions found in the December 2026 full review, with controls against over-correction."""

import asyncio
import fcntl
import json
import os
import signal
import sqlite3
from datetime import datetime, timedelta
from email.utils import format_datetime
from unittest.mock import AsyncMock, MagicMock, patch

import aiohttp
import pytest

from ku_notice_monitor import __main__ as runtime
from ku_notice_monitor import crawl, ops
from ku_notice_monitor.dialog import handle
from ku_notice_monitor.select import Facts, Notice, candidate, has_term, match, publish
from ku_notice_monitor.store import KST, SCHEMA, connect, migrate
from tests.test_migration_rehearsal import _create_legacy_db

BASE = {"major": "컴퓨터공학부", "year": "2학년", "status": "재학", "interests": ["장학"], "bio": ""}
BOARDS = {b["id"]: b for b in crawl.catalog()}
LONG_BODY = "대상: 재학생\n국가장학금 1차 신청은 한국장학재단 누리집에서 진행하며 가구원 동의가 꼭 필요합니다."


@pytest.fixture
def db():
    conn = connect(":memory:")
    yield conn
    conn.close()


def _notice(title="장학 안내", body="", key="240:1", board="일반공지", college="대학 공통", published="2026-12-20"):
    return Notice(key, title, board, published, "https://www.konkuk.ac.kr/x", body, college)


def _add(db, chat=1, **changes):
    with db:
        db.execute(
            "insert into people(chat,profile) values(?,?)", (chat, json.dumps(BASE | changes, ensure_ascii=False))
        )


def _message(text, uid=1):
    return {"message": {"chat": {"type": "private", "id": uid}, "text": text}}


# --- Personalization -------------------------------------------------------------------------


@pytest.mark.parametrize(
    "target,changes,expected",
    [
        # Two groups in one list: belonging to either is enough.
        ("신입생 및 재학생", {}, True),
        ("신·편입생, 재학생", {}, True),
        ("신입생 및 재학생", {"status": "휴학"}, False),
        ("신입생, 편입생, 복학생", {"status": "휴학"}, True),
        ("신입생, 편입생, 복학생", {}, False),
        ("신입생, 복학생", {"year": "1학년"}, True),
        ("신입생 (재학생 제외)", {"year": "1학년"}, True),
        ("신입생 (재학생 제외)", {}, False),
        ("신입생", {}, False),
        # A year and a status together still mean both.
        ("4학년 재학생", {}, False),
        ("2학년 이상 재학생", {"status": "휴학"}, False),
        # Exclusions written as a sentence.
        ("학부생(휴학생은 제외)", {}, True),
        ("학부생(휴학생은 제외)", {"status": "휴학"}, False),
        ("휴학생 신청 불가", {}, True),
        ("휴학생 신청 불가", {"status": "군휴학"}, False),
        ("휴학생 및 졸업생은 지원할 수 없음", {}, True),
        ("휴학생 및 졸업생은 지원할 수 없음", {"status": "졸업"}, False),
        ("4학년은 지원 불가", {}, True),
        ("4학년은 지원 불가", {"year": "4학년"}, False),
        ("4학년 재학생은 신청 불가", {}, True),
        ("3학년 이상 신청 불가", {}, True),
        ("3학년 이상 신청 불가", {"year": "4학년"}, False),
        # Words that end in 전공/학과 but name no department.
        ("복수전공 희망자", {}, True),
        ("다전공 및 부전공 이수자", {}, True),
        ("소단위전공 이수예정자", {}, True),
        ("전학과 학생", {}, True),
        ("모든학과", {}, True),
        ("타학과 학생 제외", {}, True),
        ("수학과 학생", {}, False),
        ("컴퓨터공학부 학생은 신청 불가", {}, False),
        ("수학과 학생은 신청 불가", {}, True),
        # A document name is not a status condition.
        ("소득 8구간 이하, 재학증명서 제출", {"status": "휴학"}, True),
        ("재학생", {"status": "기타"}, True),
    ],
)
def test_common_eligibility_phrases(target, changes, expected):
    for notice, facts in (
        (_notice(body=f"신청자격: {target}"), Facts("")),
        (_notice(), Facts("", audience=target)),
    ):
        assert bool(match(BASE | changes, notice, facts)) is expected
        assert candidate(BASE | changes, notice, facts) is expected


@pytest.mark.parametrize("title", ["2027학년도 1학기 휴학 신청 안내", "일반휴학 및 군휴학 신청 안내", "휴학 연장 안내"])
def test_enrolled_students_see_leave_application_notices(title):
    notice = _notice(title, key="234:1", board="학사공지")
    assert match(BASE | {"interests": ["휴학"]}, notice, Facts(""))
    # Without the interest it stays out of an enrolled student's feed, but reaches a student on leave.
    assert not match(BASE, notice, Facts(""))
    assert match(BASE | {"interests": [], "status": "휴학"}, notice, Facts(""))


def test_short_latin_keywords_match_whole_words():
    for text in ("office@konkuk.ac.kr email", "training", "paid"):
        assert not has_term(text, "AI")
    for text in ("ai융합 특강", "생성형 ai", "ai·sw 교육", "2026ai캠프"):
        assert has_term(text, "AI")
    assert has_term("internship 모집", "intern") and has_term("c++ 특강", "C++") and not has_term("x", " ")
    contact = _notice(body="문의: office@konkuk.ac.kr / email 접수")
    assert match(BASE | {"excludes": ["AI"]}, contact, Facts(""))
    assert not match(BASE | {"interests": ["AI"]}, contact, Facts(""))


def test_bio_filler_words_are_not_interests():
    # The onboarding prompt itself suggests this sentence.
    person = BASE | {"interests": [], "major": "", "bio": "내년 교환학생을 준비 중인 3학년"}
    assert not match(person, _notice("실험실 안전교육", "준비물: 필기구. 내년 3학년 필수"), Facts(""))
    assert "교환학생" in match(person, _notice("교환학생 선발"), Facts(""))


# --- Duplicate delivery ----------------------------------------------------------------------


def test_same_text_on_two_boards_is_sent_once(db):
    _add(db, 1)
    _add(db, 2, major="수학과", interests=["국가장학금"])
    assert publish(db, _notice("국가장학금 안내", LONG_BODY, "235:1", "장학공지"), Facts("")) == 2
    copy = _notice("국가장학금 안내", LONG_BODY + "\n", "775:9", "컴퓨터공학부", "공과대학", "2026-12-21")
    assert publish(db, copy, Facts("")) == 0
    # The copy stays searchable, and a subscriber who has not received the text still gets it.
    assert db.execute("select count(*) from posts").fetchone()[0] == 2
    _add(db, 3, college="공과대학")
    assert publish(db, _notice("국가장학금 안내", LONG_BODY, "755:3", "공과대학", "공과대학"), Facts("")) == 1


@pytest.mark.parametrize(
    "changes",
    [
        {"body": LONG_BODY.replace("1차", "2차")},
        {"body": "첨부파일 참조"},
        {"title": "국가장학금 추가 안내"},
        {"published": "2026-10-01"},
        {"published": ""},
    ],
)
def test_similar_but_different_notices_are_both_sent(db, changes):
    _add(db)
    first = {"title": "국가장학금 안내", "body": LONG_BODY}
    if changes.get("body") == "첨부파일 참조":
        first["body"] = "첨부파일 참조"
    assert publish(db, _notice(key="235:1", **first), Facts("")) == 1
    assert publish(db, _notice(key="240:2", **(first | changes)), Facts("")) == 1


# --- Delivery during an outage ---------------------------------------------------------------


@pytest.mark.parametrize("mode", ["immediate", "daily"])
def test_outage_does_not_discard_queued_notices(db, mode):
    _add(db)
    publish(db, _notice(), Facts(""))
    with db:
        db.execute("update people set mode=?", (mode,))
    api = AsyncMock()
    api.call.side_effect = [runtime.Failure(code) for code in (503, 502, 429, 500) * 5] + [True]
    for _ in range(20):
        with db:
            db.execute("update mail set due=0")
        assert asyncio.run(runtime.drain(db, api))
        row = db.execute("select sent,attempts,due from mail").fetchone()
        assert row["sent"] is None and row["attempts"] < 8 and row["due"] > 0
    with db:
        db.execute("update mail set due=0")
    assert asyncio.run(runtime.drain(db, api))
    assert db.execute("select sent from mail").fetchone()[0] is not None


def test_uncertain_sends_stay_bounded(db):
    _add(db)
    publish(db, _notice(), Facts(""))
    api = AsyncMock()
    api.call.side_effect = runtime.Failure(503, uncertain=True)
    for _ in range(20):
        with db:
            db.execute("update mail set due=0")
        asyncio.run(runtime.drain(db, api))
    assert api.call.await_count == 8


@pytest.mark.parametrize(
    "error,uncertain",
    [
        (aiohttp.ClientConnectorError(MagicMock(), OSError("no route")), False),
        (aiohttp.ConnectionTimeoutError(), False),
        (aiohttp.ServerDisconnectedError(), True),
        (TimeoutError(), True),
        (aiohttp.ContentTypeError(MagicMock(), (), status=502), False),
        (aiohttp.ContentTypeError(MagicMock(), (), status=200), True),
    ],
)
def test_telegram_failure_says_whether_the_message_may_have_arrived(monkeypatch, error, uncertain):
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "dummy")
    http = MagicMock()
    http.post.side_effect = error
    with pytest.raises(runtime.Failure) as exc:
        asyncio.run(runtime.Telegram(http).call("sendMessage", chat_id=1, text="x"))
    assert exc.value.code == 503 and exc.value.uncertain is uncertain


@pytest.mark.parametrize("interval,wait", [("900", 50), ("60", 10)])
def test_client_outlasts_a_poll_and_a_heartbeat_covers_several(db, monkeypatch, interval, wait):
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "dummy")
    monkeypatch.setenv("CRAWL_INTERVAL_SEC", interval)
    http = MagicMock()
    http.post.return_value.__aenter__.return_value.json = AsyncMock(return_value={"ok": True, "result": []})
    api = runtime.Telegram(http)
    asyncio.run(runtime.poll(db, api))
    asyncio.run(api.call("sendMessage", chat_id=1, text="x"))
    asked, sent = (call.kwargs for call in http.post.call_args_list)
    assert asked["json"]["timeout"] == wait
    assert wait < asked["timeout"].total <= wait + 10
    # A send in progress must end within the grace period of a shutdown.
    assert sent["timeout"].total < runtime._SEND_GRACE_SEC


def _run_until(db, monkeypatch, *, api_call, collect, boards, stop_when, **patches):
    monkeypatch.setenv("HEARTBEAT_PATH", "")
    monkeypatch.setenv("CRAWL_INTERVAL_SEC", "3600")
    monkeypatch.setenv("CATCHUP_GUARD", "0")
    api = MagicMock()
    api.call = api_call

    async def scenario():
        task = asyncio.create_task(runtime.run(db))
        async with asyncio.timeout(5):
            while not stop_when() and not task.done():
                await asyncio.sleep(0.01)
            if not task.done():
                os.kill(os.getpid(), signal.SIGTERM)
            await task

    with (
        patch.object(runtime, "Telegram", return_value=api),
        patch.object(runtime, "catalog", return_value=boards),
        patch.object(runtime, "collect", side_effect=collect),
        patch.multiple(runtime, **patches) if patches else patch.object(runtime, "_MIN_CRAWL_INTERVAL_SEC", 60),
    ):
        asyncio.run(scenario())


def test_shutdown_records_a_send_in_progress(db, monkeypatch):
    _add(db)
    publish(db, _notice(), Facts(""))
    sending = []

    async def call(method, **_payload):
        if method == "getUpdates":
            await asyncio.sleep(60)
        if method == "sendMessage":
            sending.append(1)
            await asyncio.sleep(0.3)
        return True

    async def collect(*_args, **_kwargs):
        return None

    _run_until(db, monkeypatch, api_call=call, collect=collect, boards=[], stop_when=lambda: bool(sending))
    # Otherwise the next start would deliver the same notice again.
    assert sending == [1]
    assert db.execute("select sent from mail").fetchone()[0] is not None


def test_one_broken_board_or_locked_db_does_not_stop_the_process(db, monkeypatch):
    seen = []

    async def call(method, **_payload):
        if method == "getUpdates":
            await asyncio.sleep(60)
        return True

    async def collect(_db, _reader, board, **_kwargs):
        seen.append(board["id"])
        if board["id"] == 1:
            raise AttributeError("unexpected markup")

    locked = MagicMock(side_effect=sqlite3.OperationalError("database is locked"))
    metrics = MagicMock(return_value={"pending_mail": 0, "active_users": 0})
    _run_until(
        db,
        monkeypatch,
        api_call=call,
        collect=collect,
        boards=[{"id": 1}, {"id": 2}],
        stop_when=lambda: metrics.call_count >= 2,
        CatchupSession=MagicMock(return_value=MagicMock(flush=locked)),
        _heartbeat_metrics=metrics,
    )
    assert seen == [1, 2] and locked.called


def test_corrupt_profile_does_not_block_other_subscribers(db):
    with db:
        db.execute("insert into people(chat,profile) values(7,'{broken'),(8,'[1]')")
    _add(db)
    assert publish(db, _notice(), Facts("")) == 1


# --- Cost ------------------------------------------------------------------------------------


def _rss(*items):
    rows = "".join(
        f"<item><title>{title}</title><link>/bbs/konkuk/234/{seq}/artclView.do</link>"
        f"<pubDate>{format_datetime(datetime.now(KST))}</pubDate><description>{body}</description></item>"
        for seq, title, body in items
    )
    return f"<rss><channel>{rows}</channel></rss>".encode()


def test_no_gemini_call_without_an_active_subscriber(db, monkeypatch):
    tomorrow = datetime.now(KST).date() + timedelta(days=1)
    monkeypatch.setenv("GEMINI_API_KEY", "dummy")
    board = BOARDS[234]
    _add(db)
    with db:
        db.execute("update people set state='paused'")
        db.execute("insert into cache values(?,'','')", (crawl.listing(board),))
    reader = AsyncMock(body_waits={}, unread_pages={}, full_reads={})
    reader.http = MagicMock()
    reader.fetch.return_value = (_rss((1, "장학 안내", f"마감: {tomorrow.month}월 {tomorrow.day}일")), "", "")
    asyncio.run(crawl.collect(db, reader, board))
    reader.http.post.assert_not_called()
    assert db.execute("select count(*) from reservations").fetchone()[0] == 0
    assert f"{tomorrow.month}월 {tomorrow.day}일" in db.execute("select deadline from posts").fetchone()[0]


# --- Exclusions and queued mail --------------------------------------------------------------


def test_new_exclusion_applies_to_a_waiting_digest(db):
    _add(db, interests=["장학", "채용"])
    _add(db, 2, interests=["채용"])
    with db:
        db.execute("update people set mode='weekly'")
    publish(db, _notice("채용 설명회", key="240:1"), Facts(""))
    publish(db, _notice("장학 안내", key="240:2"), Facts(""))
    with db:
        db.execute("insert into posts(id,key,title) values(90,'catchup:x','')")
        db.execute("""insert into mail(chat,post,payload) values(1,90,'{"text":"채용 요약"}')""")
        db.execute("insert into posts(id,key,title) values(91,'240:3','지난 채용')")
        db.execute("insert into mail(chat,post,sent) values(1,91,1)")
    answer = handle(db, _message("/exclude 채용"))
    assert answer and "1건도 뺐어요" in answer[1]["text"]
    query = "select p.title from mail m join posts p on p.id=m.post where chat=1 order by p.id"
    left = [r[0] for r in db.execute(query)]
    # Sent history and an already composed summary stay. So does the other subscriber's mail.
    assert left == ["장학 안내", "", "지난 채용"]
    assert db.execute("select count(*) from mail where chat=2").fetchone()[0] == 1


# --- Database safety -------------------------------------------------------------------------


def _dump(db, tables):
    return {t: [tuple(r) for r in db.execute(f"select * from {t} order by 1,2")] for t in tables}


@pytest.mark.parametrize("version", [1, 2, 3, 4, 5])
def test_first_crawl_after_migration_keeps_every_record(tmp_path, monkeypatch, version):
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    source, target = tmp_path / "v1.sqlite3", tmp_path / "v2.sqlite3"
    _create_legacy_db(source, version)
    old = sqlite3.connect(source)
    legacy = [r[0] for r in old.execute("select name from sqlite_master where type='table'")]
    before = _dump(old, legacy)
    old.close()

    migrate(source, target)
    db = connect(str(target))
    assert _dump(db, legacy) == before
    kept = ("people", "receipts", "mail", "cursor_state")
    imported = _dump(db, kept)
    keys = [r[0] for r in db.execute("select key from posts order by id")]
    assert len(imported["people"]) == 3 and len(imported["receipts"]) == 3 and len(imported["mail"]) == 1

    # The baseline notice is still listed. It must gain its title without a second delivery.
    reader = AsyncMock(body_waits={}, unread_pages={}, full_reads={})
    reader.http = MagicMock()
    reader.fetch.return_value = (_rss((100, "학사 안내", "본문")), "", "")
    asyncio.run(crawl.collect(db, reader, BOARDS[234]))
    db.close()

    db = connect(str(target))
    assert _dump(db, legacy) == before and _dump(db, kept) == imported
    assert [r[0] for r in db.execute("select key from posts order by id")] == keys
    post = db.execute("select title,published,url,body,fingerprint from posts where key='234:100'").fetchone()
    assert post["title"] == "기존 학사공지" and post["published"] and post["body"] == "본문" and post["fingerprint"]
    db.close()


def test_key_only_baseline_row_becomes_searchable(db):
    board = BOARDS[234]
    with db:
        db.execute("insert into posts(key,board) values('234:5','')")
        db.execute("insert into cache values(?,'','')", (crawl.listing(board),))
    _add(db)
    reader = AsyncMock(body_waits={}, unread_pages={}, full_reads={})
    reader.fetch.return_value = (_rss((5, "장학 안내", "본문")), "", "")
    asyncio.run(crawl.collect(db, reader, board))
    assert db.execute("select count(*) from mail").fetchone()[0] == 0
    answer = handle(db, _message("/search 장학"))
    assert answer and "장학 안내" in answer[1]["text"]


def test_interrupted_creation_leaves_a_reusable_file(tmp_path):
    path = str(tmp_path / "new.sqlite3")
    broken = SCHEMA.replace("CREATE TABLE IF NOT EXISTS receipts", "CREATE TABLE BROKEN SYNTAX receipts")
    with patch("ku_notice_monitor.store.SCHEMA", broken), pytest.raises(sqlite3.OperationalError):
        connect(path)
    db = connect(path)
    assert db.execute("select count(*) from people").fetchone()[0] == 0
    db.close()


def test_restore_refuses_while_the_bot_runs(tmp_path):
    path = tmp_path / "ku-v2.sqlite3"
    db = connect(str(path))
    backup = ops.backup_db(path, dest=tmp_path / "copy.sqlite3")
    with open(str(path) + ".lockfile", "a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        with pytest.raises(ValueError, match="실행 중"):
            ops.restore_db(backup, path)
    _add(db)
    db.close()
    safety = ops.restore_db(backup, path)
    assert safety is not None
    with sqlite3.connect(safety) as kept:
        assert kept.execute("select count(*) from people").fetchone()[0] == 1


def test_rotation_keeps_safety_backups(tmp_path):
    path = tmp_path / "ku-v2.sqlite3"
    connect(str(path)).close()
    backups = tmp_path / "backups"
    backups.mkdir()
    other = [backups / f"ku-v2-{name}.sqlite3" for name in ("pre-restore-20260101-000000", "copy-20260101-000000")]
    for file in other:
        file.write_bytes(b"keep")
        old = (datetime.now(KST) - timedelta(days=300)).timestamp()
        os.utime(file, (old, old))
    for _ in range(4):
        newest = ops.backup_db(path, keep=2)
    assert all(f.exists() for f in other) and newest.exists()
    assert len(list(backups.iterdir())) == len(other) + 2


def test_restore_replaces_a_damaged_database_and_keeps_its_bytes(tmp_path):
    path = tmp_path / "ku-v2.sqlite3"
    connect(str(path)).close()
    backup = ops.backup_db(path, dest=tmp_path / "copy.sqlite3")
    path.write_bytes(b"damaged" * 1000)
    kept = ops.restore_db(backup, path)
    assert kept is not None and kept.read_bytes() == b"damaged" * 1000
    assert kept.stat().st_mode & 0o777 == 0o600
    connect(str(path)).close()


# --- RSS bodies cut at 300 characters ----------------------------------------------------------


def _enrich(body, html):
    reader = AsyncMock(body_waits={}, unread_pages={}, full_reads={})
    reader.fetch.return_value = (f'<div class="artclView">{html}</div>'.encode(), "", "")
    n = _notice(body=body)
    n.cut = len(body) >= crawl._RSS_CUT_LEN  # parse() decides this from the raw description.
    asyncio.run(crawl._enrich_body(reader, n))
    return n, reader


def test_cut_rss_body_is_completed_so_that_late_eligibility_counts():
    intro = "안내 문장입니다. " * 40
    n, _ = _enrich(intro[:299], f"<p>{intro}</p><p>지원 <span>대상</span> : <b>4</b><span>학년</span></p>")
    assert "지원 대상 : 4학년" in n.body.splitlines()
    assert match(BASE, n, Facts("")) == ""
    assert match(BASE | {"year": "4학년"}, n, Facts(""))


def test_enrichment_keeps_short_bodies_and_never_loses_text():
    short, reader = _enrich("가" * 200, "<p>전체 본문</p>")
    assert short.body == "가" * 200
    reader.fetch.assert_not_awaited()
    kept, _ = _enrich("가" * 299, "<p>포스터 참고</p>")
    assert kept.body == "가" * 299


@pytest.mark.parametrize(
    "body,changes,expected",
    [
        ("멘토링 대상 : 초등학교 4~6학년·중학교 학생", {}, True),
        ("지원 자격: 고등학교 3학년 때 장학금을 받은 재학생", {}, True),
        ("지원 대상: 재학생\n지원 제외 대상 : 휴학생, 졸업생", {}, True),
        ("지원 제외 대상 : 재학 중 징계를 받은 4학년", {}, True),
        ("지원 대상: 재학생\n심사 대상 제외 시 개별 연락", {}, True),
        ("지원 대상: 재학생 중 3학년", {}, False),
        ("지원 대상: 재학생\n심사 대상 제외 시 개별 연락", {"status": "휴학"}, False),
    ],
)
def test_long_body_mentions_do_not_become_conditions(body, changes, expected):
    assert bool(match(BASE | changes, _notice(body=body), Facts(""))) is expected
