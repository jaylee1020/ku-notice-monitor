"""Load test harness: simulate thousands of subscribers through matching + rate-limited dispatch.

Measures wall-clock timing, SQLite query counts (and top SQL patterns), and peak Python memory
against a temporary on-disk SQLite database.
"""

import argparse
import asyncio
import random
import re
import sqlite3
import tempfile
import time
import tracemalloc
from collections import Counter, deque
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any
from unittest.mock import patch

from ku_notice_monitor import service
from ku_notice_monitor.analysis_models import NoticeAssessment
from ku_notice_monitor.boards import default_board_ids
from ku_notice_monitor.config import load_config
from ku_notice_monitor.matcher import keyword_fallback
from ku_notice_monitor.models import Article
from ku_notice_monitor.notifier import _error_from_response
from ku_notice_monitor.profile import empty_profile_snapshot
from ku_notice_monitor.profile_models import ProfileSnapshot
from ku_notice_monitor.storage import SQLiteStorage, User
from ku_notice_monitor.transport import Transport
from ku_notice_monitor.util import KST

_SQL_WS = re.compile(r"\s+")
_SQL_IN_LIST = re.compile(r"\bIN\s*\([^)]*\)", re.IGNORECASE)
_SQL_NUM = re.compile(r"\b\d+\b")
_SQL_STR = re.compile(r"'[^']*'")


def _normalize_sql(sql: str) -> str:
    head = sql.strip()[:200]
    compact = _SQL_WS.sub(" ", head)
    compact = _SQL_IN_LIST.sub("IN (?...)", compact)
    compact = _SQL_STR.sub("'?'", compact)
    compact = _SQL_NUM.sub("?", compact)
    return compact[:120]


class QueryCounter:
    """Count SQLite statements executed per phase and aggregate normalized SQL shapes."""

    def __init__(self) -> None:
        self.phase = "init"
        self.by_phase: Counter[str] = Counter()
        self.shapes_by_phase: dict[str, Counter[str]] = {}

    def set_phase(self, phase: str) -> None:
        self.phase = phase

    def __call__(self, sql: str) -> None:
        self.by_phase[self.phase] += 1
        shapes = self.shapes_by_phase.setdefault(self.phase, Counter())
        shapes[_normalize_sql(sql)] += 1


class _VirtualClock:
    def __init__(self, start: float) -> None:
        self.now = start
        self.slept_seconds = 0.0

    def time(self) -> float:
        return self.now

    def monotonic(self) -> float:
        return self.now

    async def sleep(self, seconds: float) -> None:
        if seconds > 0:
            self.now += seconds
            self.slept_seconds += seconds


class RateLimitedFakeSender:
    """Fake Telegram API enforcing global & per-chat rate limits with simulated 403/400/429."""

    def __init__(
        self,
        clock: _VirtualClock,
        *,
        blocked_chats: set[int],
        deleted_chats: set[int],
        global_rate_per_sec: float = 30.0,
        per_chat_min_interval: float = 1.0,
        scripted_429_at: dict[int, int] | None = None,
    ) -> None:
        self.clock = clock
        self.blocked_chats = blocked_chats
        self.deleted_chats = deleted_chats
        self.global_rate_per_sec = global_rate_per_sec
        self.per_chat_min_interval = per_chat_min_interval
        self.scripted_429_at = dict(scripted_429_at or {})

        self.attempts = 0
        self.sent_count = 0
        self.blocked_hits = 0
        self.deleted_hits = 0
        self.rate_limit_429_hits = 0
        self.violations: list[str] = []
        self._chat_last: dict[int, float] = {}
        self._global_window: deque[float] = deque()

    async def call(self, method: str, payload: dict[str, Any]) -> dict[str, Any]:
        now = self.clock.time()
        chat_id = int(payload["chat_id"])
        self.attempts += 1

        if self.attempts in self.scripted_429_at:
            retry_after = self.scripted_429_at.pop(self.attempts)
            self.rate_limit_429_hits += 1
            raise _error_from_response(
                429,
                {"description": "Too Many Requests", "parameters": {"retry_after": retry_after}},
            )

        if chat_id in self.blocked_chats:
            self.blocked_hits += 1
            raise _error_from_response(403, {"description": "Forbidden: bot was blocked by the user"})
        if chat_id in self.deleted_chats:
            self.deleted_hits += 1
            raise _error_from_response(400, {"description": "Bad Request: chat not found"})

        prev = self._chat_last.get(chat_id)
        if prev is not None and now - prev < self.per_chat_min_interval - 1e-6:
            self.violations.append(f"per-chat limit violation chat={chat_id} delta={now - prev:.4f}s")
            raise _error_from_response(429, {"description": "Too Many Requests", "parameters": {"retry_after": 1}})

        while self._global_window and now - self._global_window[0] >= 1.0 - 1e-6:
            self._global_window.popleft()
        if len(self._global_window) >= self.global_rate_per_sec:
            self.violations.append(f"global limit violation window={len(self._global_window) + 1}")
            raise _error_from_response(429, {"description": "Too Many Requests", "parameters": {"retry_after": 1}})

        self._chat_last[chat_id] = now
        self._global_window.append(now)
        self.sent_count += 1
        return {"message_id": self.sent_count, "chat": {"id": chat_id}}


@dataclass(frozen=True)
class LoadTestReport:
    num_users: int
    num_notices: int
    active_users: int
    enqueued_deliveries: int
    sent_messages: int
    blocked_deactivated: int
    muted_deferred: int
    remaining_pending: int
    rate_limit_429_hits: int
    rate_limit_violations: int
    seed_seconds: float
    match_seconds: float
    dispatch_seconds: float
    total_seconds: float
    virtual_dispatch_seconds: float
    seed_queries: int
    match_queries: int
    dispatch_queries: int
    total_queries: int
    peak_memory_mb: float
    db_size_mb: float
    top_match_queries: list[tuple[str, int]]
    top_dispatch_queries: list[tuple[str, int]]


def _sample_articles(boards: dict[int, str]) -> list[Article]:
    board_ids = list(boards.keys())

    def board_name(bid: int) -> str:
        return boards.get(bid, f"게시판 {bid}")

    return [
        Article(
            id="9001",
            title="2026학년도 2학기 필수 등록금 납부 안내",
            link="https://www.konkuk.ac.kr/bbs/konkuk/234/9001/artclView.do",
            pub_date="2026-12-19 09:00:00.0",
            author="학사팀",
            description="재학생은 2026-12-28까지 등록금을 반드시 납부해야 합니다.",
            board_name=board_name(234),
            board_id=234,
            view_count=500,
            is_pinned=False,
            attachment_count=0,
        ),
        Article(
            id="9002",
            title="2026학년도 국가장학금 및 교내 장학 신청 안내",
            link="https://www.konkuk.ac.kr/bbs/konkuk/235/9002/artclView.do",
            pub_date="2026-12-19 09:10:00.0",
            author="장학팀",
            description="장학금 신청 마감일은 2026-12-27입니다.",
            board_name=board_name(235),
            board_id=235,
            view_count=320,
            is_pinned=False,
            attachment_count=0,
        ),
        Article(
            id="9003",
            title="2027-1학기 교환학생 파견 모집 안내",
            link="https://www.konkuk.ac.kr/bbs/konkuk/237/9003/artclView.do",
            pub_date="2026-12-19 09:20:00.0",
            author="국제처",
            description="교환학생 및 국제교류 프로그램 지원자를 모집합니다.",
            board_name=board_name(237),
            board_id=237,
            view_count=210,
            is_pinned=False,
            attachment_count=0,
        ),
        Article(
            id="9004",
            title="동계 방학 현장실습 및 인턴 채용 설명회",
            link="https://kuinc.konkuk.ac.kr/bbs/job/4083/9004/artclView.do",
            pub_date="2026-12-19 09:30:00.0",
            author="대학일자리플러스",
            description="채용 연계 인턴십 및 취업 특강 안내입니다.",
            board_name=board_name(4083),
            board_id=4083,
            view_count=180,
            is_pinned=False,
            attachment_count=0,
        ),
        Article(
            id="9005",
            title="컴퓨터공학부 졸업요건 필수 확인 안내",
            link="https://cse.konkuk.ac.kr/bbs/cse/775/9005/artclView.do",
            pub_date="2026-12-19 09:40:00.0",
            author="컴퓨터공학부",
            description="컴퓨터공학부 재학생 필수 졸업요건 점검 기간은 2026-12-29까지입니다.",
            board_name=board_name(775),
            board_id=775,
            view_count=140,
            is_pinned=False,
            attachment_count=0,
        ),
        Article(
            id="9006",
            title="교내 도서관 겨울방학 운영시간 안내",
            link="https://www.konkuk.ac.kr/bbs/konkuk/240/9006/artclView.do",
            pub_date="2026-12-19 09:50:00.0",
            author="도서관",
            description="방학 기간 도서관 열람실 운영시간을 안내합니다.",
            board_name=board_name(board_ids[0] if 240 not in boards else 240),
            board_id=240 if 240 in boards else board_ids[0],
            view_count=90,
            is_pinned=False,
            attachment_count=0,
        ),
    ]


def _seed_fake_users(
    db: SQLiteStorage,
    *,
    num_users: int,
    board_ids: list[int],
    core_board_ids: list[int] | None = None,
    seed: int,
    base_time: float,
    blocked_ratio: float,
    deleted_ratio: float,
    quiet_ratio: float,
    paused_ratio: float,
) -> tuple[set[int], set[int]]:
    rng = random.Random(seed)
    core_pool = core_board_ids or board_ids
    dept_pool = [bid for bid in board_ids if bid not in set(core_pool)] or board_ids
    keyword_pool = ["장학", "취업", "인턴", "교환학생", "근로", "졸업", "수강신청", "현장실습", "도서관"]
    departments = ["컴퓨터공학부", "경영학과", "전자공학부", "경제학과", "기계항공공학부"]
    years = ["1학년", "2학년", "3학년", "4학년"]

    blocked_chats: set[int] = set()
    deleted_chats: set[int] = set()
    profiles: dict[tuple[str, str], ProfileSnapshot] = {}
    for dept in departments:
        for yr in years:
            profiles[(dept, yr)] = ProfileSnapshot.model_validate(
                {
                    "summary": f"{dept} {yr} 재학",
                    "facts": [
                        {"key": "major", "value": dept, "certainty": "explicit", "source_quote": dept},
                        {"key": "academic_year", "value": yr, "certainty": "explicit", "source_quote": yr},
                    ],
                }
            )

    with db.transaction():
        for cid in range(1, num_users + 1):
            k_core = rng.randint(min(2, len(core_pool)), min(5, len(core_pool)))
            chosen_boards = set(rng.sample(core_pool, k_core))
            k_dept = rng.randint(0, min(2, len(dept_pool)))
            if k_dept:
                chosen_boards.update(rng.sample(dept_pool, k_dept))
            if cid % 2 == 0:
                chosen_boards.add(234)  # Ensure realistic subscription concentration on 학사공지
            kw_count = rng.randint(0, 3)
            keywords = rng.sample(keyword_pool, kw_count)
            status = "paused" if rng.random() < paused_ratio else "active"
            quiet_start: int | None = None
            quiet_end: int | None = None
            # Put quiet users in 08~12 KST (active during 10:00 KST test run) so quiet-hour deferral is exercised
            if rng.random() < quiet_ratio:
                quiet_start, quiet_end = 8, 12

            profile_text = ""
            if cid % 3 == 0:
                dept = departments[cid % len(departments)]
                yr = years[cid % len(years)]
                profile = profiles[(dept, yr)]
                profile_text = f"{dept} {yr} 재학"
            else:
                profile = empty_profile_snapshot()

            user = User(
                chat_id=cid,
                status=status,  # type: ignore[arg-type]
                profile_text=profile_text,
                profile=profile,
                boards=chosen_boards,
                keywords=keywords,
                consent_at=base_time - 3600.0,
                quiet_start=quiet_start,
                quiet_end=quiet_end,
            )
            db.save(user)
            if status == "active":
                r = rng.random()
                if r < blocked_ratio:
                    blocked_chats.add(cid)
                elif r < blocked_ratio + deleted_ratio:
                    deleted_chats.add(cid)

    return blocked_chats, deleted_chats


def run_load_test(
    *,
    num_users: int = 5000,
    seed: int = 42,
    db_path: Path | None = None,
    blocked_ratio: float = 0.02,
    deleted_ratio: float = 0.01,
    quiet_ratio: float = 0.10,
    paused_ratio: float = 0.05,
    include_429: bool = True,
) -> LoadTestReport:
    """Run a complete matching + rate-limited dispatch cycle against a temp SQLite DB."""
    with patch("ku_notice_monitor.config.load_dotenv"):
        config = load_config().model_dump(exclude={"profile_text"})
    # Keep digest hour ahead of 10:00 KST so immediate notices dispatch and digests queue cleanly
    config["notifications"]["digest_hour_kst"] = 21
    config["notifications"]["reminder_days_before"] = []
    config["notifications"]["weekly_report"] = False

    boards = {item["id"]: name for name, item in config["feeds"].items() if item["enabled"]}
    board_ids = sorted(boards.keys())
    core_board_ids = sorted(default_board_ids(config["feeds"]))
    articles = _sample_articles(boards)

    run_dt = datetime(2026, 12, 19, 10, 0, tzinfo=KST)
    base_ts = run_dt.timestamp()
    clock = _VirtualClock(base_ts)
    counter = QueryCounter()

    temp_dir: tempfile.TemporaryDirectory[str] | None = None
    if db_path is None:
        temp_dir = tempfile.TemporaryDirectory(prefix="ku-loadtest-")
        db_path = Path(temp_dir.name) / "loadtest.sqlite3"

    db_path.touch(exist_ok=False)  # Never seed or drain an existing service database.
    conn = sqlite3.connect(db_path)
    try:
        db = SQLiteStorage(conn)
        conn.set_trace_callback(counter)

        tracemalloc.start()
        total_t0 = time.perf_counter()

        # Phase 1: Seed fake users and cached notice analyses
        counter.set_phase("seed")
        seed_t0 = time.perf_counter()
        blocked_chats, deleted_chats = _seed_fake_users(
            db,
            num_users=num_users,
            board_ids=board_ids,
            core_board_ids=core_board_ids,
            seed=seed,
            base_time=base_ts,
            blocked_ratio=blocked_ratio,
            deleted_ratio=deleted_ratio,
            quiet_ratio=quiet_ratio,
            paused_ratio=paused_ratio,
        )
        with db.transaction():
            for article in articles:
                assessment: NoticeAssessment = keyword_fallback(article, {})
                db.cache(service.version(article), article, assessment.model_dump(mode="json"))
            db.put("batch", {"at": base_ts, "articles": [a.to_dict() for a in articles]})
        seed_seconds = time.perf_counter() - seed_t0

        active_users = len(db.active_ids(base_ts))

        # Phase 2: Full matching + outbox fan-out (service.distribute)
        counter.set_phase("match")
        match_t0 = time.perf_counter()
        with (
            patch("ku_notice_monitor.service.now_kst", return_value=run_dt),
            patch("ku_notice_monitor.notifier.now_kst", return_value=run_dt),
            patch("ku_notice_monitor.classification.now_kst", return_value=run_dt),
        ):
            asyncio.run(service.distribute(db, config))
        match_seconds = time.perf_counter() - match_t0

        enqueued_deliveries = int(conn.execute("SELECT COUNT(*) FROM outbox").fetchone()[0])
        muted_deferred = int(conn.execute("SELECT COUNT(*) FROM outbox WHERE due > ?", (base_ts + 1,)).fetchone()[0])

        # Phase 3: Full rate-limited dispatch (Transport.drain)
        counter.set_phase("dispatch")
        scripted_429 = {50: 2, 250: 3} if include_429 and enqueued_deliveries >= 300 else {}
        sender = RateLimitedFakeSender(
            clock,
            blocked_chats=blocked_chats,
            deleted_chats=deleted_chats,
            scripted_429_at=scripted_429,
        )

        # Allow generous virtual deadline so all ready messages drain cleanly across any 429 retry_after
        virtual_budget = max(3600.0, enqueued_deliveries * 0.2 + 600.0)
        dispatch_t0 = time.perf_counter()
        with (
            patch("ku_notice_monitor.transport.time.time", new=clock.time),
            patch("ku_notice_monitor.transport.time.monotonic", new=clock.monotonic),
            patch("ku_notice_monitor.transport.asyncio.sleep", new=clock.sleep),
            patch("ku_notice_monitor.transport.now_kst", return_value=run_dt),
        ):
            transport = Transport(db, sender.call, clock.monotonic() + virtual_budget)
            # If a scripted 429 happens, Transport.drain returns early; simulate subsequent pump runs after retry_after
            for _ in range(10):
                asyncio.run(transport.drain())
                retry_until = float(db.get("retry_after", 0))
                if retry_until > clock.time():
                    clock.now = retry_until + 0.05
                    continue
                nxt = db.next_message()
                if nxt is None or nxt.ready > base_ts + 60:
                    break
                if nxt.ready > clock.time():
                    clock.now = nxt.ready + 0.05
        dispatch_seconds = time.perf_counter() - dispatch_t0

        _, peak_bytes = tracemalloc.get_traced_memory()
        tracemalloc.stop()

        total_seconds = time.perf_counter() - total_t0
        remaining_pending = int(conn.execute("SELECT COUNT(*) FROM outbox").fetchone()[0])
        conn.set_trace_callback(None)
        db_size_mb = db_path.stat().st_size / (1024 * 1024)

        return LoadTestReport(
            num_users=num_users,
            num_notices=len(articles),
            active_users=active_users,
            enqueued_deliveries=enqueued_deliveries,
            sent_messages=sender.sent_count,
            blocked_deactivated=transport.counts["blocked"],
            muted_deferred=muted_deferred,
            remaining_pending=remaining_pending,
            rate_limit_429_hits=sender.rate_limit_429_hits,
            rate_limit_violations=len(sender.violations),
            seed_seconds=seed_seconds,
            match_seconds=match_seconds,
            dispatch_seconds=dispatch_seconds,
            total_seconds=total_seconds,
            virtual_dispatch_seconds=clock.slept_seconds,
            seed_queries=counter.by_phase["seed"],
            match_queries=counter.by_phase["match"],
            dispatch_queries=counter.by_phase["dispatch"],
            total_queries=sum(counter.by_phase.values()),
            peak_memory_mb=peak_bytes / (1024 * 1024),
            db_size_mb=db_size_mb,
            top_match_queries=counter.shapes_by_phase.get("match", Counter()).most_common(6),
            top_dispatch_queries=counter.shapes_by_phase.get("dispatch", Counter()).most_common(6),
        )
    finally:
        conn.close()
        if temp_dir is not None:
            temp_dir.cleanup()


def format_report(report: LoadTestReport) -> str:
    lines = [
        f"=== Load Test Report ({report.num_users:,} users, {report.num_notices} notices) ===",
        f"Users active: {report.active_users:,} | Enqueued: {report.enqueued_deliveries:,} | "
        f"Sent: {report.sent_messages:,} | Auto-deactivated: {report.blocked_deactivated:,} | "
        f"Muted deferred: {report.muted_deferred:,} | Remaining outbox: {report.remaining_pending:,}",
        f"Rate limits: 429 handled={report.rate_limit_429_hits} | violations={report.rate_limit_violations} | "
        f"virtual dispatch span={report.virtual_dispatch_seconds:.1f}s",
        f"Timing (wall): seed={report.seed_seconds:.2f}s | match={report.match_seconds:.2f}s | "
        f"dispatch={report.dispatch_seconds:.2f}s | total={report.total_seconds:.2f}s",
        f"SQLite queries: seed={report.seed_queries:,} | match={report.match_queries:,} | "
        f"dispatch={report.dispatch_queries:,} | total={report.total_queries:,}",
        f"Resources: peak Python memory={report.peak_memory_mb:.2f} MB | SQLite DB size={report.db_size_mb:.2f} MB",
        "",
        "Top SQL shapes (match):",
        *(f"  {count:6d}x  {sql}" for sql, count in report.top_match_queries),
        "Top SQL shapes (dispatch):",
        *(f"  {count:6d}x  {sql}" for sql, count in report.top_dispatch_queries),
    ]
    return "\n".join(lines)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--users", type=int, default=5000, help="Number of fake users to create (default: 5000)")
    parser.add_argument("--seed", type=int, default=42, help="Random seed (default: 42)")
    args = parser.parse_args()
    report = run_load_test(num_users=args.users, seed=args.seed)
    print(format_report(report))


if __name__ == "__main__":
    main()
