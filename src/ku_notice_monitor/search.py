import math
import re
import sqlite3
from dataclasses import dataclass, replace
from datetime import date, datetime, timedelta

from . import majors
from .brief import clip, quoted
from .deadline import days_left
from .interests import topic
from .messages import reply, time_left
from .select import PARTICLE_RE, Facts, Notice, match
from .store import KST

PAGE_SIZE = 5
MAX_RESULTS = 50
MAX_QUERY_LEN = 180
MAX_KEYWORDS = 6
MAX_TEXT_LEN = 4000

_REL_PERIOD = re.compile(r"^(\d{1,4})(일|d|주|w|개월|달|m)$", re.IGNORECASE)
_DATE_RANGE = re.compile(r"^(\d{4}-\d{2}-\d{2})\s*(?:~|\.\.)\s*(\d{4}-\d{2}-\d{2})$")
_SINGLE_DATE = re.compile(r"^(\d{4}-\d{2}-\d{2})$")

_PRESETS: tuple[tuple[str, str, int | None], ...] = (
    ("7d", "최근 7일", 7),
    ("30d", "최근 30일", 30),
    ("all", "전체 기간", None),
)


# 평소 말로 적은 기간. "이번 주 장학금"은 최근 7일의 장학금 공지다.
_PERIOD_WORDS = {
    "오늘": "오늘",
    "어제": "어제",
    "이번주": "7일",
    "금주": "7일",
    "최근": "30일",
    "요즘": "30일",
    "이번달": "30일",
}
# 며칠 안에 마감하는 공지를 찾는가.
_CLOSING = {"오늘": 0, "내일": 1, "다음주": 14, "담주": 14, "이번달": 30, "다음달": 60}
_CLOSING |= dict.fromkeys("이번주 금주 임박 임박한 마감임박 곧 얼마".split(), 7)
_CLOSING_WORDS = frozenset("안 남은 남은거 되는 하는 인 거 것 까지".split())
# 무엇을 찾는지 알려 주지 않는 말. 남겨 두면 "공지"라는 글자가 없는 공지가 빠진다.
_VAGUE = frozenset(
    "공지 공지사항 소식 글 올라온 새 새로운 최신 뭐 알려줘 알려주세요 보여줘 보여주세요 찾아줘 찾아주세요 "
    "안녕하세요 혹시 저는 제가 좀 궁금해요 궁금합니다 있어 있어요 있나요 있나 있음 "
    "언제 언제야 언제까지 언제까지야 언제까지인가요 언제에요 언제예요 언제인가요".split()
)

# 말끝과 되묻는 말. 공지 본문의 "하고 싶은데 어떻게"와 맞으면 엉뚱한 공지가 나온다.
_FILLER_RE = re.compile(
    r"(?:하고)?싶\w*|어떻게\w*|어떡\w*|하려[면고]\w*|하는(?:법|데\w*|지|거)?|하고|받고|알고|해|해요|해야\w*|해[줘주]\w*|하나요|하면|할|할까\w*|"
    r"되[나는려면죠요]\w*|됐\w*|될까\w*|돼(?:요|나요?|죠|는지)?|받을|받으려면|수|가능(?:한[가지]?|해|할까)\w*|"
    r"언제\w*|어디\w*|뭐\w*|누구\w*|있\w*|올라왔\w*|떴\w*|나왔\w*|찾(?!아가|아오)\w*|봐\w*|보여\w*|알려\w*|주세요|주실\w*|"
    r"궁금\w*|필요[해한하합]\w*|아직|지금|관련해\w*|대해\w*|대한|저|저도|나|나도|내가|게|거|것|걸|"
    r"거예요|거야|이거|그거|이건|자세히|다시|며칠|남[은았]\w*|관심(?:이|은)?있\w*"
)
# 무엇을 묻는지 말하지 않은 말
_UNCLEAR_RE = re.compile(r"이거|그거|이건|어떻게\w*|어떡\w*|하는\w*")
# "신청하려면", "재입학하고". "신청기한", "수강제한"의 "한"은 말끝이 아니다.
_VERB_END_RE = re.compile(
    r"(?<=[가-힣]{2})(?:하고|하려\w*|하는\w*|하기|하면|하나요|할래\w*|할|(?<![기제연권무북])한|해|해요|해서|해야\w*|"
    r"[했됐]\w*|되[나는]\w*|인데|이요)$"
)
# 학생이 부르는 이름과 학교가 공지에 적는 이름
_SAME = {
    "복수전공": "다전공",
    "복전": "다전공",
    "졸업식": "학위수여식",
    "군휴학": "휴학",
    "겨울방학": "동계",
    "여름방학": "하계",
    "계절수업": "계절학기",
    "국장": "국가장학금",
    "알바": "근로",
    "토익": "어학성적",
}


def _named(word: str) -> tuple[str, ...]:
    return (word, _SAME[word]) if word in _SAME else (word,)


# "활동계획서"의 "동계"는 겨울이 아니고 "지하계단"의 "하계"는 여름이 아니다.
_NOT_SEASON = {"동계": "동계획", "하계": "하계단"}


@dataclass
class SearchQuery:
    sid: str
    keywords: list[str]
    boards: list[str] | None = None
    board_label: str | None = None
    period: str = "all"
    period_label: str = "전체 기간"
    since: str | None = None
    until: str | None = None
    closing: int = -1  # 며칠 안에 마감하는 공지만. -1이면 마감일을 보지 않는다.
    department: str = ""  # 게시판 필터로 바꾼 학과 이름

    def to_dict(self) -> dict[str, object]:
        return {
            "sid": self.sid,
            "keywords": list(self.keywords),
            "boards": list(self.boards) if self.boards is not None else None,
            "board_label": self.board_label,
            "period": self.period,
            "period_label": self.period_label,
            "since": self.since,
            "until": self.until,
            "closing": self.closing,
            "department": self.department,
        }

    @classmethod
    def from_dict(cls, raw: object) -> "SearchQuery | None":
        if not isinstance(raw, dict):
            return None
        sid = raw.get("sid")
        kws = raw.get("keywords")
        if not isinstance(sid, str) or not sid or not isinstance(kws, list):
            return None
        raw_boards = raw.get("boards")
        boards = [str(b) for b in raw_boards if isinstance(b, str) and b] if isinstance(raw_boards, list) else None
        return cls(
            sid=sid,
            keywords=[str(k) for k in kws if isinstance(k, str) and k.strip()][: 2 * MAX_KEYWORDS],
            boards=boards,
            board_label=str(raw["board_label"]) if isinstance(raw.get("board_label"), str) else None,
            period=str(raw.get("period") or "all"),
            period_label=str(raw.get("period_label") or "전체 기간"),
            since=str(raw["since"]) if isinstance(raw.get("since"), str) else None,
            until=str(raw["until"]) if isinstance(raw.get("until"), str) else None,
            closing=raw["closing"] if type(raw.get("closing")) is int else -1,
            department=str(raw.get("department") or ""),
        )


def _tokenize(raw: str) -> list[str]:
    tokens: list[str] = []
    pos, n = 0, len(raw)
    while pos < n:
        while pos < n and raw[pos].isspace():
            pos += 1
        if pos >= n:
            break
        ch = raw[pos]
        if ch in ('"', "'"):
            end = raw.find(ch, pos + 1)
            if end != -1 and (end + 1 == n or raw[end + 1].isspace()):
                part = raw[pos + 1 : end].strip()
                if part:
                    tokens.append(part)
                pos = end + 1
                continue
        next_ws = pos
        while next_ws < n and not raw[next_ws].isspace():
            next_ws += 1
        part = raw[pos:next_ws].strip()
        if part:
            tokens.append(part)
        pos = next_ws
    return tokens


def _resolve_board(value: str, catalog_boards: list[dict]) -> tuple[list[str], str] | None:
    cleaned = value.strip()
    if not cleaned:
        return None
    if cleaned.isdecimal():
        bid = int(cleaned)
        for b in catalog_boards:
            if int(b["id"]) == bid:
                return [b["name"]], b["name"]
        return None
    low = cleaned.casefold()
    exact = [b["name"] for b in catalog_boards if b["name"].casefold() == low]
    if exact:
        return [exact[0]], exact[0]
    partial = list(dict.fromkeys(b["name"] for b in catalog_boards if low in b["name"].casefold()))
    if not partial:
        return None
    label = partial[0] if len(partial) == 1 else f"{cleaned} ({len(partial)}개 게시판)"
    return partial, label


def resolve_period(code: str, today: date) -> tuple[str, str, str | None, str | None] | None:
    for pcode, label, days in _PRESETS:
        if code == pcode:
            if days is None:
                return pcode, label, None, None
            return pcode, label, (today - timedelta(days=days - 1)).isoformat(), today.isoformat()
    return None


def _parse_period(value: str, today: date) -> tuple[str, str, str | None, str | None] | None:
    cleaned = value.strip()
    if not cleaned:
        return None
    low = cleaned.casefold()
    if low in ("전체", "all", "무제한"):
        return "all", "전체 기간", None, None
    if low in ("오늘", "today"):
        return "custom", "오늘", today.isoformat(), today.isoformat()
    if low in ("어제", "yesterday"):
        y = (today - timedelta(days=1)).isoformat()
        return "custom", "어제", y, y
    rel = _REL_PERIOD.match(cleaned)
    if rel:
        amount = int(rel.group(1))
        unit = rel.group(2).lower()
        if amount <= 0:
            return None
        if unit in ("일", "d") and amount <= 3650:
            code = f"{amount}d" if amount in (7, 30) else "custom"
            return code, f"최근 {amount}일", (today - timedelta(days=amount - 1)).isoformat(), today.isoformat()
        if unit in ("주", "w") and amount <= 520:
            return "custom", f"최근 {amount}주", (today - timedelta(days=amount * 7 - 1)).isoformat(), today.isoformat()
        if unit in ("개월", "달", "m") and amount <= 120:
            return (
                "custom",
                f"최근 {amount}개월",
                (today - timedelta(days=amount * 30 - 1)).isoformat(),
                today.isoformat(),
            )
        return None
    rng = _DATE_RANGE.match(cleaned)
    if rng:
        try:
            s = date.fromisoformat(rng.group(1))
            e = date.fromisoformat(rng.group(2))
        except ValueError:
            return None
        if s > e:
            return None
        return "custom", f"{s.isoformat()} ~ {e.isoformat()}", s.isoformat(), e.isoformat()
    single = _SINGLE_DATE.match(cleaned)
    if single:
        try:
            s = date.fromisoformat(single.group(1))
        except ValueError:
            return None
        return "custom", f"{s.isoformat()} 이후", s.isoformat(), None
    return None


def _noun(word: str) -> str:
    """"장학금은 언제까지야"처럼 말로 물었다. 조사와 말끝을 떼야 그 말이 든 공지를 다 찾는다."""
    word = word.strip("?!.,~")
    bare = _VERB_END_RE.sub("", word)
    if bare != word:
        return bare
    # "전문가"의 "가"는 조사가 아니다.
    known = re.sub(r"(?:에|이|가|도|의)$", "", word)
    return known if known in _COMMON | _ASKED or topic(known) else re.sub(r"(?<=\w\w)[은는을를]$", "", word)


def _nouns(words: list[str]) -> list[str]:
    """물은 말에서 찾을 말만 남긴다. 기간과 방법을 물어도, 그 글자가 없는 공지가 답일 수 있다."""
    nouns = [_noun(w) for w in words]
    nouns = [re.sub(r"(?<=신청|모집|접수|지원)(?:기간|방법|일정|자격|대상)$", "", w) for w in nouns]
    # "정보 보안 특강"의 "정보"는 물은 것이 아니라 찾을 말이다. 끝에 붙은 것만 뺀다.
    end = next((at for at in range(len(nouns), 0, -1) if nouns[at - 1] not in _ASKED), len(nouns))
    return nouns[:end]


def _spoken(words: list[str]) -> tuple[list[str], str, int]:
    """기간을 뜻하는 말과 알맹이 없는 말을 덜어 낸다. "오늘 마감"은 올라온 날이 아니라 마감일을 묻는 말이다."""
    said: list[str] = []
    for word in words:
        joined = re.fullmatch(r"[주달](?:에|에는|은|는|의|까지\w{0,3})?[?!.,~]*", word)
        if said and said[-1] in ("이번", "다음") and joined:
            said[-1] += word
        else:
            said.append(word)
    bare = [w.strip("?!.,~") for w in said]
    # "이번 주에", "오늘은"
    times = _PERIOD_WORDS.keys() | _CLOSING.keys()
    bare = [when if (when := re.sub(r"(?:에는|에|은|는|의)$", "", w)) in times else w for w in bare]
    until = [re.sub(r"까지(?:인|인거|하는)?$", "", w) for w in bare]
    if any(w.startswith("마감") or (u != w and u in _CLOSING) for w, u in zip(bare, until, strict=True)):
        within = next((_CLOSING[u] for u in until if u in _CLOSING), -1)
        if within >= 0:
            unsaid = _CLOSING.keys() | _VAGUE | _CLOSING_WORDS
            left = [
                w
                for w, b, u in zip(said, bare, until, strict=True)
                if not {b, u} & unsaid and not _FILLER_RE.fullmatch(b)
            ]
            left = [w for w in left if not w.startswith("마감")]
            if any(b in _VAGUE or _FILLER_RE.fullmatch(b) for b in bare):
                left = _nouns(left)
            # 마감이 있는 공지는 다 신청받는 공지다. "신청"이라고 적지 않은 공지도 찾는다.
            return [w for w in left if w not in _COMMON], "", within
    period = next((_PERIOD_WORDS[w] for w in bare if w in _PERIOD_WORDS), "")
    kept = [
        w
        for w, b in zip(said, bare, strict=True)
        if b not in _PERIOD_WORDS and b not in _VAGUE and not _FILLER_RE.fullmatch(b)
    ]
    if len(words) < 2 and not period:
        return words, "", -1
    due = {w for w in kept if re.fullmatch(r"마감일?[이은]?", w.strip("?!.,~"))}
    if due and len(kept) < len(said) and not period and all(w in due or w in _COMMON for w in kept):
        # "마감 얼마 안 남은 공지"처럼 "신청 마감 언제야"도 곧 마감하는 공지를 묻는 말이다.
        return [], "", 7
    if len(kept) < len(said) and not period and all(w.strip("?!.,~") in _COMMON for w in kept):
        if any(_UNCLEAR_RE.fullmatch(b) for b in bare):
            # "이거 신청 어떻게 해"는 무엇을 찾는지 알 수 없다.
            return words, "", -1
    if len(kept) < len(said) or any(_VERB_END_RE.search(b) for b in bare):
        kept = _nouns(kept)
    return (kept, period, -1) if kept else ([], period or "7일", -1)


def at_department(q: SearchQuery, word: str, catalog_boards: list[dict]) -> SearchQuery | None:
    """그 학과 게시판에서 찾는다. 공지에는 "컴공"이라고 쓰지 않고, "경영학과"라는 글자는 남의 공지에 더 많다."""
    major = majors.named(word) if q.boards is None else None
    names = [str(b["name"]) for b in catalog_boards if major and int(b["id"]) in major.boards]
    if not major or not names:
        return None
    rest = [w for w in q.keywords if w.strip("?!.,~") != word]
    return replace(q, keywords=rest, boards=names, board_label=major.name, department=word)


def parse_query(raw: str, catalog_boards: list[dict], today: date, sid: str) -> tuple[SearchQuery | None, str | None]:
    cleaned = raw.replace("\x00", "").strip()
    if not cleaned:
        return None, None
    if len(cleaned) > MAX_QUERY_LEN:
        return None, f"검색어가 너무 길어요. {MAX_QUERY_LEN}자 안으로 입력해 주세요."
    tokens = _tokenize(cleaned)
    if not tokens:
        return None, None

    keywords: list[str] = []
    boards: list[str] | None = None
    board_label: str | None = None
    period, period_label, since, until = "all", "전체 기간", None, None
    timed = False

    for tok in tokens:
        k, sep, v = tok.partition(":")
        kl = k.casefold()
        if sep and kl in ("게시판", "board", "b"):
            resolved = _resolve_board(v, catalog_boards)
            if resolved is None:
                return None, f"게시판 '{v}'을 찾지 못했어요. 예: 게시판:학사공지, 게시판:장학"
            boards, board_label = resolved
            continue
        if sep and kl in ("기간", "period", "days", "d"):
            parsed = _parse_period(v, today)
            if parsed is None:
                return (
                    None,
                    f"기간 '{v}'을 이해하지 못했어요. 예: 기간:7일, 기간:30일, 기간:2주, 기간:2026-12-01~2026-12-19",
                )
            period, period_label, since, until = parsed
            timed = True
            continue
        keywords.append(tok)

    keywords, spoken, closing = _spoken(keywords)
    if spoken and not timed:
        period, period_label, since, until = _parse_period(spoken, today) or (period, period_label, since, until)
    if len(keywords) > MAX_KEYWORDS:
        return None, f"키워드는 최대 {MAX_KEYWORDS}개까지 입력할 수 있어요."
    if not keywords and boards is None and since is None and until is None and closing < 0 and not timed:
        return None, None
    return (
        SearchQuery(
            sid=sid,
            keywords=keywords,
            boards=boards,
            board_label=board_label,
            period=period,
            period_label=period_label,
            since=since,
            until=until,
            closing=closing,
        ),
        None,
    )


def _escape_like(term: str) -> str:
    return term.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


# Collapse revisions before filtering. A superseded deadline or a removed keyword
# must not resurrect an old version, even when the revision has a different date.
_LATEST = """id in (
    select max(id) from posts
    group by case when instr(key, '#rev:') > 0 then substr(key, 1, instr(key, '#rev:') - 1) else key end
)"""


# 이전 봇의 발송 기록과 요약용 줄은 공지가 아니다.
_REAL = "title != '' AND key NOT LIKE 'legacy:delivery:%' AND key NOT LIKE 'catchup:%'"
_TEXT = (
    "lower(title || ' ' || coalesce(summary,'') || ' ' || coalesce(body,'') "
    "|| ' ' || coalesce(board,'') || ' ' || coalesce(topic,''))"
)


def _days_left(deadline: str, published: str, today: str) -> int | None:
    return days_left(deadline, published or "", date.fromisoformat(today))


def run_search(db: sqlite3.Connection, q: SearchQuery, page: int = 0) -> tuple[list[sqlite3.Row], int, int]:
    clauses = [_LATEST, _REAL]
    params: list[object] = []
    text_expr = _TEXT
    for kw in q.keywords:
        either: list[str] = []
        for name in _named(kw):
            like = f"%{_escape_like(name.lower())}%"
            found_in = f"replace({text_expr}, '{_NOT_SEASON[name]}', '')" if name in _NOT_SEASON else text_expr
            either.append(f"{found_in} LIKE ? ESCAPE '\\'")
            params.append(like)
            if len(name) >= 3 and " " not in name:
                # "국가근로" also finds "국가 근로".
                either.append(f"replace({text_expr}, ' ', '') LIKE ? ESCAPE '\\'")
                params.append(like)
        clauses.append(f"({' OR '.join(either)})")
    if q.boards:
        placeholders = ",".join("?" for _ in q.boards)
        clauses.append(f"board IN ({placeholders})")
        params.extend(q.boards)
    if q.closing >= 0:
        db.create_function("days_left", 3, _days_left, deterministic=True)
        clauses.append("deadline != '' AND days_left(deadline, published, ?) BETWEEN 0 AND ?")
        params.extend((datetime.now(KST).date().isoformat(), q.closing))
    if q.since:
        clauses.append("published != '' AND published >= ?")
        params.append(q.since)
    if q.until:
        clauses.append("published != '' AND published <= ?")
        params.append(q.until)

    where = " AND ".join(clauses)
    total = int(db.execute(f"SELECT count(*) FROM posts WHERE {where}", params).fetchone()[0])
    shown = min(total, MAX_RESULTS)
    pages = max(1, math.ceil(shown / PAGE_SIZE)) if shown else 1
    clamped = max(0, min(page, pages - 1))
    # A notice about the words comes before one that only mentions them.
    phrase = f"%{_escape_like(''.join(q.keywords).lower().replace(' ', ''))}%"
    titled = "replace(lower(title), ' ', '') LIKE ? ESCAPE '\\'"
    # "휴학 신청"은 본문에 두 말이 다 있는 공지보다 제목에 "휴학"이 있는 공지가 먼저다.
    subject = [kw for kw in q.keywords if kw not in _COMMON] or q.keywords
    in_title, words = "", []
    for rank, said in enumerate((q.keywords, subject), 1):
        each = " AND ".join(f"({' OR '.join([titled] * len(_named(kw)))})" for kw in said) or "1"
        in_title += f"WHEN {each} THEN {rank} "
        words += [f"%{_escape_like(name.lower().replace(' ', ''))}%" for kw in said for name in _named(kw)]
    # 마감이 가까운 순서. 물음표 순서도 ORDER BY에 나오는 순서와 같아야 한다.
    soonest = "days_left(deadline, published, ?), " if q.closing >= 0 else ""
    order = [datetime.now(KST).date().isoformat()] if soonest else []
    rows = db.execute(
        f"SELECT id, title, board, published, url, summary, deadline FROM posts WHERE {where} "
        f"ORDER BY {soonest}CASE WHEN replace(lower(title), ' ', '') LIKE ? ESCAPE '\\' THEN 0 "
        f"{in_title}ELSE 3 END, published DESC, id DESC LIMIT ? OFFSET ?",
        [*params, *order, phrase, *words, PAGE_SIZE, clamped * PAGE_SIZE],
    ).fetchall()
    return rows, total, clamped


def _navigation() -> list[dict[str, str]]:
    return [
        {"text": "검색어 입력", "callback_data": "input:search"},
        {"text": "처음 화면", "callback_data": "/start"},
    ]


# "감사위원 모집"에서 "모집"만 남겨 찾으면 아무 공지나 나온다.
_COMMON = frozenset("신청 모집 안내 공고 방법 추천 관련 대상 기간 일정 확인 선발 접수 자격".split())
# 찾은 공지에서 읽을 것. 마감일은 찾은 공지마다 보여 준다.
_ASKED = frozenset("방법 법 기간 일정 대상 자격 조건 관련 정보 안내 확인 마감 마감일 시작".split())


def _common(word: str) -> bool:
    return word in _COMMON or bool(_FILLER_RE.fullmatch(word))


def forgive(db: sqlite3.Connection, q: SearchQuery, catalog_boards: list[dict]) -> tuple[SearchQuery, list[str]]:
    """Rescue a sentence such as "장학금은 언제까지야?": drop particles and words no notice contains."""
    said = [word.strip("?!.,~ ") or word for word in q.keywords]
    forms = [list(dict.fromkeys((word, PARTICLE_RE.sub("", word), _VERB_END_RE.sub("", word)))) for word in said]
    # "교외장학금"은 "[교외] ○○재단 장학금"도 찾는다.
    halves = {
        word: (word[:at], word[at:])
        for word in said
        for at in range(2, len(word) - 1)
        if topic(word[at:]) and not topic(word)
    }
    # 어떤 말이 함께 나오는지 공지를 한 번만 훑어 알아낸다. 고른 기간과 게시판은 보지 않는다. 넓히면 찾을 수 있어서다.
    looked = {form for each in (*forms, *halves.values()) for form in each if form}
    needles = {name: name.lower().replace(" ", "") for form in looked for name in _named(form)}
    together: set[frozenset[str]] = set()
    for (text,) in db.execute(f"SELECT {_TEXT} FROM posts WHERE {_LATEST} AND {_REAL}"):
        joined = text.replace(" ", "") if any(len(needle) >= 3 for needle in needles.values()) else ""
        there = {f for f, needle in needles.items() if f.lower() in text or len(needle) >= 3 and needle in joined}
        there -= {f for f in there if f in _NOT_SEASON and f not in text.replace(_NOT_SEASON[f], "")}
        together.add(frozenset(form for form in looked if not there.isdisjoint(_named(form))))
    known = frozenset().union(*together)
    for at in reversed(range(len(said))):
        parts = halves.get(said[at])
        if parts and not any(form in known for form in forms[at]) and any(set(parts) <= found for found in together):
            said[at : at + 1], forms[at : at + 1] = parts, [[part] for part in parts]
    kept = [next((f for f in each if f in known), "") for each in forms]
    dropped = [word for word, form in zip(said, kept, strict=True) if not form]
    for word in dropped:
        major = at_department(replace(q, keywords=[*filter(None, kept), word]), word, catalog_boards)
        if major and run_search(db, replace(major, since=None, until=None, closing=-1))[1]:
            return major, [w for w in dropped if w != word]
    # 말을 모두 담은 공지가 없으면 주제와 긴 말부터 담아 찾을 수 있는 데까지 찾는다.
    chosen: set[str] = set()
    for form in sorted(filter(None, kept), key=lambda f: (not topic(f), _common(f), -len(f))):
        if any(chosen | {form} <= found for found in together):
            chosen.add(form)
    dropped += [form for form in kept if form and form not in chosen]
    if dropped and all(_common(form) or len(form) < 2 for form in chosen):
        return q, []
    return replace(q, keywords=[form for form in kept if form in chosen]), dropped


def find(
    db: sqlite3.Connection, q: SearchQuery, catalog_boards: list[dict]
) -> tuple[SearchQuery, list[sqlite3.Row], int, int, list[str]]:
    """학과 이름만 말했으면 그 학과 게시판을, 찾은 것이 없으면 너그럽게 다시 찾는다."""
    dropped: list[str] = []
    if len(q.keywords) == 1 and (there := at_department(q, q.keywords[0], catalog_boards)):
        # "교육"처럼 흔한 말이기도 한 별칭은 그 말이 든 공지가 훨씬 적을 때만 학과로 본다.
        here = run_search(db, replace(there, since=None, until=None, closing=-1))[1]
        named = re.search(r"(?:과|학부)$", q.keywords[0])
        if here and (named or here >= 3 * run_search(db, replace(q, since=None, until=None, closing=-1))[1]):
            q = there
    rows, total, page = run_search(db, q)
    if not total and q.keywords:
        q, dropped = forgive(db, q, catalog_boards)
        rows, total, page = run_search(db, q)
    return q, rows, total, page, dropped


def help_message(sid: str) -> dict[str, object]:
    return {
        "text": (
            "🔎 공지 검색\n"
            "등록한 관심사와 관계없이 저장된 전체 공지를 찾아요.\n"
            "아래에서 기간을 고르거나 검색어 입력을 눌러 주세요.\n\n"
            "바로 검색하려면 /search 장학금 또는 /search 인턴 기간:30일 처럼 보내세요."
        ),
        "reply_markup": {
            "inline_keyboard": [
                [
                    {"text": "최근 7일 공지", "callback_data": f"srch:q:{sid}:7d"},
                    {"text": "최근 30일 공지", "callback_data": f"srch:q:{sid}:30d"},
                ],
                [{"text": "7일 안에 마감하는 공지", "callback_data": f"srch:q:{sid}:due"}],
                _navigation(),
            ]
        },
    }


def render_results(
    q: SearchQuery, rows: list[sqlite3.Row], total: int, page: int, dropped: list[str] | None = None
) -> dict[str, object]:
    parts: list[str] = []
    if q.keywords:
        parts.append(" ".join(q.keywords))
    if q.board_label:
        parts.append(f"게시판:{q.board_label}")
    if q.closing >= 0:
        parts.append("오늘 마감" if not q.closing else f"{q.closing}일 안에 마감")
    if q.closing < 0 or q.period != "all":
        parts.append(q.period_label)
    header = f"🔎 검색 · {' · '.join(parts)}"
    today = datetime.now(KST).date()

    if not rows:
        lines = [header, "", "조건에 맞는 저장된 공지가 없어요."]
        relax: list[dict[str, str]] = []
        if q.period != "all":
            relax.append({"text": "전체 기간으로 검색", "callback_data": f"srch:f:{q.sid}:all"})
        if q.boards:
            relax.append({"text": "모든 게시판으로 검색", "callback_data": f"srch:b:{q.sid}:all"})
        res: dict[str, object] = {"text": "\n".join(lines), "link_preview_options": {"is_disabled": True}}
        res["reply_markup"] = {"inline_keyboard": ([relax] if relax else []) + [_navigation()]}
        return res

    shown = min(total, MAX_RESULTS)
    pages = max(1, math.ceil(shown / PAGE_SIZE))
    count_line = (
        f"총 {total}건 중 상위 {MAX_RESULTS}건 표시 ({page + 1}/{pages}쪽) · 조건을 더 좁혀 보세요"
        if total > MAX_RESULTS
        else f"총 {total}건 ({page + 1}/{pages}쪽)"
    )
    if dropped:
        count_line = f"{quoted(' '.join(dropped)[:40], '은', '는')} 빼고 찾았어요.\n{count_line}"
    blocks: list[str] = [header, count_line]
    length = len(header) + len(count_line) + 2
    start_idx = page * PAGE_SIZE
    for idx, row in enumerate(rows, start_idx + 1):
        title = str(row["title"] or "")[:140]
        board = str(row["board"] or "")
        pub = str(row["published"] or "") or "날짜 미상"
        deadline = str(row["deadline"] or "").strip()
        meta = f"{board} · {pub}" + (f" · 마감 {deadline[:40]}{time_left(deadline, pub, today)}" if deadline else "")
        summary = clip(" / ".join(str(row["summary"] or "").splitlines()), 110)
        url = str(row["url"] or "")
        entry_lines = [f"{idx}. {title}", meta]
        if summary and summary != title:
            entry_lines.append(summary)
        if url.startswith("https://"):
            entry_lines.append(url)
        entry = "\n".join(entry_lines)
        if length + len(entry) + 2 > MAX_TEXT_LEN:
            break
        blocks.append(entry)
        length += len(entry) + 2

    keyboard: list[list[dict[str, str]]] = []
    if pages > 1:
        nav: list[dict[str, str]] = []
        if page > 0:
            nav.append({"text": "◀ 이전", "callback_data": f"srch:p:{q.sid}:{page - 1}"})
        nav.append({"text": f"{page + 1}/{pages}", "callback_data": "srch:noop"})
        if page + 1 < pages:
            nav.append({"text": "다음 ▶", "callback_data": f"srch:p:{q.sid}:{page + 1}"})
        keyboard.append(nav)

    period_row = [
        {
            "text": ("✓ " if q.period == code else "") + ("전체" if code == "all" else label.replace("최근 ", "")),
            "callback_data": f"srch:f:{q.sid}:{code}",
        }
        for code, label, _ in _PRESETS
    ]
    keyboard.extend([period_row, _navigation()] if q.closing < 0 else [_navigation()])

    return {
        "text": "\n\n".join(blocks),
        "link_preview_options": {"is_disabled": True},
        "reply_markup": {"inline_keyboard": keyboard},
    }


def received(db: sqlite3.Connection, chat: int, today: date) -> dict:
    """The notices this student was sent, newest first. A summary counts as each notice inside it.

    A row bundled into a newer version of the same notice was never sent.
    """
    rows = db.execute(
        """select p.title,p.board,p.published,p.url,p.deadline from mail m join posts p on p.id=m.post
           left join mail b on b.chat=m.chat and b.post=m.bundled and exists(
               select 1 from posts c where c.id=m.bundled and c.key like 'catchup:%')
           where m.chat=? and coalesce(m.sent,b.sent) is not null and p.title != ''
           and p.key not like 'legacy:%' and p.key not like 'catchup:%'
           order by coalesce(m.sent,b.sent) desc, p.id desc limit 10""",
        (chat,),
    ).fetchall()
    none = "다시 보여드릴 공지가 아직 없어요. 앞으로 보내드린 공지를 여기에서 볼 수 있어요."
    lines = [f"📬 최근에 보내드린 공지 {len(rows)}건" if rows else none]
    for number, row in enumerate(rows, 1):
        meta = f"{row['board'] or '게시판 미상'} · {row['published'] or '날짜 미상'}"
        if deadline := str(row["deadline"] or "")[:40]:
            meta += f" · 마감 {deadline}{time_left(deadline, row['published'] or '', today)}"
        lines.extend(["", f"{number}. {clip(str(row['title']), 120)}", meta])
        if str(row["url"] or "").startswith("https://"):
            lines.append(row["url"])
    result = reply("\n".join(lines), ("맞춤 공지 보기", "personal"), ("공지 검색", "/search"))
    result["link_preview_options"] = {"is_disabled": True}
    return result


def personal_recent(db: sqlite3.Connection, profile: dict, boards: list[dict], today: date) -> dict:
    """Use local rules only. Browsing must not enqueue mail or mark notices as sent."""
    colleges = {str(b["id"]): b["college"] for b in boards}
    since = (today - timedelta(days=29)).isoformat()
    rows = db.execute(
        f"""select key,title,board,published,url,body,summary,deadline,topic,audience from posts
           where {_LATEST} and published between ? and ? and title != '' and key not like 'legacy:%'
           and key not like 'catchup:%' order by published desc, id desc limit 300""",
        (since, today.isoformat()),
    )
    lines = ["내 조건에 맞는 최근 공지", "30일 내 최신 300건에서 학과와 관심사 등으로 골라 최대 3건을 보여드려요."]
    links: list[tuple[str, str]] = []
    for row in rows:
        key = row["key"].partition("#rev:")[0]
        board_id = key.partition(":")[0]
        if board_id not in colleges:
            continue
        url = row["url"] or ""
        if not url.startswith("https://"):
            continue
        notice = Notice(
            key, row["title"], row["board"] or "", row["published"], url, row["body"] or "", colleges[board_id]
        )
        facts = Facts(row["summary"] or "", row["deadline"] or "", row["topic"] or "", row["audience"] or "")
        reason = match(profile, notice, facts)
        if not reason:
            continue
        number = len(links) + 1
        meta = f"{notice.board} · {notice.published}"
        if facts.deadline:
            meta += f" · 마감 {facts.deadline[:40]}{time_left(facts.deadline, notice.published, today)}"
        lines.extend(["", f"{number}. {notice.title[:120]}", meta, reason])
        links.append((f"{number}번 원문 ↗", url))
        if number == 3:
            break
    if not links:
        lines.extend(["", "아직 조건에 맞는 공지를 찾지 못했어요. 전체 공지를 보거나 관심 분야를 바꿔 보세요."])
    else:
        lines.extend(["", "신청 조건과 마감은 원문에서 확인해 주세요."])
    result = reply("\n".join(lines), *links)
    rows_ui = result.setdefault("reply_markup", {}).setdefault("inline_keyboard", [])
    rows_ui.append(
        [{"text": "전체 공지 보기", "callback_data": "recent"}, {"text": "내 정보 수정", "callback_data": "/profile"}]
    )
    result["link_preview_options"] = {"is_disabled": True}
    return result
