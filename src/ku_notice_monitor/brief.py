"""공지 본문에서 알림 카드에 담을 몇 줄을 고른다. 대상, 혜택, 방법이 있으면 그 줄부터 보여 준다."""

import re

from .deadline import find_deadline

LINE = 90
MAX_LINES = 3

_MARKS = "○●◦◎▪▫◾▶►▷◆◇■□☞※★☆✔✅▌•❍➤"
_BREAKS = (
    (re.compile(r"[\u200b-\u200d\ufeff\u2060]"), ""),
    # 주소는 카드에서 눌러도 원문보다 나을 게 없고 자리만 차지한다.
    (re.compile(r"[,\s]*https?://[\w./?=&%#~:@!$*+,;-]+"), " "),
    (re.compile(rf"\s*(?=[{_MARKS}])"), "\n"),
    # RSS는 줄을 이어 붙인다. "바랍니다.1. 대상"이나 "안내  가. 기간"을 다시 나눈다.
    (re.compile(r"(?<=[가-힣]\.)\s*(?=[가-힣0-9(\[])"), "\n"),
    (re.compile(r"(?<=[가-힣)\]])\s*(?=\d{1,2}[.)]\s*[가-힣(\[])"), "\n"),
    (re.compile(r"(?<=[가-힣][?!])(?=[^\s?!)\]\"'”’」』])"), "\n"),
    (re.compile(r"(?<=[가-힣\d)])(?=(?:장소|대상|혜택|일시|신청\s?방법)\s*[:：])"), "\n"),
    (re.compile(r"\s{2,}(?=(?:[가나다라마바사아자차카타파하]|\d{1,2})[.)]\s)"), "\n"),
    (re.compile(r"(?<=[가-힣)])\s{2,}(?=-\s)|\s+(?=-\s+[가-힣]{2,8}\s*[:：])"), "\n"),
)
_LEAD_RE = re.compile(
    r"^(?:[^\w(\[{<「『‘“'\"《〈【+]+|[ㅇo](?=\s)|\(?\d{1,2}[.)](?!\d)\s*|[가나다라마바사아자차카타파하][.)]\s+)+"
)
_TAIL_RE = re.compile(r"\s+(?:[가나다라마바사아자차카타파하]|\d{1,2})[.)]$|\s*[(\[<]$")
# "~ 1. 16."의 "16."은 다음 항목의 번호가 아니라 날짜다.
_ENDS_WITH_DATE_RE = re.compile(r"(?:^|[^\d.\s]\s*|\d{4}\s*[.년]\s*)\d{1,2}\s*[.월]\s*\d{1,2}\.$")
# 날짜 하나로 시작하고 다른 날짜가 없는 값
_OPENING = r"^\D{0,6}(?:(?:20)?\d\d\s*[.년/-]\s*)?\d{1,2}\s*[./월-]\s*\d{1,2}(?!\d|.*\d\s*[./월]\s*\d)"
# 이름, 줄 머리, 값에 꼭 있어야 하는 말. 표 머리글이나 "대상(大賞): 이사장상" 같은 값을 거른다.
_LABELS: tuple[tuple[str, re.Pattern[str], re.Pattern[str]], ...] = tuple(
    (name, re.compile(rf"^(?:{words})(?:\s*\([^)]{{1,20}}\))?(?:\s*[:：]\s*|\s+|$)(?P<value>.*)$"), re.compile(needs))
    for name, words, needs in (
        (
            "신청 시작",
            r"(?:신청|접수|모집|지원)\s*(?:기간|일시|일정)",
            rf"{_OPENING}[^~∼～–]*(?:부터|오픈|시작|선착순|이후|[~∼～]\s*(?:$|[가-힣]))(?!.*\d\s*(?::|시(?!간)))",
        ),
        ("신청 시작", r"(?:신청|접수|모집|지원)\s*(?:시작|오픈)(?:\s*(?:일시?|시간))?", rf"{_OPENING}.*$"),
        (
            "대상",
            r"(?:(?:지원|신청|참여|참가|모집|선발|교육|추천|응모|이수|접수)\s*)?(?:대상(?:자)?|자격(?:\s*요건)?)",
            r"학생|재학|휴학|졸업|신입|[1-6]\s*학년|\d\s*학기|누구나|청년|구성원|[가-힣]자(?:$|[\s(,/]|에|로|만|인)",
        ),
        (
            "혜택",
            r"(?:장학|지원|지급)\s*(?:금액|내용|액)|장학금(?:액)?|(?:(?:참여|활동|지원|주요)\s*)?(?:혜택|특전)",
            r"\d\s*(?:원|만|천|점|%)|전액|지급|지원|제공|면제|무료|수료증|상장",
        ),
        (
            "일정",
            r"(?:(?:교육|행사|활동|운영|실습|프로그램|참여|워크숍)\s*)?(?:일시|기간|일정)",
            r"\d\s*[./월]\s*\d",
        ),
        (
            "방법",
            r"(?:신청|지원|접수|참여|참가|응모)\s*방법",
            r"^(?!\d).*(?:신청|제출|접수|방문|메일|온라인|홈페이지|링크|QR|설문|시스템|포[털탈]|지원)",
        ),
    )
)
_ANY_LABEL_RE = re.compile(r"^[가-힣A-Za-z/· ]{2,14}\s*[:：]")
# 인사말, 소제목, "첨부 참조"처럼 카드에 옮겨도 알 수 있는 게 없는 줄
_POOR_RE = re.compile(
    r"^안녕하세요|^.{2,44}(?:안내|공고|모집)$|^.{2,22}입니다[.!]?$|^붙임|^문의|^(?:항목|내용|비고|구분|일정)$"
    r"|(?:관심|참여|지원|신청|양해).{0,8}(?:바랍니다|부탁)|변경될 수 있|수시로 확인|바로\s*가기|[:：]$"
    r"|첨부(?:파일|된)?.{0,12}(?:참조|참고|확인)|(?:아래|다음)와? ?같이|\d{2,3}-\d{3,4}-"
)


def quoted(word: str, closed: str, opened: str) -> str:
    """‘인턴’과, ‘봉사’와. 받침이 있으면 closed, 없으면 opened. ㄹ받침 뒤에는 "으로"를 안 쓴다."""
    last = ord(word[-1]) - 0xAC00 if word else -1
    final = last % 28 if 0 <= last < 11172 else 0
    return f"‘{word}’{closed if final and (closed != '으로' or final != 8) else opened}"


def clip(text: str, limit: int) -> str:
    """낱말 중간에서 끊지 않고, 줄였으면 …를 붙인다."""
    text = " ".join(text.split())
    if len(text) <= limit:
        return text
    cut = text[: limit - 1]
    space = cut.rfind(" ")
    if space >= limit * 0.6:
        cut = cut[:space]
    return cut.rstrip(" ,.·:;-~(/[…") + "…"


def _bare(text: str) -> str:
    return re.sub(r"[\W_]+", "", text)


def _lines(title: str, body: str) -> list[str]:
    # 빈칸이 길게 이어지면 줄을 나누는 데 오래 걸린다. 두 칸은 항목 사이를 뜻하기도 해서 남긴다.
    text = re.sub(r"\s*\n\s*", "\n", re.sub(r"[^\S\n]{2,}", "  ", body.replace("\xa0", " ")))
    for pattern, new in _BREAKS:
        text = pattern.sub(new, text)
    name = _bare(title)
    # "[학사] 전과 안내(12. 21. 수정)"에서 앞뒤 꾸밈을 뺀 제목이 본문 첫머리에 다시 나온다.
    core = re.sub(r"^(?:\s*\[[^\]]*\])+\s*|\s*\([^()]*\)\s*$", "", title).strip()
    result = []
    for raw in text.split("\n"):
        line = " ".join(_LEAD_RE.sub("", raw.strip()).split())
        line = line if _ENDS_WITH_DATE_RE.search(line) else _TAIL_RE.sub("", line)
        if core and line.startswith(core):
            line = _LEAD_RE.sub("", line[len(core) :].strip())
        bare = _bare(line)
        if len(bare) < 2 or bare.isdigit() or bare in name or (name and name in bare and len(bare) < len(name) + 12):
            continue
        result.append(line)
    return result


def _facts(lines: list[str]) -> dict[str, str]:
    found: dict[str, str] = {}
    for i, line in enumerate(lines):
        for name, pattern, needs in _LABELS:
            m = pattern.match(line)
            if not m or name in found:
                continue
            value = m["value"].strip(" :：-")
            if len(value) < 2 and i + 1 < len(lines) and not _ANY_LABEL_RE.match(lines[i + 1]):
                value = lines[i + 1]
            # "대상자 발표"나 "장학금 신청 안내"처럼 이름표가 아닌 문장은 콜론이 없다.
            labeled = re.match(r"^[^:：]{2,24}[:：]", line) or not m["value"]
            whole = not re.search(r"[,(:：]$|(?:후|및|또는|(?<!상)시)$", value)
            if labeled and whole and needs.search(value) and not _POOR_RE.search(value):
                found[name] = value
            break
    return found


def brief(title: str, body: str, published: str) -> str:
    """세 줄까지. 읽을 본문이 없으면 빈 글자."""
    lines = _lines(title, body)
    found = _facts(lines)
    # 마감 없이 여는 때만 있는 신청. 마감이 있으면 카드의 마감 줄에 나온다.
    if "신청 시작" in found and find_deadline(title, body, published):
        del found["신청 시작"]
    order = dict.fromkeys(name for name, *_ in _LABELS)
    facts = [f"{name}: {found[name]}" for name in order if name in found][:MAX_LINES]
    rich = [line for line in lines if not _POOR_RE.search(line)]
    if len(facts) < 2:
        used = _bare(" ".join(facts))
        prose = [line for line in rich if len(line) >= 12 and _bare(line) not in used and not _ANY_LABEL_RE.match(line)]
        room = MAX_LINES - len(facts)
        facts = prose[: 1 if facts else room] + facts
    if not facts:
        facts = (rich or [line for line in lines if line[-1] not in ":："])[:MAX_LINES]
    return "\n".join(clip(line, LINE) for line in facts)
