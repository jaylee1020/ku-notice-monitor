"""Private-chat update handler, independent of Telegram polling and HTTP."""

from dataclasses import dataclass

from .followups import apply_button_press, keyboard_for
from .profile import ProfileResolutionError, resolve_profile_snapshot
from .storage import Storage, User
from .util import now_kst

INTRO = (
    "건국대 공지를 구독 게시판과 내 조건에 맞춰 알려드립니다.\n"
    "동의하면 채팅 ID, 프로필 원문과 분석 결과, 구독 설정, 동의 시각, 알림과 피드백 기록을 "
    "운영 DB에 탈퇴까지 저장합니다. 프로필 입력 시 구조화를 위해 OpenAI에 원문을 전송합니다. "
    "이름·학번·연락처는 적지 마세요. /stop 으로 삭제할 수 있습니다. Telegram 대화는 별도로 삭제하세요."
)
HELP = (
    "/start 서비스 안내 및 동의\n/profile 학과·학년·재학 여부·관심사 설정\n"
    "/boards 게시판 선택\n/keywords +장학 또는 /keywords -장학\n"
    "/pause 일시정지 · /resume 재개\n/status 구독 확인\n/stop 탈퇴 및 삭제\n/help 도움말"
)


@dataclass
class Response:
    chat_id: int
    payload: dict
    callback: str | None = None


def reply(text: str, rows: list | None = None) -> dict:
    payload: dict = {"text": text}
    if rows:
        payload["reply_markup"] = {"inline_keyboard": rows}
    return payload


def board_choices(user: User, boards: dict[int, str]) -> dict:
    return reply(
        "구독할 게시판을 선택하세요.",
        [
            [{"text": ("✅ " if key in user.boards else "▫️ ") + name, "callback_data": f"board:{key}"}]
            for key, name in boards.items()
        ],
    )


class Bot:
    def __init__(self, db: Storage, config: dict, admins: set[int]):
        self.db = db
        self.config = config
        self.admins = admins
        self.boards = {item["id"]: name for name, item in config["feeds"].items() if item["enabled"]}

    async def handle(self, update: dict) -> Response | None:
        """Consume once. Return only transient replies and callback acknowledgements."""
        uid = update["update_id"]
        if uid < self.db.get("offset", 0):
            return None
        callback = update.get("callback_query", {})
        message = callback.get("message", {}) if callback else update.get("message", {})
        chat = message.get("chat", {})
        cid = chat.get("id")
        sender = (callback or message).get("from", {}).get("id")
        with self.db.transaction():
            if chat.get("type") != "private" or not cid or cid != sender:
                self.db.put("offset", uid + 1)
                return None
            user = self.db.user(cid)
            data = callback.get("data", "")
            raw = message.get("text")
            text = raw.strip() if not callback and isinstance(raw, str) else ""
            if (not callback and not text) or (
                callback and (not message.get("message_id") or not isinstance(data, str))
            ):
                self.db.put("offset", uid + 1)
                return None
            parts = text.split(None, 1)
            command = parts[0].split("@", 1)[0].lower() if parts else ""
            arg = parts[1] if len(parts) > 1 else ""
            if user and command.startswith("/") and command != "/profile":
                user.awaiting_profile = False
            if data == "consent" and not user:
                user = User(chat_id=cid, boards=set(self.boards))
            if command == "/stop":
                self.db.delete(cid)
                user = None
                payload = reply("구독을 해지하고 운영 DB에서 개인 데이터를 삭제했습니다.")
            elif command in {"/admin_stats", "/broadcast"}:
                payload = self.admin(cid, command, arg.strip(), uid)
            elif command == "/help":
                payload = reply(HELP)
            elif command == "/start" or not user:
                payload = reply(INTRO, [[{"text": "동의하고 구독하기", "callback_data": "consent"}]])
            else:
                payload = await self.subscriber(user, command, arg.strip(), text, data, message)
            self.db.put("offset", uid + 1)
            if user:
                if user.status == "blocked":
                    user.status = "paused"
                self.db.save(user)
                self.db.enqueue(cid, f"update:{uid}", "reply", payload)
                payload = {}
            if payload or callback:
                return Response(cid, payload, callback.get("id"))
            return None

    def admin(self, cid: int, command: str, arg: str, uid: int) -> dict:
        if cid not in self.admins:
            return reply("운영자 전용 명령입니다.")
        if command == "/admin_stats":
            counts = self.db.stats()
            return reply(
                " · ".join(
                    f"{label} {counts.get(key, 0)}"
                    for key, label in [
                        ("active", "구독"),
                        ("paused", "정지"),
                        ("blocked", "차단"),
                        ("pending", "대기"),
                        ("failed", "실패 대기"),
                    ]
                )
            )
        if not arg or len(arg.encode("utf-16-le")) // 2 > 3500:
            return reply("/broadcast 안내 문구 (최대 UTF-16 3500단위)")
        ids = self.db.active_ids()
        for recipient in ids:
            self.db.enqueue(recipient, f"broadcast:{uid}", "broadcast", reply("[운영 공지]\n" + arg))
        return reply(f"{len(ids)}명에게 발송 예약했습니다.")

    async def subscriber(self, user: User, command: str, arg: str, text: str, data: str, message: dict) -> dict:
        if data == "consent":
            return reply("구독 중입니다. /profile 로 내 조건을 설정하세요.\n" + HELP)
        if data.startswith("board:"):
            key = next((k for k in self.boards if data == f"board:{k}"), None)
            if key is not None:
                user.boards.symmetric_difference_update({key})
                if key not in user.boards:
                    user.followups["pending_digest"] = [
                        m for m in user.followups.get("pending_digest", []) if m["article"]["board_id"] != key
                    ]
            return {**board_choices(user, self.boards), "message_id": message["message_id"]}
        if data:
            result = apply_button_press(user.followups, data, now_kst())
            if result:
                if result.record.get("done_at"):
                    self.db.cancel_reminders(user.chat_id, result.ref)
                return {"message_id": message["message_id"], "reply_markup": keyboard_for(result.ref, result.record)}
            return reply("만료된 버튼입니다.")
        if command == "/boards":
            return board_choices(user, self.boards)
        if command == "/profile" or (user.awaiting_profile and text and not text.startswith("/")):
            value = arg if command == "/profile" else text
            user.awaiting_profile = True
            if not value or len(value) > 2000:
                return reply("학과·학년·재학/휴학·관심사를 2천 자 이내로 적어주세요. 이름과 학번은 제외하세요.")
            if value != user.profile_text:
                now = now_kst()
                today = now.date().isoformat()
                quota = user.followups.get("profile_quota", {})
                if now.timestamp() - quota.get("last", 0) < 60:
                    return reply("프로필은 1분에 한 번 변경할 수 있습니다. 잠시 뒤 다시 입력해 주세요.")
                count = quota.get("count", 0) if quota.get("day") == today else 0
                if count >= 10:
                    return reply("오늘의 프로필 분석 한도 10회에 도달했습니다. 한국 시각 자정 이후 다시 시도하세요.")
                user.followups["profile_quota"] = {"day": today, "count": count + 1, "last": now.timestamp()}
                try:
                    profile = await resolve_profile_snapshot({"ai": self.config["ai"], "profile_text": value})
                except ProfileResolutionError:
                    return reply("분석에 실패해 이전 설정을 유지했습니다. 다시 입력해 주세요.")
                user.profile_text, user.profile = value, profile
            user.awaiting_profile = False
            return reply("프로필을 저장했습니다.")
        if command == "/keywords":
            word = arg[1:].strip().casefold()
            if arg.startswith("+") and 0 < len(word) <= 40 and len(user.keywords) < 30 and word not in user.keywords:
                user.keywords.append(word)
            elif arg.startswith("-") and word in user.keywords:
                user.keywords.remove(word)
            return reply(
                "키워드 (최대 30개, 각 40자)\n"
                + (", ".join(user.keywords) or "없음")
                + "\n/keywords +장학 · /keywords -장학"
            )
        if command in {"/pause", "/resume"}:
            if command == "/pause":
                user.followups["pending_digest"] = []
            user.status = "paused" if command == "/pause" else "active"
            return reply("일시정지했습니다." if user.status == "paused" else "알림을 재개했습니다.")
        if command == "/status":
            names = ", ".join(v for k, v in self.boards.items() if k in user.boards)
            return reply(
                f"{user.status} · 프로필 {'등록' if user.profile_text else '미등록'} · "
                f"키워드 {len(user.keywords)}개\n게시판 {names or '없음'}"
            )
        return reply(HELP)
