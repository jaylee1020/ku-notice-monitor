"""Collect once, extract shared facts, then evaluate locally for each subscriber."""

import asyncio
import json
import os
import time
from datetime import datetime
from functools import partial
from itertools import batched

from . import decision
from .analysis_models import NoticeAssessment
from .bot import Bot
from .config import load_config
from .feeds import BoardFeedState, enrich_articles_with_body
from .followups import keyboard_for, notice_ref, record_classification, track_notices
from .llm import openai_configured
from .main import (
    FeedCollectionError,
    NewArticleFloodError,
    _collect_feeds,
    _detail_refresh_is_due,
    _digest_is_due,
    _new_stats,
    _queue_followups,
    _select_detail_refresh_articles,
    _unique_by_key,
)
from .matcher import keyword_fallback, validate_assessment_grounding
from .models import Article, ClassifiedNotice
from .net import ContentCache, FileContentCache, HostRateLimiter, MemoryContentCache, RobotsChecker
from .notifier import build_digest_messages, build_urgent_messages, call_telegram, telegram_session
from .openai_classifier import analyze_with_openai
from .ops import notify, observe
from .personalization import build_notice_match_text, personalize
from .state import enqueue_digest, filter_new_articles, get_pending_digest, mark_as_seen, prune_crawl, seed_new_boards
from .storage import Storage, User, open_storage
from .transport import Transport
from .util import KST, next_unmuted_timestamp, now_kst


class StorageFeedStateStore:
    """Persist per-board ETag/Last-Modified and circuit-breaker state in Storage."""

    def __init__(self, db: Storage):
        self.db = db

    def get_board_state(self, board_key: str) -> BoardFeedState:
        raw = (self.db.get("feed_state") or {}).get(board_key)
        return BoardFeedState.from_dict(raw) if isinstance(raw, dict) else BoardFeedState()

    def save_board_state(self, board_key: str, state: BoardFeedState) -> None:
        data = dict(self.db.get("feed_state") or {})
        data[board_key] = state.to_dict()
        with self.db.transaction():
            self.db.put("feed_state", data)


def _content_cache(db: Storage) -> ContentCache:
    cache_dir = getattr(db, "cache_dir", None)
    return FileContentCache(cache_dir) if cache_dir is not None else MemoryContentCache()


_inflight_analyses: dict[str, asyncio.Future[NoticeAssessment | None]] = {}


def version(article: Article) -> str:
    return f"{article.key}:{article.fingerprint}"


async def shared_facts(
    db: Storage,
    articles: list[Article],
    config: dict,
    *,
    content_cache: ContentCache | None = None,
    rate_limiter: HostRateLimiter | None = None,
    robots_checker: RobotsChecker | None = None,
) -> dict[str, NoticeAssessment]:
    facts: dict[str, NoticeAssessment] = {}
    missing: list[Article] = []
    waiting: list[tuple[Article, asyncio.Future[NoticeAssessment | None]]] = []
    claimed: dict[str, asyncio.Future[NoticeAssessment | None]] = {}
    loop = asyncio.get_running_loop()

    for article in articles:
        ver = version(article) + decision.namespace()
        cached = db.analysis(ver)
        if cached:
            facts[article.key] = restore(cached)
            continue
        inflight = _inflight_analyses.get(ver)
        if inflight is not None:
            waiting.append((article, inflight))
            continue
        fut: asyncio.Future[NoticeAssessment | None] = loop.create_future()
        _inflight_analyses[ver] = fut
        claimed[ver] = fut
        missing.append(article)

    public_config = {k: config[k] for k in ("ai", "settings")}
    public_config["shared_analysis"] = True
    if decision.enabled():
        public_config["usage_db"] = db
    size = config["ai"]["max_concurrency"]
    try:
        for start in range(0, len(missing), size):
            group = missing[start : start + size]
            engine: decision.Engine = decision.gemini if decision.enabled() else analyze_with_openai
            results = await engine(
                group,
                public_config,
                content_cache=content_cache,
                rate_limiter=rate_limiter,
                robots_checker=robots_checker,
            )
            with db.transaction():
                for article in group:
                    ver = version(article) + decision.namespace()
                    outcome = results.get(article.key)
                    assessment: NoticeAssessment | None = None
                    if outcome:
                        assessment = validate_assessment_grounding(
                            article, outcome.assessment, attachment_text=outcome.attachment_text
                        )
                        facts[article.key] = assessment
                        db.cache(ver, article, assessment.model_dump(mode="json"))
                    claimed_fut = claimed.pop(ver, None)
                    _inflight_analyses.pop(ver, None)
                    if claimed_fut is not None and not claimed_fut.done():
                        claimed_fut.set_result(assessment)
    except BaseException as exc:
        for ver, fut in claimed.items():
            _inflight_analyses.pop(ver, None)
            if not fut.done():
                fut.set_exception(exc)
                fut.exception()  # The owner also propagates errors when there are no waiters.
        observe(db, "ai", "failed", requested=len(missing))
        raise
    else:
        if missing and (decision.enabled() or openai_configured()):
            failed = sum(article.key not in facts for article in missing)
            observe(db, "ai", "partial" if failed else "ok", requested=len(missing), failed=failed)
    finally:
        for ver, fut in claimed.items():
            _inflight_analyses.pop(ver, None)
            if not fut.done():
                fut.set_result(None)

    for article, fut in waiting:
        assessment = await asyncio.shield(fut)
        if assessment is not None:
            facts[article.key] = assessment
    return facts


def html_payload(text: str, markup: dict | None = None) -> dict:
    payload: dict = {"text": text, "parse_mode": "HTML", "link_preview_options": {"is_disabled": True}}
    if markup:
        payload["reply_markup"] = markup
    return payload


def queue_for_user(
    db: Storage,
    user: User,
    articles: list[Article],
    facts: dict[str, NoticeAssessment],
    config: dict,
    fallback: dict[str, NoticeAssessment],
    *,
    now: datetime | None = None,
    match_texts: dict[str, str] | None = None,
    personalize_cache: dict[tuple[str, bool, bool], ClassifiedNotice] | None = None,
    urgent_parts_cache: dict[tuple[str, str, str, tuple[str, ...]], list[str]] | None = None,
    payload_json_cache: dict[tuple[str, str | None], str] | None = None,
    verdicts: dict[str, decision.Verdict] | None = None,
    persist: bool = True,
) -> None:
    now = now or now_kst()
    mute_due = next_unmuted_timestamp(now, user.quiet_start, user.quiet_end)
    settings = config["notifications"]
    state = user.followups
    tracked = state.get("tracked_notices")
    today = now.date().isoformat()
    if tracked:
        state["tracked_notices"] = {
            k: v
            for k, v in tracked.items()
            if v.get("keep_until", "9999") > today
            and v.get("notice", {}).get("article", {}).get("board_id") in user.boards
        }
    pending_digest = state.get("pending_digest")
    if pending_digest:
        state["pending_digest"] = [m for m in pending_digest if m["article"]["board_id"] in user.boards]
    matches = [
        personalize(
            a,
            facts.get(a.key),
            user,
            config,
            fallback=fallback.get(a.key),
            match_text=match_texts.get(a.key) if match_texts is not None else None,
            result_cache=personalize_cache,
        )
        for a in articles
        if a.board_id in user.boards
    ]
    if verdicts:
        matches = [verdicts[m.article.key].apply(m) if m.article.key in verdicts else m for m in matches]
    record_classification(
        state,
        now,
        immediate=sum(m.delivery == "immediate" for m in matches),
        review=sum(m.delivery == "review" for m in matches),
        digest=sum(m.delivery == "digest" for m in matches),
        suppressed=[m for m in matches if m.delivery == "suppress"],
    )
    relevant = [m for m in matches if m.delivery != "suppress"]
    track_notices(state, relevant, now)
    for match in relevant:
        ref = notice_ref(match.article.key)
        record = state["tracked_notices"].get(ref)
        if match.delivery == "digest":
            # Avoid replicating long article bodies per subscriber.
            enqueue_digest([ClassifiedNotice.from_dict(record["notice"]) if record else match], state)
            continue
        markup = keyboard_for(ref, record) if record and settings["feedback_buttons"] else None
        cache_key = (match.article.key, match.delivery, match.reason, tuple(match.uncertainties))
        if urgent_parts_cache is not None and cache_key in urgent_parts_cache:
            parts = urgent_parts_cache[cache_key]
        else:
            parts = build_urgent_messages([match], calendar_links=settings["calendar_links"])
            if urgent_parts_cache is not None:
                urgent_parts_cache[cache_key] = parts
        notice_ver = version(match.article)
        last_idx = len(parts) - 1
        for i, part in enumerate(parts):
            part_markup = markup if i == last_idx else None
            payload = html_payload(part, part_markup)
            encoded: str | None = None
            if payload_json_cache is not None:
                markup_key = (
                    f"{ref}:{bool(record.get('done_at'))}:{record.get('feedback')}:{bool(record.get('has_deadline'))}"
                    if part_markup and record
                    else None
                )
                pj_key = (part, markup_key)
                encoded = payload_json_cache.get(pj_key)
                if encoded is None:
                    encoded = json.dumps(payload, ensure_ascii=False)
                    payload_json_cache[pj_key] = encoded
            db.enqueue(
                user.chat_id,
                notice_ver,
                f"notice:{i}",
                payload,
                quiet_until=mute_due,
                board=match.article.board_id,
                payload_json=encoded,
            )
    # Keep boards separate so an unsubscribe can cancel only that board's queued summary.
    if _digest_is_due(config, now, state) and state.get("last_digest_enqueued_date") != today:
        groups: dict[int, list[ClassifiedNotice]] = {}
        for pending in get_pending_digest(state):
            groups.setdefault(pending.article.board_id, []).append(pending)
        for board, group in groups.items():
            parts = build_digest_messages(group, calendar_links=settings["calendar_links"])
            for i, part in enumerate(parts):
                db.enqueue(
                    user.chat_id,
                    f"digest:{board}:{today}",
                    "digest:" + str(i),
                    html_payload(part),
                    quiet_until=mute_due,
                    board=board,
                )
        state["pending_digest"] = []
        state["last_digest_enqueued_date"] = today
    stats = _new_stats()
    stats["new_articles"] = len(matches)
    _queue_followups(state, config, stats)
    for item in state.pop("pending_deliveries", []):
        enqueue_followup(db, user, item)
    if persist:
        db.save(user)


def enqueue_followup(db: Storage, user: User, item: dict, due: float = 0) -> None:
    """Use the same delivery keys for current and imported outbox entries."""
    payload = html_payload(item["text"], item.get("reply_markup"))
    target_dt = datetime.fromtimestamp(due, KST) if due > 0 else now_kst()
    effective_due = max(due, next_unmuted_timestamp(target_dt, user.quiet_start, user.quiet_end))
    if item["kind"] == "reminder":
        prefix, _, rest = str(item.get("dedup_key") or item.get("metadata", {}).get("group_id", "")).partition(":")
        ref, _, _ = rest.partition(":")
        if prefix == "reminder" and ref:
            record = user.followups.get("tracked_notices", {}).get(ref, {})
            board = record.get("notice", {}).get("article", {}).get("board_id")
            db.enqueue(
                user.chat_id, ref, "reminder:" + item["id"], payload, due, board=board, quiet_until=effective_due
            )
            return
    db.enqueue(user.chat_id, item["id"], item["kind"], payload, due, quiet_until=effective_due)


async def _crawl(
    db: Storage,
    config: dict,
    state: dict,
    limiter: HostRateLimiter,
    robots: RobotsChecker,
    content_cache: ContentCache,
) -> tuple[list[Article], list[Article], dict[str, str], dict[str, str]]:
    feed_store = StorageFeedStateStore(db)
    try:
        batch = await _collect_feeds(
            config,
            _new_stats(),
            retry_in_run=False,
            state_store=feed_store,
            rate_limiter=limiter,
            robots_checker=robots,
        )
    except FeedCollectionError:
        delay = min(900, max(300, db.get("feed_backoff", 0) * 2))
        with db.transaction():
            db.put("feed_backoff", delay)
            db.put("next_feed", time.time() + delay)
        raise
    failed = sum(not status.success for status in batch.statuses)
    all_articles = _unique_by_key(batch.articles)
    rss = {a.key: a.fingerprint for a in all_articles}
    boards = {s.board_id for s in batch.statuses if s.success}
    settings = config["settings"]
    if settings["seed_on_first_run"] and not state["seen_ids"] and "known_boards" not in state:
        state["known_boards"] = []
    seed_new_boards(all_articles, boards, state, rss)
    candidates = filter_new_articles(all_articles, state, source_fingerprints=rss)
    limit = settings["max_new_articles_per_run"]
    if len(candidates) > limit:
        raise NewArticleFloodError()
    targets = candidates
    refresh_keys = {a.key for a in candidates if a.key in state["seen_ids"]}
    if _detail_refresh_is_due(state, config):
        refreshed = _select_detail_refresh_articles(all_articles, state, config)
        refresh_keys.update(a.key for a in refreshed)
        targets = _unique_by_key(candidates, refreshed)
        state["last_detail_refresh_at"] = now_kst().isoformat()
    enriched = (
        await enrich_articles_with_body(
            targets,
            config,
            content_cache=content_cache,
            refresh_keys=refresh_keys or None,
            rate_limiter=limiter,
            robots_checker=robots,
        )
        if targets
        else set()
    )
    body = {a.key: a.fingerprint for a in targets if a.key in enriched}
    changed = filter_new_articles(all_articles, state, source_fingerprints=rss, enriched_fingerprints=body)
    if len(changed) > limit:
        raise NewArticleFloodError()
    observe(db, "crawl", "partial" if failed else "ok", boards=len(batch.statuses), failed=failed)
    return all_articles, changed, rss, body


async def collect(db: Storage, config: dict, interval: int) -> None:
    state = db.get("crawl", {"seen_ids": {}})
    limiter = HostRateLimiter()
    robots = RobotsChecker()
    content_cache = _content_cache(db)
    try:
        all_articles, changed, rss, body = await _crawl(db, config, state, limiter, robots, content_cache)
    except (Exception, asyncio.CancelledError):
        observe(db, "crawl", "failed")
        raise
    if db.active_ids():
        await shared_facts(
            db,
            changed,
            config,
            content_cache=content_cache,
            rate_limiter=limiter,
            robots_checker=robots,
        )
    with db.transaction():
        mark_as_seen(all_articles, state, rss, body)
        prune_crawl(state)
        db.put("feed_backoff", 0)
        db.put("crawl", state)
        db.put("batch", {"at": time.time(), "articles": [a.to_dict() for a in changed]})
        db.put("next_feed", time.time() + interval)
    await distribute(db, config)


def restore(raw: dict) -> NoticeAssessment:
    return decision.Attributes.model_validate(raw) if "targets" in raw else NoticeAssessment.model_validate(raw)


async def personal_batch(
    db: Storage, group: tuple[int, ...], articles: list[Article], facts: dict[str, NoticeAssessment], batch_at: float
) -> dict[int, tuple[User, dict[str, decision.Verdict]]]:
    results: dict[int, tuple[User, dict[str, decision.Verdict]]] = {}
    cap = max(0, int(os.getenv("DECISION_DAILY_LIMIT", "10")))
    size = max(1, min(10, int(os.getenv("DECISION_GROUP_SIZE", "10"))))
    for a in articles:
        f = facts.get(a.key)
        if not isinstance(f, decision.Attributes):
            continue
        ids = [u.chat_id for u in db.users_batch(group) if decision.candidate(u, a, f)]
        for chunk in batched(ids, size):
            users = []
            today = now_kst().date().isoformat()
            with db.transaction():
                for u in db.users_batch(chunk):
                    if (
                        u.status != "active"
                        or u.last_batch >= batch_at
                        or u.consent_at > batch_at
                        or not decision.candidate(u, a, f)
                    ):
                        continue
                    quota = u.followups.get("decision_quota", {})
                    count = quota.get("count", 0) if quota.get("day") == today else 0
                    if count >= cap:
                        continue
                    u.followups["decision_quota"] = {"day": today, "count": count + 1}
                    users.append(u)
                db.save_batch_progress([(u.chat_id, u.last_batch, u.followups) for u in users])
            if not users:
                continue
            try:
                answers = await decision.judge(db, users, a, f)
            except decision.ERRORS:
                continue
            for u in users:
                if u.chat_id in answers:
                    original, verdicts = results.setdefault(u.chat_id, (u, {}))
                    if same_profile(original, u):
                        verdicts[a.key] = answers[u.chat_id]
    return results


def same_profile(a: User, b: User) -> bool:
    return (
        a.consent_at == b.consent_at
        and a.profile_text == b.profile_text
        and a.profile == b.profile
        and a.keywords == b.keywords
        and a.boards == b.boards
        and a.followups.get("google_consent") == b.followups.get("google_consent")
    )


async def distribute(db: Storage, config: dict) -> None:
    """Resume interrupted fan-out without storing a recipient list outside users."""
    batch = db.get("batch")
    if not batch:
        return
    changed = [Article.from_dict(item) for item in batch["articles"]]
    facts = {a.key: restore(cached) for a in changed if (cached := db.analysis(version(a) + decision.namespace()))}
    fallback = {a.key: keyword_fallback(a, {}) for a in changed if a.key not in facts}
    match_texts = {a.key: build_notice_match_text(a, facts.get(a.key) or fallback[a.key]) for a in changed}
    personalize_cache: dict[tuple[str, bool, bool], ClassifiedNotice] = {}
    urgent_parts_cache: dict[tuple[str, str, str, tuple[str, ...]], list[str]] = {}
    payload_json_cache: dict[tuple[str, str | None], str] = {}
    now = now_kst()
    batch_at = batch["at"]
    for group in batched(db.active_ids(batch_at), 50):
        decisions: dict[int, tuple[User, dict[str, decision.Verdict]]] = {}
        if decision.enabled():
            decisions = await personal_batch(db, group, changed, facts, batch_at)
        with db.transaction():
            users = db.users_batch(group)
            progress: list[tuple[int, float, dict]] = []
            for user in users:
                if user.status != "active" or user.last_batch >= batch_at or user.consent_at > batch_at:
                    continue
                original, verdicts = decisions.get(user.chat_id, (user, {}))
                user.last_batch = batch_at
                queue_for_user(
                    db,
                    user,
                    changed,
                    facts,
                    config,
                    fallback,
                    now=now,
                    match_texts=match_texts,
                    personalize_cache=personalize_cache,
                    urgent_parts_cache=urgent_parts_cache,
                    payload_json_cache=payload_json_cache,
                    verdicts=verdicts if same_profile(original, user) else None,
                    persist=False,
                )
                progress.append((user.chat_id, batch_at, user.followups))
            db.save_batch_progress(progress)
        await asyncio.sleep(0)
    with db.transaction():
        current = db.get("batch")
        if current and current["at"] == batch_at:
            db.put("batch", None)


async def run_service() -> None:
    config = load_config().model_dump(exclude={"profile_text"})
    token = os.environ["TELEGRAM_BOT_TOKEN"].strip()
    admins = {int(x) for x in os.getenv("ADMIN_CHAT_IDS", "").split(",") if x.strip()}
    budget = int(os.getenv("RUN_BUDGET_SECONDS", "120"))
    interval = int(os.getenv("FEED_INTERVAL_SECONDS", "3600"))
    if not token or budget <= 0 or interval <= 0:
        raise ValueError("환경변수 설정 오류")
    with open_storage() as db:
        async with telegram_session() as session:
            transport = Transport(db, partial(call_telegram, session, token), time.monotonic() + budget)
            bot = Bot(db, config, admins)
            mode = os.getenv("TELEGRAM_MODE", "polling")
            if mode == "webhook":
                from .webhook import serve

                await serve(transport, bot, lambda: _cycle(transport, config, interval, budget, admins=admins), budget)
            elif mode == "polling":
                await _cycle(transport, config, interval, budget, bot)
            else:
                raise ValueError("TELEGRAM_MODE must be polling or webhook")


async def _cycle(
    transport: Transport,
    config: dict,
    interval: int,
    budget: int,
    bot: Bot | None = None,
    *,
    admins: set[int] | None = None,
) -> None:
    db = transport.db
    transport.deadline = time.monotonic() + budget
    try:
        async with asyncio.timeout(budget):
            if bot is not None:
                await transport.poll(bot)
            try:
                if db.get("batch"):
                    await distribute(db, config)
                elif time.time() >= db.get("next_feed", 0):
                    # Leave room for commands and pending deliveries even during a source outage.
                    async with asyncio.timeout(max(0, transport.deadline - time.monotonic() - min(5, budget / 4))):
                        await collect(db, config, interval)
            finally:
                await transport.drain()
                await notify(transport, bot.admins if bot else admins or set())
    except TimeoutError:
        transport.counts["deferred"] = 1
    finally:
        counts = transport.counts
        if counts["sent"] or counts["failed"] or counts["blocked"]:
            observe(db, "delivery", "failed" if counts["failed"] else "ok", **counts)
        if bot is not None or any(transport.counts.values()):
            with db.transaction():
                db.record_run(transport.counts)
        for key in transport.counts:
            transport.counts[key] = 0
