"""Private-chat update handler, independent of Telegram polling and HTTP."""

import math
import re
import time
from dataclasses import dataclass
from datetime import datetime
from typing import Literal

from .analysis_models import NoticeAssessment
from .boards import CollegeGroup, default_board_ids, group_boards_by_college
from .delivery import (
    DEFAULT_DIGEST_HOUR_KST,
    DIGEST_HOUR_PRESETS,
    effective_digest_hour,
    format_delivery_mode,
    next_digest_datetime,
    parse_digest_hour,
    sync_digest_schedule,
)
from .followups import apply_button_press, keyboard_for
from .personalization import personalize
from .profile import ProfileResolutionError, resolve_profile_snapshot
from .search import (
    SearchQuery,
    execute_search,
    parse_search_query,
    render_search_response,
    resolve_period_preset,
    search_help_payload,
)
from .storage import Storage, User
from .util import KST, format_quiet_hours, next_unmuted_timestamp, now_kst, parse_quiet_hours

INTRO = (
    "안녕하세요! 건국대학교 공지 알리미입니다.\n"
    "구독한 게시판과 내 조건(키워드·프로필)에 맞는 공지만 골라 텔레그램으로 알려드립니다.\n\n"
    "시작 전 개인정보 안내:\n"
    "· 동의하면 채팅 ID, 프로필 원문과 분석 결과, 구독 설정, 알림 방식·요약 시각, 조용한 시간(방해금지), "
    "동의 시각, 알림·피드백 기록을 탈퇴 시까지 운영 DB에 저장합니다.\n"
    "· 프로필을 입력하면 구조화를 위해 OpenAI에 원문을 전송합니다. 이름·학번·연락처는 적지 마세요.\n"
    "· 언제든 /stop 명령으로 모든 저장 데이터를 즉시 삭제할 수 있습니다. (텔레그램 대화는 별도 삭제)"
)

HELP = (
    "건국대 공지 알리미 명령어 안내\n\n"
    "공지 검색\n"
    "· /search — 저장된 공지 검색 (키워드 · 게시판 · 기간)\n"
    "  예: /search 장학금 · /search 수강신청 게시판:학사공지 · /search 인턴 기간:30일\n\n"
    "시작 및 설정\n"
    "· /start — 처음 설정 마법사 실행 (게시판 · 키워드/프로필 · 미리보기)\n"
    "· /settings — 구독·요약·조용한 시간 설정 한눈에 보기 및 변경\n"
    "· /boards — 구독 게시판 선택\n"
    "· /keywords — 관심 키워드 관리 (+추가 / -삭제)\n"
    "· /profile — 학과·학년·재학 여부·관심사 설정\n\n"
    "알림 방식 및 제어\n"
    "· /digest — 알림 방식 설정 (즉시 알림 / 하루 요약 시각, 예: /digest 09, /digest 21:00, /digest off)\n"
    "· /mute — 조용한 시간(방해금지) 설정 (종료 후 한 번에 수신, 예: /mute 23 07, /mute off)\n"
    "· /pause — 알림 일시정지 · /resume — 알림 재개\n"
    "· /status — 현재 구독 상태 확인\n\n"
    "기타\n"
    "· /help — 도움말 보기\n"
    "· /stop — 구독 해지 및 개인 데이터 즉시 삭제"
)

PRESET_KEYWORDS = ("장학", "수강신청", "취업", "교환학생", "근로", "졸업")
QUIET_PRESETS = ((22, 8), (23, 7), (0, 7))
COLLEGES_PER_PAGE = 6
BOARDS_PER_PAGE = 8
_MAX_KEYWORDS = 30
_MAX_KEYWORD_LEN = 40
_KEYWORD_SPLIT_RE = re.compile(r"[,\n;]+")
_STATUS_LABELS = {"active": "구독 중", "paused": "일시정지", "blocked": "비활성(차단)"}
_DELIVERY_BADGES = {"immediate": "🚨 중요", "review": "🔍 확인 필요", "digest": "📌 요약"}
_DELIVERY_PRIORITY = {"immediate": 3, "review": 2, "digest": 1}


@dataclass
class Response:
    chat_id: int
    payload: dict
    callback: str | None = None


def reply(text: str, rows: list[list[dict[str, str]]] | None = None) -> dict:
    payload: dict = {"text": text}
    if rows:
        payload["reply_markup"] = {"inline_keyboard": rows}
    return payload


def _chunk_buttons(buttons: list[dict[str, str]], cols: int = 2) -> list[list[dict[str, str]]]:
    return [buttons[i : i + cols] for i in range(0, len(buttons), cols)]


def _board_rows(user: User, boards: dict[int, str], prefix: str) -> list[list[dict[str, str]]]:
    buttons = [
        {"text": ("✅ " if key in user.boards else "▫️ ") + name, "callback_data": f"{prefix}{key}"}
        for key, name in boards.items()
    ]
    return _chunk_buttons(buttons, 2)


def board_choices(user: User, boards: dict[int, str], *, with_back: bool = False) -> dict:
    selected = len(user.boards & set(boards))
    rows = _board_rows(user, boards, "board:")
    if with_back:
        rows.append([{"text": "◀️ 설정으로 돌아가기", "callback_data": "settings:home"}])
    return reply(
        f"구독할 게시판을 선택하세요. (현재 {selected}/{len(boards)}개 선택)\n"
        "버튼을 눌러 여러 게시판을 켜거나 끌 수 있습니다.",
        rows,
    )


def _format_user_summary(
    user: User,
    boards: dict[int, str],
    *,
    default_digest_hour: int = DEFAULT_DIGEST_HOUR_KST,
) -> str:
    board_names = [name for key, name in boards.items() if key in user.boards]
    if len(board_names) > 12:
        board_text = ", ".join(board_names[:12]) + f" 외 {len(board_names) - 12}개"
    else:
        board_text = ", ".join(board_names) if board_names else "없음"
    kw_text = ", ".join(user.keywords) if user.keywords else "없음"
    profile_text = user.profile.summary or ("등록됨" if user.profile_text else "미등록")
    delivery_text = format_delivery_mode(
        user.delivery_mode,
        user.digest_hour,
        default_hour=default_digest_hour,
    )
    quiet_text = format_quiet_hours(user.quiet_start, user.quiet_end)
    status_text = _STATUS_LABELS.get(user.status, user.status)
    return (
        f"· 상태: {status_text}\n"
        f"· 알림 방식: {delivery_text}\n"
        f"· 조용한 시간(방해금지): {quiet_text}\n"
        f"· 게시판 ({len(board_names)}개): {board_text}\n"
        f"· 키워드 ({len(user.keywords)}개): {kw_text}\n"
        f"· 프로필: {profile_text}"
    )


def _toggle_board(user: User, key: int) -> None:
    user.boards.symmetric_difference_update({key})
    if key not in user.boards:
        user.followups["pending_digest"] = [
            m for m in user.followups.get("pending_digest", []) if m["article"]["board_id"] != key
        ]


def _set_group_boards(user: User, board_ids: set[int], *, enabled: bool) -> None:
    if enabled:
        user.boards.update(board_ids)
        return
    user.boards.difference_update(board_ids)
    user.followups["pending_digest"] = [
        m for m in user.followups.get("pending_digest", []) if m["article"]["board_id"] not in board_ids
    ]


def _pagination_row(
    page: int,
    total_pages: int,
    prev_cb: str,
    next_cb: str,
    noop_cb: str,
) -> list[dict[str, str]]:
    row: list[dict[str, str]] = []
    if page > 0:
        row.append({"text": "⬅️ 이전", "callback_data": prev_cb})
    row.append({"text": f"{page + 1}/{total_pages}", "callback_data": noop_cb})
    if page + 1 < total_pages:
        row.append({"text": "다음 ➡️", "callback_data": next_cb})
    return row


def _parse_int_parts(parts: list[str], expected_len: int) -> list[int] | None:
    if len(parts) != expected_len:
        return None
    values: list[int] = []
    for raw in parts:
        if not raw.isdigit():
            return None
        values.append(int(raw))
    return values


def _clear_input_modes(user: User) -> None:
    user.awaiting_profile = False
    user.followups.pop("awaiting_keywords", None)


def _is_onboarding(user: User) -> bool:
    ob = user.followups.get("onboarding")
    return isinstance(ob, dict) and not ob.get("done", False)


def _add_keywords(user: User, raw: str) -> tuple[list[str], list[str]]:
    """쉼표/줄바꿈으로 구분된 키워드를 추가·제거하고 (추가됨, 제거됨) 목록을 반환한다."""
    added: list[str] = []
    removed: list[str] = []
    for token in _KEYWORD_SPLIT_RE.split(raw):
        cleaned = token.strip()
        if not cleaned:
            continue
        if cleaned.startswith("-"):
            word = cleaned[1:].strip().casefold()
            if word and word in user.keywords:
                user.keywords.remove(word)
                removed.append(word)
            continue
        if cleaned.startswith("+"):
            cleaned = cleaned[1:].strip()
        word = cleaned.casefold()
        if 0 < len(word) <= _MAX_KEYWORD_LEN and len(user.keywords) < _MAX_KEYWORDS and word not in user.keywords:
            user.keywords.append(word)
            added.append(word)
    return added, removed


class Bot:
    def __init__(self, db: Storage, config: dict, admins: set[int]):
        self.db = db
        self.config = config
        self.admins = admins
        self.boards = {item["id"]: name for name, item in config["feeds"].items() if item["enabled"]}
        self.default_boards = default_board_ids(config["feeds"])
        self.college_groups: list[CollegeGroup] = group_boards_by_college(config["feeds"], enabled_only=True)
        self._board_location: dict[int, tuple[int, int]] = {}
        for group in self.college_groups:
            for pos, info in enumerate(group.boards):
                self._board_location[info.id] = (group.index, pos // BOARDS_PER_PAGE)

    async def handle(self, update: dict, *, check_offset: bool = True) -> Response | None:
        """Consume once. Return only transient replies and callback acknowledgements."""
        uid = update["update_id"]
        current_offset = int(self.db.get("offset", 0))
        if check_offset and uid < current_offset:
            return None
        if self.db.is_update_processed(uid):
            if check_offset:
                with self.db.transaction():
                    self.db.put("offset", uid + 1)
            return None
        callback = update.get("callback_query", {})
        message = callback.get("message", {}) if callback else update.get("message", {})
        chat = message.get("chat", {})
        cid = chat.get("id")
        sender = (callback or message).get("from", {}).get("id")
        with self.db.transaction():
            if not self.db.mark_update_processed(uid):
                return None
            if check_offset:
                self.db.put("offset", uid + 1)
            if chat.get("type") != "private" or not cid or cid != sender:
                return None
            user = self.db.user(cid)
            data = callback.get("data", "")
            raw = message.get("text")
            text = raw.strip() if not callback and isinstance(raw, str) else ""
            if (not callback and not text) or (
                callback and (not message.get("message_id") or not isinstance(data, str))
            ):
                return None
            parts = text.split(None, 1)
            command = parts[0].split("@", 1)[0].lower() if parts else ""
            arg = parts[1] if len(parts) > 1 else ""
            if user and command.startswith("/") and command != "/profile":
                _clear_input_modes(user)
            if data == "consent" and not user:
                user = User(chat_id=cid, boards=set(self.default_boards))
                user.followups["onboarding"] = {"step": "boards", "done": False}
            if command == "/stop":
                self.db.delete(cid)
                user = None
                payload = reply("구독을 해지하고 운영 DB에서 개인 데이터를 모두 삭제했습니다.")
            elif command in {"/admin_stats", "/broadcast"}:
                payload = self.admin(cid, command, arg.strip(), uid)
            elif command == "/help":
                payload = reply(HELP)
            elif not user:
                payload = reply(INTRO, [[{"text": "✅ 동의하고 시작하기", "callback_data": "consent"}]])
            elif command == "/start":
                _clear_input_modes(user)
                user.followups["onboarding"] = {"step": "boards", "done": False}
                payload = self._onboarding_boards(user, notice="현재 설정을 불러왔습니다. 단계별로 다시 설정해 보세요.")
            else:
                payload = await self.subscriber(user, command, arg.strip(), text, data, message)
            if user:
                if user.status == "blocked":
                    user.status = "paused"
                self.db.save(user)
                if payload:
                    self.db.enqueue(cid, f"update:{uid}", "reply", payload)
                payload = {}
            if payload or callback:
                return Response(cid, payload, callback.get("id"))
            return None

    def admin(self, cid: int, command: str, arg: str, uid: int) -> dict:
        if cid not in self.admins:
            return reply("운영자 전용 명령입니다.")
        if command == "/admin_stats":
            summary = self.db.admin_summary()
            lines = [
                "📊 운영 현황",
                f"· 구독자: 구독 {summary.get('active', 0)} · 정지 {summary.get('paused', 0)} · "
                f"차단 {summary.get('blocked', 0)} (전체 {summary['total_users']}명)",
                f"· 설정: 프로필 {summary['with_profile']}명 · 키워드 {summary['with_keywords']}명 · "
                f"방해금지 {summary['with_quiet_hours']}명 · 하루 요약 {summary.get('with_digest_mode', 0)}명",
                f"· 발송 대기열: 대기 {summary.get('pending', 0)} · 지연 {summary['delayed']} · "
                f"실패 대기 {summary.get('failed', 0)}",
                f"· 최근 24시간: 발송 {summary['sent_24h']}건 · 실행 {summary['runs_24h']}회 "
                f"(차단 {summary['runs_blocked_24h']} · 실패 {summary['runs_failed_24h']} · "
                f"시간초과 {summary['runs_deferred_24h']})",
                f"· 캐시된 공지 분석: {summary['cached_notices']}건",
            ]
            last_run_at = summary.get("last_run_at")
            if isinstance(last_run_at, (int, float)):
                last_dt = datetime.fromtimestamp(last_run_at, KST)
                lines.append(f"· 최근 실행: {last_dt.strftime('%Y-%m-%d %H:%M')} (KST)")
            failed = summary["runs_failed_24h"]
            attempts = failed + summary["runs_sent_24h"]
            rate = f"{failed / attempts:.1%}" if attempts else "기록 없음"
            lines.append(f"· 전송 실패율(24시간, 차단 제외): {rate}")
            crawl = self.db.get("ops:crawl")
            if crawl:
                stamp = datetime.fromtimestamp(crawl["at"], KST)
                lines.append(f"· 크롤링: {crawl['status']} ({stamp:%m-%d %H:%M} KST)")
            else:
                lines.append("· 크롤링: 기록 없음")
            counts = summary["board_subscribers"]
            boards = list(dict.fromkeys([*counts, *self.boards]))
            pages = max(1, math.ceil(len(boards) / 20))
            page = int(arg) if re.fullmatch(r"[0-9]{1,6}", arg) else 1
            page = min(max(page, 1), pages)
            lines.append(f"· 게시판별 활성 구독 ({page}/{pages})")
            for bid in boards[(page - 1) * 20 : page * 20]:
                name = self.boards.get(bid, f"게시판 {bid}")
                lines.append(f"{name} {counts.get(bid, 0)}명")
            if page < pages:
                lines.append(f"다음 페이지 /admin_stats {page + 1}")
            return reply("\n".join(lines))
        if not arg or len(arg.encode("utf-16-le")) // 2 > 3500:
            return reply("/broadcast 안내 문구 (최대 UTF-16 3500단위)")
        ids = self.db.active_ids()
        start = max(time.time(), self.db.get("broadcast_until", 0))
        payload = reply("[운영 공지]\n" + arg)
        for index, recipient in enumerate(ids):
            self.db.enqueue(recipient, f"broadcast:{uid}", "broadcast", payload, due=start + index / 20)
        self.db.put("broadcast_until", start + len(ids) / 20)
        return reply(f"{len(ids)}명에게 발송 예약했습니다.")

    def _board_picker_overview(
        self,
        user: User,
        *,
        mode: Literal["ob", "br"],
        page: int = 0,
        with_back: bool = False,
        notice: str | None = None,
    ) -> dict:
        if len(self.college_groups) <= 1:
            return self._board_picker_group(
                user,
                mode=mode,
                group_idx=0,
                page=page,
                with_back=with_back,
                notice=notice,
            )

        selected_total = len(user.boards & set(self.boards))
        total_pages = max(1, math.ceil(len(self.college_groups) / COLLEGES_PER_PAGE))
        clamped_page = max(0, min(page, total_pages - 1))
        start = clamped_page * COLLEGES_PER_PAGE
        page_groups = self.college_groups[start : start + COLLEGES_PER_PAGE]

        if mode == "ob":
            user.followups["onboarding"] = {"step": "boards", "done": False}
            lines = [
                "1/3단계 · 단과대학·학과별 게시판을 선택하세요.",
                "학교 공통 공지가 기본 선택되어 있으며, 본인 단과대학·학과를 추가할 수 있습니다.",
                f"현재 총 {selected_total}/{len(self.boards)}개 선택됨 (페이지 {clamped_page + 1}/{total_pages})",
            ]
        else:
            lines = [
                "📋 구독 게시판 관리 · 단과대학·분류를 선택하세요.",
                f"현재 총 {selected_total}/{len(self.boards)}개 선택됨 (페이지 {clamped_page + 1}/{total_pages})",
            ]

        selected_names = [name for key, name in self.boards.items() if key in user.boards]
        if selected_names:
            preview = ", ".join(selected_names[:6])
            if len(selected_names) > 6:
                preview += f" 외 {len(selected_names) - 6}개"
            lines.append(f"선택 중: {preview}")
        if notice:
            lines.extend(["", notice])

        buttons: list[dict[str, str]] = []
        for group in page_groups:
            sel = len(user.boards & group.board_ids)
            prefix = "✅ " if sel > 0 else "▫️ "
            buttons.append(
                {
                    "text": f"{prefix}{group.name} ({sel}/{len(group.boards)})",
                    "callback_data": f"{mode}:g:{group.index}:0",
                }
            )
        rows = _chunk_buttons(buttons, 2)

        if total_pages > 1:
            rows.append(
                _pagination_row(
                    clamped_page,
                    total_pages,
                    f"{mode}:gp:{clamped_page - 1}",
                    f"{mode}:gp:{clamped_page + 1}",
                    f"{mode}:noop",
                )
            )

        if mode == "ob":
            rows.append(
                [
                    {"text": "⭐ 기본 추천 선택", "callback_data": "ob:boards:default"},
                    {"text": "전체 해제", "callback_data": "ob:boards:none"},
                ]
            )
            rows.append([{"text": "다음: 키워드·프로필 ➡️", "callback_data": "ob:step:interests"}])
        elif with_back:
            rows.append([{"text": "◀️ 설정으로 돌아가기", "callback_data": "settings:home"}])

        return reply("\n".join(lines), rows)

    def _board_picker_group(
        self,
        user: User,
        *,
        mode: Literal["ob", "br"],
        group_idx: int,
        page: int = 0,
        with_back: bool = False,
        notice: str | None = None,
    ) -> dict:
        if not self.college_groups:
            return board_choices(user, self.boards, with_back=with_back)
        clamped_group = max(0, min(group_idx, len(self.college_groups) - 1))
        group = self.college_groups[clamped_group]
        total_pages = max(1, math.ceil(len(group.boards) / BOARDS_PER_PAGE))
        clamped_page = max(0, min(page, total_pages - 1))
        start = clamped_page * BOARDS_PER_PAGE
        page_boards = group.boards[start : start + BOARDS_PER_PAGE]

        selected_in_group = len(user.boards & group.board_ids)
        selected_total = len(user.boards & set(self.boards))
        if mode == "ob":
            user.followups["onboarding"] = {"step": "boards", "done": False}
            header = f"1/3단계 · {group.name} 게시판 선택"
        else:
            header = f"📋 {group.name} 게시판 선택"

        lines = [
            header,
            f"이 분류 {selected_in_group}/{len(group.boards)}개 · 전체 {selected_total}/{len(self.boards)}개 선택됨",
            "버튼을 눌러 여러 게시판을 켜거나 끌 수 있습니다.",
        ]
        if total_pages > 1:
            lines.append(f"페이지 {clamped_page + 1}/{total_pages}")
        if notice:
            lines.extend(["", notice])

        buttons = [
            {
                "text": ("✅ " if info.id in user.boards else "▫️ ") + info.name,
                "callback_data": f"{mode}:bt:{group.index}:{clamped_page}:{info.id}",
            }
            for info in page_boards
        ]
        rows = _chunk_buttons(buttons, 2)

        if total_pages > 1:
            rows.append(
                _pagination_row(
                    clamped_page,
                    total_pages,
                    f"{mode}:g:{group.index}:{clamped_page - 1}",
                    f"{mode}:g:{group.index}:{clamped_page + 1}",
                    f"{mode}:noop",
                )
            )

        if len(group.boards) > 1:
            rows.append(
                [
                    {"text": "이 분류 전체 선택", "callback_data": f"{mode}:ga:{group.index}:{clamped_page}"},
                    {"text": "이 분류 전체 해제", "callback_data": f"{mode}:gn:{group.index}:{clamped_page}"},
                ]
            )
        elif mode == "ob" and len(self.college_groups) <= 1:
            rows.append(
                [
                    {"text": "전체 선택", "callback_data": "ob:boards:all"},
                    {"text": "전체 해제", "callback_data": "ob:boards:none"},
                ]
            )

        nav_row: list[dict[str, str]] = []
        if len(self.college_groups) > 1:
            overview_page = group.index // COLLEGES_PER_PAGE
            nav_row.append({"text": "◀️ 단과대학 목록", "callback_data": f"{mode}:gp:{overview_page}"})
        if mode == "ob":
            nav_row.append({"text": "다음: 키워드·프로필 ➡️", "callback_data": "ob:step:interests"})
        elif with_back:
            nav_row.append({"text": "◀️ 설정으로 돌아가기", "callback_data": "settings:home"})
        if nav_row:
            rows.append(nav_row)

        return reply("\n".join(lines), rows)

    def _onboarding_boards(self, user: User, *, notice: str | None = None) -> dict:
        return self._board_picker_overview(user, mode="ob", page=0, notice=notice)

    def _boards_menu(self, user: User, *, with_back: bool = False, notice: str | None = None) -> dict:
        return self._board_picker_overview(user, mode="br", page=0, with_back=with_back, notice=notice)

    def _onboarding_interests(self, user: User, *, notice: str | None = None) -> dict:
        user.followups["onboarding"] = {"step": "interests", "done": False}
        kw_text = ", ".join(user.keywords) if user.keywords else "없음"
        profile_text = user.profile.summary or ("등록됨" if user.profile_text else "미등록")
        lines = [
            "2/3단계 · 관심 키워드나 짧은 프로필을 추가하세요. (선택 사항)",
            "추천 키워드를 누르거나 직접 입력하면 맞춤 공지를 더 정확히 골라드립니다.",
            "",
            f"· 현재 키워드: {kw_text}",
            f"· 현재 프로필: {profile_text}",
        ]
        if notice:
            lines.extend(["", notice])
        preset_buttons = [
            {
                "text": ("✅ " if kw in user.keywords else "▫️ ") + kw,
                "callback_data": f"ob:kw:{kw}",
            }
            for kw in PRESET_KEYWORDS
        ]
        rows = _chunk_buttons(preset_buttons, 3)
        rows.append(
            [
                {"text": "🔤 키워드 직접 입력", "callback_data": "ob:input:keywords"},
                {"text": "📝 짧은 프로필 입력", "callback_data": "ob:input:profile"},
            ]
        )
        rows.append(
            [
                {"text": "◀️ 게시판", "callback_data": "ob:step:boards"},
                {"text": "다음: 미리보기 ➡️", "callback_data": "ob:step:preview"},
            ]
        )
        return reply("\n".join(lines), rows)

    def _build_preview_lines(self, user: User, *, limit: int = 5) -> list[str]:
        recent = self.db.recent_notices(user.boards, self.boards, limit=25)
        if not recent:
            return [
                "아직 수집된 최근 공지가 없어 미리보기를 표시할 수 없습니다.",
                "첫 공지 수집이 끝나면 선택한 조건에 맞는 공지가 도착합니다.",
            ]
        evaluated = []
        for article, raw_analysis in recent:
            try:
                assessment = NoticeAssessment.model_validate(raw_analysis)
            except Exception:
                assessment = None
            evaluated.append(personalize(article, assessment, user, self.config))
        matched = [item for item in evaluated if item.delivery != "suppress"]
        matched.sort(key=lambda item: _DELIVERY_PRIORITY.get(item.delivery, 0), reverse=True)
        if not matched:
            lines = [
                f"최근 공지 {len(recent)}건 중 현재 키워드·프로필에 직접 일치한 공지는 없습니다.",
                "필수 학사·등록금 공지는 키워드와 무관하게 계속 알려드립니다.",
                "",
                "선택 게시판의 최근 공지 예시:",
            ]
            for item in evaluated[:3]:
                lines.append(f"· [{item.article.board_name}] {item.article.title}")
            return lines
        lines = [
            f"최근 공지 {len(recent)}건 중 {len(matched)}건이 내 조건과 일치합니다. (상위 {min(limit, len(matched))}건)"
        ]
        for item in matched[:limit]:
            badge = _DELIVERY_BADGES.get(item.delivery, "📌 알림")
            lines.append(f"· {badge} [{item.article.board_name}] {item.article.title}")
        return lines

    def _onboarding_preview(self, user: User) -> dict:
        user.followups["onboarding"] = {"step": "preview", "done": False}
        lines = [
            "3/3단계 · 최근 공지 미리보기 및 확인",
            "",
            *self._build_preview_lines(user, limit=5),
            "",
            "현재 선택한 설정:",
            _format_user_summary(user, self.boards, default_digest_hour=self._default_digest_hour()),
        ]
        rows = [
            [{"text": "✅ 이 설정으로 시작하기", "callback_data": "ob:confirm"}],
            [
                {"text": "◀️ 키워드·프로필", "callback_data": "ob:step:interests"},
                {"text": "◀️ 게시판", "callback_data": "ob:step:boards"},
            ],
        ]
        return reply("\n".join(lines), rows)

    def _settings_home(self, user: User, *, notice: str | None = None) -> dict:
        lines = [
            "⚙️ 구독 설정",
            "",
            _format_user_summary(user, self.boards, default_digest_hour=self._default_digest_hour()),
        ]
        if notice:
            lines.extend(["", notice])
        pause_btn = (
            {"text": "▶️ 알림 재개", "callback_data": "settings:toggle_pause"}
            if user.status == "paused"
            else {"text": "⏸️ 일시정지", "callback_data": "settings:toggle_pause"}
        )
        rows = [
            [
                {"text": "📋 게시판 변경", "callback_data": "settings:boards"},
                {"text": "🏷️ 키워드 관리", "callback_data": "settings:keywords"},
            ],
            [
                {"text": "👤 프로필 수정", "callback_data": "settings:profile"},
                {"text": "📬 알림 방식 · 요약", "callback_data": "settings:digest"},
            ],
            [
                {"text": "🌙 조용한 시간", "callback_data": "settings:mute"},
                {"text": "👀 공지 미리보기", "callback_data": "settings:preview"},
            ],
            [
                pause_btn,
                {"text": "🔄 처음부터 다시 설정", "callback_data": "ob:step:boards"},
            ],
        ]
        return reply("\n".join(lines), rows)

    def _settings_keywords(self, user: User, *, notice: str | None = None) -> dict:
        kw_text = ", ".join(user.keywords) if user.keywords else "없음"
        lines = [
            f"🏷️ 관심 키워드 관리 (최대 {_MAX_KEYWORDS}개, 각 {_MAX_KEYWORD_LEN}자)",
            f"현재 키워드: {kw_text}",
            "추천 키워드를 눌러 켜거나 끄고, 직접 입력할 수도 있습니다.",
        ]
        if notice:
            lines.extend(["", notice])
        preset_buttons = [
            {"text": ("✅ " if kw in user.keywords else "▫️ ") + kw, "callback_data": f"skw:{kw}"}
            for kw in PRESET_KEYWORDS
        ]
        rows = _chunk_buttons(preset_buttons, 3)
        action_row = [{"text": "🔤 키워드 직접 입력", "callback_data": "settings:input:keywords"}]
        if user.keywords:
            action_row.append({"text": "🗑️ 전체 삭제", "callback_data": "settings:kw:clear"})
        rows.append(action_row)
        rows.append([{"text": "◀️ 설정으로 돌아가기", "callback_data": "settings:home"}])
        return reply("\n".join(lines), rows)

    def _default_digest_hour(self) -> int:
        return int(self.config.get("notifications", {}).get("digest_hour_kst", DEFAULT_DIGEST_HOUR_KST))

    def _digest_menu(self, user: User, *, with_back: bool = False, notice: str | None = None) -> dict:
        default_hour = self._default_digest_hour()
        active_hour = effective_digest_hour(user, self.config)
        mode_text = format_delivery_mode(user.delivery_mode, user.digest_hour, default_hour=default_hour)
        lines = [
            "📬 알림 방식 · 하루 요약 설정 (한국 시각 기준)",
            f"현재 설정: {mode_text}",
        ]
        if user.delivery_mode == "digest":
            next_dt = next_digest_datetime(now_kst(), active_hour, user)
            day_label = "오늘" if next_dt.date() == now_kst().date() else "내일"
            lines.append(f"다음 하루 요약 예정: {day_label} {next_dt:%H:%M} (KST)")
        lines.extend(
            [
                "",
                "· 즉시 알림: 중요 공지는 바로 받고, 일반 관심 공지는 정해진 시각에 요약으로 받습니다.",
                "· 하루 요약: 모든 맞춤 공지를 하루 한 번, 선택한 시각에 한꺼번에 묶어 받습니다.",
                "직접 입력 예: /digest 09 · /digest 21:00 · /digest off",
            ]
        )
        if notice:
            lines.extend(["", notice])

        rows: list[list[dict[str, str]]] = [
            [
                {
                    "text": ("✅ " if user.delivery_mode == "immediate" else "▫️ ") + "⚡ 즉시 알림",
                    "callback_data": "digest:mode:immediate",
                },
                {
                    "text": ("✅ " if user.delivery_mode == "digest" else "▫️ ") + "📬 하루 요약",
                    "callback_data": "digest:mode:digest",
                },
            ]
        ]
        hour_buttons = [
            {
                "text": (("✅ " if active_hour == h else "") + f"{h:02d}:00"),
                "callback_data": f"digest:hour:{h}",
            }
            for h in DIGEST_HOUR_PRESETS
        ]
        rows.extend(_chunk_buttons(hour_buttons, 3))
        if with_back:
            rows.append([{"text": "◀️ 설정으로 돌아가기", "callback_data": "settings:home"}])
        return reply("\n".join(lines), rows)

    def _apply_digest(
        self,
        user: User,
        mode: Literal["immediate", "digest"],
        hour: int | None = None,
    ) -> str:
        user.delivery_mode = mode
        if hour is not None:
            user.digest_hour = hour
        active_hour = effective_digest_hour(user, self.config)
        now = now_kst()
        sync_digest_schedule(user, now, active_hour)
        if mode == "immediate":
            return "알림 방식을 '즉시 알림'으로 변경했습니다. 중요 공지는 도착 즉시 알려드립니다."
        next_dt = next_digest_datetime(now, active_hour, user)
        day_label = "오늘" if next_dt.date() == now.date() else "내일"
        return (
            f"알림 방식을 '하루 요약 (매일 {active_hour:02d}:00 KST)'으로 설정했습니다.\n"
            f"다음 요약은 {day_label} {next_dt:%H:%M} (KST)에 묶어 보내드립니다."
        )

    def _mute_menu(self, user: User, *, with_back: bool = False, notice: str | None = None) -> dict:
        quiet_text = format_quiet_hours(user.quiet_start, user.quiet_end)
        lines = [
            "🌙 조용한 시간(방해금지) 설정 (한국 시각 기준)",
            f"현재 설정: {quiet_text}",
            "조용한 시간 동안 도착한 알림은 종료 시각에 한 번에 모아 보내드립니다.",
            "직접 입력 예: /mute 23 07 · /mute 23:00-07:00 · /mute off",
        ]
        if notice:
            lines.extend(["", notice])
        preset_buttons = [
            {
                "text": (("✅ " if (user.quiet_start, user.quiet_end) == (s, e) else "") + f"{s:02d}:00 ~ {e:02d}:00"),
                "callback_data": f"mute:{s}:{e}",
            }
            for s, e in QUIET_PRESETS
        ]
        rows: list[list[dict[str, str]]] = [
            preset_buttons[:2],
            [preset_buttons[2], {"text": "🔔 조용한 시간 해제", "callback_data": "mute:off"}],
        ]
        if with_back:
            rows.append([{"text": "◀️ 설정으로 돌아가기", "callback_data": "settings:home"}])
        return reply("\n".join(lines), rows)

    def _apply_mute(self, user: User, start: int | None, end: int | None) -> str:
        user.quiet_start = start
        user.quiet_end = end
        now = now_kst()
        unmute_at = next_unmuted_timestamp(now, start, end)
        self.db.reschedule_quiet(user.chat_id, now.timestamp(), unmute_at)
        if start is None or end is None:
            return "조용한 시간(방해금지)을 해제했습니다. 알림이 즉시 전달됩니다."
        return (
            f"조용한 시간(방해금지)을 {format_quiet_hours(start, end)}로 설정했습니다.\n"
            "이 시간 동안 도착한 알림은 종료 시각에 한 번에 모아 보내드립니다."
        )

    async def _handle_profile_text(self, user: User, value: str) -> dict:
        onboarding = _is_onboarding(user)
        user.awaiting_profile = True
        if not value or len(value) > 2000:
            return reply(
                "학과·학년·재학/휴학·관심사를 2천 자 이내로 적어주세요.\n"
                "예: 컴퓨터공학부 3학년 재학, 장학금·인턴 관심 (이름과 학번은 제외하세요)"
            )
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
                rows = [[{"text": "건너뛰고 미리보기 ➡️", "callback_data": "ob:step:preview"}]] if onboarding else None
                return reply("프로필 분석에 실패해 이전 설정을 유지했습니다. 다시 입력해 주세요.", rows)
            user.profile_text, user.profile = value, profile
        user.awaiting_profile = False
        if onboarding:
            return self._onboarding_interests(user, notice="✅ 프로필을 저장했습니다.")
        return reply("프로필을 저장했습니다.", [[{"text": "⚙️ 설정 보기", "callback_data": "settings:home"}]])

    def _next_search_sid(self, user: User) -> str:
        seq = int(user.followups.get("search_seq", 0)) + 1
        user.followups["search_seq"] = seq
        return format(seq, "x")

    def _run_search(self, user: User, query: SearchQuery, *, page: int = 0) -> dict:
        user.followups["last_search"] = query.to_dict()
        result = execute_search(self.db, user, query, self.boards, page=page)
        return render_search_response(
            query,
            result,
            has_subscribed_boards=bool(user.boards & set(self.boards)),
        )

    def _handle_search_command(self, user: User, arg: str) -> dict:
        sid = self._next_search_sid(user)
        if not arg:
            return search_help_payload(sid)
        query, error = parse_search_query(arg, self.boards, now_kst(), sid=sid)
        if error is not None:
            return reply(error)
        if query is None:
            return search_help_payload(sid)
        return self._run_search(user, query, page=0)

    def _handle_search_callback(self, user: User, data: str, msg_id: int) -> dict:
        if data == "srch:noop":
            return {}
        parts = data.split(":")
        if len(parts) < 3:
            return reply("만료되었거나 알 수 없는 검색 버튼입니다. /search 로 다시 검색해 주세요.")
        action = parts[1]
        sid = parts[2]
        if action == "q" and len(parts) == 5:
            scope_raw, period_code = parts[3], parts[4]
            resolved = resolve_period_preset(period_code, now_kst())
            if scope_raw not in {"my", "all"} or resolved is None:
                return reply("만료되었거나 알 수 없는 검색 버튼입니다. /search 로 다시 검색해 주세요.")
            code, label, since_ts, until_ts = resolved
            query = SearchQuery(
                sid=sid,
                keywords=[],
                scope="subscribed" if scope_raw == "my" else "all",
                period_code=code,
                period_label=label,
                since_ts=since_ts,
                until_ts=until_ts,
            )
            return {**self._run_search(user, query, page=0), "message_id": msg_id}

        saved = SearchQuery.from_dict(user.followups.get("last_search"))
        if saved is None or saved.sid != sid:
            return reply("만료된 검색 결과입니다. /search 로 다시 검색해 주세요.")

        if action == "p" and len(parts) == 4 and parts[3].isdecimal():
            return {**self._run_search(user, saved, page=int(parts[3])), "message_id": msg_id}
        if action == "f" and len(parts) == 4:
            resolved = resolve_period_preset(parts[3], now_kst())
            if resolved is None:
                return reply("만료되었거나 알 수 없는 검색 버튼입니다. /search 로 다시 검색해 주세요.")
            saved.period_code, saved.period_label, saved.since_ts, saved.until_ts = resolved
            return {**self._run_search(user, saved, page=0), "message_id": msg_id}
        if action == "s" and len(parts) == 4 and parts[3] in {"all", "my"}:
            saved.board_ids = None
            saved.board_label = None
            saved.scope = "subscribed" if parts[3] == "my" else "all"
            return {**self._run_search(user, saved, page=0), "message_id": msg_id}
        return reply("만료되었거나 알 수 없는 검색 버튼입니다. /search 로 다시 검색해 주세요.")

    async def _handle_callback(self, user: User, data: str, message: dict) -> dict:
        msg_id = message["message_id"]
        if data in {"ob:noop", "br:noop", "srch:noop"}:
            return {}
        if data.startswith("srch:"):
            return self._handle_search_callback(user, data, msg_id)
        if data == "consent":
            return self._onboarding_boards(user, notice="환영합니다! 간단한 3단계 설정을 시작합니다.")
        if data.startswith("ob:gp:") or data.startswith("br:gp:"):
            mode: Literal["ob", "br"] = "ob" if data.startswith("ob:") else "br"
            parsed_gp = _parse_int_parts(data.split(":")[2:], 1)
            if parsed_gp is not None:
                return {
                    **self._board_picker_overview(user, mode=mode, page=parsed_gp[0], with_back=(mode == "br")),
                    "message_id": msg_id,
                }
            return reply("만료되었거나 알 수 없는 버튼입니다. /boards 에서 다시 진행해 주세요.")
        if data.startswith("ob:g:") or data.startswith("br:g:"):
            mode = "ob" if data.startswith("ob:") else "br"
            parsed_g = _parse_int_parts(data.split(":")[2:], 2)
            if parsed_g is not None and 0 <= parsed_g[0] < len(self.college_groups):
                return {
                    **self._board_picker_group(
                        user,
                        mode=mode,
                        group_idx=parsed_g[0],
                        page=parsed_g[1],
                        with_back=(mode == "br"),
                    ),
                    "message_id": msg_id,
                }
            return reply("만료되었거나 알 수 없는 버튼입니다. /boards 에서 다시 진행해 주세요.")
        if data.startswith("ob:bt:") or data.startswith("br:bt:"):
            mode = "ob" if data.startswith("ob:") else "br"
            parsed_bt = _parse_int_parts(data.split(":")[2:], 3)
            if parsed_bt is not None and 0 <= parsed_bt[0] < len(self.college_groups):
                gidx, page, bid = parsed_bt
                if bid in self.boards:
                    _toggle_board(user, bid)
                return {
                    **self._board_picker_group(
                        user,
                        mode=mode,
                        group_idx=gidx,
                        page=page,
                        with_back=(mode == "br"),
                    ),
                    "message_id": msg_id,
                }
            return reply("만료되었거나 알 수 없는 버튼입니다. /boards 에서 다시 진행해 주세요.")
        if data.startswith(("ob:ga:", "ob:gn:", "br:ga:", "br:gn:")):
            parts = data.split(":")
            mode = "ob" if parts[0] == "ob" else "br"
            parsed_bulk = _parse_int_parts(parts[2:], 2)
            if parsed_bulk is not None and 0 <= parsed_bulk[0] < len(self.college_groups):
                gidx, page = parsed_bulk
                _set_group_boards(user, self.college_groups[gidx].board_ids, enabled=(parts[1] == "ga"))
                return {
                    **self._board_picker_group(
                        user,
                        mode=mode,
                        group_idx=gidx,
                        page=page,
                        with_back=(mode == "br"),
                    ),
                    "message_id": msg_id,
                }
            return reply("만료되었거나 알 수 없는 버튼입니다. /boards 에서 다시 진행해 주세요.")
        if data.startswith("ob:board:"):
            key = next((k for k in self.boards if data == f"ob:board:{k}"), None)
            if key is not None:
                _toggle_board(user, key)
                if key in self._board_location:
                    gidx, page = self._board_location[key]
                    return {
                        **self._board_picker_group(user, mode="ob", group_idx=gidx, page=page),
                        "message_id": msg_id,
                    }
            return {**self._onboarding_boards(user), "message_id": msg_id}
        if data == "ob:boards:default":
            removed = user.boards - self.default_boards
            user.boards = set(self.default_boards)
            if removed:
                user.followups["pending_digest"] = [
                    m for m in user.followups.get("pending_digest", []) if m["article"]["board_id"] not in removed
                ]
            return {
                **self._onboarding_boards(user, notice="학교 기본 추천 게시판으로 설정했습니다."),
                "message_id": msg_id,
            }
        if data == "ob:boards:all":
            user.boards = set(self.boards)
            return {**self._onboarding_boards(user), "message_id": msg_id}
        if data == "ob:boards:none":
            user.boards.clear()
            user.followups["pending_digest"] = []
            return {**self._onboarding_boards(user), "message_id": msg_id}
        if data == "ob:step:boards":
            _clear_input_modes(user)
            return {**self._onboarding_boards(user), "message_id": msg_id}
        if data == "ob:step:interests":
            _clear_input_modes(user)
            if not (user.boards & set(self.boards)):
                return {
                    **self._onboarding_boards(user, notice="⚠️ 최소 1개 이상의 게시판을 선택해 주세요."),
                    "message_id": msg_id,
                }
            return {**self._onboarding_interests(user), "message_id": msg_id}
        if data.startswith("ob:kw:"):
            word = data[len("ob:kw:") :].strip().casefold()
            if word in PRESET_KEYWORDS:
                if word in user.keywords:
                    user.keywords.remove(word)
                elif len(user.keywords) < _MAX_KEYWORDS:
                    user.keywords.append(word)
            return {**self._onboarding_interests(user), "message_id": msg_id}
        if data == "ob:input:keywords":
            user.awaiting_profile = False
            user.followups["awaiting_keywords"] = "onboarding"
            return reply(
                "추가할 관심 키워드를 쉼표(,)로 구분해 입력해 주세요.\n"
                "예: 장학, 인턴, 현장실습\n"
                "삭제하려면 앞에 -를 붙이세요. (예: -인턴)",
                [[{"text": "◀️ 취소하고 돌아가기", "callback_data": "ob:step:interests"}]],
            )
        if data == "ob:input:profile":
            user.followups.pop("awaiting_keywords", None)
            user.awaiting_profile = True
            return reply(
                "학과·학년·재학/휴학·관심사를 2천 자 이내로 적어주세요.\n"
                "예: 컴퓨터공학부 3학년 재학, 장학금·인턴 관심\n"
                "이름·학번·연락처는 적지 마세요.",
                [[{"text": "◀️ 취소하고 돌아가기", "callback_data": "ob:step:interests"}]],
            )
        if data == "ob:step:preview":
            _clear_input_modes(user)
            if not (user.boards & set(self.boards)):
                return {
                    **self._onboarding_boards(user, notice="⚠️ 최소 1개 이상의 게시판을 선택해 주세요."),
                    "message_id": msg_id,
                }
            return {**self._onboarding_preview(user), "message_id": msg_id}
        if data == "ob:confirm":
            _clear_input_modes(user)
            if not (user.boards & set(self.boards)):
                return {
                    **self._onboarding_boards(user, notice="⚠️ 최소 1개 이상의 게시판을 선택해 주세요."),
                    "message_id": msg_id,
                }
            user.followups["onboarding"] = {"done": True}
            user.status = "active"
            text = (
                "🎉 설정이 완료되었습니다! 이제 맞춤 공지를 알려드릴게요.\n\n"
                + _format_user_summary(user, self.boards, default_digest_hour=self._default_digest_hour())
                + "\n\n언제든 /settings 에서 하루 요약·조용한 시간을 설정하거나 /search 로 공지를 검색할 수 있습니다."
            )
            return {
                **reply(text, [[{"text": "⚙️ 설정 보기", "callback_data": "settings:home"}]]),
                "message_id": msg_id,
            }

        if data == "settings:home":
            _clear_input_modes(user)
            return {**self._settings_home(user), "message_id": msg_id}
        if data == "settings:boards":
            _clear_input_modes(user)
            return {**self._boards_menu(user, with_back=True), "message_id": msg_id}
        if data == "settings:keywords":
            _clear_input_modes(user)
            return {**self._settings_keywords(user), "message_id": msg_id}
        if data.startswith("skw:"):
            word = data[len("skw:") :].strip().casefold()
            if word in PRESET_KEYWORDS:
                if word in user.keywords:
                    user.keywords.remove(word)
                elif len(user.keywords) < _MAX_KEYWORDS:
                    user.keywords.append(word)
            return {**self._settings_keywords(user), "message_id": msg_id}
        if data == "settings:input:keywords":
            user.awaiting_profile = False
            user.followups["awaiting_keywords"] = "settings"
            return reply(
                "추가할 키워드를 쉼표(,)로 구분해 입력해 주세요.\n예: 장학, 인턴, 현장실습 (삭제는 -인턴)",
                [[{"text": "◀️ 설정으로 돌아가기", "callback_data": "settings:keywords"}]],
            )
        if data == "settings:kw:clear":
            user.keywords.clear()
            return {**self._settings_keywords(user, notice="키워드를 모두 삭제했습니다."), "message_id": msg_id}
        if data == "settings:profile":
            user.followups.pop("awaiting_keywords", None)
            user.awaiting_profile = True
            current = user.profile.summary or ("등록됨" if user.profile_text else "미등록")
            return reply(
                f"현재 프로필: {current}\n새 프로필을 2천 자 이내로 입력해 주세요. (이름·학번·연락처 제외)",
                [[{"text": "◀️ 설정으로 돌아가기", "callback_data": "settings:home"}]],
            )
        if data == "settings:mute":
            _clear_input_modes(user)
            return {**self._mute_menu(user, with_back=True), "message_id": msg_id}
        if data == "settings:digest":
            _clear_input_modes(user)
            return {**self._digest_menu(user, with_back=True), "message_id": msg_id}
        if data in {"digest:mode:immediate", "digest:mode:digest"}:
            target_mode: Literal["immediate", "digest"] = (
                "digest" if data.endswith(":digest") else "immediate"
            )
            notice = self._apply_digest(user, target_mode)
            return {**self._digest_menu(user, with_back=True, notice=notice), "message_id": msg_id}
        if data.startswith("digest:hour:"):
            raw_hour = data[len("digest:hour:") :]
            if raw_hour.isdecimal() and 0 <= int(raw_hour) <= 23:
                notice = self._apply_digest(user, "digest", int(raw_hour))
                return {**self._digest_menu(user, with_back=True, notice=notice), "message_id": msg_id}
            return reply("만료되었거나 올바르지 않은 요약 시각 버튼입니다. /digest 로 다시 설정해 주세요.")
        if data == "settings:toggle_pause":
            if user.status == "paused":
                user.status = "active"
                notice = "알림을 재개했습니다."
            else:
                user.status = "paused"
                user.followups["pending_digest"] = []
                notice = "알림을 일시정지했습니다."
            return {**self._settings_home(user, notice=notice), "message_id": msg_id}
        if data == "settings:preview":
            lines = ["👀 최근 공지 미리보기", "", *self._build_preview_lines(user, limit=5)]
            return {
                **reply("\n".join(lines), [[{"text": "◀️ 설정으로 돌아가기", "callback_data": "settings:home"}]]),
                "message_id": msg_id,
            }

        if data.startswith("board:"):
            key = next((k for k in self.boards if data == f"board:{k}"), None)
            if key is not None:
                _toggle_board(user, key)
                if key in self._board_location:
                    gidx, page = self._board_location[key]
                    return {
                        **self._board_picker_group(user, mode="br", group_idx=gidx, page=page, with_back=True),
                        "message_id": msg_id,
                    }
            return {**self._boards_menu(user, with_back=True), "message_id": msg_id}
        if data == "mute:off":
            notice = self._apply_mute(user, None, None)
            return {**self._mute_menu(user, with_back=True, notice=notice), "message_id": msg_id}
        if data.startswith("mute:"):
            parts = data.split(":")
            if len(parts) == 3 and parts[1].isdigit() and parts[2].isdigit():
                start, end = int(parts[1]), int(parts[2])
                if 0 <= start <= 23 and 0 <= end <= 23 and start != end:
                    notice = self._apply_mute(user, start, end)
                    return {**self._mute_menu(user, with_back=True, notice=notice), "message_id": msg_id}
            return reply("만료되었거나 올바르지 않은 방해금지 버튼입니다. /mute 로 다시 설정해 주세요.")
        if data == "help:show":
            return reply(HELP)

        result = apply_button_press(user.followups, data, now_kst())
        if result:
            if result.record.get("done_at"):
                self.db.cancel_reminders(user.chat_id, result.ref)
            return {"message_id": msg_id, "reply_markup": keyboard_for(result.ref, result.record)}
        return reply("만료되었거나 알 수 없는 버튼입니다. /settings 에서 다시 진행해 주세요.")

    async def subscriber(self, user: User, command: str, arg: str, text: str, data: str, message: dict) -> dict:
        if data:
            return await self._handle_callback(user, data, message)
        if command == "/search":
            return self._handle_search_command(user, arg)
        if command == "/settings":
            return self._settings_home(user)
        if command == "/boards":
            return self._boards_menu(user)
        if command == "/digest":
            if not arg:
                return self._digest_menu(user)
            lowered = arg.casefold()
            if lowered in {"off", "immediate", "즉시", "해제", "끄기"}:
                notice = self._apply_digest(user, "immediate")
                return self._digest_menu(user, notice=notice)
            if lowered in {"on", "digest", "요약", "켜기"}:
                notice = self._apply_digest(user, "digest")
                return self._digest_menu(user, notice=notice)
            parsed_hour = parse_digest_hour(arg)
            if parsed_hour is None:
                return self._digest_menu(
                    user,
                    notice="⚠️ 시각 형식을 인식하지 못했습니다. 예: /digest 09, /digest 21:00, /digest off",
                )
            notice = self._apply_digest(user, "digest", parsed_hour)
            return self._digest_menu(user, notice=notice)
        if command == "/mute":
            if not arg:
                return self._mute_menu(user)
            if arg.lower() in {"off", "none", "clear", "해제", "끄기"}:
                notice = self._apply_mute(user, None, None)
                return self._mute_menu(user, notice=notice)
            parsed = parse_quiet_hours(arg)
            if parsed is None:
                return self._mute_menu(
                    user,
                    notice="⚠️ 시간 형식을 인식하지 못했습니다. 예: /mute 23 07, /mute 23:00-07:00, /mute off",
                )
            notice = self._apply_mute(user, parsed[0], parsed[1])
            return self._mute_menu(user, notice=notice)
        if command == "/profile" or (user.awaiting_profile and text and not text.startswith("/")):
            value = arg if command == "/profile" else text
            return await self._handle_profile_text(user, value)
        if user.followups.get("awaiting_keywords") and text and not text.startswith("/"):
            mode = user.followups.pop("awaiting_keywords", None)
            added, removed = _add_keywords(user, text)
            parts: list[str] = []
            if added:
                parts.append("추가: " + ", ".join(added))
            if removed:
                parts.append("삭제: " + ", ".join(removed))
            notice = " · ".join(parts) if parts else "변경된 키워드가 없습니다. (최대 30개, 각 40자)"
            if mode == "onboarding":
                return self._onboarding_interests(user, notice=notice)
            return self._settings_keywords(user, notice=notice)
        if command == "/keywords":
            if not arg:
                return self._settings_keywords(user)
            word = arg[1:].strip().casefold()
            if arg.startswith("+") and 0 < len(word) <= _MAX_KEYWORD_LEN and len(user.keywords) < _MAX_KEYWORDS:
                if word not in user.keywords:
                    user.keywords.append(word)
            elif arg.startswith("-") and word in user.keywords:
                user.keywords.remove(word)
            else:
                _add_keywords(user, arg)
            return reply(
                f"키워드 (최대 {_MAX_KEYWORDS}개, 각 {_MAX_KEYWORD_LEN}자)\n"
                + (", ".join(user.keywords) or "없음")
                + "\n/keywords +장학 · /keywords -장학"
            )
        if command in {"/pause", "/resume"}:
            if command == "/pause":
                user.followups["pending_digest"] = []
            user.status = "paused" if command == "/pause" else "active"
            text = (
                "알림을 일시정지했습니다. /resume 으로 다시 켤 수 있습니다."
                if user.status == "paused"
                else "알림을 재개했습니다."
            )
            return reply(text)
        if command == "/status":
            return reply(
                "📋 현재 구독 상태\n\n"
                + _format_user_summary(user, self.boards, default_digest_hour=self._default_digest_hour())
            )
        if command.startswith("/"):
            return reply(
                f"알 수 없는 명령어입니다: {command}\n"
                "/help 로 사용 가능한 명령어를 확인하거나 아래 설정 버튼을 눌러 주세요.",
                [
                    [
                        {"text": "⚙️ 설정 열기", "callback_data": "settings:home"},
                        {"text": "📖 도움말", "callback_data": "help:show"},
                    ]
                ],
            )
        return reply(
            "명령어나 버튼을 사용해 주세요.\n설정 변경은 /settings, 전체 안내는 /help 에서 확인할 수 있습니다.",
            [
                [
                    {"text": "⚙️ 설정 열기", "callback_data": "settings:home"},
                    {"text": "📖 도움말", "callback_data": "help:show"},
                ]
            ],
        )
