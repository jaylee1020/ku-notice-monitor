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
    "전부 전부다 모두 전체 다 모든 아무거나 뭐든 상관없음 상관없어요 상관없어 상관없습니다 무관 "
    "모름 몰라요 모르겠어요 모르겠음 모르겠습니다".split()
)
_NONE = frozenset(
    "없음 없어요 없어 없다 없습니다 없습니당 없는데요 없네요 딱히 별로 특별히 아직 지금은 그냥 "
    "아니요 아니오 아뇨 ㄴㄴ".split()
)
_FILLER_RE = re.compile(
    r"관심.*|관련.*|정보\w?|소식\w?|공지\w*|알림\w?|분야\w?|내용|쪽|우선\w*|주로|특히|위주.*|최대한|가능하면|"
    r"받고|받기|보고|듣고|알고|하고|싶\w*|원해요|원합니다|원함|희망\w*|있\w*|좋\w*|주세요|부탁\w*|해요|"
    r"저는|제가|나는|그리고|또는|및|등|것|거|거요|요"
)
_JOINER_RE = re.compile(r"[,，/·\n]|(?<=[가-힣A-Za-z])이랑\s+|\s+(?:그리고|또는|및|하고)\s+(?!싶)")
_ENDING_RE = re.compile(
    r"(?<=[가-힣]{2})(?:이랑|랑|하고|이나|이요|예요|이에요|입니다|에는|에|은|는|을|를|과|와|도|만|요|나)$"
)
_MARK_RE = re.compile(r"[,.!?~…\"'‘’“”()]+")


def _words(text: str) -> list[str]:
    return _MARK_RE.sub(" ", text).split()


def topic(word: str) -> str:
    """가입 화면의 여덟 주제 가운데 이 말이 뜻하는 것. 없으면 빈 글자."""
    return _TOPIC_OF.get(word) or _TOPIC_OF.get(_ENDING_RE.sub("", word), "")


def _only(text: str, known: frozenset[str]) -> bool:
    words = [w for w in _words(text) if not _FILLER_RE.fullmatch(w) and w != "학교"]
    if not words:
        return known is _ALL and bool(re.search("공지|소식|정보|알림", text))
    return all({w, _ENDING_RE.sub("", w), w.removesuffix("요")} & known for w in words)


def says_nothing(text: str) -> bool:
    """"없음", "딱히 없어요"."""
    return _only(text, _NONE)


def says_everything(text: str) -> bool:
    """"전부", "다 받고 싶어요", "잘 모르겠어요"."""
    parts = _JOINER_RE.split(text.replace("잘 모르", "모르"))
    return not says_nothing(text) and any(_only(part, _ALL) for part in parts)


@lru_cache(maxsize=4096)
def read(text: str) -> tuple[str, ...]:
    """주제 이름과, 주제로 읽히지 않아 그대로 찾을 말. "없음"은 빈 묶음이다."""
    if says_everything(text):
        return TOPICS
    found: list[str] = []
    for part in _JOINER_RE.split(text):
        words = _words(part)
        if not words or says_nothing(part):
            continue
        topics = [topic(w) for w in words if topic(w)]
        rest = [w for w in words if not topic(w) and not _FILLER_RE.fullmatch(w)]
        if topics:
            rest = [w for w in rest if w not in _ALL | _NONE]
        if len(rest) == len(words):
            rest = part.split()  # 덧붙인 말이 없으면 적은 그대로 둔다.
        elif rest:
            rest[-1] = _ENDING_RE.sub("", rest[-1])
        found.extend((*topics, " ".join(rest)))
    return tuple(dict.fromkeys(t for t in found if t))
