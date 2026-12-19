"""Local per-subscriber notice personalization (shared by service fan-out and bot previews)."""

from typing import Literal

from .analysis_models import AudienceFit, InterestFit, NoticeAssessment
from .classification import classify_assessment
from .eligibility import apply_profile_eligibility
from .matcher import keyword_fallback
from .models import Article, ClassifiedNotice
from .profile_models import PreferenceKind
from .storage import User


def build_notice_match_text(article: Article, shared: NoticeAssessment) -> str:
    """Precompute lowercase text used for keyword/interest matching."""
    return f"{article.title} {article.description} {shared.summary}".casefold()


def personalize(
    article: Article,
    facts: NoticeAssessment | None,
    user: User,
    config: dict,
    *,
    fallback: NoticeAssessment | None = None,
    match_text: str | None = None,
) -> ClassifiedNotice:
    source: Literal["openai", "rules"] = "openai" if facts else "rules"
    shared = facts or fallback or keyword_fallback(article, {})
    text = match_text if match_text is not None else build_notice_match_text(article, shared)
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
