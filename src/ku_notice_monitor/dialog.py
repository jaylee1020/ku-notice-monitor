import json
import re
import sqlite3
import time
from datetime import datetime

from .crawl import catalog
from .search import (
    SearchQuery,
    help_message,
    parse_query,
    render_results,
    resolve_period,
    run_search,
)
from .store import DEFAULT_DIGEST_DAY, DEFAULT_DIGEST_HOUR, KST, next_digest_due

COMMANDS = {
    "start": "처음 설정하기",
    "search": "저장된 공지 검색",
    "exclude": "제외 키워드 관리",
    "digest": "즉시 알림 · 하루/주간 요약 설정",
    "profile": "내 정보 확인과 수정",
    "settings": "수신·요약·방해 금지 설정",
    "preview": "알림 예시 보기",
    "stop": "구독 해지 및 개인 데이터 삭제",
    "help": "사용 방법",
}
STEPS = {
    "major": (
        "학과를 입력해 주세요. 예: 컴퓨터공학부, 컴공 (복수전공은 쉼표로 구분)",
        ["컴퓨터공학부", "경영대학", "미정"],
    ),
    "year": ("몇 학년이세요?", [f"{i}학년" for i in range(1, 7)] + ["해당 없음"]),
    "status": ("현재 학적을 알려 주세요.", ["재학", "휴학", "군휴학", "졸업예정", "졸업", "기타"]),
    "interests": (
        "관심 분야를 쉼표로 나눠 적거나 아래에서 골라 주세요.",
        ["장학", "인턴", "교환학생", "창업", "수강신청"],
    ),
    "bio": ("마지막으로 나에 대해 한 줄만 적어 주세요. 주민번호 등 민감한 정보는 빼 주세요.", ["건너뛰기"]),
}
STEP_KEYS = tuple(STEPS)
MAX_EXCLUDES = 20
MAX_EXCLUDE_LEN = 30

_MAJOR_ALIASES: dict[str, str] = {
    "컴공": "컴퓨터공학부",
    "컴퓨터": "컴퓨터공학부",
    "컴퓨터공학": "컴퓨터공학부",
    "컴퓨터공학과": "컴퓨터공학부",
    "전전": "전기전자공학부",
    "전기전자": "전기전자공학부",
    "전기전자공학": "전기전자공학부",
    "전기전자공학과": "전기전자공학부",
    "전자공학과": "전기전자공학부",
    "기공": "기계항공공학부",
    "기계": "기계항공공학부",
    "기계항공": "기계항공공학부",
    "기계공학부": "기계항공공학부",
    "기계공학과": "기계항공공학부",
    "항공": "기계항공공학부",
    "산공": "산업공학과",
    "산업공학": "산업공학과",
    "화공": "화학공학부",
    "화학공학": "화학공학부",
    "화학공학과": "화학공학부",
    "사환공": "사회환경공학부",
    "사회환경": "사회환경공학부",
    "사회환경공학": "사회환경공학부",
    "생공": "생물공학과",
    "생물공학": "생물공학과",
    "경영": "경영대학",
    "경영학과": "경영대학",
    "경영학부": "경영대학",
    "경제": "경제학과",
    "행정": "행정학과",
    "정외": "정치외교학과",
    "정치외교": "정치외교학과",
    "국무": "국제무역학과",
    "국제무역": "국제무역학과",
    "응통": "응용통계학과",
    "응용통계": "응용통계학과",
    "국문": "국어국문학과",
    "국어국문": "국어국문학과",
    "영문": "영어영문학과",
    "영어영문": "영어영문학과",
    "미컴": "미디어커뮤니케이션학과",
    "미디어": "미디어커뮤니케이션학과",
    "미디어커뮤니케이션": "미디어커뮤니케이션학과",
    "수학": "수학과",
    "화학": "화학과",
    "물리": "물리학과",
    "건축": "건축학부",
    "건축학과": "건축학부",
    "미에공": "미래에너지공학과",
    "미래에너지": "미래에너지공학과",
    "스융공": "스마트ICT융합공학과",
    "스마트ict": "스마트ICT융합공학과",
    "스마트ict융합": "스마트ICT융합공학과",
    "시생공": "시스템생명공학과",
    "시스템생명": "시스템생명공학과",
    "생특": "생명과학특성학과",
    "생명과학특성": "생명과학특성학과",
    "수의": "수의학과",
    "수의예과": "수의학과",
    "커디": "커뮤니케이션디자인학과",
    "커뮤니케이션디자인": "커뮤니케이션디자인학과",
    "산디": "산업디자인학과",
    "산업디자인": "산업디자인학과",
    "교공": "교육공학과",
    "교육공학": "교육공학과",
    "교육": "교육학과",
    "수교": "수학교육과",
    "영교": "영어교육과",
    "일교": "일어교육과",
    "체교": "체육교육과",
    "음교": "음악교육과",
}

_EXTRA_COLLEGES: dict[str, str] = {
    "수학교육과": "사범대학",
    "영어교육과": "사범대학",
    "일어교육과": "사범대학",
    "체육교육과": "사범대학",
    "음악교육과": "사범대학",
    "철학과": "문과대학",
    "사학과": "문과대학",
    "지리학과": "문과대학",
    "부동산학과": "부동산과학원",
}

WEEKDAYS = ("월", "화", "수", "목", "금", "토", "일")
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


def format_delivery(mode: str, hour: int, day: int) -> str:
    h = hour if 0 <= hour <= 23 else DEFAULT_DIGEST_HOUR
    d = day if 0 <= day <= 6 else DEFAULT_DIGEST_DAY
    if mode == "daily":
        return f"하루 요약 (매일 {h:02d}시)"
    if mode == "weekly":
        return f"주간 요약 (매주 {WEEKDAYS[d]}요일 {h:02d}시)"
    return "즉시 알림"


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
    lines.append("직접 설정 예: /digest off · /digest 21 · /digest weekly 월 9")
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
    due = 0.0 if mode == "immediate" else next_digest_due(time.time(), mode, hour, day)
    db.execute("update mail set due=? where chat=? and sent is null and payload is null", (due, uid))


def _load_json_dict(raw: object) -> dict:
    if not isinstance(raw, str) or not raw.strip():
        return {}
    try:
        parsed = json.loads(raw)
        return parsed if isinstance(parsed, dict) else {}
    except ValueError:
        return {}


def _has_profile_info(p: dict) -> bool:
    if any(str(p.get(k) or "").strip() for k in ("major", "year", "status", "bio")):
        return True
    interests = p.get("interests")
    return isinstance(interests, list) and any(str(x).strip() for x in interests)


def _get_excludes(p: dict) -> list[str]:
    raw = p.get("excludes")
    if not isinstance(raw, list):
        return []
    return [str(x).strip() for x in raw if str(x).strip()]


def _normalize_major(raw: str) -> tuple[str, str]:
    tokens = [t.strip() for t in re.split(r"[,，/]", raw) if t.strip()]
    if not tokens:
        return "", ""
    normalized: list[str] = []
    seen: set[str] = set()
    for tok in tokens:
        key = re.sub(r"\s+", "", tok).casefold()
        canon = _MAJOR_ALIASES.get(key, tok)
        ckey = canon.casefold()
        if ckey not in seen:
            seen.add(ckey)
            normalized.append(canon)

    boards = [b for b in catalog() if b.get("college") and b["college"] != "대학 공통"]
    college = ""
    for major in normalized:
        mkey = major.casefold()
        for b in boards:
            name = str(b.get("name") or "").strip().casefold()
            dept = str(b.get("department") or "").strip().casefold()
            if mkey == name or (dept and mkey == dept):
                college = str(b["college"])
                break
        if college:
            break
        if major in _EXTRA_COLLEGES:
            college = _EXTRA_COLLEGES[major]
            break
    return ", ".join(normalized), college


def _format_step_value(p: dict, field: str) -> str:
    if field == "interests":
        items = [str(x).strip() for x in (p.get("interests") or []) if str(x).strip()]
        return ", ".join(items) if items else "없음"
    val = str(p.get(field) or "").strip()
    return val if val else "없음"


def _step_reply(draft: dict, existing: dict, notice: str | None = None, msg_id: int | None = None) -> dict:
    idx = len(draft)
    field = STEP_KEYS[idx]
    prompt, choices = STEPS[field]
    editing = _has_profile_info(existing)
    lines = [f"[{idx + 1}/{len(STEP_KEYS)}] {prompt}"]
    if editing:
        lines.append(f"현재 저장된 값: {_format_step_value(existing, field)}")
    if notice:
        lines.extend(["", notice])

    buttons = [{"text": label, "callback_data": f"{field}:{label}"} for label in choices]
    rows = [buttons[i : i + 2] for i in range(0, len(buttons), 2)]
    nav: list[dict[str, str]] = []
    if editing:
        nav.append({"text": "유지", "callback_data": "step:keep"})
    if idx > 0:
        nav.append({"text": "◀ 이전", "callback_data": "step:back"})
    nav.append({"text": "취소", "callback_data": "step:cancel"})
    rows.append(nav)
    res: dict = {"text": "\n".join(lines), "reply_markup": {"inline_keyboard": rows}}
    if msg_id is not None:
        res["message_id"] = msg_id
    return res


def _format_delivery_status(user: sqlite3.Row) -> str:
    state = "수신 중" if user["state"] == "active" else "일시정지"
    delivery = format_delivery(str(user["mode"] or "immediate"), int(user["digest_hour"]), int(user["digest_day"]))
    start, end = user["start"], user["end"]
    quiet = "꺼짐" if start is None or end is None else f"{start}시~{end}시"
    return f"{state} · {delivery} · 방해 금지 {quiet}"


def _format_profile_summary(p: dict, user: sqlite3.Row) -> str:
    lines = ["👤 내 프로필"]
    major = str(p.get("major") or "").strip()
    college = str(p.get("college") or "").strip()
    year = str(p.get("year") or "").strip()
    status = str(p.get("status") or "").strip()
    interests = [str(x).strip() for x in (p.get("interests") or []) if str(x).strip()]
    excludes = _get_excludes(p)
    bio = str(p.get("bio") or "").strip()

    if _has_profile_info(p):
        if major:
            major_label = f"{major} ({college})" if college and college != major else major
            lines.append(f"· 학과/단과대: {major_label}")
        else:
            lines.append("· 학과/단과대: 미설정")
        year_status = " · ".join(x for x in (year, status) if x)
        lines.append(f"· 학년·학적: {year_status or '미설정'}")
        lines.append(f"· 관심 분야: {', '.join(interests) if interests else '미설정'}")
        if excludes:
            lines.append(f"· 제외 키워드: {', '.join(excludes)}")
        if bio:
            lines.append(f"· 한 줄 소개: {bio}")
    elif isinstance(p.get("boards"), list) and p["boards"]:
        lines.append(f"· 구독 게시판 {len(p['boards'])}개 (정보 수정에서 학과와 관심사를 입력해 주세요)")
        if excludes:
            lines.append(f"· 제외 키워드: {', '.join(excludes)}")

    lines.extend(["", f"📬 알림: {_format_delivery_status(user)}"])
    return "\n".join(lines)


def _finish_onboarding(db: sqlite3.Connection, user: sqlite3.Row, draft: dict, existing: dict) -> dict:
    uid = user["chat"]
    major, college = _normalize_major(str(draft.get("major") or ""))
    year = str(draft.get("year") or "").strip()
    status = str(draft.get("status") or "").strip()
    interests = [str(x).strip() for x in (draft.get("interests") or []) if str(x).strip()]
    bio = str(draft.get("bio") or "").strip()
    profile: dict[str, object] = {
        "major": major,
        "college": college,
        "year": year,
        "status": status,
        "interests": interests,
        "bio": bio,
    }
    excludes = _get_excludes(existing)
    if excludes:
        profile["excludes"] = excludes

    db.execute("update people set profile=?, draft=null where chat=?", (json.dumps(profile, ensure_ascii=False), uid))
    if user["state"] == "blocked":
        db.execute("update people set state='active' where chat=?", (uid,))

    summary_lines = ["✅ 저장했어요! 새 공지부터 적용돼요."]
    major_label = f"{major} ({college})" if major and college and college != major else (major or "미설정")
    year_status = " · ".join(x for x in (year, status) if x) or "미설정"
    interests_label = ", ".join(interests) if interests else "미설정"
    summary_lines.append(f"· 학과/단과대: {major_label}")
    summary_lines.append(f"· 학년·학적: {year_status}")
    summary_lines.append(f"· 관심 분야: {interests_label}")
    if excludes:
        summary_lines.append(f"· 제외 키워드: {', '.join(excludes)}")
    return reply(
        "\n".join(summary_lines),
        ("내 정보 보기", "/profile"),
        ("알림 설정", "/settings"),
        ("제외 키워드", "exclude:menu"),
        ("예시 보기", "/preview"),
    )


def _exclude_menu(
    excludes: list[str], has_profile: bool, notice: str | None = None, msg_id: int | None = None
) -> dict:
    lines = ["🚫 제외 키워드 관리"]
    if excludes:
        lines.append(f"등록됨 ({len(excludes)}/{MAX_EXCLUDES}개): {', '.join(excludes)}")
        lines.append("아래 버튼을 누르거나 명령어로 개별 삭제·초기화할 수 있어요.")
    else:
        lines.append("등록된 제외 키워드가 없어요.")
        lines.append("제외할 단어를 등록하면 해당 단어가 들어간 공지는 보내지 않아요.")
    lines.extend(
        [
            "",
            "사용 예:",
            "· /exclude 홍보, 설문 (추가)",
            "· /exclude 삭제 홍보 (삭제)",
            "· /exclude 초기화 (전체 삭제)",
        ]
    )
    if not has_profile:
        lines.append("\n💡 아직 프로필이 없어요. /start 로 내 정보를 등록하면 함께 적용돼요.")
    if notice:
        lines.extend(["", notice])

    del_buttons = [
        {"text": f"× {kw[:18]}", "callback_data": f"exclude:del:{idx}"} for idx, kw in enumerate(excludes)
    ]
    rows = [del_buttons[i : i + 2] for i in range(0, len(del_buttons), 2)]
    ctrl: list[dict[str, str]] = []
    if excludes:
        ctrl.append({"text": "전체 삭제", "callback_data": "exclude:clear"})
    ctrl.append({"text": "◀ 내 정보", "callback_data": "/profile"})
    rows.append(ctrl)
    res: dict = {"text": "\n".join(lines), "reply_markup": {"inline_keyboard": rows}}
    if msg_id is not None:
        res["message_id"] = msg_id
    return res


def _save_excludes(db: sqlite3.Connection, uid: int, profile: dict, excludes: list[str]) -> None:
    updated = dict(profile)
    if excludes:
        updated["excludes"] = excludes
    else:
        updated.pop("excludes", None)
    db.execute("update people set profile=? where chat=?", (json.dumps(updated, ensure_ascii=False), uid))


def _handle_exclude_cmd(db: sqlite3.Connection, user: sqlite3.Row, arg: str) -> dict:
    uid = int(user["chat"])
    profile = _load_json_dict(user["profile"])
    excludes = _get_excludes(profile)
    has_profile = _has_profile_info(profile) or (isinstance(profile.get("boards"), list) and bool(profile["boards"]))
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

    raw_terms = [t.strip() for t in re.split(r"[,，]", cleaned) if t.strip()]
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

    if added:
        _save_excludes(db, uid, profile, new_list)

    notes: list[str] = []
    if added:
        notes.append(f"추가했어요: {', '.join(added)}")
    if skipped_dup:
        notes.append(f"이미 등록된 {skipped_dup}개는 건너뛰었어요.")
    if rejected:
        notes.append(f"사용할 수 없는 {rejected}개(빈 값, '/' 시작, {MAX_EXCLUDE_LEN}자 초과)는 제외했어요.")
    if over_limit:
        notes.append(f"최대 {MAX_EXCLUDES}개까지만 등록할 수 있어 {over_limit}개는 추가하지 못했어요.")
    return _exclude_menu(new_list, has_profile, notice=" ".join(notes) if notes else None)


def _handle_exclude_cb(db: sqlite3.Connection, user: sqlite3.Row, data: str, msg_id: int | None) -> dict:
    uid = int(user["chat"])
    profile = _load_json_dict(user["profile"])
    excludes = _get_excludes(profile)
    has_profile = _has_profile_info(profile) or (isinstance(profile.get("boards"), list) and bool(profile["boards"]))

    if data == "exclude:menu":
        return _exclude_menu(excludes, has_profile, msg_id=msg_id)
    if data == "exclude:clear":
        if not excludes:
            return _exclude_menu(excludes, has_profile, notice="지울 제외 키워드가 없어요.", msg_id=msg_id)
        _save_excludes(db, uid, profile, [])
        return _exclude_menu([], has_profile, notice="제외 키워드를 모두 삭제했어요.", msg_id=msg_id)
    if data.startswith("exclude:del:"):
        idx_str = data[len("exclude:del:") :]
        if idx_str.isdecimal():
            idx = int(idx_str)
            if 0 <= idx < len(excludes):
                removed = excludes.pop(idx)
                _save_excludes(db, uid, profile, excludes)
                return _exclude_menu(excludes, has_profile, notice=f"‘{removed}’을(를) 삭제했어요.", msg_id=msg_id)
        return _exclude_menu(excludes, has_profile, notice="이미 삭제되었거나 만료된 버튼이에요.", msg_id=msg_id)
    return _exclude_menu(excludes, has_profile, notice="알 수 없는 버튼이에요.", msg_id=msg_id)


def _load_search_state(user: sqlite3.Row) -> dict:
    return _load_json_dict(user["search_state"])


def _save_search_state(db: sqlite3.Connection, uid: int, state: dict) -> None:
    db.execute("update people set search_state=? where chat=?", (json.dumps(state, ensure_ascii=False), uid))


def _handle_search_cmd(db: sqlite3.Connection, user: sqlite3.Row, arg: str) -> dict:
    uid = int(user["chat"])
    state = _load_search_state(user)
    seq = int(state.get("seq", 0)) + 1
    sid = format(seq, "x")
    state["seq"] = seq
    if not arg.strip():
        _save_search_state(db, uid, state)
        return help_message(sid)
    today = datetime.now(KST).date()
    query, error = parse_query(arg, catalog(), today, sid)
    if error is not None:
        return reply(error)
    if query is None:
        _save_search_state(db, uid, state)
        return help_message(sid)
    state["last"] = query.to_dict()
    _save_search_state(db, uid, state)
    rows, total, page = run_search(db, query, page=0)
    return render_results(query, rows, total, page)


def _handle_search_cb(db: sqlite3.Connection, user: sqlite3.Row, data: str, msg_id: int | None) -> dict:
    if data == "srch:noop":
        return {}
    uid = int(user["chat"])
    parts = data.split(":")
    if len(parts) < 3:
        return reply("만료되었거나 알 수 없는 검색 버튼이에요. /search 로 다시 검색해 주세요.")
    action, sid = parts[1], parts[2]
    state = _load_search_state(user)
    today = datetime.now(KST).date()

    if action == "q" and len(parts) == 4:
        resolved = resolve_period(parts[3], today)
        if resolved is None:
            return reply("만료되었거나 알 수 없는 검색 버튼이에요. /search 로 다시 검색해 주세요.")
        pcode, plabel, since, until = resolved
        query = SearchQuery(sid=sid, keywords=[], period=pcode, period_label=plabel, since=since, until=until)
        state["last"] = query.to_dict()
        _save_search_state(db, uid, state)
        rows, total, page = run_search(db, query, page=0)
        res = render_results(query, rows, total, page)
        return {**res, "message_id": msg_id} if msg_id is not None else res

    saved = SearchQuery.from_dict(state.get("last"))
    if saved is None or saved.sid != sid:
        return reply("만료된 검색 결과예요. /search 로 다시 검색해 주세요.")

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
    else:
        return reply("만료되었거나 알 수 없는 검색 버튼이에요. /search 로 다시 검색해 주세요.")

    state["last"] = saved.to_dict()
    _save_search_state(db, uid, state)
    rows, total, page = run_search(db, saved, page=target_page)
    res = render_results(saved, rows, total, page)
    return {**res, "message_id": msg_id} if msg_id is not None else res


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


def _handle_digest_cb(db: sqlite3.Connection, user: sqlite3.Row, data: str, msg_id: int | None) -> dict:
    uid = int(user["chat"])
    mode = str(user["mode"] or "immediate")
    hour = int(user["digest_hour"])
    day = int(user["digest_day"])
    notice: str | None = None

    if data == "digest:menu":
        res = _digest_menu(mode, hour, day)
        return {**res, "message_id": msg_id} if msg_id is not None else res

    parts = data.split(":")
    if len(parts) == 3 and parts[1] == "mode" and parts[2] in ("immediate", "daily", "weekly"):
        mode = parts[2]
        _apply_digest(db, uid, mode, hour, day)
        notice = f"알림 방식을 {format_delivery(mode, hour, day)}으로 바꿨어요."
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

    res = _digest_menu(mode, hour, day, notice=notice)
    return {**res, "message_id": msg_id} if msg_id is not None else res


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
    raw_mid = msg.get("message_id")
    msg_id = raw_mid if isinstance(raw_mid, int) and not isinstance(raw_mid, bool) else None
    with db:
        db.execute("insert or ignore into people(chat) values(?)", (uid,))
        user = db.execute("select * from people where chat=?", (uid,)).fetchone()
        return uid, respond(db, user, text, bool(callback), msg_id)


def respond(db: sqlite3.Connection, user: sqlite3.Row, text: str, button: bool, msg_id: int | None = None) -> dict:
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
        return reply("구독을 해지하고 운영 DB에서 개인 데이터를 삭제했어요.")
    if text == "/help":
        return reply(
            "건대봇은 내 학과와 관심사에 맞는 새 공지만 골라 보내드려요.\n"
            "· /start — 처음 설정하기\n"
            "· /profile — 내 정보 확인·수정\n"
            "· /search 키워드 — 저장된 공지 검색 (게시판:·기간: 지원)\n"
            "· /exclude — 제외 키워드 관리 (추가·삭제·초기화)\n"
            "· /digest — 즉시 알림 · 하루/주간 요약 설정\n"
            "· /settings — 일시정지·요약·방해 금지 설정\n"
            "· /preview — 알림 예시 보기\n"
            "· /stop — 구독 해지 및 개인 데이터 삭제",
            ("예시 보기", "/preview"),
            ("알림 설정", "/settings"),
            ("제외 키워드", "exclude:menu"),
            ("내 정보", "/profile"),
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
    if button and text.startswith("srch:"):
        return _handle_search_cb(db, user, text, msg_id)
    if not button and (text == "/search" or text.startswith("/search ")):
        return _handle_search_cmd(db, user, text[len("/search") :].strip())
    if button and text.startswith("exclude:"):
        return _handle_exclude_cb(db, user, text, msg_id)
    if not button and (text == "/exclude" or text.startswith("/exclude ")):
        return _handle_exclude_cmd(db, user, text[len("/exclude") :].strip())
    if button and text.startswith("digest:"):
        return _handle_digest_cb(db, user, text, msg_id)
    if not button and (text == "/digest" or text.startswith("/digest ")):
        return _handle_digest_cmd(db, user, text[len("/digest") :].strip())
    if button and re.fullmatch("(up|down):[0-9]{1,15}", text):
        vote, post = text.split(":")
        changed = db.execute("update mail set vote=? where post=? and chat=? and sent is not null", (vote, post, uid))
        return reply(
            "의견을 기록했어요. 더 나은 알림에 반영할게요!" if changed.rowcount else "예시이거나 만료된 알림이에요."
        )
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
                return reply("시작과 종료 시각을 다르게 입력해 주세요. 예: /settings 23-7")
            save("start", start)
            save("end", end)
        if text in ("night", "off"):
            start, end = (22, 8) if text == "night" else (None, None)
            save("start", start)
            save("end", end)
        quiet = "꺼짐" if start is None or end is None else f"{start}시~{end}시"
        delivery = format_delivery(str(user["mode"] or "immediate"), int(user["digest_hour"]), int(user["digest_day"]))
        return reply(
            f"⚙️ 알림 {'수신 중' if state == 'active' else '일시정지'} · {delivery} · 방해 금지 {quiet} (한국 시간)\n"
            "직접 설정 예: /settings 23-7 · /digest weekly 월 9",
            ("일시정지", "pause") if state == "active" else ("다시 받기", "resume"),
            ("알림 방식·요약", "digest:menu"),
            ("밤 10시~아침 8시", "night"),
            ("방해 금지 끄기", "off"),
            ("제외 키워드", "exclude:menu"),
            ("내 정보", "/profile"),
        )
    if text in ("/start", "/profile"):
        if user["state"] == "blocked" and text == "/start":
            save("state", "active")
            user = db.execute("select * from people where chat=?", (uid,)).fetchone()
        p = _load_json_dict(user["profile"])
        has_legacy_boards = isinstance(p.get("boards"), list) and bool(p["boards"])
        if _has_profile_info(p) or has_legacy_boards:
            save("draft", None)
            return reply(
                _format_profile_summary(p, user),
                ("정보 수정", "edit"),
                ("제외 키워드", "exclude:menu"),
                ("알림 설정", "/settings"),
                ("예시 보기", "/preview"),
            )
        if text == "/profile":
            excludes = _get_excludes(p)
            extra = f"\n제외 키워드: {', '.join(excludes)}" if excludes else ""
            return reply(
                f"아직 내 정보가 등록되지 않았어요.{extra}\n/start 로 학과와 관심사를 등록해 주세요.",
                ("동의하고 시작", "edit"),
                ("제외 키워드", "exclude:menu"),
            )
        return reply(
            "안녕하세요! 학과와 관심사에 맞는 건국대 새 공지만 골라 보내드려요.\n"
            "입력한 정보는 봇 DB에 저장하며, AI 개인화가 켜진 경우 익명 프로필(채팅 ID 제외)만 "
            "Gemini 매칭에 쓸 수 있어요.",
            ("동의하고 시작", "edit"),
            ("예시 보기", "/preview"),
        )
    existing = _load_json_dict(user["profile"])
    draft = _load_json_dict(user["draft"])
    if len(draft) >= len(STEP_KEYS):
        draft = {}
    if button and text == "step:cancel":
        save("draft", None)
        has_legacy_boards = isinstance(existing.get("boards"), list) and bool(existing["boards"])
        if _has_profile_info(existing) or has_legacy_boards:
            return reply(
                "수정을 취소했어요. 기존 정보는 그대로 유지돼요.",
                ("내 정보 보기", "/profile"),
                ("알림 설정", "/settings"),
            )
        return reply(
            "설정을 취소했어요. 언제든 /start 로 다시 시작할 수 있어요.",
            ("다시 시작", "edit"),
            ("예시 보기", "/preview"),
        )
    if button and text == "edit":
        draft = {}
        save("draft", json.dumps(draft, ensure_ascii=False))
        return _step_reply(draft, existing, msg_id=msg_id)
    if button and text == "step:back":
        if not user["draft"]:
            return reply("진행 중인 설정이 없어요. /start 로 시작해 주세요.", ("처음 설정", "edit"))
        if not draft:
            return _step_reply(draft, existing, notice="첫 단계예요.", msg_id=msg_id)
        keep_keys = STEP_KEYS[: len(draft) - 1]
        draft = {k: draft[k] for k in keep_keys if k in draft}
        save("draft", json.dumps(draft, ensure_ascii=False))
        return _step_reply(draft, existing, msg_id=msg_id)
    if button and text == "step:keep":
        if not user["draft"]:
            return reply("진행 중인 설정이 없어요. /start 로 시작해 주세요.", ("처음 설정", "edit"))
        if not _has_profile_info(existing):
            return _step_reply(
                draft,
                existing,
                notice="유지할 기존 값이 없어요. 직접 입력하거나 버튼을 골라 주세요.",
                msg_id=msg_id,
            )
        field = STEP_KEYS[len(draft)]
        if field == "interests":
            draft[field] = [str(x).strip() for x in (existing.get("interests") or []) if str(x).strip()]
        else:
            draft[field] = str(existing.get(field) or "").strip()
        if field == "bio":
            return _finish_onboarding(db, user, draft, existing)
        save("draft", json.dumps(draft, ensure_ascii=False))
        return _step_reply(draft, existing, msg_id=msg_id)
    if user["draft"]:
        field = STEP_KEYS[len(draft)]
        if button:
            if not text.startswith(field + ":"):
                return reply("이전 단계예요. 최근 질문에 답해 주세요.")
            text = text.split(":", 1)[1]
        if text.startswith("/") or len(text) > 180 or (field in ("year", "status") and text not in STEPS[field][1]):
            return reply("180자 안으로 입력하거나 앞의 버튼을 골라 주세요.")
        if field == "interests":
            terms = list(dict.fromkeys(t.strip() for t in re.split("[,，]", text) if t.strip()))
            if not terms:
                return reply("관심 분야를 하나 이상 적어 주세요.")
            draft[field] = terms
        else:
            draft[field] = "" if text in ("해당 없음", "건너뛰기", "미정") else text
        if field == "bio":
            return _finish_onboarding(db, user, draft, existing)
        save("draft", json.dumps(draft, ensure_ascii=False))
        return _step_reply(draft, existing, msg_id=msg_id if button else None)
    return reply("무슨 명령인지 잘 모르겠어요. /start 로 시작하거나 /help 를 확인해 주세요.", ("사용 방법", "/help"))
