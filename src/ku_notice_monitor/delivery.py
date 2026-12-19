"""사용자별 알림 전달 정책(하루 요약 스케줄링 및 조용한 시간 묶음 발송)."""

from __future__ import annotations

import re
from collections.abc import Sequence
from datetime import datetime, timedelta
from html import escape
from typing import Any

from .constants import MAX_TELEGRAM_MESSAGE_LENGTH
from .models import ClassifiedNotice
from .storage import Pending, User
from .util import to_kst

DEFAULT_DIGEST_HOUR_KST = 21
DIGEST_HOUR_PRESETS: tuple[int, ...] = (8, 12, 18, 21, 0)

_DIGEST_HOUR_RE = re.compile(r"^\s*(\d{1,2})(?::00|시)?\s*$")


def effective_digest_hour(user: User, config: dict) -> int:
    """사용자에게 적용되는 한국 시각 기준 요약 발송 시각(0~23)."""
    if user.digest_hour is not None:
        return int(user.digest_hour)
    return int(config.get("notifications", {}).get("digest_hour_kst", DEFAULT_DIGEST_HOUR_KST))


def should_defer_to_digest(user: User, match: ClassifiedNotice) -> bool:
    """해당 공지를 즉시 보내지 않고 일일 요약 대기열로 모을지 결정한다."""
    if match.delivery == "suppress":
        return False
    return match.delivery == "digest" or user.delivery_mode == "digest"


def user_digest_is_due(user: User, config: dict, now: datetime, state: dict) -> bool:
    """현재 한국 시각 기준으로 사용자의 오늘 일일 요약을 발송할 시점인지 판단한다."""
    local = to_kst(now)
    today = local.date().isoformat()
    if local.hour < effective_digest_hour(user, config):
        return False
    if state.get("last_digest_enqueued_date") == today:
        return False
    if state.get("last_digest_sent_date") == today:
        return False
    return True


def next_digest_datetime(now: datetime, digest_hour: int, user: User | None = None) -> datetime:
    """다음 하루 요약 발송 예정 시각(KST)을 계산한다."""
    local = to_kst(now)
    candidate = local.replace(hour=digest_hour, minute=0, second=0, microsecond=0)
    if local.hour >= digest_hour or (
        user and user.followups.get("last_digest_enqueued_date") == local.date().isoformat()
    ):
        return candidate + timedelta(days=1)
    return candidate


def sync_digest_schedule(user: User, now: datetime, effective_hour: int) -> None:
    """실제 발송 예약은 유지하고, 이미 지난 시각 때문에 건너뛴 예약만 다시 연다."""
    local = to_kst(now)
    today = local.date().isoformat()
    state = user.followups
    if state.get("last_digest_enqueued_date") != today:
        if local.hour >= effective_hour:
            state["last_digest_enqueued_date"] = today
            state["digest_skipped_date"] = today
    elif state.get("digest_skipped_date") == today and local.hour < effective_hour:
        state.pop("last_digest_enqueued_date")
        state.pop("digest_skipped_date")


def parse_digest_hour(raw: str) -> int | None:
    """'9', '09:00', '21시', '자정', '24' 등을 KST 시각(0~23)으로 파싱한다."""
    cleaned = raw.strip()
    if not cleaned:
        return None
    if cleaned.casefold() in {"자정", "midnight"}:
        return 0
    match = _DIGEST_HOUR_RE.match(cleaned)
    if not match:
        return None
    hour = int(match.group(1))
    if hour == 24:
        return 0
    if 0 <= hour <= 23:
        return hour
    return None


def format_delivery_mode(
    delivery_mode: str,
    digest_hour: int | None,
    *,
    default_hour: int = DEFAULT_DIGEST_HOUR_KST,
) -> str:
    """사용자의 알림 전달 방식을 한국어로 표시한다."""
    hour = digest_hour if digest_hour is not None else default_hour
    if delivery_mode == "digest":
        return f"하루 요약 (매일 {hour:02d}:00 KST)"
    if digest_hour is not None and digest_hour != default_hour:
        return f"즉시 알림 (일반 요약 {hour:02d}:00 KST)"
    return "즉시 알림"


_QUIET_STRIP_HEADERS: tuple[tuple[str, str], ...] = (
    ("<b>[중요] 놓치면 안 되는 공지</b>", "🚨 "),
    ("<b>[확인 필요] 대상인지 확인해 주세요</b>", "🔍 "),
)


def _format_quiet_entry(index: int, item: Pending) -> str:
    raw_text = str(item.payload.get("text") or "").strip()
    if item.payload.get("parse_mode") != "HTML":
        body = escape(raw_text, quote=True)
    else:
        body = raw_text
        for prefix, badge in _QUIET_STRIP_HEADERS:
            if body.startswith(prefix):
                remainder = body[len(prefix) :].lstrip("\n")
                body = f"{badge}{remainder}" if remainder else body
                break
    return f"<b>{index}.</b> {body}" if body else f"<b>{index}.</b> (내용 없음)"


def bundle_quiet_items(items: Sequence[Pending]) -> tuple[dict[str, Any], list[Pending]]:
    """조용한 시간 동안 보류된 여러 알림을 종료 후 한 메시지로 묶는다.

    텔레그램 최대 메시지 길이(4096자) 안에서 최대한 많은 항목을 순서대로 담고,
    실제로 담긴 항목 목록을 함께 반환해 원자적으로 발송 완료 처리할 수 있게 한다.
    """
    if not items:
        raise ValueError("묶을 알림 항목이 비어 있습니다.")
    if len(items) == 1:
        return items[0].payload, [items[0]]

    # 모든 항목이 들어가거나 일부만 들어갈 때의 헤더 여유 길이를 미리 확보한다.
    max_header_len = len(f"<b>🌙 조용한 시간 동안 도착한 알림 ({len(items)}건, 이어서 도착)</b>")
    selected: list[Pending] = []
    blocks: list[str] = []
    body_len = 0

    for item in items:
        entry = _format_quiet_entry(len(selected) + 1, item)
        sep_len = 2 if blocks else 0
        if max_header_len + 2 + body_len + sep_len + len(entry) > MAX_TELEGRAM_MESSAGE_LENGTH:
            break
        selected.append(item)
        blocks.append(entry)
        body_len += sep_len + len(entry)

    if len(selected) <= 1:
        return items[0].payload, [items[0]]

    if len(selected) < len(items):
        header = f"<b>🌙 조용한 시간 동안 도착한 알림 ({len(selected)}건, 이어서 도착)</b>"
    else:
        header = f"<b>🌙 조용한 시간 동안 도착한 알림 {len(selected)}건</b>"

    payload: dict[str, Any] = {
        "text": header + "\n\n" + "\n\n".join(blocks),
        "parse_mode": "HTML",
        "link_preview_options": {"is_disabled": True},
    }
    return payload, selected
