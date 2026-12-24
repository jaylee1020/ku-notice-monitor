"""Profile setup and editing. Only a completed form replaces saved preferences."""

import json
import re
import sqlite3
from datetime import datetime

from . import grade, interests, majors
from .brief import quoted
from .crawl import catalog
from .grade import school_year
from .messages import delivery_status, reply, welcome
from .store import KST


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
    topics = p.get("interests")
    return isinstance(topics, list) and any(str(x).strip() for x in topics)


def _get_excludes(p: dict) -> list[str]:
    raw = p.get("excludes")
    if not isinstance(raw, list):
        return []
    return [str(x).strip() for x in raw if str(x).strip()]


_COLLEGE_WORD_RE = re.compile(r"대(?:학)?$")


def _drop_college_words(raw: str) -> str:
    """"경영대학 기술경영학과"의 "경영대학"은 경영학과라는 뜻이 아니다. 같은 단과대의 학과를 따로 적었으면 뺀다."""
    words = re.split(r"([,，/\s]+)", raw)
    named = {c for w in words if not _COLLEGE_WORD_RE.search(w) for m in majors.parse(w) for c in m.colleges}

    def repeated(word: str) -> bool:
        said = {majors.college_named(word), *(c for m in majors.parse(word) for c in m.colleges)}
        return bool(_COLLEGE_WORD_RE.search(word)) and bool(named & said)

    return "".join(w for w in words if not repeated(w))


def _pieces(raw: str) -> list[str]:
    """"컴공, 경영", "컴공+경영", "컴공(복전 경영)"을 학과마다 나눈다. 학과가 없는 괄호는 덧붙인 설명이라 버린다."""
    raw = re.sub(r"[(\[（]([^()\[\]（）]*)[)\]）]", lambda m: f",{m[1]}," if _names_major(m[1]) else " ", raw)
    return [t.strip() for t in re.split(r"[,，/+&]", re.sub(r"[()\[\]（）]", " ", raw)) if t.strip()]


def _normalize_major(raw: str) -> tuple[str, str]:
    names: list[str] = []
    college = ""
    renamed = datetime.now(KST).date() >= majors.RENAME_DAY
    for token in _pieces(_drop_college_words(", ".join(_pieces(raw)))):
        found = majors.parse(token)
        # "첨단융합공학부 재료공학과"는 재료공학과다.
        found = [m for m in found if not any(m.name in other.terms for other in found if other is not m)]
        for major in found:
            names.append((renamed and major.next_name) or major.name)
            college = college or (renamed and major.next_college) or major.college
        if not found and not _SECOND_RE.fullmatch(token):
            names.append(token)
            college = college or (token if token in majors.COLLEGES else "")
    return ", ".join(dict.fromkeys(names)), college


# 대답 전체가 지금 상태를 말할 때만 읽는다. "휴학 안 해요", "내년에 3학년"처럼 다른 말이 섞이면 다시 묻는다.
_NOW = r"(?:저는|저|지금은?|현재는?|이제|올해)?"
_IS = r"(?:이에요|이예요|예요|에요|입니다|이요|요|임|어요|습니다|있어요|있습니다|있음|음)?"
_YEAR_RE = re.compile(rf"{_NOW}([1-6])(?:학년)?(?:재학중|(?:으로|에)?편입(?:생|했)?)?{_IS}")
_NO_YEAR_RE = re.compile(
    rf"{_NOW}(?:(?:일반|특수|전문|교육|행정|산업|부동산|(?:경영|법학|의학)(?:전문)?)?대학원(?:생)?|"
    rf"(?:대학원)?(?:석사|박사|석박사?통합|석박사?)(?:과정)?(?:생|수료(?:생|했)?)?|졸업(?:생|했)?)"
    rf"(?:\d(?:학기|년차)(?:생)?)?(?:재학)?(?:중)?{_IS}"
)
_NEWCOMER_RE = re.compile(rf"{_NOW}(?:신입생|새내기){_IS}")
_STATUSES = {
    status: re.compile(rf"{_NOW}(?:{said}){_IS}")
    for status, said in {
        "재학": r"재학(?:중|생)?|(?:학교에?)?다니고|(?:학교에?)?다니는중",
        "휴학": r"휴학(?:중|생|했)?",
        "군휴학": r"군휴학(?:중|생|했)?|군대에?(?:갔|왔|가있)|군대에?있|군복무중|복무중|군인",
        "졸업예정": r"졸업예정(?:자|생)?|졸업유예(?:중|생|했)?|졸업을?앞두고|졸업을?앞둔학생|수료(?:생|했)?",
        "졸업": r"졸업(?:생|했)?",
        "기타": r"기타",
    }.items()
}


def _majors_in(answer: str) -> set[majors.Major]:
    return set(majors.parse(" ".join(_pieces(answer))))


def _said_year(text: str, major: str = "") -> str:
    """major는 앞에서 고른 학과. "컴공 3학년이에요"처럼 그 학과를 함께 말해도 학년을 읽는다."""
    known = _majors_in(major)
    colleges = {c for m in known for c in m.colleges}
    rest = [
        w for w in text.split()
        if majors.college_named(w) not in colleges and (not (said := set(majors.parse(w))) or said - known)
    ]
    answer = re.sub(r"[\s.!~]", "", "".join(rest))
    if _NEWCOMER_RE.fullmatch(answer):
        return "1학년"
    if _NO_YEAR_RE.fullmatch(answer):
        return NO_YEAR
    found = _YEAR_RE.fullmatch(answer)
    return f"{found[1]}학년" if found else text


def _other_major(text: str, major: str) -> str | None:
    """앞에서 답한 학과(major)를 고치는 말이면 고친 학과. "컴공 3학년"처럼 다른 말이 섞이면 고치지 않는다(None).

    어느 학과를 바꾸려는지 알 수 없으면 빈 글자.
    """
    text, denied = re.subn(r"^(?:아니?|아니요|아뇨)[\s,.]+", "", text)
    words = [w for w in re.split(r"[\s,，/+&()（）\[\]:]+", text) if w]
    second = [bool(_SECOND_RE.fullmatch(w)) for w in words]
    if not words or not all(is_label or majors.parse(w) for w, is_label in zip(words, second, strict=True)):
        return None
    if not _majors_in(text) - _majors_in(major):
        return None
    # "복수전공은 경영이에요", "경영 복전"은 주전공을 바꾸는 말이 아니라 보태는 말이다.
    if not major or not (second[0] or 2 * sum(second) >= len(words)):
        return text
    names = _normalize_major(major)[0].split(", ")
    if denied and len(names) > 1:
        # "아니, 복전은 경제"는 앞에서 적은 복수전공을 고치는 말이다. 어느 쪽이 복수전공이었는지 짐작하지 않는다.
        first, *rest = _pieces(major)
        labelled = any("주전공" in piece for piece in rest) or re.search(r"(?:복수|부|다|이중|2)전공|복전", first)
        if len(names) > 2 or labelled or len(_majors_in(first)) > 1:
            return ""
        major = names[0]
    return f"{major}, {text}"


def _said_status(text: str) -> str:
    said = re.sub(r"[\s.!~]", "", text)
    return next((status for status, pattern in _STATUSES.items() if pattern.fullmatch(said)), text)


_UNDECIDED_RE = re.compile(r"미정|(?:안|못)\s*정|모름|몰라|모르|(?:^|\s)(?:없|아니요|아직\s*$)")
_NO_NAME_RE = re.compile(r"(?:학과|학부|전공|주전공|복수전공|부전공|다전공|전과|문과|이과)[은는이가를도]?")


_SECOND_RE = re.compile(r"(?:(?:복수|부|다)전공|복전)(?:[은는이가을를으로도]{0,2}|이?에요|예요|이?요|입니다)")


def _names_major(text: str) -> bool:
    """목록에 없더라도 "간호학과"처럼 학과 이름으로 보이는 말이 있다."""
    names = [w for w in text.split() if re.search(r"(?:과|학부|전공)[은는이가를도]?$", w)]
    return any(not _NO_NAME_RE.fullmatch(w) for w in names) or bool(majors.parse(text))


def _undecided(answer: str) -> bool:
    """"아직 1학년이라 미정". "간호학과는 미정"처럼 학과 이름이 있으면 목록에서 못 찾았다고 알려야 한다."""
    return bool(_UNDECIDED_RE.search(answer)) and not _names_major(answer)


def _decided(raw: str) -> str:
    """"컴공, 복수전공은 미정"에서 정한 학과만 남긴다."""
    names = [t.strip(" .!?~") for t in _pieces(raw)]
    return ", ".join(t for t in names if t and not _undecided(t) and not _SECOND_RE.fullmatch(t))


def _interest_note(terms: list[str]) -> str:
    """직접 적은 말을 어떻게 알아들었는지 알려 준다. 말없이 넘어가면 엉뚱하게 저장돼도 모른다."""
    if not terms:
        return "관심 분야는 비워 둘게요. 학과 공지와 내 학년에 맞는 학사 공지를 보내드려요."
    note = f"관심 분야: {', '.join(terms)}"
    if literal := [t for t in terms if t not in interests.TOPICS]:
        note += f"\n{quoted(', '.join(literal)[:80], '은', '는')} 그 말이 들어간 공지를 찾아드려요."
    return note


def _major_note(major: str) -> str:
    """학과 게시판을 연결하지 못했다면 알려 준다. 말없이 넘어가면 학과 공지가 오는 줄 안다."""
    names = [m.strip() for m in major.split(",") if m.strip()]
    unknown = [m for m in names if not majors.find(m) and m not in majors.COLLEGES]
    without = [m for m in names if (found := majors.find(m)) and not found.boards]
    if unknown:
        return (
            f"{quoted(', '.join(unknown)[:60], '을', '를')} 학과 목록에서 찾지 못해 학과 게시판과 연결하지 못했어요. "
            "이름이 다르다면 학과를 다시 적어 주세요. 대학 공통 공지는 그대로 받을 수 있어요."
        )
    if without:
        return (
            f"{', '.join(without)} 학과 게시판은 아직 모으지 않아요. "
            "대학 공통 공지 중에서 관심 분야와 학년에 맞는 소식을 보내드려요."
        )
    return ""


def _has_board(major: str) -> bool:
    """학과나 단과대 게시판을 하나라도 모으고 있다."""
    colleges = {b["name"] for b in catalog()} & majors.COLLEGES
    names = [m.strip() for m in major.split(",")]
    found = [m for name in names if (m := majors.find(name))]
    return bool(colleges & set(names)) or any(m.boards or colleges & set(m.colleges) for m in found)


def _why_interests(major: str, boards: object = None) -> str:
    """관심 분야를 비워 두면 보낼 공지가 거의 없는 학생에게 그 까닭을 말한다. boards는 따로 고른 게시판."""
    if boards or _has_board(major):
        return ""
    if not major:
        return "학과를 정하지 않아서 관심 분야로 공지를 찾아요."
    if not all(majors.find(name.strip()) for name in major.split(",")):
        return f"{major} 게시판을 찾지 못해서, 관심 분야가 없으면 보내드릴 공지가 거의 없어요."
    return f"{major} 게시판은 아직 모으지 않아서, 관심 분야가 없으면 보내드릴 공지가 거의 없어요."


def _major_heard(answer: str) -> str:
    """적은 말을 어느 학과로 알아들었는지 바로 보여 준다."""
    major = _normalize_major(answer)[0]
    return _major_note(major) or (f"학과: {major}" if major else "")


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
    topics = [str(x).strip() for x in (p.get("interests") or []) if str(x).strip()]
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
        lines.append(f"· 관심 분야: {', '.join(topics) if topics else '미설정'}")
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
    "year": "몇 학년이세요? 대학원생이나 졸업생은 ‘해당 없음’을 골라 주세요.",
    "status": "현재 학적을 알려 주세요.",
    "interests": "어떤 소식을 받고 싶으세요?\n여러 개를 고른 뒤 완료를 누르세요. 직접 적을 땐 쉼표로 나눠 보내 주세요.",
    "bio": "추가로 알려주고 싶은 게 있나요? (선택)\n예를 들어 ‘내년 교환학생 준비 중’처럼 한 줄로 적어 주세요. "
    "학번이나 연락처는 적지 마세요. 답을 보내거나 건너뛰면 저장돼요.",
}
EVERYTHING = "골라 둔 관심 분야를 확인해 주세요. 받지 않을 것은 눌러서 빼고, 선택 완료를 눌러 주세요."
NO_YEAR = "해당 없음"  # 대학원생이나 졸업생
CHOICES = {
    "year": [f"{i}학년" for i in range(1, 7)] + [NO_YEAR],
    "status": ["재학", "휴학", "군휴학", "졸업예정", "졸업", "기타"],
    "interests": list(interests.TOPICS),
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


def _major_rows(group: str) -> list[list[tuple[str, str]]]:
    if not group:
        return [[("단과대에서 찾기", "college:all")], [("학과 미정", "major:미정")]]
    colleges: dict[str, list[str]] = {}
    for name, college in majors.offered(datetime.now(KST).date()):
        colleges.setdefault(college, []).append(name)
    if group in colleges:
        return _pairs([(name, f"major:{name}") for name in colleges[group]]) + [
            [("학과 미정, 단과대 소식만", f"major:{group}")],
            [("다른 단과대 찾기", "college:all")],
        ]
    buttons = [
        (names[0], f"major:{names[0]}") if len(names) == 1 else (college, f"college:{college}")
        for college, names in sorted(colleges.items())
    ]
    return _pairs(buttons) + [[("학과 미정", "major:미정")]]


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
        if not (existing if single else draft).get("year"):
            lines.append("대학원 공지도 받으려면 ‘대학원, 장학’처럼 적어 주세요.")
        picked = draft.get("_picked", [])
        rows = _pairs([(("✓ " if item in picked else "") + item, f"pick:{item}") for item in CHOICES[field]])
        if picked:
            lines.append(f"선택한 관심 분야: {', '.join(picked)}")
            rows.append([(f"{len(picked)}개 선택 완료", "pick:done"), ("다시 고르기", "pick:reset")])
        else:
            rows.append([("모두 고르기", "pick:all")])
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
    if not single or single == "year":
        profile["year_of"] = draft.get("_year_of") or school_year(datetime.now(KST).date())
        if not single and has_subscription(existing) and grade.told(existing) > profile["year_of"]:
            # 수정을 멈춘 사이 새 학년을 확인했다. 그 답이 더 새것이다.
            profile["year"], profile["year_of"] = existing.get("year") or "", existing["year_of"]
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
    if single == "status" and (asking := grade.question(profile, datetime.now(KST).date(), "✅ 학적 저장 완료\n\n")):
        # 새 학년을 묻는 메시지에서 학적부터 바꿨다. 학년 버튼이 사라지지 않게 다시 묻는다.
        return asking
    label = FIELDS[single] if single else "내 정보"
    note = _major_note(profile.get("major") or "") if single in (None, "major") else ""
    extra: list[tuple[str, str]] = []
    if single == "major" and not profile.get("interests"):
        # 학과만 바꾸면 관심 분야를 묻는 화면을 지나지 않는다.
        if why := _why_interests(profile["major"], profile.get("boards")):
            more = " 다만 관심 분야를 비워 두면 보내드릴 공지가 거의 없어요. 관심 분야를 골라 주세요."
            note = f"{note}{more}" if note else f"{why} 관심 분야를 골라 주세요."
            extra = [("관심 분야 고르기", "field:interests")]
    if single == "interests" and any(t not in interests.TOPICS for t in profile["interests"] or [""]):
        note = _interest_note(profile["interests"])
    if note:
        message += f"\n\n💡 {note}"
    return reply(
        f"✅ {label} 저장 완료\n{message}\n\n{_format_profile_summary(profile, user)}",
        *extra,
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
            known = [str(x) for x in existing.get("interests") or []]
            draft["_picked"] = list(dict.fromkeys(word for x in known for word in interests.read(x)))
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
    field, note = _current(draft), ""
    # 전체 수정을 마치면 기존 게시판 구독은 사라진다.
    boards = existing.get("boards") if "_field" in draft else None
    major = _normalize_major(str(draft.get("major", existing.get("major")) or ""))[0]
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
        if field == "interests" and not existing.get(field) and (why := _why_interests(major)):
            return show(f"{why} 관심 분야를 하나 이상 골라 주세요.")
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
            if item == "all":
                draft["_picked"] = list(dict.fromkeys([*picked, *CHOICES[field]]))
                return show(EVERYTHING)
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
        if field == "year" and not button:
            text = _said_year(text, str((existing if "_field" in draft else draft).get("major") or ""))
            if text not in CHOICES[field] and "_field" not in draft and not re.search(r"\d", text):
                # 바로 앞에서 적은 학과를 고치려는 말인지 본다.
                if group := majors.college(text, datetime.now(KST).date()):
                    draft.pop("major")
                    return show(group=group)
                other = _other_major(text, str(draft.get("major") or ""))
                if other == "":
                    draft.pop("major")
                    return show("주전공과 복수전공을 모두 다시 적어 주세요. 예: 컴공, 복수전공 경영")
                if other:
                    draft["major"] = _decided(other)
                    return show(_major_heard(draft["major"]))
        if field == "status" and not button:
            text = _said_status(text)
        if field in ("year", "status") and text not in CHOICES[field]:
            hint = ""
            if "_field" not in draft and majors.parse(text):
                press = "눌러" if field == "year" else "두 번 눌러"
                hint = f"학과를 고치려면 ‘◀ 이전’을 {press} 주세요."
            return show(f"아래에서 {FIELDS[field]} 항목을 골라 주세요. {hint}".strip())
        if field == "interests":
            if not button and interests.unclear(text):
                return show("빼고 싶은 것이 있다면 버튼으로 골라 주세요. ‘모두 고르기’를 누른 뒤 하나씩 뺄 수 있어요.")
            picked = [] if not button and interests.says_nothing(text) else draft.get("_picked", [])
            terms = picked if button else list(dict.fromkeys([*picked, *interests.read(text)]))
            if not button and interests.says_everything(text):
                draft["_picked"] = terms
                return show(EVERYTHING)
            if not terms and (why := _why_interests(major, boards)) or not (terms or interests.says_nothing(text)):
                return show(f"{why} 관심 분야를 하나 이상 골라 주세요.".strip())
            if len(", ".join(terms)) > 180:
                return show("관심 분야를 모두 합쳐 180자 안으로 적어 주세요.")
            draft[field] = terms
            note = "" if button else _interest_note(terms)
        elif field == "major" and not _decided(text) and _UNDECIDED_RE.search(text):
            draft[field] = ""
        elif field == "bio" and interests.says_nothing(text):
            draft[field] = ""
        elif field == "major" and not _normalize_major(text)[0]:
            return show("학과 이름을 입력하거나 학과 미정을 선택해 주세요.")
        elif (
            field == "major"
            and not button
            and (group := majors.college(text, datetime.now(KST).date()))
        ):
            return show(group=group)
        elif field == "major":
            draft[field] = _decided(text)
        else:
            skip = {"year": NO_YEAR, "bio": "건너뛰기"}
            draft[field] = "" if text == skip.get(field) else text
    draft.pop("_picked", None)
    if field == "year":
        draft["_year_of"] = school_year(datetime.now(KST).date())
    if "_field" in draft or field == "bio":
        return _finish(db, user, draft, existing)
    return show(_major_heard(draft["major"]) if field == "major" else note)
