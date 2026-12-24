"""Plain-text messages and buttons for private Telegram chats."""

import re
import sqlite3
from datetime import date, datetime, timedelta

from .brief import quoted
from .deadline import days_left, show_day
from .store import DEFAULT_DIGEST_DAY, DEFAULT_DIGEST_HOUR, KST

WEEKDAYS = ("월", "화", "수", "목", "금", "토", "일")
BOT_ABOUT = "건국대 공지 중 내 학과와 관심사에 맞는 소식을 골라 보내드려요. 건국대학교 비공식 알림 봇입니다."
BOT_DESCRIPTION = (
    "건국대 장학금, 수강신청, 인턴 공지를 한곳에서 확인하세요.\n\n"
    "아래 시작 버튼을 누르면 예시를 먼저 볼 수 있어요. "
    "학과와 관심사를 선택하면 새 공지가 이 채팅방으로 와요.\n\n"
    "건국대학교 비공식 알림 봇입니다. 신청 조건과 마감은 공지 원문에서 확인해 주세요."
)


def reply(text: str, *options: tuple[str, str]) -> dict:
    buttons = [
        {"text": label, ("url" if value.startswith("https://") else "callback_data"): value} for label, value in options
    ]
    result: dict = {"text": text}
    if buttons:
        result["reply_markup"] = {"inline_keyboard": [buttons[i : i + 2] for i in range(0, len(buttons), 2)]}
    return result


def welcome(note: str = "") -> dict:
    result = reply(
        "안녕하세요! 건대봇이에요.\n"
        "학과와 관심사에 맞는 새 공지를 이 채팅방으로 보내드려요.\n\n"
        "아래 버튼으로 다섯 가지 질문에 답해 주세요. 한 줄 소개는 건너뛸 수 있어요.\n\n"
        "채팅 ID와 답변은 알림을 위해 저장해요. AI 맞춤 기능을 쓰는 경우 채팅 ID를 뺀 "
        "프로필과 제외 키워드를 Gemini에 보낼 수 있어요. 내 정보는 언제든 삭제할 수 있어요."
        + (f"\n\n{note}" if note else ""),
        ("동의하고 시작하기", "edit"),
        ("알림 예시 보기", "/preview"),
        ("최근 공지 둘러보기", "recent"),
        ("사용 방법", "/help"),
    )
    result["reply_markup"]["inline_keyboard"] = [
        [button] for row in result["reply_markup"]["inline_keyboard"] for button in row
    ]
    return result


def time_left(deadline: str, published: str, today: date) -> str:
    """" · D-5"처럼 마감 옆에 붙일 말. 날짜를 알 수 없으면 빈 글자."""
    left = days_left(deadline, published, today)
    if left is None:
        return ""
    if left < 0:
        return " · 마감 지났어요"
    return {0: " · 오늘 마감", 1: " · 내일 마감"}.get(left, f" · D-{left}")


def card(
    post: int,
    title: str,
    board: str,
    published: str,
    url: str,
    summary: str,
    deadline: str,
    reason: str,
    today: date | None = None,
    early: bool = False,
    opening: str = "",
) -> dict:
    """early: 때를 놓치지 않게 요약보다 먼저 보내는 공지. opening: 여는 날에 맞춰 보낼 때 그날."""
    lines = [f"📌 {title[:240]}", f"{board} · {published or '날짜 미상'}"]
    left = time_left(deadline, published or "", today or datetime.now(KST).date()) if deadline else ""
    if deadline:
        lines.append(f"⏰ 마감 · {deadline[:100]}{left}")
    if early and opening:
        day = re.search(r"(\d+)월 (\d+)일", opening)
        if not day or not re.search(rf"신청 시작:.*(?<!\d)0?{day[1]}\s*[./월-]\s*0?{day[2]}(?!\d)", summary):
            lines.append(f"🗓 신청 시작 · {opening}")
        lines.append("신청이 열리는 날에 맞춰 요약보다 먼저 보내요.")
    elif early:
        lines.append("마감이 가까워 요약보다 먼저 보내요.")
    if summary and summary.strip() != title.strip():
        lines.extend(["", summary[:900]])
    else:
        lines.extend(["", "본문을 글로 읽지 못했어요. 그림이나 첨부파일, 링크만 있을 수 있어요. 원문을 확인해 주세요."])
    if reason:
        lines.extend(["", f"왜 나에게? {reason[:180]}"])
    rows = []
    if url.startswith("https://"):
        rows.append([{"text": "공지 원문 보기 ↗", "url": url}])
    rows.append(
        [
            {"text": "👍 유용해요", "callback_data": f"up:{post}"},
            {"text": "👎 관련 없어요", "callback_data": f"down:{post}"},
        ]
    )
    return {
        "text": "\n".join(lines),
        "reply_markup": {"inline_keyboard": rows},
        "link_preview_options": {"is_disabled": True},
    }


def format_delivery(mode: str, hour: int, day: int) -> str:
    h = hour if 0 <= hour <= 23 else DEFAULT_DIGEST_HOUR
    d = day if 0 <= day <= 6 else DEFAULT_DIGEST_DAY
    if mode == "daily":
        return f"하루 요약 (매일 {h:02d}시)"
    if mode == "weekly":
        return f"주간 요약 (매주 {WEEKDAYS[d]}요일 {h:02d}시)"
    return "즉시 알림"


def delivery_status(user: sqlite3.Row) -> str:
    state = "수신 중" if user["state"] == "active" else "일시정지"
    delivery = format_delivery(str(user["mode"] or "immediate"), int(user["digest_hour"]), int(user["digest_day"]))
    start, end = user["start"], user["end"]
    quiet = "꺼짐" if start is None or end is None else f"{start}시~{end}시"
    return f"{state} · {delivery} · 방해 금지 {quiet}"


def preview(user: sqlite3.Row, profile: dict, registered: bool) -> dict:
    today = datetime.now(KST).date()
    topic = next((str(x).strip()[:24] for x in profile.get("interests") or [] if str(x).strip()), "")
    title = f"{topic or '장학금'} 프로그램 신청 안내"
    reason = "관심 분야를 장학으로 설정한 경우예요."
    if topic:
        reason = f"관심 분야 {quoted(topic, '과', '와')} 관련된 공지예요."
    sample = card(
        0,
        title,
        "학생지원팀",
        today.isoformat(),
        "",
        "참여하려면 학교 포털에서 신청해 주세요.",
        f"{show_day(today + timedelta(days=5), today)} 18:00",
        reason,
    )
    mode = format_delivery(user["mode"], user["digest_hour"], user["digest_day"])
    contents = sample["text"]
    if user["mode"] in ("daily", "weekly"):
        contents = f"📬 {mode} · 1건\n\n1. {contents.removeprefix('📌 ')}"
    return reply(
        f"알림 예시 · 실제 공지가 아니에요.\n\n{contents}\n\n실제 알림에는 공지 원문 링크가 함께 와요.",
        ("설정 이어하기", "step:resume")
        if user["draft"]
        else (("내 정보", "/profile") if registered else ("시작 화면으로", "/start")),
        ("최근 공지 보기", "recent"),
    )


def notification_check(user: sqlite3.Row, registered: bool) -> dict:
    if not registered:
        return reply(
            "아직 알림을 받을 준비가 되지 않았어요. 내 정보를 저장하면 새 공지부터 받을 수 있어요.",
            ("처음 설정·이어하기", "/start"),
            ("알림 예시 보기", "/preview"),
        )
    state = user["state"]
    action = ("알림 설정", "/settings")
    if state == "paused":
        reason = "일시정지 중에는 새 공지를 모으지 않아요."
        action = ("다시 받기", "resume")
    elif state == "blocked":
        reason = "봇이 차단된 상태로 기록돼 있어요. 시작을 눌러 다시 연결하세요."
        action = ("시작", "/start")
    else:
        reason = "설정한 조건에 맞는 새 공지가 있을 때만 보내드려요."
        if user["mode"] in ("daily", "weekly"):
            reason += " 요약 시각에 모아서 보내고, 요약 날이나 그 전에 마감하거나 신청이 열리는 공지는 바로 보내요."
        start, end = user["start"], user["end"]
        hour = datetime.now(KST).hour
        if start is not None and end is not None and (hour - start) % 24 < (end - start) % 24:
            reason += f" 지금은 방해 금지 시간이라 {end}시 이후에 보내드려요."
    return reply(
        f"알림 확인 · 한국 시간\n{delivery_status(user)}\n{reason}\n\n"
        "아래에서 테스트를 누르면 알림 설정과 관계없이 이 채팅방에 메시지 한 건을 바로 보내요. "
        "휴대폰의 알림 권한은 봇이 확인할 수 없어요.",
        ("지금 테스트 받기", "notify:test"),
        action,
        ("맞춤 공지 보기", "personal"),
        ("내 정보", "/profile"),
    )


def notification_sample() -> dict:
    return reply(
        "🔔 건대봇 테스트 메시지\n이 메시지가 보이면 봇과 연결돼 있어요.\n\n"
        "휴대폰 알림이 안 뜨면 이 채팅방의 음소거와 휴대폰 설정에서 텔레그램 알림 권한을 확인해 주세요. "
        "채팅방을 보고 있을 때는 알림이 따로 뜨지 않을 수 있어요.\n\n"
        "기존 알림 설정은 바꾸지 않았어요.",
        ("알림 설정", "/settings"),
        ("내 정보", "/profile"),
    )
