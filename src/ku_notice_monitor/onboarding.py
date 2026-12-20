"""Profile setup and editing. Only a completed form replaces saved preferences."""

import json
import re
import sqlite3

from .crawl import catalog
from .messages import delivery_status, reply, welcome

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
        if "boards" in p:
            lines.append(f"· 기존 구독 게시판 {len(p['boards'])}개")
        lines.append(f"· 관심 분야: {', '.join(interests) if interests else '미설정'}")
        if excludes:
            lines.append(f"· 제외 키워드: {', '.join(excludes)}")
        if bio:
            lines.append(f"· 한 줄 소개: {bio[:200]}")
    elif isinstance(p.get("boards"), list) and p["boards"]:
        lines.append(f"· 구독 게시판 {len(p['boards'])}개 (정보 수정에서 학과와 관심사를 입력해 주세요)")
        if excludes:
            lines.append(f"· 제외 키워드: {', '.join(excludes)}")

    lines.extend(["", f"📬 알림: {delivery_status(user)}"])
    return "\n".join(lines)


FIELDS = {"major": "학과", "year": "학년", "status": "학적", "interests": "관심 분야", "bio": "한 줄 소개"}
PROMPTS = {
    "major": "어느 학과에 다니세요?\n단과대에서 찾거나 채팅창에 학과를 적어 주세요. 복수전공은 쉼표로 나눠 주세요.",
    "year": "몇 학년이세요?",
    "status": "현재 학적을 알려 주세요.",
    "interests": "어떤 소식을 받고 싶으세요?\n여러 개를 고른 뒤 완료를 누르세요. 직접 적을 땐 쉼표로 나눠 보내 주세요.",
    "bio": "추가로 알려주고 싶은 게 있나요? (선택)\n예를 들어 ‘내년 교환학생 준비 중’처럼 한 줄로 적어 주세요. "
    "학번이나 연락처는 적지 마세요. 답을 보내거나 건너뛰면 저장돼요.",
}
CHOICES = {
    "year": [f"{i}학년" for i in range(1, 7)] + ["해당 없음"],
    "status": ["재학", "휴학", "군휴학", "졸업예정", "졸업", "기타"],
    "interests": ["장학", "인턴", "교환학생", "창업", "수강신청", "취업", "공모전", "봉사"],
}


def has_subscription(p: dict) -> bool:
    return _has_profile_info(p) or (isinstance(p.get("boards"), list) and bool(p["boards"]))


def profile_menu(user: sqlite3.Row, p: dict) -> dict:
    if not has_subscription(p):
        excludes = _get_excludes(p)
        note = "아직 내 정보가 등록되지 않았어요."
        if excludes:
            note += f"\n제외 키워드: {', '.join(excludes)}"
        return welcome(note)
    options = [("한 항목 수정", "field:menu"), ("전체 수정", "edit")]
    if user["draft"]:
        options = [("수정 이어하기", "step:resume"), ("수정 취소", "step:cancel")]
    return reply(
        _format_profile_summary(p, user),
        *options,
        ("제외 키워드", "exclude:menu"),
        ("알림 설정", "/settings"),
        ("알림 예시", "/preview"),
        ("맞춤 공지 보기", "personal"),
    )


def _current(draft: dict) -> str:
    # Pre-existing drafts contain only the answers collected so far.
    return draft.get("_field") or next((f for f in FIELDS if f not in draft), "bio")


def _pairs(buttons: list[tuple[str, str]]) -> list[list[tuple[str, str]]]:
    return [buttons[i : i + 2] for i in range(0, len(buttons), 2)]


def _college_options(boards: list[dict], group: str) -> list[dict]:
    group_boards = [b for b in boards if b["college"] == group]
    dept_boards = [b for b in group_boards if b.get("category") == "department" or b.get("department")]
    return dept_boards or group_boards


def _major_rows(group: str) -> list[list[tuple[str, str]]]:
    boards = [b for b in catalog() if b.get("college") and b["college"] != "대학 공통"]
    if not group:
        return [[("단과대에서 찾기", "college:all")], [("학과 미정", "major:미정")]]
    colleges = sorted({b["college"] for b in boards})
    if group in colleges:
        names = [(b["name"], f"dept:{b['id']}") for b in _college_options(boards, group)]
        return _pairs(names) + [[("다른 단과대 찾기", "college:all")]]
    college_buttons: list[tuple[str, str]] = []
    for name in colleges:
        opts = _college_options(boards, name)
        if len(opts) == 1 and opts[0]["name"] == name:
            college_buttons.append((name, f"dept:{opts[0]['id']}"))
        else:
            college_buttons.append((name, f"college:{name}"))
    return _pairs(college_buttons) + [[("학과 미정", "major:미정")]]


def _question(draft: dict, existing: dict, notice: str = "", group: str = "") -> dict:
    field = _current(draft)
    single = "_field" in draft
    idx = list(FIELDS).index(field)
    heading = f"{FIELDS[field]} 수정" if single else f"[{idx + 1}/{len(FIELDS)}] {FIELDS[field]}"
    lines = [heading, PROMPTS[field]]
    if single and field != "bio":
        lines.append("답변을 마치면 이 항목만 저장돼요.")
    if _has_profile_info(existing):
        lines.append(f"현재 저장된 값: {_format_step_value(existing, field)[:200]}")
    if "boards" in existing and field == "major":
        lines.append("학과를 바꾸거나 전체 수정을 저장하면 기존 게시판 구독이 학과 기준으로 바뀌어요.")
    if field == "major":
        rows = _major_rows(group)
        if group:
            lines[1] = "단과대를 골라 주세요." if group == "all" else f"{group}에서 학과를 골라 주세요."
            lines.append("목록에 없다면 학과 이름을 채팅창에 직접 적어 주세요.")
    elif field == "interests":
        picked = draft.get("_picked", [])
        rows = _pairs([(("✓ " if item in picked else "") + item, f"pick:{item}") for item in CHOICES[field]])
        if picked:
            lines.append(f"선택한 관심 분야: {', '.join(picked)}")
            rows.append([(f"{len(picked)}개 선택 완료", "pick:done"), ("다시 고르기", "pick:reset")])
    elif field == "bio":
        rows = [[("한 줄 소개 지우기" if existing.get("bio") else "건너뛰기", "bio:건너뛰기")]]
    else:
        rows = _pairs([(item, f"{field}:{item}") for item in CHOICES[field]])
    if notice:
        lines.extend(["", notice])
    nav: list[tuple[str, str]] = []
    if not single:
        if _has_profile_info(existing):
            nav.append(("유지", "step:keep"))
        if idx:
            nav.append(("◀ 이전", "step:back"))
    nav.append(("취소", "step:cancel"))
    rows.append(nav)
    return {
        "text": "\n".join(lines),
        "reply_markup": {
            "inline_keyboard": [[{"text": label, "callback_data": data} for label, data in row] for row in rows]
        },
    }


def _finish(db: sqlite3.Connection, user: sqlite3.Row, draft: dict, existing: dict) -> dict:
    single = draft.get("_field")
    if single:
        profile = {**existing, single: draft[single]}
    else:
        profile = {key: draft[key] for key in FIELDS}
        if _get_excludes(existing):
            profile["excludes"] = _get_excludes(existing)
    if not single or single == "major":
        profile["major"], profile["college"] = _normalize_major(profile["major"])
        if not single or profile["major"] != existing.get("major"):
            profile.pop("boards", None)
    db.execute(
        "update people set profile=?,draft=null where chat=?",
        (json.dumps(profile, ensure_ascii=False), user["chat"]),
    )
    if user["state"] == "active":
        message = "조건에 맞는 새 공지가 올라오면 이 채팅방으로 보내드려요."
        action = ("알림 방식 선택", "digest:menu")
    elif user["state"] == "paused":
        message = "현재 알림이 일시정지돼 있어요. 다시 받기를 누르면 새 공지를 보내드려요."
        action = ("다시 받기", "resume")
    else:
        message = "알림을 다시 받으려면 시작 버튼을 눌러 주세요."
        action = ("시작", "/start")
    label = FIELDS[single] if single else "내 정보"
    return reply(
        f"✅ {label} 저장 완료\n{message}\n\n{_format_profile_summary(profile, user)}",
        ("맞춤 공지 보기", "personal"),
        action,
        ("내 정보 수정", "/profile"),
        ("알림 예시", "/preview"),
        ("알림 확인·테스트", "/check"),
        ("사용 방법", "/help"),
    )


def setup(db: sqlite3.Connection, user: sqlite3.Row, text: str, button: bool) -> dict | None:
    """Consume only setup input. Keep unrelated menu commands out of the draft."""
    existing = _load_json_dict(user["profile"])
    draft = _load_json_dict(user["draft"])
    active = bool(user["draft"])
    action = text if button else ""
    uid = user["chat"]

    def show(notice: str = "", group: str = "") -> dict:
        db.execute("update people set draft=? where chat=?", (json.dumps(draft, ensure_ascii=False), uid))
        return _question(draft, existing, notice, group)

    if action == "step:cancel" or text == "/cancel":
        db.execute("update people set draft=null where chat=?", (uid,))
        if has_subscription(existing):
            return reply(
                "수정을 취소했어요. 기존 정보는 그대로 유지돼요.",
                ("내 정보 보기", "/profile"),
                ("알림 설정", "/settings"),
            )
        return welcome("설정을 취소했어요. 작성 중인 답변을 지웠어요.")
    if action == "edit":
        draft.pop("_paused", None)
        return show("작성 중이던 설정을 이어갈게요." if active else "")
    if action.startswith("field:"):
        if not has_subscription(existing):
            return welcome()
        if active:
            return show("작성 중인 설정을 마치거나 취소한 뒤 수정해 주세요.")
        key = action.removeprefix("field:")
        if key not in FIELDS:
            return reply(
                "어떤 정보를 바꿀까요? 선택한 항목만 저장해요.",
                *((label, f"field:{name}") for name, label in FIELDS.items()),
                ("내 정보로", "/profile"),
            )
        draft = {"_field": key}
        if key == "interests":
            draft["_picked"] = existing.get("interests") or []
        return show()
    if not active:
        if action.startswith(("step:", "pick:", "college:", "dept:")) or action.partition(":")[0] in FIELDS:
            return reply("이미 끝난 설정이에요. /start 로 돌아가 주세요.", ("처음 화면", "/start"))
        return None
    if action == "step:resume" or text == "/start":
        draft.pop("_paused", None)
        return show("작성 중이던 설정을 이어갈게요.")
    if draft.pop("_paused", False) and not button:
        return reply(
            "작성 중인 내 정보가 있어요. 방금 보낸 내용은 저장하지 않았어요.",
            ("설정 이어하기", "step:resume"),
            ("설정 취소", "step:cancel"),
        )
    field = _current(draft)
    if action == "step:back" and "_field" not in draft:
        if field == "major":
            return show("첫 단계예요.")
        prev = list(FIELDS)[list(FIELDS).index(field) - 1]
        value = draft.pop(prev)
        draft.pop("_picked", None)
        if prev == "interests":
            draft["_picked"] = value
        return show()
    if action == "step:keep" and "_field" not in draft:
        if not _has_profile_info(existing):
            return show("유지할 기존 값이 없어요. 직접 입력하거나 버튼을 골라 주세요.")
        draft[field] = existing.get(field) or ([] if field == "interests" else "")
    else:
        if action.startswith("college:") and field == "major":
            return show(group=action.removeprefix("college:"))
        if action.startswith("dept:") and field == "major":
            board_id = action.removeprefix("dept:")
            text = next((b["name"] for b in catalog() if str(b["id"]) == board_id and b["college"] != "대학 공통"), "")
            if not text:
                return show("목록이 바뀌었어요. 학과를 다시 골라 주세요.")
        elif action.startswith("pick:") and field == "interests":
            item = action.removeprefix("pick:")
            picked = draft.setdefault("_picked", [])
            if item == "reset":
                draft.pop("_picked", None)
                return show()
            if item in CHOICES[field]:
                if item in picked:
                    picked.remove(item)
                else:
                    picked.append(item)
                return show()
            if item != "done" or not picked:
                return show("관심 분야를 하나 이상 골라 주세요.")
            text = ", ".join(picked)
        elif button:
            if not text.startswith(field + ":"):
                return show("이전 단계의 버튼이에요. 아래에서 다시 골라 주세요.")
            text = text.split(":", 1)[1].strip()
        if not text or text.startswith("/") or len(text) > 180:
            return show("아래 버튼을 누르거나 180자 안으로 적어 주세요.")
        if field == "year" and re.fullmatch("[1-6]", text):
            text += "학년"
        if field == "status":
            text = text.replace(" ", "")
            text = {"재학생": "재학", "휴학생": "휴학", "졸업생": "졸업"}.get(text, text)
        if field in ("year", "status") and text not in CHOICES[field]:
            return show(f"아래에서 {FIELDS[field]} 항목을 골라 주세요.")
        if field == "interests":
            terms = [t.strip() for t in re.split("[,，]", text) if t.strip()]
            terms = list(dict.fromkeys([*draft.get("_picked", []), *terms]))
            if not terms or len(", ".join(terms)) > 180:
                return show("관심 분야를 하나 이상, 모두 합쳐 180자 안으로 적어 주세요.")
            draft[field] = terms
        elif field == "major" and not _normalize_major(text)[0]:
            return show("학과 이름을 입력하거나 학과 미정을 선택해 주세요.")
        else:
            skip = {"major": "미정", "year": "해당 없음", "bio": "건너뛰기"}
            draft[field] = "" if text == skip.get(field) else text
    draft.pop("_picked", None)
    if "_field" in draft or field == "bio":
        return _finish(db, user, draft, existing)
    return show()
