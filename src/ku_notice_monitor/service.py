"""Collect once, extract shared facts, then evaluate locally for each subscriber."""

import asyncio
import os
import time
from functools import partial
from itertools import batched
from typing import Literal

from .analysis_models import AudienceFit, InterestFit, NoticeAssessment
from .bot import Bot
from .classification import classify_assessment
from .config import load_config
from .eligibility import apply_profile_eligibility
from .feeds import BoardFeedState, enrich_articles_with_body
from .followups import keyboard_for, notice_ref, record_classification, track_notices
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
from .profile_models import PreferenceKind
from .state import enqueue_digest, filter_new_articles, get_pending_digest, mark_as_seen, prune_crawl, seed_new_boards
from .storage import Storage, User, open_storage
from .transport import Transport
from .util import now_kst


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
    missing = []
    for article in articles:
        cached = db.analysis(version(article))
        if cached:
            facts[article.key] = NoticeAssessment.model_validate(cached)
        else:
            missing.append(article)
    public_config = {k: config[k] for k in ("ai", "settings")}
    public_config["shared_analysis"] = True
    analyze_kwargs: dict[str, object] = {}
    if content_cache is not None:
        analyze_kwargs["content_cache"] = content_cache
    if rate_limiter is not None:
        analyze_kwargs["rate_limiter"] = rate_limiter
    if robots_checker is not None:
        analyze_kwargs["robots_checker"] = robots_checker
    size = config["ai"]["max_concurrency"]
    for start in range(0, len(missing), size):
        group = missing[start : start + size]
        results = await analyze_with_openai(group, public_config, **analyze_kwargs)  # type: ignore[arg-type]
        with db.transaction():
            for article in group:
                outcome = results.get(article.key)
                if outcome:
                    assessment = validate_assessment_grounding(
                        article, outcome.assessment, attachment_text=outcome.attachment_text
                    )
                    facts[article.key] = assessment
                    db.cache(version(article), article, assessment.model_dump(mode="json"))
    return facts


def personalize(
    article: Article,
    facts: NoticeAssessment | None,
    user: User,
    config: dict,
    *,
    fallback: NoticeAssessment | None = None,
) -> ClassifiedNotice:
    source: Literal["openai", "rules"] = "openai" if facts else "rules"
    shared = facts or fallback or keyword_fallback(article, {})
    text = f"{article.title} {article.description} {shared.summary}".casefold()
    interests = [
        *user.keywords,
        *(
            p.statement.strip().casefold()
            for p in user.profile.preferences
            if p.kind == PreferenceKind.PRIORITY and p.statement.strip()
        ),
    ]
    hit = any(word in text for word in interests)
    excluded = any(
        p.statement.strip().casefold() in text
        for p in user.profile.preferences
        if p.kind == PreferenceKind.EXCLUDE and p.statement.strip()
    )
    base = shared.model_copy(
        update={
            "audience_fit": AudienceFit.UNKNOWN,
            "interest_fit": InterestFit.HIGH if hit and not excluded else InterestFit.LOW,
            "interest_reason": "구독 키워드 또는 관심사 일치" if hit else "일치 없음",
        }
    )
    matched = apply_profile_eligibility(base, user.profile)
    return classify_assessment(article, matched, source=source, **config["classification"])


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
) -> None:
    now = now_kst()
    settings = config["notifications"]
    state = user.followups
    tracked = state.get("tracked_notices", {})
    state["tracked_notices"] = {
        k: v
        for k, v in tracked.items()
        if v.get("keep_until", "9999") > now.date().isoformat()
        and v.get("notice", {}).get("article", {}).get("board_id") in user.boards
    }
    state["pending_digest"] = [m for m in state.get("pending_digest", []) if m["article"]["board_id"] in user.boards]
    matches = [
        personalize(a, facts.get(a.key), user, config, fallback=fallback.get(a.key))
        for a in articles
        if a.board_id in user.boards
    ]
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
        parts = build_urgent_messages([match], calendar_links=settings["calendar_links"])
        for i, part in enumerate(parts):
            db.enqueue(
                user.chat_id,
                version(match.article),
                f"notice:{i}",
                html_payload(part, markup if i == len(parts) - 1 else None),
                board=match.article.board_id,
            )
    # Keep boards separate so an unsubscribe can cancel only that board's queued summary.
    today = now.date().isoformat()
    if _digest_is_due(config, now, state) and state.get("last_digest_enqueued_date") != today:
        groups: dict[int, list[ClassifiedNotice]] = {}
        for pending in get_pending_digest(state):
            groups.setdefault(pending.article.board_id, []).append(pending)
        for board, group in groups.items():
            parts = build_digest_messages(group, calendar_links=settings["calendar_links"])
            for i, part in enumerate(parts):
                db.enqueue(user.chat_id, f"digest:{board}:{today}", "digest:" + str(i), html_payload(part), board=board)
        state["pending_digest"] = []
        state["last_digest_enqueued_date"] = today
    stats = _new_stats()
    stats["new_articles"] = len(matches)
    _queue_followups(state, config, stats)
    for item in state.pop("pending_deliveries", []):
        enqueue_followup(db, user, item)
    db.save(user)


def enqueue_followup(db: Storage, user: User, item: dict, due: float = 0) -> None:
    """Use the same delivery keys for current and imported outbox entries."""
    payload = html_payload(item["text"], item.get("reply_markup"))
    if item["kind"] == "reminder":
        prefix, _, rest = str(item.get("dedup_key") or item.get("metadata", {}).get("group_id", "")).partition(":")
        ref, _, _ = rest.partition(":")
        if prefix == "reminder" and ref:
            record = user.followups.get("tracked_notices", {}).get(ref, {})
            board = record.get("notice", {}).get("article", {}).get("board_id")
            db.enqueue(user.chat_id, ref, "reminder:" + item["id"], payload, due, board=board)
            return
    db.enqueue(user.chat_id, item["id"], item["kind"], payload, due)


async def collect(db: Storage, config: dict, interval: int) -> None:
    state = db.get("crawl", {"seen_ids": {}})
    limiter = HostRateLimiter()
    robots = RobotsChecker()
    feed_store = StorageFeedStateStore(db)
    content_cache = _content_cache(db)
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


async def distribute(db: Storage, config: dict) -> None:
    """Resume interrupted fan-out without storing a recipient list outside users."""
    batch = db.get("batch")
    changed = [Article.from_dict(item) for item in batch["articles"]]
    facts = {a.key: NoticeAssessment.model_validate(cached) for a in changed if (cached := db.analysis(version(a)))}
    fallback = {a.key: keyword_fallback(a, {}) for a in changed if a.key not in facts}
    for group in batched(db.active_ids(batch["at"]), 50):
        with db.transaction():
            for cid in group:
                user = db.user(cid)
                if user:
                    user.last_batch = batch["at"]
                    queue_for_user(db, user, changed, facts, config, fallback)
        await asyncio.sleep(0)
    with db.transaction():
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
            try:
                async with asyncio.timeout(budget):
                    await transport.poll(Bot(db, config, admins))
                    try:
                        if db.get("batch"):
                            await distribute(db, config)
                        elif time.time() >= db.get("next_feed", 0):
                            # Leave room for commands and pending deliveries even during a source outage.
                            async with asyncio.timeout(
                                max(0, transport.deadline - time.monotonic() - min(5, budget / 4))
                            ):
                                await collect(db, config, interval)
                    finally:
                        await transport.drain()
            except TimeoutError:
                transport.counts["deferred"] = 1
            finally:
                with db.transaction():
                    db.record_run(transport.counts)
