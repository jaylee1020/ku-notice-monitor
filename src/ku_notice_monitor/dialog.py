import json
import re
import sqlite3
import time
from datetime import datetime

from . import grade, majors, phrases
from .brief import quoted
from .crawl import catalog
from .messages import WEEKDAYS, format_delivery, notification_check, notification_sample, preview, reply, welcome
from .messages import card as card
from .onboarding import (
    _get_excludes,
    _load_json_dict,
    has_subscription,
    profile_menu,
    setup,
)
from .onboarding import _normalize_major as _normalize_major
from .search import (
    SearchQuery,
    at_department,
    find,
    help_message,
    parse_query,
    personal_recent,
    received,
    render_results,
    resolve_period,
    run_search,
)
from .select import has_term
from .store import KST, hurry, next_digest_due

COMMANDS = {
    "start": "처음 시작하거나 이어서 설정하기",
    "help": "사용 방법과 전체 메뉴",
    "search": "저장된 공지 검색",
    "exclude": "제외 키워드 관리",
    "digest": "즉시 알림 · 하루/주간 요약 설정",
    "profile": "내 정보 확인과 수정",
    "settings": "수신·요약·방해 금지 설정",
    "preview": "알림 예시 보기",
    "check": "알림이 안 올 때 확인하기",
    "cancel": "작성 중인 설정 취소",
    "unsubscribe": "알림 중지와 구독 해지 안내",
}
MAX_PLAIN_SEARCH = 60
MAX_EXCLUDES = 20
MAX_EXCLUDE_LEN = 30

DIGEST_HOURS = (8, 12, 18, 21)
_WEEKDAY_MAP = {
    "월": 0,
    "월요일": 0,
    "mon": 0,
    "monday": 0,
    "화": 1,
    "화요일": 1,
    "tue": 1,
    "tuesday": 1,
    "수": 2,
    "수요일": 2,
    "wed": 2,
    "wednesday": 2,
    "목": 3,
    "목요일": 3,
    "thu": 3,
    "thursday": 3,
    "금": 4,
    "금요일": 4,
    "fri": 4,
    "friday": 4,
    "토": 5,
    "토요일": 5,
    "sat": 5,
    "saturday": 5,
    "일": 6,
    "일요일": 6,
    "sun": 6,
    "sunday": 6,
}
_HOUR_RE = re.compile(r"^(\d{1,2})(?::00|시)?$")


def _parse_hour(token: str) -> int | None:
    cleaned = token.strip().casefold()
    if cleaned in ("자정", "midnight"):
        return 0
    m = _HOUR_RE.match(cleaned)
    if not m:
        return None
    val = int(m.group(1))
    if val == 24:
        return 0
    return val if 0 <= val <= 23 else None


def _parse_weekday(token: str) -> int | None:
    return _WEEKDAY_MAP.get(token.strip().casefold())


def _digest_menu(mode: str, hour: int, day: int, notice: str | None = None) -> dict:
    lines = [
        "📬 알림 방식 · 요약 설정 (한국 시간)",
        f"현재: {format_delivery(mode, hour, day)}",
    ]
    if mode in ("daily", "weekly"):
        nxt = datetime.fromtimestamp(next_digest_due(time.time(), mode, hour, day), KST)
        lines.append(f"다음 요약 예정: {nxt:%m/%d} ({WEEKDAYS[nxt.weekday()]}) {nxt:%H:%M}")
        lines.append("요약 날이나 그 전에 마감하거나 신청이 열리는 공지는 바로 보내요.")
    lines.append("새 공지가 있을 때만 보내요. 요약을 고르면 아래에서 시간을 바꿀 수 있어요.")
    if notice:
        lines.extend(["", notice])

    rows: list[list[dict[str, str]]] = [
        [
            {"text": ("✓ " if mode == "immediate" else "") + "즉시 알림", "callback_data": "digest:mode:immediate"},
            {"text": ("✓ " if mode == "daily" else "") + "하루 요약", "callback_data": "digest:mode:daily"},
            {"text": ("✓ " if mode == "weekly" else "") + "주간 요약", "callback_data": "digest:mode:weekly"},
        ]
    ]
    if mode in ("daily", "weekly"):
        rows.append(
            [
                {"text": ("✓ " if hour == h else "") + f"{h:02d}시", "callback_data": f"digest:hour:{h}"}
                for h in DIGEST_HOURS
            ]
        )
    if mode == "weekly":
        rows.append(
            [
                {"text": ("✓ " if day == idx else "") + label, "callback_data": f"digest:day:{idx}"}
                for idx, label in enumerate(WEEKDAYS)
            ]
        )
    rows.append([{"text": "◀ 알림 설정", "callback_data": "/settings"}])
    return {"text": "\n".join(lines), "reply_markup": {"inline_keyboard": rows}}


def _apply_digest(db: sqlite3.Connection, uid: int, mode: str, hour: int, day: int) -> None:
    db.execute("update people set mode=?, digest_hour=?, digest_day=? where chat=?", (mode, hour, day, uid))
    due = next_digest_due(time.time(), mode, hour, day)
    db.execute("update mail set due=? where chat=? and sent is null and payload is null", (due, uid))
    hurry(db, uid)


def _exclude_menu(excludes: list[str], has_profile: bool, notice: str | None = None) -> dict:
    lines = ["🚫 제외 키워드 관리"]
    if excludes:
        lines.append(f"등록됨 ({len(excludes)}/{MAX_EXCLUDES}개): {', '.join(excludes)}")
        lines.append("단어 옆 ×를 누르면 목록에서 지워요.")
    else:
        lines.append("등록된 제외 키워드가 없어요.")
        lines.append("받고 싶지 않은 단어를 추가하면 그 단어가 들어간 공지는 보내지 않아요.")
    if not has_profile:
        lines.append("\n💡 아직 프로필이 없어요. /start 로 내 정보를 등록하면 함께 적용돼요.")
    if notice:
        lines.extend(["", notice])

    del_buttons = [{"text": f"× {kw[:18]}", "callback_data": f"exclude:del:{idx}"} for idx, kw in enumerate(excludes)]
    rows = [del_buttons[i : i + 2] for i in range(0, len(del_buttons), 2)]
    ctrl: list[dict[str, str]] = []
    if excludes:
        ctrl.append({"text": "전체 삭제", "callback_data": "exclude:clear"})
    ctrl.append({"text": "◀ 내 정보", "callback_data": "/profile"})
    rows.append([{"text": "제외할 단어 추가", "callback_data": "input:exclude"}])
    rows.append(ctrl)
    return {"text": "\n".join(lines), "reply_markup": {"inline_keyboard": rows}}


def _save_excludes(db: sqlite3.Connection, uid: int, profile: dict, excludes: list[str]) -> None:
    updated = dict(profile)
    if excludes:
        updated["excludes"] = excludes
    else:
        updated.pop("excludes", None)
    db.execute("update people set profile=? where chat=?", (json.dumps(updated, ensure_ascii=False), uid))


def _drop_excluded_mail(db: sqlite3.Connection, uid: int, terms: list[str]) -> int:
    """A weekly digest can hold notices for days. Apply a new exclusion to those as well."""
    dropped = [
        (uid, row["post"])
        for row in db.execute(
            """select m.post,p.title,p.body,p.board,p.topic from mail m join posts p on p.id=m.post
               where m.chat=? and m.sent is null and m.payload is null and m.bundled is null""",
            (uid,),
        ).fetchall()
        if any(
            has_term(" ".join(str(row[k] or "") for k in ("title", "body", "board", "topic")).casefold(), t)
            for t in terms
        )
    ]
    db.executemany("delete from mail where chat=? and post=?", dropped)
    return len(dropped)


def _handle_exclude_cmd(db: sqlite3.Connection, user: sqlite3.Row, arg: str) -> dict:
    uid = int(user["chat"])
    profile = _load_json_dict(user["profile"])
    excludes = _get_excludes(profile)
    has_profile = has_subscription(profile)
    cleaned = arg.strip()
    if not cleaned:
        return _exclude_menu(excludes, has_profile)

    low = cleaned.casefold()
    if low in ("초기화", "clear", "전체삭제"):
        if not excludes:
            return _exclude_menu(excludes, has_profile, notice="지울 제외 키워드가 없어요.")
        _save_excludes(db, uid, profile, [])
        return _exclude_menu([], has_profile, notice="제외 키워드를 모두 삭제했어요.")

    rem_match = re.match(r"^(?:삭제|remove|del)(?:\s+(.*))?$", cleaned, re.IGNORECASE)
    if rem_match:
        target_raw = (rem_match.group(1) or "").strip()
        if not target_raw:
            return _exclude_menu(excludes, has_profile, notice="삭제할 키워드를 입력해 주세요. 예: /exclude 삭제 홍보")
        targets = {t.strip().casefold() for t in re.split(r"[,，]", target_raw) if t.strip()}
        new_list = [kw for kw in excludes if kw.casefold() not in targets]
        removed = len(excludes) - len(new_list)
        if not removed:
            return _exclude_menu(excludes, has_profile, notice="일치하는 제외 키워드를 찾지 못했어요.")
        _save_excludes(db, uid, profile, new_list)
        return _exclude_menu(new_list, has_profile, notice=f"제외 키워드 {removed}개를 삭제했어요.")

    raw_terms = [t.strip() for t in re.split(r"[,，]", cleaned.removeprefix("+ ")) if t.strip()]
    if not raw_terms:
        return _exclude_menu(excludes, has_profile, notice="추가할 키워드를 입력해 주세요. 예: /exclude 홍보, 설문")

    existing_keys = {kw.casefold() for kw in excludes}
    added: list[str] = []
    skipped_dup = 0
    rejected = 0
    over_limit = 0
    new_list = list(excludes)
    for term in raw_terms:
        if term.startswith("/") or len(term) > MAX_EXCLUDE_LEN:
            rejected += 1
            continue
        tkey = term.casefold()
        if tkey in existing_keys:
            skipped_dup += 1
            continue
        if len(new_list) >= MAX_EXCLUDES:
            over_limit += 1
            continue
        existing_keys.add(tkey)
        new_list.append(term)
        added.append(term)

    notes: list[str] = []
    if added:
        _save_excludes(db, uid, profile, new_list)
        notes.append(f"추가했어요: {', '.join(added)}")
        if dropped := _drop_excluded_mail(db, uid, added):
            notes.append(f"보내려고 모아 둔 알림 {dropped}건도 뺐어요.")
    if skipped_dup:
        notes.append(f"이미 등록된 {skipped_dup}개는 건너뛰었어요.")
    if rejected:
        notes.append(f"사용할 수 없는 {rejected}개(빈 값, '/' 시작, {MAX_EXCLUDE_LEN}자 초과)는 제외했어요.")
    if over_limit:
        notes.append(f"최대 {MAX_EXCLUDES}개까지만 등록할 수 있어 {over_limit}개는 추가하지 못했어요.")
    return _exclude_menu(new_list, has_profile, notice=" ".join(notes) if notes else None)


def _handle_exclude_cb(db: sqlite3.Connection, user: sqlite3.Row, data: str) -> dict:
    uid = int(user["chat"])
    profile = _load_json_dict(user["profile"])
    excludes = _get_excludes(profile)
    has_profile = has_subscription(profile)

    if data == "exclude:stale":
        return _exclude_menu(excludes, has_profile, notice="목록이 바뀌었어요. 지울 단어를 다시 골라 주세요.")
    if data == "exclude:menu":
        return _exclude_menu(excludes, has_profile)
    if data == "exclude:clear":
        if not excludes:
            return _exclude_menu(excludes, has_profile, notice="지울 제외 키워드가 없어요.")
        _save_excludes(db, uid, profile, [])
        return _exclude_menu([], has_profile, notice="제외 키워드를 모두 삭제했어요.")
    if data.startswith("exclude:del:"):
        idx_str = data[len("exclude:del:") :]
        if idx_str.isdecimal():
            idx = int(idx_str)
            if 0 <= idx < len(excludes):
                removed = excludes.pop(idx)
                _save_excludes(db, uid, profile, excludes)
                return _exclude_menu(excludes, has_profile, notice=f"‘{removed}’을(를) 삭제했어요.")
        return _exclude_menu(excludes, has_profile, notice="이미 삭제되었거나 만료된 버튼이에요.")
    return _exclude_menu(excludes, has_profile, notice="알 수 없는 버튼이에요.")


def _load_search_state(user: sqlite3.Row) -> dict:
    return _load_json_dict(user["search_state"])


def _save_search_state(db: sqlite3.Connection, uid: int, state: dict) -> None:
    db.execute("update people set search_state=? where chat=?", (json.dumps(state, ensure_ascii=False), uid))


def _expired_search(why: str) -> dict:
    return reply(f"{why} 다시 검색해 주세요.", ("다시 검색", "input:search"), ("처음 화면", "/start"))


_MY_MAJOR_RE = re.compile(r"^(?:내|우리|저희)\s*(?:학과|학부|전공|과)(?=\s|$)")


def _search(db: sqlite3.Connection, user: sqlite3.Row, arg: str) -> tuple[dict, bool]:
    """The screen, and whether it answers the student: notices, or a period that can be widened."""
    uid = int(user["chat"])
    state = _load_search_state(user)
    seq = int(state.get("seq", 0)) + 1
    sid = format(seq, "x")
    state["seq"] = seq
    major = re.split(r"[,，/]", str(_load_json_dict(user["profile"]).get("major") or ""))[0].strip()
    mine = majors.find(major) if _MY_MAJOR_RE.match(arg) else None
    if mine:
        # "우리 과 공지"의 과는 등록한 학과다.
        arg = _MY_MAJOR_RE.sub(mine.name, arg)
    query, error = parse_query(arg, catalog(), datetime.now(KST).date(), sid)
    if error is not None:
        return reply(error, ("다시 검색", "input:search"), ("처음 화면", "/start")), False
    if query is None:
        _save_search_state(db, uid, state)
        return help_message(sid), False
    if mine:
        there = at_department(query, mine.name, catalog())
        # 학과 게시판에 없으면 학과 이름이 적힌 다른 게시판의 공지라도 찾는다.
        query = there if there and (not there.keywords or run_search(db, there)[1]) else query
    query, rows, total, page, dropped = find(db, query, catalog())
    state["last"] = query.to_dict()
    _save_search_state(db, uid, state)
    return render_results(query, rows, total, page, dropped), total > 0 or query.period != "all" or query.closing >= 0


def _handle_search_cb(db: sqlite3.Connection, user: sqlite3.Row, data: str) -> dict:
    if data == "srch:noop":
        return {}
    uid = int(user["chat"])
    parts = data.split(":")
    if len(parts) < 3:
        return _expired_search("만료되었거나 알 수 없는 검색 버튼이에요.")
    action, sid = parts[1], parts[2]
    state = _load_search_state(user)
    today = datetime.now(KST).date()

    if action == "q" and len(parts) == 4:
        resolved = resolve_period("all" if parts[3] == "due" else parts[3], today)
        if resolved is None:
            return _expired_search("만료되었거나 알 수 없는 검색 버튼이에요.")
        pcode, plabel, since, until = resolved
        query = SearchQuery(sid=sid, keywords=[], period=pcode, period_label=plabel, since=since, until=until)
        query.closing = 7 if parts[3] == "due" else -1
        state["last"] = query.to_dict()
        _save_search_state(db, uid, state)
        rows, total, page = run_search(db, query, page=0)
        return render_results(query, rows, total, page)

    saved = SearchQuery.from_dict(state.get("last"))
    if saved is None or saved.sid != sid:
        return _expired_search("만료된 검색 결과예요.")

    target_page = 0
    if action == "p" and len(parts) == 4 and parts[3].isdecimal():
        target_page = int(parts[3])
    elif action == "f" and len(parts) == 4:
        resolved = resolve_period(parts[3], today)
        if resolved is None:
            return reply("알 수 없는 기간 필터예요. /search 로 다시 검색해 주세요.")
        saved.period, saved.period_label, saved.since, saved.until = resolved
    elif action == "b" and len(parts) == 4 and parts[3] == "all":
        saved.boards = None
        saved.board_label = None
        if saved.department:
            saved.keywords.insert(0, saved.department)
            saved.department = ""
    else:
        return _expired_search("만료되었거나 알 수 없는 검색 버튼이에요.")

    state["last"] = saved.to_dict()
    _save_search_state(db, uid, state)
    rows, total, page = run_search(db, saved, page=target_page)
    return render_results(saved, rows, total, page)


def _handle_digest_cmd(db: sqlite3.Connection, user: sqlite3.Row, arg: str) -> dict:
    uid = int(user["chat"])
    mode = str(user["mode"] or "immediate")
    hour = int(user["digest_hour"])
    day = int(user["digest_day"])
    cleaned = arg.strip()
    if not cleaned:
        return _digest_menu(mode, hour, day)

    tokens = cleaned.split()
    head = tokens[0].casefold()
    if head in ("off", "immediate", "즉시", "끄기", "해제"):
        _apply_digest(db, uid, "immediate", hour, day)
        return _digest_menu("immediate", hour, day, notice="즉시 알림으로 바꿨어요.")

    if head in ("on", "daily", "하루", "매일"):
        new_hour = hour
        if len(tokens) > 2:
            return _digest_menu(mode, hour, day, notice="형식을 확인해 주세요. 예: /digest daily 21")
        if len(tokens) == 2:
            parsed = _parse_hour(tokens[1])
            if parsed is None:
                return _digest_menu(mode, hour, day, notice="시각을 0~23시로 입력해 주세요. 예: /digest daily 9")
            new_hour = parsed
        _apply_digest(db, uid, "daily", new_hour, day)
        return _digest_menu("daily", new_hour, day, notice=f"매일 {new_hour:02d}시 하루 요약으로 바꿨어요.")

    if head in ("weekly", "주간", "매주"):
        new_day, new_hour = day, hour
        if len(tokens) > 3:
            return _digest_menu(mode, hour, day, notice="형식을 확인해 주세요. 예: /digest weekly 월 9")
        for tok in tokens[1:]:
            wd = _parse_weekday(tok)
            if wd is not None:
                new_day = wd
                continue
            hr = _parse_hour(tok)
            if hr is not None:
                new_hour = hr
                continue
            return _digest_menu(mode, hour, day, notice="요일이나 시각을 이해하지 못했어요. 예: /digest weekly 월 9")
        _apply_digest(db, uid, "weekly", new_hour, new_day)
        return _digest_menu(
            "weekly", new_hour, new_day, notice=f"매주 {WEEKDAYS[new_day]}요일 {new_hour:02d}시 주간 요약으로 바꿨어요."
        )

    if len(tokens) == 1:
        parsed = _parse_hour(tokens[0])
        if parsed is not None:
            _apply_digest(db, uid, "daily", parsed, day)
            return _digest_menu("daily", parsed, day, notice=f"매일 {parsed:02d}시 하루 요약으로 바꿨어요.")

    return _digest_menu(
        mode,
        hour,
        day,
        notice="형식을 이해하지 못했어요. 예: /digest off · /digest 21 · /digest weekly 월 9",
    )


def _handle_digest_cb(db: sqlite3.Connection, user: sqlite3.Row, data: str) -> dict:
    uid = int(user["chat"])
    mode = str(user["mode"] or "immediate")
    hour = int(user["digest_hour"])
    day = int(user["digest_day"])
    notice: str | None = None

    if data == "digest:menu":
        return _digest_menu(mode, hour, day)

    parts = data.split(":")
    if len(parts) == 3 and parts[1] == "mode" and parts[2] in ("immediate", "daily", "weekly"):
        mode = parts[2]
        _apply_digest(db, uid, mode, hour, day)
        notice = "알림 방식을 저장했어요."
    elif len(parts) == 3 and parts[1] == "hour" and parts[2].isdecimal() and 0 <= int(parts[2]) <= 23:
        hour = int(parts[2])
        if mode == "immediate":
            mode = "daily"
        _apply_digest(db, uid, mode, hour, day)
        notice = f"요약 시각을 {hour:02d}시로 바꿨어요."
    elif len(parts) == 3 and parts[1] == "day" and parts[2].isdecimal() and 0 <= int(parts[2]) <= 6:
        day = int(parts[2])
        mode = "weekly"
        _apply_digest(db, uid, mode, hour, day)
        notice = f"주간 요약 요일을 {WEEKDAYS[day]}요일로 바꿨어요."
    else:
        return reply("알 수 없는 요약 설정 버튼이에요. /digest 로 다시 설정해 주세요.")

    return _digest_menu(mode, hour, day, notice=notice)


def _route_input(db: sqlite3.Connection, user: sqlite3.Row, text: str, button: bool) -> tuple[sqlite3.Row, str]:
    """A free-text prompt consumes one reply only. Never feed it into an unfinished profile."""
    uid = user["chat"]
    state = _load_search_state(user)
    pending = state.pop("awaiting", None)
    if pending:
        _save_search_state(db, uid, state)
        if text == "/cancel":
            text = "/search" if pending["kind"] == "search" else "/exclude"
        elif not button and not text.startswith("/"):
            if time.time() >= pending["until"]:
                text = "/expired"
            elif text.strip("!. ") == "취소":
                text = "/search" if pending["kind"] == "search" else "/exclude"
            elif pending["kind"] == "search":
                text = "/search " + text
            else:
                # Treat '삭제', '초기화', etc. as literal terms when using the add button.
                text = "/exclude + " + text
    elif not button and not text.startswith("/"):
        writing = bool(user["draft"]) and not _load_json_dict(user["draft"]).get("_paused")
        text = phrases.command(text, writing) or text
    if button and text in ("input:search", "input:exclude"):
        state["awaiting"] = {"kind": text.split(":")[1], "until": time.time() + 600}
        _save_search_state(db, uid, state)
    navigating = text.startswith("/") or (
        button
        and (
            text.startswith(("input:", "digest:", "srch:", "exclude:", "notify:", "stop:", "grade:"))
            or text in ("recent", "personal", "pause", "resume", "night", "off")
        )
    )
    if user["draft"] and navigating and text not in ("/start", "/cancel", "/stop"):
        draft = _load_json_dict(user["draft"])
        draft["_paused"] = True
        db.execute("update people set draft=? where chat=?", (json.dumps(draft, ensure_ascii=False), uid))
    if pending or (user["draft"] and navigating):
        user = db.execute("select * from people where chat=?", (uid,)).fetchone()
    return user, text


def handle(db: sqlite3.Connection, update: dict) -> tuple[int, dict] | None:
    callback = update.get("callback_query") or {}
    msg = callback.get("message") or update.get("message") or {}
    chat = msg.get("chat") or {}
    uid = chat.get("id")
    sender = (callback.get("from") or {}).get("id") if callback else (msg.get("from") or chat).get("id")
    if chat.get("type") != "private" or not isinstance(uid, int) or isinstance(uid, bool) or sender != uid:
        return None
    # Any message proves that the student unblocked the bot. Not everyone presses start again.
    db.execute("update people set state='active' where chat=? and state='blocked'", (uid,))
    raw_text = callback.get("data") if callback else msg.get("text")
    text = str(raw_text or "").strip()
    if not text:
        if callback or not any(key in msg for key in ("sticker", "photo", "document", "voice", "video")):
            return None
        return uid, reply(
            "버튼이나 글자로 대화할 수 있어요. 아래에서 시작해 주세요.",
            ("시작·이어하기", "/start"),
            ("사용 방법", "/help"),
        )
    if not callback:
        text = re.sub(r"^(/[a-z]+)@[A-Za-z0-9_]+(?=$|\s)", r"\1", text)
        if text.startswith("/start "):
            text = "/start"
    raw_mid = msg.get("message_id")
    msg_id = raw_mid if isinstance(raw_mid, int) and not isinstance(raw_mid, bool) else None
    with db:
        db.execute("insert or ignore into people(chat) values(?)", (uid,))
        user = db.execute("select * from people where chat=?", (uid,)).fetchone()
        if callback and text.startswith(("exclude:del:", "exclude:clear")):
            # Telegram can still deliver buttons from an old copy of the menu.
            # An old index may now refer to a different keyword.
            previous = str(msg.get("text") or "").splitlines()
            if len(previous) > 1 and previous[0].startswith("🚫"):
                p = _load_json_dict(user["profile"])
                menu = _exclude_menu(_get_excludes(p), has_subscription(p))
                if previous[1] != menu["text"].splitlines()[1]:
                    text = "exclude:stale"
        user, text = _route_input(db, user, text, bool(callback))
        result = respond(db, user, text, bool(callback))
        send_separately = text.startswith(("up:", "down:")) or text == "notify:test"
        if callback and result and msg_id is not None and not send_separately:
            result["message_id"] = msg_id
        return uid, result


def respond(db: sqlite3.Connection, user: sqlite3.Row, text: str, button: bool) -> dict:
    uid = user["chat"]

    def save(field, value):
        db.execute(f"update people set {field}=? where chat=?", (value, uid))

    if not button and text in ("/pause", "/resume", "/recent", "/personal"):
        text, button = text[1:], True
    if button and text == "stop:ask":
        return reply(
            "정말 해지할까요?\n내 정보, 설정, 받은 알림 기록을 모두 지우고 새 공지를 보내지 않아요. 되돌릴 수 없어요.",
            ("네, 삭제하고 해지", "stop:yes"),
            ("아니요, 계속 받기", "/profile"),
        )
    if (text == "/stop" and not button) or (button and text == "stop:yes"):
        # A migrated DB also holds the original tables. Re-importing after
        # deletion would restore the personal data from the offline snapshot.
        tables = {r[0] for r in db.execute("select name from sqlite_master where type='table'")}
        if "users" in tables:
            if "deliveries" in tables:
                if "outbox" in tables:
                    db.execute(
                        "delete from outbox where delivery_id in (select id from deliveries where chat_id=?)",
                        (uid,),
                    )
                db.execute("delete from deliveries where chat_id=?", (uid,))
            db.execute("delete from users where chat_id=?", (uid,))
        db.execute("create table if not exists legacy_import_closed (closed integer)")
        db.execute("delete from user_quota where chat=?", (uid,))
        db.execute("delete from mail where chat=?", (uid,))
        db.execute("delete from receipts where chat=?", (uid,))
        db.execute("delete from people where chat=?", (uid,))
        return reply(
            "구독을 해지하고 내 정보와 알림 기록을 삭제했어요. 다시 받고 싶으면 언제든 시작을 눌러 주세요.",
            ("다시 시작", "/start"),
        )
    profile = _load_json_dict(user["profile"])
    registered = has_subscription(profile)
    if text == "/start" and not user["draft"]:
        return profile_menu(user, profile) if registered else welcome()
    if text == "/profile":
        if user["draft"] and not registered:
            return reply(
                "아직 설정을 마치지 않았어요. 작성한 내용은 남아 있어요.",
                ("설정 이어하기", "step:resume"),
                ("설정 취소", "step:cancel"),
            )
        return profile_menu(user, profile)
    if text == "/expired":
        return reply(
            "입력 대기 시간이 지났어요. 방금 보낸 내용은 저장하지 않았어요.",
            ("다시 검색", "input:search"),
            ("제외할 단어 추가", "input:exclude"),
            ("처음 화면", "/start"),
        )
    if text == "/check" or (button and text == "notify:test"):
        if button and text == "notify:test" and registered:
            return notification_sample()
        return notification_check(user, registered)
    if text == "/id":
        # 운영자가 OPERATOR_CHAT_ID에 넣을 번호. 학생에게는 필요 없어 도움말에 적지 않는다.
        return reply(f"이 대화의 번호예요.\n\n{uid}", ("처음 화면", "/start"))
    if text == "/unsubscribe":
        return reply(
            "잠시 쉬고 싶다면 일시정지를 누르세요. 내 정보는 그대로 남아요.\n\n"
            "완전히 해지하면 내 정보와 알림 기록을 모두 지우고 되돌릴 수 없어요. 다음 화면에서 한 번 더 확인해요.",
            ("일시정지", "pause"),
            ("구독 해지", "stop:ask"),
            ("돌아가기", "/start"),
        )
    if text == "/help":
        return reply(
            "건대봇 사용 방법\n"
            "버튼을 누르면 이 메시지가 바뀌어요. 채팅창 옆 메뉴에서도 다시 시작할 수 있어요.\n\n"
            "· /start 처음 설정하거나 이어하기\n"
            "· /profile 내 정보 수정 · /cancel 작성 취소\n"
            "· /search 공지 검색 · /preview 알림 예시\n"
            "· /settings 알림 시간 · /digest 모아 받기\n"
            "· /exclude 원치 않는 단어 제외\n"
            "· /unsubscribe 구독 해지 안내",
            ("설정 이어하기" if user["draft"] else ("내 정보" if registered else "처음 시작하기"), "/start"),
            ("최근 공지", "recent"),
            ("공지 검색", "/search"),
            ("알림 예시", "/preview"),
            ("알림 설정", "/settings"),
            ("제외 키워드", "exclude:menu"),
            ("알림이 안 와요", "/check"),
            ("구독 해지 안내", "/unsubscribe"),
        )
    if text == "/preview":
        return preview(user, profile, registered)
    if button and text == "input:search":
        return reply(
            "찾고 싶은 단어를 채팅창에 보내 주세요. 예를 들어 ‘장학금’이나 ‘인턴’처럼요.",
            ("취소", "/search"),
            ("처음 화면", "/start"),
        )
    if button and text == "input:exclude":
        return reply(
            "받고 싶지 않은 단어를 채팅창에 보내 주세요. 여러 개라면 쉼표로 나눠 주세요. 예) 홍보, 설문",
            ("취소", "exclude:menu"),
            ("처음 화면", "/start"),
        )
    if button and re.fullmatch(r"grade:([1-6]|left):20\d\d", text):
        return grade.answer(db, uid, profile, text) if registered else welcome()
    if button and text == "personal":
        return personal_recent(db, profile, catalog(), datetime.now(KST).date()) if registered else welcome()
    if text == "/received" and not button:
        return received(db, uid, datetime.now(KST).date()) if registered else welcome()
    if button and text == "recent":
        return _search(db, user, "기간:7일")[0]
    if button and text.startswith("srch:"):
        return _handle_search_cb(db, user, text)
    if text == "/search" or (not button and text.startswith("/search ")):
        return _search(db, user, text[len("/search") :].strip())[0]
    if button and text.startswith("exclude:"):
        return _handle_exclude_cb(db, user, text)
    if not button and (text == "/exclude" or text.startswith("/exclude ")):
        return _handle_exclude_cmd(db, user, text[len("/exclude") :].strip())
    if button and text.startswith("digest:"):
        return _handle_digest_cb(db, user, text)
    if not button and (text == "/digest" or text.startswith("/digest ")):
        return _handle_digest_cmd(db, user, text[len("/digest") :].strip())
    if button and re.fullmatch("(up|down):[0-9]{1,15}", text):
        vote, post = text.split(":")
        changed = db.execute("update mail set vote=? where post=? and chat=? and sent is not null", (vote, post, uid))
        if not changed.rowcount:
            return reply("예시이거나 만료된 알림이에요.", ("내 정보", "/profile"))
        if vote == "down":
            return reply(
                "의견을 기록했어요. 비슷한 공지를 줄이려면 제외 키워드를 추가해 주세요.",
                ("제외할 단어 추가", "input:exclude"),
                ("내 정보", "/profile"),
            )
        return reply("유용하다는 의견을 기록했어요.")
    custom = re.fullmatch(r"/settings ([01]?\d|2[0-3])[- ]([01]?\d|2[0-3])", text)
    if custom or text == "/settings" or (button and text in ("pause", "resume", "night", "off")):
        state = user["state"]
        start, end = user["start"], user["end"]
        if text in ("pause", "resume"):
            state = "active" if text == "resume" else "paused"
            save("state", state)
        if custom:
            start, end = map(int, custom.groups())
            if start == end:
                return reply(
                    "시작과 종료 시각을 다르게 입력해 주세요. 예: /settings 23-7", ("알림 설정", "/settings")
                )
            save("start", start)
            save("end", end)
        if text in ("night", "off"):
            start, end = (22, 8) if text == "night" else (None, None)
            save("start", start)
            save("end", end)
        quiet = "꺼짐" if start is None or end is None else f"{start}시~{end}시"
        delivery = format_delivery(str(user["mode"] or "immediate"), int(user["digest_hour"]), int(user["digest_day"]))
        hint = "" if registered else "아직 구독 전이에요. 아래는 내 정보 저장 후 적용될 설정이에요.\n"
        if state != "active":
            hint += "쉬는 동안 올라온 공지는 따로 보내지 않아요. 다시 받은 뒤 ‘맞춤 공지 보기’에서 확인해 주세요.\n"
        return reply(
            hint
            + f"⚙️ 알림 {'수신 중' if state == 'active' else '일시정지'} · {delivery} · 방해 금지 {quiet} (한국 시간)\n"
            "방해 금지 시간에 온 알림은 끝난 뒤 보내드려요. 직접 설정하려면 /settings 23-7 처럼 입력하세요.",
            ("일시정지", "pause") if state == "active" else ("다시 받기", "resume"),
            *([("맞춤 공지 보기", "personal")] if registered else []),
            ("알림 방식·요약", "digest:menu"),
            ("밤 10시~아침 8시", "night"),
            ("방해 금지 끄기", "off"),
            ("제외 키워드", "exclude:menu"),
            ("내 정보", "/profile") if registered else ("처음 설정", "/start"),
            ("알림 확인·테스트", "/check"),
            ("사용 방법", "/help"),
        )
    answer = setup(db, user, text, button)
    if answer is not None:
        return answer
    if not registered:
        return welcome("도움이 필요하면 /help 를 눌러 주세요.")
    hello = "아래에서 할 일을 골라 주세요. 전체 메뉴는 /help 에 있어요."
    if not button and not text.startswith("/") and len(text) <= MAX_PLAIN_SEARCH:
        # Students type "국가근로" right into the chat. Treat it as a search.
        screen, useful = _search(db, user, text)
        if useful:
            return screen
        hello = f"{quoted(text, '으로', '로')} 찾은 공지가 없어요. {hello}"
    return reply(
        hello,
        ("공지 검색", "/search"),
        ("내 정보", "/profile"),
        ("알림 설정", "/settings"),
        ("사용 방법", "/help"),
    )
