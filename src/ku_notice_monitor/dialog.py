import json
import re
import sqlite3

from .crawl import catalog

COMMANDS = {
    "start": "처음 설정하기",
    "profile": "내 정보 확인과 수정",
    "settings": "수신과 방해 금지 설정",
    "preview": "알림 예시 보기",
    "stop": "구독 해지 및 개인 데이터 삭제",
    "help": "사용 방법",
}
STEPS = {
    "major": ("학과를 입력해 주세요. 예를 들어 컴퓨터공학부처럼 적어 주세요.", ["컴퓨터공학부", "경영대학", "미정"]),
    "year": ("몇 학년이세요?", [f"{i}학년" for i in range(1, 7)] + ["해당 없음"]),
    "status": ("현재 학적을 알려 주세요.", ["재학", "휴학", "군휴학", "졸업예정", "졸업", "기타"]),
    "interests": (
        "관심 분야를 쉼표로 나눠 적거나 하나를 골라 주세요.",
        ["장학", "인턴", "교환학생", "창업", "수강신청"],
    ),
    "bio": ("마지막으로 나에 대해 한 줄만 적어 주세요. 주민번호 등 민감한 정보는 빼 주세요.", ["건너뛰기"]),
}


def reply(text: str, *options: tuple[str, str]) -> dict:
    buttons = [
        {"text": label, ("url" if value.startswith("https://") else "callback_data"): value} for label, value in options
    ]
    result: dict = {"text": text}
    if buttons:
        result["reply_markup"] = {"inline_keyboard": [buttons[i : i + 2] for i in range(0, len(buttons), 2)]}
    return result


def card(post: int, title: str, board: str, published: str, url: str, summary: str, deadline: str, reason: str) -> dict:
    due = f"\n⏰ 마감 · {deadline}" if deadline else ""
    options: list[tuple[str, str]] = []
    if url.startswith("https://"):
        options.append(("원문 보기 ↗", url))
    options.extend((("👍", f"up:{post}"), ("👎", f"down:{post}")))
    return reply(
        f"📌 {title[:240]}\n{board} · {published or '날짜 미상'}{due}\n\n{summary}\n\n왜 나에게? {reason}",
        *options,
    )


def handle(db: sqlite3.Connection, update: dict) -> tuple[int, dict] | None:
    callback = update.get("callback_query") or {}
    msg = callback.get("message") or update.get("message") or {}
    chat = msg.get("chat") or {}
    uid = chat.get("id")
    sender = (callback.get("from") or chat).get("id")
    if chat.get("type") != "private" or not isinstance(uid, int) or sender != uid:
        return None
    raw_text = callback.get("data") if callback else msg.get("text")
    text = str(raw_text or "").strip()
    if not text:
        return None
    if not callback:
        text = re.sub(r"^(/[a-z]+)@[A-Za-z0-9_]+(?=$|\s)", r"\1", text)
    with db:
        db.execute("insert or ignore into people(chat) values(?)", (uid,))
        user = db.execute("select * from people where chat=?", (uid,)).fetchone()
        return uid, respond(db, user, text, bool(callback))


def respond(db: sqlite3.Connection, user: sqlite3.Row, text: str, button: bool) -> dict:
    uid = user["chat"]

    def save(field, value):
        db.execute(f"update people set {field}=? where chat=?", (value, uid))

    if text == "/stop" and not button:
        # A migrated DB also holds the original tables. Re-importing after
        # deletion would restore the personal data from the offline snapshot.
        tables = {r[0] for r in db.execute("select name from sqlite_master where type='table'")}
        if "users" in tables:
            if "deliveries" in tables:
                if "outbox" in tables:
                    db.execute("delete from outbox where delivery_id in (select id from deliveries where chat_id=?)",
                               (uid,))
                db.execute("delete from deliveries where chat_id=?", (uid,))
            db.execute("delete from users where chat_id=?", (uid,))
        db.execute("create table if not exists legacy_import_closed (closed integer)")
        db.execute("delete from mail where chat=?", (uid,))
        db.execute("delete from receipts where chat=?", (uid,))
        db.execute("delete from people where chat=?", (uid,))
        return reply("구독을 해지하고 운영 DB에서 개인 데이터를 삭제했어요.")
    if text == "/help":
        return reply(
            "건대봇은 내 정보와 맞는 새 공지만 보내요. /start 로 시작하고 /profile 에서 수정하세요. "
            "/settings 에서 잠시 쉴 수 있어요. /stop 으로 구독을 해지하고 개인 데이터를 삭제해요.",
            ("예시 보기", "/preview"),
        )
    if text == "/preview":
        return card(
            0,
            "[예시] 교내 장학금 신청",
            "장학공지",
            "2026-12-01",
            "https://www.konkuk.ac.kr/",
            "포털에서 신청해 주세요.",
            "12월 15일 18시",
            "관심 분야 장학과 일치해요.",
        )
    if button and re.fullmatch("(up|down):[0-9]{1,15}", text):
        vote, post = text.split(":")
        changed = db.execute("update mail set vote=? where post=? and chat=? and sent is not null", (vote, post, uid))
        return reply("의견을 기록했어요. 고맙습니다!" if changed.rowcount else "예시이거나 만료된 알림이에요.")
    custom = re.fullmatch(r"/settings ([01]?\d|2[0-3])[- ]([01]?\d|2[0-3])", text)
    if custom or text in ("/settings", "pause", "resume", "night", "off"):
        state = user["state"]
        start, end = user["start"], user["end"]
        if text in ("pause", "resume"):
            state = "active" if text == "resume" else "paused"
            save("state", state)
        if custom:
            start, end = map(int, custom.groups())
            if start == end:
                return reply("시작과 종료 시각을 다르게 입력해 주세요.")
            save("start", start)
            save("end", end)
        if text in ("night", "off"):
            start, end = (22, 8) if text == "night" else (None, None)
            save("start", start)
            save("end", end)
        quiet = "꺼짐" if start is None else f"{start}시~{end}시"
        return reply(
            f"알림 {'수신 중' if state == 'active' else '일시정지'} · 방해 금지 {quiet} (한국 시간)\n"
            "직접 설정 예시 /settings 23-7",
            ("일시정지", "pause") if state == "active" else ("다시 받기", "resume"),
            ("밤 10시~아침 8시", "night"),
            ("방해 금지 끄기", "off"),
        )
    if text in ("/start", "/profile"):
        if user["state"] == "blocked" and text == "/start":
            save("state", "active")
        p = json.loads(user["profile"] or "{}")
        if p:
            header = " · ".join(x for x in (p.get("major"), p.get("year"), p.get("status")) if x)
            interests = ", ".join(p.get("interests") or [])
            bio = str(p.get("bio") or "").strip()
            lines = [line for line in (header, interests, bio) if line]
            if not lines and isinstance(p.get("boards"), list) and p["boards"]:
                lines.append(f"구독 게시판 {len(p['boards'])}개 (정보 수정에서 학과와 관심사를 입력해 주세요)")
            if lines:
                save("draft", None)
                return reply("\n".join(lines), ("정보 수정", "edit"), ("알림 설정", "/settings"))
        return reply(
            "안녕하세요! 학과와 관심사에 맞는 새 공지를 찾아드려요. 입력한 정보는 봇 DB에 저장하고 매칭에만 써요.",
            ("동의하고 시작", "edit"),
            ("예시 보기", "/preview"),
        )
    draft = json.loads(user["draft"] or "{}")
    if button and text == "edit":
        draft = {}
    elif user["draft"]:
        field = list(STEPS)[len(draft)]
        if button:
            if not text.startswith(field + ":"):
                return reply("이전 단계예요. 최근 질문에 답해 주세요.")
            text = text.split(":", 1)[1]
        if text.startswith("/") or len(text) > 180 or (field in ("year", "status") and text not in STEPS[field][1]):
            return reply("180자 안으로 입력하거나 앞의 버튼을 골라 주세요.")
        if field == "interests":
            terms = [t.strip() for t in re.split("[,，]", text) if t.strip()]
            if not terms:
                return reply("관심 분야를 하나 이상 적어 주세요.")
            draft[field] = terms
        else:
            draft[field] = "" if text in ("해당 없음", "건너뛰기", "미정") else text
        if field == "bio":
            majors = [m.strip() for m in re.split(r"[,，/]", draft.get("major", "")) if m.strip()]
            draft["college"] = next((b["college"] for m in majors for b in catalog() if b["name"] == m), "")
            save("profile", json.dumps(draft, ensure_ascii=False))
            save("draft", None)
            if user["state"] == "blocked":
                save("state", "active")
            return reply("저장했어요! 새 공지부터 적용돼요.", ("예시 보기", "/preview"), ("알림 설정", "/settings"))
    else:
        return reply("/start 로 시작하거나 /help 를 확인해 주세요.")
    save("draft", json.dumps(draft))
    field = list(STEPS)[len(draft)]
    prompt, choices = STEPS[field]
    return reply(prompt, *[(c, field + ":" + c) for c in choices])
