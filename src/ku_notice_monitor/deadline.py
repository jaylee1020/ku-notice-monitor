"""공지에서 신청 마감을 읽어 "2027년 1월 11일(월) 16:00"처럼 한 모양으로 적는다."""

import re
from collections.abc import Iterator
from dataclasses import dataclass, replace
from datetime import date, timedelta

WEEKDAYS = "월화수목금토일"
BY_GRADE = "학년마다 달라요. 원문에서 확인해 주세요."

_TIME = r"(?:(?:오전|오후|낮|밤)?\s*\d{1,2}\s*(?::\s*\d{2}(?!\d)|시(?!간)(?:\s*\d{1,2}\s*분)?)|자정|정오)"

# 학과는 "12/24 목 16:59", "12. 24.목"처럼 괄호 없이도 적는다.
_WEEKDAY = r"(?:\(\s*[월화수목금토일](?:요일)?\s*\)|[월화수목금토일](?:요일)?(?:(?![가-힣])|(?=부터|까지))\.?)"

_YEAR = r"(?:19|20)\d\d|(?<=['‘’])\d\d|1[3-9]|[2-9]\d"


# "2026년"과 "12월" 다음에서만 줄이 바뀔 수 있다. "12/22~28" 다음 줄의 "- 1. 11."을 2028년으로 읽지 않는다.
_GAP = r"[^\S\n]*"


def _date(k: int) -> str:
    return (
        # 두 자리 연도는 달과 헷갈리지 않는 13 이상만. "11. 6. 18:00"은 2011년이 아니라 11월 6일 18시다.
        rf"(?<![\d.:])(?:['‘’]?(?P<y{k}>{_YEAR}){_GAP}(?:(?:년|(?<=\d\d\d\d)[./-])\s*|[./-]{_GAP}))?"
        rf"(?P<m{k}>1[0-2]|0?[1-9]){_GAP}(?:[./-]{_GAP}|월\s*)"
        rf"(?P<d{k}>3[01]|[12]\d|0?[1-9])(?!\d)(?:{_GAP}일)?(?:{_GAP}\.)?"
        rf"(?:\s*{_WEEKDAY})?"
        rf"(?:\s*,?\s*(?P<t{k}>{_TIME}))?"
    )


# "12. 22. ~ 28.", "12/22~28". "~ 7일간", "~ 5명", "~ 25,000원"의 숫자는 끝 날짜가 아니다.
# "28 장소", "28 인원"은 끝 날짜다.
_UNIT = (
    r"(?:월|년|주간?|분|시간?|회|차시?|명|번|개(?:월|소|팀|사|교|국)?|건|장|권|세|만|호|층|점|원|팀|인|부|학점|학기|학년)"
    r"(?:(?![가-힣])|(?=씩|이내|이상|이하|내외|정도|까지|동안|모집|선발))"
    r"|월[말중초경]|여\s?명|일\s?(?:간|이내|동안|안에|내(?![가-힣]))"
)
_DAY_ONLY = (
    rf"(?P<dd>3[01]|[12]\d|0?[1-9])(?!\d)(?!{_GAP}(?:{_UNIT}))(?:{_GAP}(?:일|\.)?{_GAP}{_WEEKDAY}|{_GAP}일(?:(?![가-힣])|(?=까지))"
    # "~ 28. 3. 신청방법"의 3은 다음 항목의 번호다.
    r"|\.(?!\d|[^\S\n]*\d{1,2}[^\S\n]*[./월][^\S\n]*\d)"
    r"|(?=\s+\d{1,2}\s*(?::\s*\d{2}|시(?!간)))"
    rf"|(?!,\d|\.\d|/\d|[^\S\n]*(?::\s*\d|%)))"
    rf"\s*(?P<dt>{_TIME})?"
)
_SPAN_RE = re.compile(
    # 줄머리표 "- 2026. 10. 1."을 끝 날짜로 읽지 않도록, 앞 날짜가 없으면 물결표만 받는다.
    # "12. 22.부터 12. 28.까지"처럼 물결표 없이도 적는다.
    rf"(?:{_date(1)}{_GAP}(?:부터{_GAP}(?P<from>)|(?:부터)?{_GAP}(?P<dash>[–-]))"
    rf"|(?:{_date(4)})?\s*(?:부터)?\s*(?P<tilde>[~∼～〜]))"
    rf"(?:\s*{_date(2)}|{_GAP}{_DAY_ONLY})(?:\s*까지)?"
    # "12. 22. 10:00 ~ 17:00"은 하루 동안이다. 끝 시각이 마감이다.
    rf"|{_date(3)}(?:\s*(?:부터\s*[~∼～〜–-]?|[~∼～〜–-])\s*(?P<end>{_TIME}))?\s*(?P<until>까지)?"
)
# "12/22 오전 10시 구글폼 오픈", "12. 22.부터 선착순", "12. 22. ~ 모집 완료 시"는 여는 날이다. 마감이 아니다.
_OPENS_RE = re.compile(
    r"[^\S\n]*(?:\([^)\n]{1,12}\)[^\S\n]*)?(?:"
    r"부터|이후(?![^.\n]{0,20}(?:불가|않|없))|[~∼～〜]"
    r"|[–-][^\S\n]*(?:[가-힣]{1,4}[^\S\n]*){1,2}시(?:까지)?(?![가-힣])"
    r"|(?:구글\s?폼|폼|신청|접수|모집|온라인|링크)?[^\S\n]*(?:시작|오픈|개시|open)(?!\s*(?:일|전|시간|[:：])))",
    re.IGNORECASE,
)
_REPLY = (
    r"신청|접수|모집|제출|지원|응모|등록|예약|추천|납부|설문|조사|투표|평가|회신|응답|답변|입력|정정|이수|반납"
    r"|수강\s?(?:변경|취소|철회|포기)"
)
# "면접평가 일시"는 답을 받는 때가 아니다.
_ASKED = r"신청|접수|모집|제출|지원|응모|등록|설문(?:\s?조사)?|투표|회신"
# 날짜 뒤로 같은 절 안. "~까지 참가자를 받으며 행사는 1월에 개최합니다"의 "개최"는 이 날짜의 말이 아니다.
_CLAUSE = (
    r"(?:(?![.\n]|,\s|\s[-–/]\s|(?<=니다)\s|(?<=세요)\s|(?:[으하되]|이)며\s|(?:하|되|있|받|이)고[\s,]).){0,90}?"
)
# "8월 18일부터 29일까지 여름 주간을 개최합니다"는 행사 기간이다.
_HELD_RE = re.compile(rf",?{_CLAUSE}(?:개최|열립|열려|휴관|제한|중단|(?:진행|운영)(?:[합할하]|됩|될|되))")
# "교육을 진행합니다", "여름 주간을 개최합니다"
_HOLDS_RE = re.compile(
    r"(?:교육|행사|캠프|특강|강의|수업|실습|연수|대회|축제|주간|프로그램|상담|공연|전시|체험)(?:을|를|이|가)"
)
_REPLY_RE = re.compile(rf",?{_CLAUSE}(?:{_REPLY})")
# "강의평가는 12월 22일부터 28일까지 진행합니다", "설문기간: ~", "장학금 신청은 홈페이지에서 ~까지 진행됩니다"
_REPLIES_RE = re.compile(
    rf"(?:(?:{_REPLY}){_GAP}(?:기간|일정)?|(?:{_ASKED}){_GAP}일[시자]){_GAP}(?:(?:(?:은|는|이|가|을|를)\s|[:：])(?:(?!니다|\.\s|\n).){{0,40}}|[은는이가]?{_GAP})\Z"
)
_EVENT = (
    r"(?:교육|활동|공사|운영|행사|실습|근무|파견|휴관|시험|전시|이용|사용|개최|봉사|캠프|연수|프로그램|진행|대여|공연|체험"
    r"|수업|강의|대회|개강|면접|발표|오리엔테이션)"
)
# "12. 22.부터 12. 30. 결과 발표", "12. 22.부터 1. 11. 오리엔테이션"의 뒤 날짜는 신청이 끝나는 날이 아니다.
_NEWS_RE = re.compile(rf"[^\n]{{0,30}}(?:{_EVENT}|결과|합격|특강|시작)")
_EVENT_RE = re.compile(rf"(?:{_EVENT}\s*(?:기간|일정|일자)|일시)\s*[\])】>]?\s*[:：]?\s*$")
_ACTION = (
    r"(?:신청|접수|모집|지원|제출|납부|응모|공모(?=\s*(?:기간|기한|마감|일정))|등록|추천|참가\s*신청|원서\s*접수|서류\s*접수"
    r"|조사|투표|예약|시행)"
)
# "신청 기간", "서류제출기한", "지원 마감"처럼 바로 뒤에 날짜가 오는 말. "활동 기간"과 "지원기간: 1년"은 아니다.
_LABEL_RE = re.compile(
    # "4. 이수신청서 접수 / 가. 기간: 9. 16. ~ 9. 23."의 첫 항목은 바로 위 제목의 기간이다.
    r"(?:(?:신청|접수|모집|지원|제출|납부|응모|등록)서?(?:\s*(?:접수|신청|제출|절차|방법))?"
    r"\s*(?:가[.)]|\(?1\)|①)\s*기간|"
    rf"{_ACTION}\s*(?:서류?\s*)?"
    # "접수 및 운영기간"은 받지만 "이메일 제출 / 행사일시"는 이어 읽지 않는다.
    rf"(?:(?:및\s*|/)[가-힣]+\s*|/\s+(?!{_EVENT}|일시|기간)[가-힣]+\s*)?"
    r"(?:기간|기한|(?:마감|종료)(?:\s*일시?)?|일정|일시|일자)?"
    # "강의평가 기간", "수강신청 변경기간", "신고기간"
    r"|(?:강의\s*평가|설문|신고|정정|철회|포기|취소|(?:수강|신청|과목|전공)\s*변경)\s*(?:기간|기한)"
    r"|마감(?:\s*일시?)?|기한)"
    r"(?:\s*\([^)\d]{1,20}\))?\s*[\])】>]?\s*[:：]?\s*"
)
# 말과 날짜 사이에 다른 말이 끼었다. "정원 마감 시까지 / 교육기간: 1. 11. ~ 1. 16."
_OTHER_RE = re.compile(
    r"[.!?]\s|발표|면접|활동|운영|시작|이후|조회|^\s*(?:시까지|시(?![가-힣])|상시|추후|선착순|미정|별도)"
    rf"|{_EVENT}\s*(?:기간|일시|일정|일자?(?!\s*이전)|[:：\n])"
)
_MINOR_LABEL_RE = re.compile(
    r"강의\s*평가|설문|신고|정정|철회|포기|취소|변경|(?:수강|신청|과목|전공)\s*변경|모집\s*(?:가[.)]|\(?1\)|①)"
)
_UNDO_RE = re.compile(r"(?:환불|반환|취소|철회|포기|이의)\s?\Z")
# "강의평가 시행 안내 / 기간: 4. 5. ~ 4. 11."처럼 이름 없이 적은 기간.
# "근로장학생 신청 안내"의 "기간"은 일하는 기간이다.
_BARE_TITLE_RE = re.compile(
    r"^(?!.*(?:모집|선발|채용|캠프|특강|교육(?!\s?만족)|실습|시험|운영|이용|행사))"
    r".*(?:강의\s?평가|설문|조사|투표|응모|공모|수강\s?(?:신청|정정|변경|포기|철회))"
)
_BARE_LABEL_RE = re.compile(r"(?<![가-힣] )(?<![가-힣])(?:기간|참여\s?기간|응답\s?기간)\s*[:：]\s*")
# 공모전 글의 "전시 안내 / 기간: …"은 응모 기간이 아니다.
_OTHER_HEADING_RE = re.compile(
    r"^(?!.*(?:설문|조사|평가|응모|공모|투표|수강|신청|접수)).*"
    r"(?:전시|상영|공연|시상|경품|상품|수령|지급|배부|발급|심사|발표|활동|근무|캠프|행사|견학|체험|워크숍|교육|실습|강의)"
)
_STRONG_LABEL_RE = re.compile(r"기간|기한|마감|종료")
# 제목의 "(~12/28 연장)", "(12/28 마감)", "[마감 12/28]"
_TITLE_END_RE = re.compile(r"\s*(?:마감|연장)?\s*(?:$|[)\]☆★])")
_TITLE_DUE_RE = re.compile(r"(?:마감(?:일)?|기한)\s*[:：]?\s*$")
_TITLE_ASKS_RE = re.compile(
    rf"{_REPLY}|참가자|참여자|수강생|교육생|연수생|희망자|선발|포기|면제|공모|챌린지"
    r"|(?:의무|예방|안전|윤리)\s?교육|법정"
)
_TITLE_EVENT_RE = re.compile(
    r"캠프|특강|강연|강좌|행사|축제|주간|대회|공연|전시|박람회|설명회|상담|워크숍|워크샵|세미나|포럼|교육|실습|시험|고사"
    r"|휴관|휴무|휴장|휴업|중단|점검|공사|제한|이용|운영|개방|방학|연휴|개최"
)


@dataclass(frozen=True)
class _Found:
    start: int
    end: int
    day: date
    time: str
    spanned: bool
    until: bool
    opens: bool = False  # 여는 날
    whole: bool = False  # 앞 날짜까지 적은 여러 날. "12/22 ~ 12/28"
    oneday: bool = False  # "12. 22. 10:00 ~ 17:00"


def _year(raw: str | None, month: int, base: date) -> int:
    if raw:
        return int(raw) if len(raw) == 4 else 2000 + int(raw)
    # 12월 공지의 "1. 15."는 다음 해다.
    return base.year + 1 if month < base.month - 6 else base.year


def _dates(text: str, base: date) -> Iterator[_Found]:
    for m in _SPAN_RE.finditer(text):
        overnight = False
        try:
            if m["until"] or m["m3"]:
                month, raw_day, year, time = int(m["m3"]), m["d3"], m["y3"], m["t3"]
                if m["end"]:
                    time, overnight = _end_time(" ".join((time or "").split()), " ".join(m["end"].split()))
            elif m["m2"]:
                month, raw_day, year, time = int(m["m2"]), m["d2"], m["y2"] or None, m["t2"]
            elif m["m1"] or m["m4"]:
                # "1. 4.(월) ~ 5. 신청방법"의 5는 다음 항목의 번호다.
                bare = not m["dt"] and not m[0].rstrip().endswith("까지")
                item = bare and int(m["dd"]) <= 12 and re.match(rf"\. (?!{_WEEKDAY})[가-힣]", text[m.end("dd") :])
                if int(m["dd"]) < int(m["d1"] or m["d4"]) or item:
                    continue
                month, raw_day, year, time = int(m["m1"] or m["m4"]), m["dd"], m["y1"] or m["y4"], m["dt"]
            else:
                continue
            day = date(_year(year, month, base), month, int(raw_day)) + timedelta(days=overnight)
        except ValueError:
            continue
        # 날짜 뒤의 줄바꿈까지 읽혔으면 뺀다. 다음 줄의 "선착순"이나 "시작"은 이 날짜의 말이 아니다.
        end = m.start() + len(m[0].rstrip())
        until = m[0].rstrip().endswith("까지")
        spanned = any(m[name] is not None for name in ("tilde", "dash", "from", "end"))
        if m["from"] is not None and not until and ("\n" in text[m.start("from") : end] or _NEWS_RE.match(text, end)):
            continue
        yield _Found(
            m.start(),
            end,
            day,
            " ".join((time or "").split()),
            spanned,
            until,
            opens=not spanned and not until and bool(_OPENS_RE.match(text, end)),
            whole=bool(m["m1"] or m["m4"]),
            oneday=m["end"] is not None,
        )


def _base(published: str) -> date:
    """해를 적지 않은 날짜를 읽을 기준일."""
    try:
        return date.fromisoformat(published[:10])
    except ValueError:
        return date.today()


def show_day(day: date, base: date) -> str:
    year = f"{day.year}년 " if day.year != base.year else ""
    return f"{year}{day.month}월 {day.day}일({WEEKDAYS[day.weekday()]})"


def _show(found: _Found, base: date) -> str:
    text = show_day(found.day, base)
    return f"{text} {found.time}" if found.time else text


def _by_grade(text: str, dates: list[_Found], first: _Found) -> list[_Found]:
    """"4학년: 11. 16. ~ 11. 18. / 전학년: 11. 19. ~ 11. 20."처럼 학년마다 이어지는 마감이 서로 다르면 그 날짜들."""
    group, end = [], first.start
    for found in dates:
        if first.start <= found.start <= first.start + 160 and (found.spanned or found.until):
            # "모집대상: 3~4학년 / 신청기간: ~ / 실습기간: ~"의 실습기간은 다른 학년의 마감이 아니다.
            if _ROW_RE.search(text[max(0, found.start - 40) if found is first else end : found.start]):
                group.append(found)
            end = found.end
    return group if first in group and len({found.day for found in group}) > 1 else []


# "2. 12. 28.(월)까지 제출"의 2는 항목 번호다. 13부터는 두 자리 연도일 수 있다.
_NUMBERED_RE = re.compile(
    r"(?:^|(?<=[가-힣)] )(?=[\d. ]{6,12}\([월화수목금토일]))"
    r"(?:1[0-2]|[1-9])\. (?=(?:1[0-2]|[1-9])\. ?(?:3[01]|[12]\d|[1-9])\.(?!\d))",
    re.MULTILINE,
)


def _packed(text: str) -> str:
    """빈칸이 길게 이어지면 날짜를 찾는 데 오래 걸린다. 100칸이면 몇 초다."""
    return _NUMBERED_RE.sub("", re.sub(r"\s*\n\s*", "\n", re.sub(r"[^\S\n]+", " ", text)).lstrip())


_BREAK_RE = re.compile(r"\n|\s[-–/]\s")
_WHO_RE = re.compile(r"학부생|재학생|휴학생|졸업생|대학원생|신입생|편입생|수료생|온라인|오프라인|이메일|방문|우편")


# "수강신청 변경 안내"의 "변경기간"은 신청 기간이다. "운영시간 변경 안내"는 아니다.
_CHANGE_TITLE_RE = re.compile(
    r"(?:수강|신청|과목|전공)(?:\s*(?:확인|취소|추가|내역)?\s*(?:및|[·/,(])?\s*)(?:변경|정정)(?!\s*된)"
)
_CHANGE_LABEL_RE = re.compile(r"변경\s*(?:기간|기한)\s*[:：]?\s*")
_GRADE = r"[1-6]\s*학년(?!\s*도)|전\s?학년|신입생|편입생|졸업\s?예정|재학생"
_GRADE_RE = re.compile(_GRADE)
# 날짜 바로 앞에 누구의 날짜인지 적은 줄. "신입생 캠프: 2. 15. ~ 2. 17."은 아니다.
_ROW_RE = re.compile(
    rf"(?:{_GRADE}|전체|그\s?외|기타|나머지)(?![^\n]{{0,15}}(?:{_EVENT}|일시))[^\n]{{0,15}}\s*\Z"
)
# 말과 날짜 사이의 항목 번호. "신청 일정 / 가. 4학년: 2. 15.". "신청 일정 / 가. 온라인 설명회: 2. 15."는 잇지 않는다.
_ITEM_RE = re.compile(
    r"(?:^|(?<=\s))(?:[가나다라마]|\d)[.)]\s(?=\s*(?:$|(?:[1-6][\s~∼,·ㆍ/-]*)+학년|신입생|편입생|전\s?학년|졸업\s?예정|재학생))"
)


def _reaches(body: str, label: re.Match[str], end: int, strong: bool) -> bool:
    """이 말이 줄이나 "/"를 건너 body[end]의 날짜를 가리키는가. "신청방법: 이메일 접수" 다음 줄의 날짜는 아니다."""
    between = body[label.start() : end]
    if not _BREAK_RE.search(between):
        return True
    # "접수: 방문 접수"와 다음 줄의 "기간: 1. 11."은 "접수 기간"이 아니다.
    if strong and not re.match(r"마감|기한|.*\n\s*\S", label[0]):
        return True
    before = _BREAK_RE.split(body[max(0, label.start() - 60) : label.start()])[-1]
    if re.search(r"[:：]|\d\s*[./월]\s*\d|선착순\s*$", before):
        return False
    if strong:
        return True
    head, *rest = _BREAK_RE.split(_WHO_RE.sub("", body[label.start() + len(label[0].rstrip()) : end]))
    return not re.search("[가-힣]", head) and not re.search("[가-힣]{3}", " ".join(rest))


def _end_time(start: str, end: str) -> tuple[str, bool]:
    """하루 시간대의 끝 시각과, 다음 날인지. "오후 2시 ~ 5시"는 오후 5시, "18:00 ~ 09:00"은 다음 날 9시다."""
    first, last = _minutes(start), _minutes(end)
    if first is None or last is None:
        return end, False
    if last == 0:
        return "24:00", False
    if last > first and not start.startswith(("오후", "낮", "밤")) or re.match("오전|오후|낮|밤|자정|정오", end):
        return end, last <= first
    marker = "밤" if start.startswith("밤") else "오후"
    clock = first >= 780 and not start.startswith(("오후", "낮", "밤")) or end.startswith("0")
    if last < 720 and last + 720 > first and not clock:
        return f"{marker} {end}", False
    return end, last <= first


_OPEN_LABEL_RE = re.compile(
    r"(?:신청|접수|모집|지원|예약|등록)\s*(?:시작|오픈|개시)(?:\s*(?:일시?|시간))?\s*[:：]?\s*\Z"
)
_REPLY_WHEN_RE = re.compile(rf"(?:{_ASKED})\s*일시\s*[:：]?\s*\Z")
# "12월 11일(금) 10시부터 신청을 받습니다". "~부터 증명서 신청 화면이 바뀝니다", "~부터 신청할 수 없습니다",
# "~부터 신청하신 분께 지급합니다"는 아니다.
_TAKES_RE = re.compile(
    rf"{_CLAUSE}(?:{_REPLY})(?:을|를|이|가|은|는)?\s?(?:$|[.\n)]"
    r"|(?:받(?![은지])|가능(?!\s?여부)|시작|오픈|개시|접수(?![된한자]|[을를이가]?\s?(?:마감|종료|중단))|하(?![신는지])|할(?=\s?수)|해|합|됩)"
    r"(?![^.\n]{0,12}(?:없|못|않|불가)))"
)
# "12월 11일(금)에 신청이 시작됩니다", "신청은 12월 11일(금)에 시작합니다"
_STARTS_RE = re.compile(rf"[^\S\n]*(?:\(?선착순|에\s(?:(?:{_REPLY})[을를이가]?\s)?(?:시작|오픈|열))")
# "신청은 이메일로 받고 교육은 12. 11.(금)부터 시작"은 교육을 시작하는 날이다.
_OTHER_TOPIC_RE = re.compile(
    rf"(?:{_EVENT}|결과|발표|합격|지급|입사|배부|점검)[가-힣]{{0,4}}?(?:은|는|을|를|이|가|[:：])\s"
)
# "활동보고서는 1월 31일까지 제출"
_LATER_RE = re.compile(r"보고서|후기|소감문|결과물|정산|영수증")


def _line(text: str, found: _Found) -> str:
    end = text.find("\n", found.end)
    return text[text.rfind("\n", 0, found.start) + 1 : end if end >= 0 else len(text)]


def _openings(text: str, base: date) -> Iterator[_Found]:
    """신청이 열리는 날들."""
    for found in _dates(text, base):
        before, after = text[max(0, found.start - 60) : found.start].removesuffix("("), text[found.end :]
        alone = not (found.spanned or found.until)
        if alone and _OPEN_LABEL_RE.search(before):
            yield found
        elif found.opens or (alone and _STARTS_RE.match(after)):
            said = _REPLIES_RE.search(before)
            asks = (said and not _OTHER_TOPIC_RE.search(said[0])) or _TAKES_RE.match(after)
            if asks and (not _EVENT_RE.search(before) or _REPLY_WHEN_RE.search(before)):
                yield found


def find_deadline(title: str, body: str, published: str) -> str:
    return _read(title, body, published)[0]


def _read(title: str, body: str, published: str) -> tuple[str, list[_Found]]:
    """마감과, 마감이 학년마다 다르면 그 날짜들."""
    title, body = _packed(title), _packed(body)
    base = _base(published)

    def possible(found: _Found) -> bool:
        return base - timedelta(days=1) <= found.day <= base + timedelta(days=240)

    # 1. 제목: "(12. 22. ~ 1. 20.)", "(~11월 6일)", "(1/11(월) 오전 9시까지)"
    in_title: _Found | None = None
    for found in _dates(title, base):
        closed = _TITLE_END_RE.match(title, found.end)
        asks = bool(_TITLE_ASKS_RE.search(title))
        extended = closed and "연장" in closed[0] and asks
        due = closed and ("마감" in closed[0] or extended or _TITLE_DUE_RE.search(title[: found.start]))
        # "취업 특강(12/28 14:00~16:00)", "[12/28~30] 겨울 캠프"는 행사가 열리는 때다.
        held = found.whole and not found.until and _TITLE_EVENT_RE.search(title)
        if (held and not asks) or (found.whole and _EVENT_RE.search(title[: found.start])):
            continue
        ends = found.spanned and not found.oneday
        if possible(found) and not found.opens and (found.until or (closed and (ends or due))):
            if not held:
                # "(~12/23)"처럼 제목에는 날짜만 있고 본문에 "12. 23. 17:00까지"가 있으면 시각도 적는다.
                timed = None if found.time else _shown(find_deadline("", body, published), published)
                same = timed and timed[0] == found.day
                return _show(replace(found, time=timed[1]) if timed and same else found, base), []
            # "취업박람회 참가 신청(1/11~12)"은 행사 날짜일 수 있다. 본문에 더 이른 마감이 있으면 그쪽이다.
            in_title = found
            break

    def event(found: _Found) -> bool:
        """신청이 아니라 행사가 열리는 기간인가."""
        before = body[max(0, found.start - 60) : found.start]
        held = _HELD_RE.match(body, found.end)
        # "~까지 설문 조사를 진행합니다", "진행기간: ~까지 설문에 응답해 주세요"는 답을 받는 기간이다.
        asks = _REPLY_RE.match(held[0]) if held else _REPLY_RE.match(body, found.end)
        asks = asks or re.match(r"[^.\n]{0,90}(?:기한|기간)\s?내", body[found.end :])
        # "강의평가는 ~까지 진행합니다"도 그렇지만, "이메일 접수 1. 11.부터 1. 16.까지 교육을 진행합니다"는 아니다.
        if not (held and _HOLDS_RE.search(held[0])):
            asks = asks or _REPLIES_RE.search(before)
        # "특강 시간: 12. 22. 14:00부터 16:00까지"는 신청을 뜻하는 말이 없으면 행사 시각이다.
        return found.spanned and bool(held or found.oneday or _EVENT_RE.search(before)) and not asks

    def first_come(found: _Found) -> bool:
        return bool(re.match(r"[^\S\n]*\(?선착순(?!\s*마감)", body[found.end :]))

    def headed(label: re.Match[str]) -> bool:
        """이름 없는 "기간:"이 전시나 시상의 제목 아래 있는가."""
        for line in reversed(body[max(0, label.start() - 200) : label.start()].split("\n")):
            if re.search("[가-힣]{2}", line) and ":" not in line:
                return bool(_OTHER_HEADING_RE.search(line)) and not re.search(r"[다요][.!]?\s*$", line)
        return False

    # 2. 본문: 신청·접수를 뜻하는 말 바로 뒤의 날짜
    dates = [d for d in _dates(body, base) if possible(d)]
    ranked: list[tuple[int, int, _Found, list[_Found]]] = []
    labels = list(_LABEL_RE.finditer(body))
    if _CHANGE_TITLE_RE.search(title):
        labels += _CHANGE_LABEL_RE.finditer(body)
    if _BARE_TITLE_RE.search(title):
        labels += [each for each in _BARE_LABEL_RE.finditer(body) if not headed(each)]
    for label in labels:
        after = next((d for d in dates if d.start >= label.end() - 1), None)
        if after is None:
            continue
        between = _ITEM_RE.sub(" ", body[label.end() : after.start])
        grades = _GRADE_RE.search(between[:40])
        strong = bool(_STRONG_LABEL_RE.search(label[0]))
        if len(between) > (40 if grades else 24 if strong else 14) or _OTHER_RE.search(between):
            continue
        # "취소기간", "설문기간", "환불 신청기간"은 신청 날짜가 따로 없을 때만 마감으로 본다.
        bare = label.re is _BARE_LABEL_RE
        # "예비수강신청 안내"에 함께 적힌 "본수강신청: 5. 31. ~ 6. 4."는 다음 일정이다.
        later = "예비" in title and re.search(r"본\s?수강\s?\Z", body[max(0, label.start() - 5) : label.start()])
        minor = (
            bare
            or _MINOR_LABEL_RE.match(label[0])
            or _UNDO_RE.search(body, max(0, label.start() - 6), label.start())
            or re.match(r"(?:취소|철회)\s*[:：]", between)
        )
        if grades and (group := _by_grade(body, dates, after)):
            ranked.append((2 if minor else 0, label.start(), after, group))
            continue
        if not (grades and "학년" in grades[0]) and not _reaches(body, label, after.start, strong):
            continue
        # "신청기간: 12. 22. 10:00 (선착순)"도 여는 시각이다.
        opens = after.opens or (after.time and not (after.spanned or after.until) and first_come(after))
        if opens and not re.search(r"기한|마감|종료", label[0]):
            continue
        if strong or ((after.spanned or after.until) and not event(after)):
            ranked.append((4 if later else 3 if bare else 2 if minor else 0 if strong else 1, label.start(), after, []))
    best, group = min(ranked, key=lambda r: r[:2])[2:] if ranked else (None, [])
    if group:
        return BY_GRADE, group
    if best and re.search(r"휴\s?학?.{0,8}복\s?학|복\s?학?.{0,8}휴\s?학", title):
        # "휴학 신청: ~ 9. 28. / 복학 신청: ~ 9. 3." 늦은 날만 보여 주면 복학할 학생이 놓친다.
        # 군휴학이나 신청 취소의 날짜는 누구에게나 맞는 마감이 아니다.
        plain = re.compile(r"(?:^|[^가-힣]|일반\s?)[휴복]\s?학\s?\Z")
        kinds = [r[2] for r in ranked if r[0] < 2 and plain.search(body[max(0, r[1] - 8) : r[1]])]
        best = min(kinds or [best], key=lambda found: found.day)

    # 3. 그 밖의 "12월 31일까지"
    until = next((d for d in dates if d.until and not event(d)), None)
    if best and until and min(ranked, key=lambda r: r[:2])[0] == 3:
        # 이름 없는 "기간:"보다 "12. 28.까지 회신"이 이르면 그쪽이다. "12. 20.까지 가입한 학생"은 아니다.
        if re.match(r"[^.\n]{0,20}(?:회신|제출|신청|접수|송부|응답|보내|등록)", body[until.end :]):
            best = min(best, until, key=lambda found: found.day)
    last = best or until
    if last and not best and _LATER_RE.search(_line(body, last)) and any(_openings(body, base)):
        # 신청은 여는 때만 적혀 있고, 이 날짜는 뽑힌 뒤에 할 일이다.
        last = None
    if in_title and not (last and last.day < in_title.day):
        return _show(in_title, base), []
    if not last or best:
        return (_show(last, base) if last else ""), []
    if re.search(r"[1-6]\s*학년(?!\s*도)[^.\n]{0,12}$", body[: last.start]) and (group := _by_grade(body, dates, last)):
        return BY_GRADE, group
    return _show(last, base), []


def find_opening(title: str, body: str, published: str, today: date | None = None) -> str:
    """신청이 열리는 날 가운데 가장 이른 것. 이미 연 것은 뺀다."""
    base = _base(published)
    since = today or base
    days = [found for text in (_packed(title), _packed(body)) for found in _openings(text, base)]
    near = [found for found in days if since <= found.day <= base + timedelta(days=240)]
    return _show(min(near, key=lambda found: found.day), base) if near else ""


def opens_first(deadline: str, title: str, body: str, published: str, today: date) -> str:
    """마감보다 여는 날에 맞춰 알려야 하는 공지의 여는 날. 마감이 없거나 선착순이면 여는 날을 놓치면 끝나기도 한다."""
    closes = _shown(deadline, published) or _shown(find_deadline(title, body, published), published)
    if closes and "선착순" not in title + body:
        return ""
    opening = find_opening(title, body, published, today)
    opens = _shown(opening, published)
    return opening if opens and not (closes and closes[0] <= opens[0]) else ""


def act_by(deadline: str, title: str, body: str, published: str, today: date) -> str:
    """이날보다 늦게 알려 주면 소용이 없는 날."""
    known, by_grade = (deadline, []) if is_day(deadline, published) else _read(title, body, published)
    if by_grade:
        # 누구의 날짜인지는 원문에서 봐야 한다. 가장 이른 것에 맞춘다.
        left = [found for found in by_grade if found.day >= today]
        known = _show(min(left, key=lambda found: found.day), _base(published)) if left else ""
    return opens_first(deadline, title, body, published, today) or known


_PLAIN_RE = re.compile(
    r"부터|까지|이내|마감|신청|접수|제출|모집|지원|응모|등록|원서|서류|기한|기간|일시|일|[\s.,:()]"
)


def tidy(raw: str, published: str) -> str:
    """다른 데서 읽은 마감 문구를 같은 모양으로 적는다.

    날짜 하나로 다 읽은 때만 바꾼다. "예산 소진 시까지", "12. 28. ~ 31.", "1차·2차"처럼 남는 말이 있으면 빈 글자."""
    try:
        base = date.fromisoformat(published[:10])
    except ValueError:
        return ""
    raw = _packed(raw)
    dates = list(_dates(raw, base))
    rest = raw
    for found in reversed(dates):
        rest = rest[: found.start] + " " + rest[found.end :]
    if _PLAIN_RE.sub("", rest):
        return ""
    # "12. 28.부터 1. 5.까지"의 앞 날짜는 마감이 아니다.
    last = [d for d in dates if d.until or d.spanned] or [d for d in dates if not d.opens]
    return _show(last[0], base) if len({d.day for d in last}) == 1 else ""


_SHOWN_RE = re.compile(rf"(?:(\d{{4}})년 )?(\d{{1,2}})월 (\d{{1,2}})일\(([{WEEKDAYS}])\)\s*({_TIME})?")


def _shown(deadline: str | None, published: str | None) -> tuple[date, str] | None:
    """저장된 마감의 날짜와 시각. 예전 판이 원문 그대로 저장한 것도 읽는다."""
    if not deadline or not published:
        return None
    m = _SHOWN_RE.fullmatch(deadline) or _SHOWN_RE.fullmatch(tidy(deadline, published))
    if not m:
        return None
    try:
        year = int(m[1]) if m[1] else date.fromisoformat(published[:10]).year
        day = date(year, int(m[2]), int(m[3]))
    except ValueError:
        return None
    return day, m[5] or ""


def is_day(deadline: str | None, published: str | None) -> bool:
    """날짜로 읽히는 마감인가. "예산 소진 시까지"나 빈 글자는 아니다."""
    return _shown(deadline, published) is not None


def days_left(deadline: str, published: str, today: date) -> int | None:
    """find_deadline이 적은 마감까지 남은 날. 다른 형식의 글이면 None."""
    shown = _shown(deadline, published)
    return (shown[0] - today).days if shown else None


def _minutes(time: str) -> int | None:
    """"18:00", "18시", "오후 6시"는 같은 시각이다."""
    m = re.search(r"(\d{1,2})\s*(?::|시)\s*(\d{1,2})?", time)
    if not m:
        return {"정오": 720, "자정": 1440}.get(time)
    hour = int(m[1])
    if (hour <= 12 and time.startswith("밤")) or (hour < 12 and time.startswith(("오후", "낮"))):
        hour += 12
    return hour * 60 + int(m[2] or 0)


def conflict(a: tuple[str | None, str], b: tuple[str | None, str]) -> bool:
    """두 글의 (마감, 게시일)이 서로 다른 마감을 말하는가. 한쪽이 마감이나 시각을 적지 않았으면 다르다고 할 수 없다."""
    first, second = _shown(*a), _shown(*b)
    if not first or not second:
        return False
    times = {_minutes(time) for _, time in (first, second)} - {None}
    return first[0] != second[0] or len(times) > 1
