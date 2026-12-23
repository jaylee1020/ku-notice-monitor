"""학생이 자유롭게 적은 말을 읽는다.

버튼 대신 "장학금이랑 취준", "전부", "없어요"처럼 적는 학생이 많다. 글자 그대로만 찾으면 맞는 공지가 없거나,
"없음"이 들어간 아무 공지나 간다."""

import re
from functools import lru_cache

TOPICS = ("장학", "인턴", "교환학생", "창업", "수강신청", "취업", "공모전", "봉사")
# 주제와 뜻이 같은 말만 적는다. "국가근로"나 "말하기 대회"처럼 더 좁은 말은 적은 그대로 찾아야 한다.
_SAME = {
    "장학": "장학금 장학생 장학제도 장학혜택",
    "인턴": "인턴십 인턴쉽 인턴사원",
    "교환학생": "교환 교환학기 파견학생 교환학생제도",
    "창업": "스타트업 창업지원",
    "수강신청": "수강 수강정정",
    "취업": "취준 취준생 취업준비 취직 채용 구직 일자리 취업정보",
    "공모전": "공모 경진대회",
    "봉사": "봉사활동 자원봉사",
}
_TOPIC_OF = {word: topic for topic, words in _SAME.items() for word in (topic, *words.split())}
_ALL = frozenset(
    "전부 전부다 모두 전체 전체선택 다 모든 모든거 모든걸 아무거나 뭐든 상관없음 상관없어요 상관없어 상관없습니다 무관 "
    "모름 몰라요 모르겠어요 모르겠음 모르겠습니다".split()
)
_NONE = frozenset(
    "없음 없어요 없어 없다 없습니다 없습니당 없는데요 없네요 딱히 별로 특별히 아직 지금은 그냥 "
    "아니요 아니오 아뇨 ㄴㄴ".split()
)
# 혼자서는 주제가 되지 않는 말. 이 말로 찾으면 아무 공지나 걸린다.
STOPWORDS = frozenset(
    (
        "안녕하세요 건국대 건국대학교 대학교 대학 학생 학생입니다 재학 재학생 재학중 공지 공지사항 안내 관련 대한 "
        "있는 있어요 싶어요 합니다 입니다 관심 정보 소식 모집 신청 전공 학년 학과 학부 받고 원해요 알림 부탁 "
        "부탁드려요 잘부탁 준비 준비중 준비하고 예정 예정입니다 계획 희망 희망합니다 생각 현재 내년 올해 작년 "
        "이번 다음 학기 방학 참여 참여하고 위해 통해 그리고 하고 싶습니다 있습니다 찾고 관심있는 관심이 많아요 "
        "많습니다 좋아해요 좋아합니다 중입니다 중이에요 예요 이에요 학교 생활 활동 경험 프로그램 지원 참가 대상 "
        "가능 필요 기회 확인 일정 기간 마감 시간 이후 이전 추천 본인 우리 저희 저는 제가 나는 많은 많이 좋은 모든 "
        "다른 같은 하는 되는 함께 직접 아직 딱히 그냥 정말 별로 아니요 아니오 "
        "교내 교외 필수 중요 중요한 급한"
    ).split()
)
_FILLER_RE = re.compile(
    r"관심(?:이|은|도|만|사|분야\w?|있\w+)?|관련(?:된|한|해서|하여|있는|이)?|(?:정보|소식|공지|공지사항|알림|내용)(?:을|를|은|는|도|만|요)?|"
    r"분야(?:의|를|에|는)?|쪽|우선(?:적으로)?|주로|특히|위주(?:로|의)?|최대한|가능하면|받고|받기|보고|듣고|알고|하고|"
    r"싶(?:은데|네|어)?요?|싶(?:습니다|음|다|은)|원해요|원합니다|원함|희망(?:해요|합니다|함|하는)?|"
    r"있(?:어요|습니다|음|는|다|어)|좋(?:아요?|아해요|아합니다|습니다|겠어요|겠습니다|은|음)|"
    r"주세요|(?:보내|알려)\s*(?:줘요?|주세요)|선택|위에\w?|부탁(?:해요|합니다|드려요|드립니다|드릴게요)?|해요|저는|제가|나는|그리고|또는|및|등|것|거|거요|요"
)
# "학·석사", "국내·외", "R&D"처럼 한 글자가 붙은 기호는 나누는 표시가 아니다.
_JOINER_RE = re.compile(
    r"[,，;#\n]|(?<=[가-힣A-Za-z0-9]{2})\s*[/·+&]\s*(?=[가-힣A-Za-z0-9]{2})|(?<=[가-힣A-Za-z])이랑\s+|"
    r"\s+(?:그리고|또는|및|하고)\s+(?!싶)"
)
_ENDING_RE = re.compile(
    r"(?<=[가-힣]{2})(?:이랑|랑|하고|이나|이요|예요|이에요|입니다|에는|에|은|는|을|를|과|와|도|만|요|나)$"
)
_MARK_RE = re.compile(r"[.!?~…\"'‘’“”()]+")
_EXCEPT_RE = re.compile(r"(?:은|는|만)?\s*(?:빼고|제외(?:하고|한)?|말고)(?=\s|$)")
_ANY_NEWS_RE = re.compile(r"\s*(?:학교\s*)?(?:공지|소식|정보|알림)(?:사항)?\s*")
_UNWANTED_RE = re.compile(r"(?:^|\s)(?:없|별로|싫)")


def topic(word: str) -> str:
    """가입 화면의 여덟 주제 가운데 이 말이 뜻하는 것. 없으면 빈 글자."""
    return _TOPIC_OF.get(word) or _TOPIC_OF.get(_ENDING_RE.sub("", word), "")


def _words(text: str) -> list[str]:
    """낱말로 나눈다. "수강 신청"처럼 띄어 쓴 주제는 한 낱말로 붙인다."""
    words: list[str] = []
    for word in _MARK_RE.sub(" ", text).split():
        if words and topic(words[-1] + word):
            words[-1] += word
        else:
            words.append(word)
    return words


def _only(text: str, known: frozenset[str]) -> bool:
    words = [w for w in _words(text) if not _FILLER_RE.fullmatch(w) and w != "학교"]
    return bool(words) and all({w, _ENDING_RE.sub("", w), w.removesuffix("요")} & known for w in words)


def says_nothing(text: str) -> bool:
    """"없음", "딱히 없어요"."""
    return _only(text, _NONE)


def _says_all(part: str) -> bool:
    return not says_nothing(part) and _only(part.replace("잘 모르", "모르"), _ALL)


def says_everything(text: str) -> bool:
    """"전부", "다 받고 싶어요", "잘 모르겠어요", "학교 소식"."""
    parts = _JOINER_RE.split(text)
    return bool(_ANY_NEWS_RE.fullmatch(text)) or any(_says_all(_EXCEPT_RE.split(part)[-1]) for part in parts)


def _read_part(part: str) -> list[str]:
    if _says_all(part):
        return list(TOPICS)
    words = _words(part)
    topics = [topic(w) for w in words if topic(w)]
    rest = [w for w in words if not topic(w) and not _FILLER_RE.fullmatch(w)]
    if topics or len(rest) < len(words):
        # "인턴 모집", "그냥 장학 전부", "중요한 공지만"에서 남는 말은 주제가 아니다.
        rest = [w for w in rest if not {w, _ENDING_RE.sub("", w)} & (STOPWORDS | _ALL | _NONE)]
    if len(rest) == len(words):
        rest = part.split()  # 덧붙인 말이 없으면 적은 그대로 둔다.
    elif rest:
        rest[-1] = _ENDING_RE.sub("", rest[-1])
    return [*topics, " ".join(rest)]


@lru_cache(maxsize=4096)
def read(text: str) -> tuple[str, ...]:
    """주제 이름과, 주제로 읽히지 않아 그대로 찾을 말. "없음"은 빈 묶음이고, "창업 빼고 다"에는 창업이 없다."""
    if _ANY_NEWS_RE.fullmatch(text):
        return TOPICS
    found: list[str] = []
    unwanted: set[str] = set()
    for part in _JOINER_RE.split(text):
        *excepted, wanted = _EXCEPT_RE.split(part)
        unwanted.update(topic(w) for each in excepted for w in _words(each))
        if says_nothing(wanted):
            continue
        if _UNWANTED_RE.search(wanted) and any(topic(w) for w in _words(wanted)):
            unwanted.update(topic(w) for w in _words(wanted))
            continue
        found.extend(_read_part(wanted))
    # 한글 한 글자와 숫자는 어느 공지에나 들어 있다.
    return tuple(dict.fromkeys(t for t in found if t not in unwanted and not re.fullmatch(r"[가-힣]?|\d+번?", t)))
