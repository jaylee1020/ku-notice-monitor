"""수정된 공지에서 무엇이 바뀌었는지 한 줄로 적는다. 다시 알릴 만큼 바뀌지 않았으면 빈 글자."""

import re
import sqlite3
from collections import Counter
from difflib import SequenceMatcher

from .brief import clip
from .deadline import BY_GRADE, find_deadline, tidy

STORED_LEN = 2000  # 이만큼만 저장한다.
_NOTE = "✏️ "
EDITED = "[수정] "
_UNREAD = "공지가 고쳐졌어요. 달라진 내용은 원문에서 확인해 주세요."
_TRIVIAL_LEN = 3  # 말끝, 조사, 기호를 빼고 이보다 많이 바뀌면 알린다.
_NEAR = 12  # 바뀐 두 곳이 이만큼 가까우면 한 덩어리로 보여 준다.
_QUOTE_LEN = 80
_CONTEXT = 8  # 숫자나 낱말 가운데만 바뀌어도 그 말 전체를 견주도록 앞뒤 같은 글자를 이만큼 넣는다.
_CUT_TAIL = 12  # 잘린 글의 끝 이만큼을 다른 글에서 찾아, 두 글을 같은 자리까지만 견준다.
# 이 말이 바뀌면 한 글자 차이라도 알린다.
_WEIGHTY_RE = re.compile(
    r"\d+(?:\s*[천만억])?|(?<![A-Za-z])[A-F][+0]?(?![A-Za-z])|(?<![가-힣])안(?=\s)|취소|마감|연장|연기|중단|종료|불가능|불가|가능|제외|추가|변경|정정|대상|필수|않|없|못|"
    r"재학|휴학|복학|졸업|수료|신입|편입|대학원|석사|박사|외국인|유학생|학부생|전교생|누구나|교직원|남학생|여학생|"
    r"온라인|오프라인|비대면|대면|방문|우편|이메일|"
    r"오전|오후|[월화수목금토일]요일|(?<![.!?\n])(?<![.!?\n]\s)이상|이하|이내|미만|초과|무료|유료"
)
# 이 항목에 적힌 말도 그렇다. "공학관"과 "신공학관"은 다른 곳이다.
_FIELD_RE = re.compile(
    r"(?:장소|위치(?![한하])|제출처|접수처|집결지?|서류|준비물|방법|자격|대상)(?![가-힣]{2})(?:[^\n]{0,60}|\s*\n[^\n]{0,20})$"
)
# 바뀌어도 뜻이 같은 인사말과 말끝.
_MANNER_RE = re.compile(
    r"안녕하(?:세요|십니까)|감사합니다|고맙습니다|(?<![\w)%+] )(?<![\w)%+])이상입니다|"
    r"(?:많은\s*)?(?:(?:관심|참여|신청|이용|양해)\s*)?(?:[과와]\s*(?:관심|참여)\s*)?(?:[을를]\s*)?"
    r"(?:부탁\s?드립니다|부탁\s?드려요|바랍니다)|"
    r"(?<=[가-힣])(?:입니다|이에요|이예요|예요|합니다|해요|하세요|하십시오|됩니다|돼요|습니다|어요|아요|립니다|려요|"
    r"해\s?주세요|하시기\s?바랍니다|해\s?주시기\s?바랍니다)(?![가-힣])"
)
_PARTICLE_RE = re.compile(r"에서|으로|이며|에|로|은|는|이|가|을|를|의|과|와|임")


def _squeeze(text: str, skip: re.Pattern[str] | None = None) -> tuple[str, list[int]]:
    """RSS와 상세 페이지는 띄어쓰기가 다르다. 빈칸을 빼고 견주고, 보여 줄 때는 원래 자리에서 옮긴다."""
    skipped = {i for m in skip.finditer(text) for i in range(*m.span())} if skip else set()
    places = [i for i, char in enumerate(text) if not char.isspace() and i not in skipped]
    return "".join(text[i] for i in places), places


def _is_cut(text: str, other: str, known: bool | None) -> bool:
    """RSS는 태그까지 세어 300자에서 자른다. 기록이 없는 옛 글은 길이로 짐작한다."""
    if known is not None:
        return known
    return len(text) <= 310 and (len(text) >= 200 or len(other) > len(text) + 100)


def _weight(text: str, places: list[int], first: int, last: int) -> Counter[str]:
    """원래 글에서 센다. 빈칸을 뺀 글에서는 "학생이 하루"가 "이하"로 읽힌다."""
    return Counter(_WEIGHTY_RE.findall(text[places[first] : places[last - 1] + 1])) if last > first else Counter()


def _letters(text: str, places: list[int], first: int, last: int) -> str:
    """바뀐 말에서 기호와, 낱말 끝에 붙은 조사를 뺀 것."""
    changed = "".join(text[i] for i in places[first:last])
    if last > first and _PARTICLE_RE.fullmatch(changed) and not re.match(r"\w", text[places[last - 1] + 1 :]):
        return ""
    return re.sub(r"[^\w+]|_", "", changed)


def _words(text: str, places: list[int], first: int, last: int) -> tuple[int, int]:
    """빈칸을 뺀 자리 first~last를 원래 글의 자리로 옮기고 그 낱말의 처음과 끝까지 넓힌다."""
    low, high = places[first], places[last - 1] + 1
    start = max(text.rfind(" ", 0, low), text.rfind("\n", 0, low)) + 1
    tail = re.search(r"\s", text[high:])
    end = high + tail.start() if tail else len(text)
    if end - start > _QUOTE_LEN:
        # 긴 링크 가운데가 바뀌었으면 바뀐 자리의 둘레만 보여 준다.
        return max(start, low - 20), min(end, high + 20)
    return start, end


def _end(text: str, places: list[int], last: int) -> int:
    """last 앞까지의 끝 자리. 견주지 않은 말끝("합니다")이 이어 붙어 있으면 그 끝까지."""
    end = places[last - 1] + 1
    gap = re.match(r"\S*", text[end : places[last] if last < len(places) else len(text)])
    return end + (gap.end() if gap else 0)


def _slide(text: str, places: list[int], first: int, last: int, left: int, right: int) -> tuple[int, int, int]:
    """통째로 넣거나 뺀 말을 낱말 단위에 맞춘다. 마지막 값은 앞뒤에 있는 줄바꿈 수, 맞추지 못했으면 -1.

    "- 재학생", "- 휴학생"처럼 비슷한 줄이 이어지면 "학생\\n- 휴"가 빠졌다고 나온다. 같은 글자만큼 밀면
    "- 휴학생"이 된다. left와 right는 양쪽에서 똑같은 글자 수.
    """
    low = high = 0
    while -low < left and text[places[first + low - 1]] == text[places[last + low - 1]]:
        low -= 1
    while high < right and text[places[first + high]] == text[places[last + high]]:
        high += 1
    fits = []
    for shift in range(low, high + 1):
        start, end = places[first + shift], _end(text, places, last + shift)
        before, after = text[start - 1 : start] or "\n", text[end : end + 1] or "\n"
        if before.isspace() and after.isspace():
            fits.append(((before + after).count("\n"), -abs(shift), shift))
    if not fits:
        return first, last, -1
    breaks, _, shift = max(fits)
    return first + shift, last + shift, breaks


def _in_context(text: str, start: int, end: int) -> tuple[int, int]:
    """"75학점"만 보이면 무엇이 바뀌었는지 모른다. 짧은 말은 같은 줄의 앞말과 뒷말을 붙인다."""
    left = text.rfind("\n", 0, start) + 1
    right = text.find("\n", end) if "\n" in text[end:] else len(text)
    if end - start < 20:
        words = [m.start() + left for m in re.finditer(r"\S+", text[left:start])]
        start = min((w for w in words if start - w <= 16), default=start)
        ends = [m.end() + end for m in re.finditer(r"\S+", text[end:right])]
        end = max((e for e in ends if e - end <= 8), default=end)
    return start, end


def _same_length(cut: str, whole: str) -> int:
    """잘린 글(cut)의 끝이 다른 글(whole)에서는 어디까지인지. 찾지 못하면 0."""
    tail = cut[-_CUT_TAIL:]
    ends = [m.start() + len(tail) for m in re.finditer(f"(?={re.escape(tail)})", whole)]
    return min(ends, key=lambda end: abs(end - len(cut)), default=0)


def _body_change(old: str, new: str, old_cut: bool, new_cut: bool) -> str:
    before, old_places = _squeeze(old)
    after, new_places = _squeeze(new)
    if not before or not after:
        # 한쪽을 못 읽었으면 견줄 수 없다. 놓치는 것보다 한 번 더 알리는 게 낫다.
        return "" if before == after else _UNREAD
    # 잘린 글의 뒤쪽은 견주지 않는다. 다 읽은 글이면 끝에 덧붙이거나 뺀 말도 바뀐 점이다.
    if (old_cut and after.startswith(before)) or (new_cut and before.startswith(after)):
        return ""
    if old_cut and (length := _same_length(before, after)):
        new = new[: new_places[length - 1] + 1]
    elif new_cut and (length := _same_length(after, before)):
        old = old[: old_places[length - 1] + 1]
    before, old_places = _squeeze(old, _MANNER_RE)
    after, new_places = _squeeze(new, _MANNER_RE)
    if not before or not after:
        return "" if before == after else _UNREAD
    after = after[: len(before) + (200 if old_cut else 2000)]
    ops = SequenceMatcher(None, before, after, autojunk=False).get_opcodes()
    same = [a2 - a1 if op == "equal" else 0 for op, a1, a2, _, _ in ops] + [0]
    # 첫 값은 보여 줄 차례: 숫자나 중요한 말 0, 장소 같은 항목에 적힌 말 1, 나머지 2.
    spans: list[tuple[int, int, int]] = []
    dropped: list[tuple[int, str]] = []
    amount = 0
    for i, (op, a1, a2, b1, b2) in enumerate(ops):
        at_end = a2 == len(before) and b2 == len(after)
        if op == "equal" or (at_end and ((op == "insert" and old_cut) or (op == "delete" and new_cut))):
            continue
        letters = _letters(old, old_places, a1, a2) + _letters(new, new_places, b1, b2)
        amount += len(letters)
        # 앞뒤로 같은 글자를 똑같이 넣고 견준다. "201호에서"가 "201호"가 된 것은 번호가 바뀐 게 아니다.
        left, right = min(same[i - 1], _CONTEXT), min(same[i + 1], _CONTEXT)
        rank = 2
        if _weight(old, old_places, a1 - left, a2 + right) != _weight(new, new_places, b1 - left, b2 + right):
            rank = 0
        elif letters and _FIELD_RE.search(new[: new_places[b1]] if op == "insert" else old[: old_places[a1]]):
            rank = 1
        if op == "delete":
            a1, a2, breaks = _slide(old, old_places, a1, a2, same[i - 1], same[i + 1])
            gone = old[old_places[a1] : _end(old, old_places, a2)]
            if breaks == 2 or (breaks >= 0 and len(gone) >= 10):
                dropped.append((rank, gone))
                continue
            # 낱말 하나나 그 일부가 빠졌으면 고쳐진 자리를 보여 줘야 알아본다.
            b1, b2 = max(0, b1 - 1), max(b2, 1)
        elif op == "insert":
            b1, b2, _ = _slide(new, new_places, b1, b2, same[i - 1], same[i + 1])
        start, end = _words(new, new_places, b1, b2)
        near = bool(spans) and start - spans[-1][2] <= _NEAR and "\n" not in new[spans[-1][2] : start]
        if near and end - spans[-1][1] <= _QUOTE_LEN:
            # "3번 창구"가 "5번 창구로 변경"이 되면 "5번"과 "창구로 변경"을 떼지 않는다.
            # 더 길게 이으면 뒤에 나오는 날짜가 줄임표에 가려진다.
            spans[-1] = (min(rank, spans[-1][0]), min(start, spans[-1][1]), max(end, spans[-1][2]))
        else:
            spans.append((rank, start, end))
    if amount <= _TRIVIAL_LEN and all(rank == 2 for rank, *_ in [*spans, *dropped]):
        return ""
    # 긴 말 하나만 보이면 다른 곳에서 바뀐 날짜나 번호를 놓친다. 뜻이 큰 말은 세 곳까지 적는다.
    found = [(rank, start - end, start, end, "") for rank, start, end in spans]
    found += [(rank, -len(text), len(new), len(new), text) for rank, text in dropped]
    found.sort()
    big = sum(rank < 2 for rank, *_ in found)
    best = found[: max(2, min(3, big))]
    ranges: list[tuple[int, int]] = []
    for start, end in sorted(_in_context(new, start, end) for _, _, start, end, text in best if not text):
        if ranges and start < ranges[-1][1]:
            # 두 곳의 앞뒤 말이 겹치면 한 번만 적는다.
            first, last = ranges[-1]
            if end - first <= _QUOTE_LEN:
                ranges[-1] = (first, max(end, last))
                continue
            if last - first <= _QUOTE_LEN:
                start = last
        ranges.append((start, end))
    quotes = [f"“{clip(new[start:end], _QUOTE_LEN)}”" for start, end in ranges]
    lost = [f"“{clip(text, _QUOTE_LEN)}”" for *_, text in best if text]
    note = f"본문이 바뀌었어요: {', '.join(dict.fromkeys(quotes))}" if quotes else ""
    more = f"그 밖에 {big - 3}곳이 더 바뀌었어요" if big > 3 else ""
    return ". ".join(filter(None, [note, f"본문에서 빠졌어요: {', '.join(lost)}" if lost else "", more]))


def _deadlines(title: str, body: str, published: str, other: str, other_cut: bool) -> set[str]:
    """본문에서 읽은 마감. 상대 글이 잘렸으면 같은 길이까지만 읽은 마감도 함께 준다."""
    found = {find_deadline(title, body, published)}
    if other_cut and len(other) < len(body):
        places = _squeeze(body)[1]
        length = len(_squeeze(other)[0])
        # 앞쪽에 몇 글자를 더하거나 빼면 날짜가 잘린 자리에 걸린다. 조금 더 읽은 것도 견준다.
        for end in (length, length + 40):
            found.add(find_deadline(title, body[: (places[:end] or [0])[-1] + 1], published))
    return found


def with_note(change: str, summary: str) -> str:
    return f"{_NOTE}{change}\n{summary}".strip()


def without_note(summary: str) -> str:
    return summary.partition("\n")[2] if summary.startswith(_NOTE) else summary


def what_changed(
    old_title: str,
    old_body: str,
    new_title: str,
    new_body: str,
    published: str,
    known: str = "",
    old_cut: bool | None = None,
    new_cut: bool | None = None,
    known_now: str = "",
) -> str:
    """known과 known_now는 이전 글과 새 글을 본문 전체로 읽었을 때 저장한 마감, cut은 본문이 앞부분만 있는지다."""
    old_cut = len(old_body) >= STORED_LEN or _is_cut(old_body, new_body, old_cut)
    new_cut = _is_cut(new_body, old_body, new_cut)
    known = tidy(known, published)
    before = known or find_deadline(old_title, old_body, published)
    after = find_deadline(new_title, new_body, published) or tidy(known_now, published)
    # 저장한 글은 잘려 있어서, 그 뒤에 적힌 마감이 새로 생긴 것처럼 보일 수 있다.
    seen = {known} | _deadlines(old_title, old_body, published, new_body, new_cut)
    still = _deadlines(new_title, new_body, published, old_body, old_cut)
    if before and after and BY_GRADE not in (before, after) and after not in seen and before not in still:
        return f"마감이 바뀌었어요: {before} → {after}"
    if "".join(old_title.split()) != "".join(new_title.split()):
        return f"제목이 바뀌었어요. 이전 제목: {clip(old_title, 80)}"
    return _body_change(old_body, new_body, old_cut, new_cut)


def change_since(seen: sqlite3.Row, now: sqlite3.Row, unsure: str = _UNREAD) -> str:
    """저장한 두 글을 견준다. 학생이 마지막으로 본 글로 되돌아왔으면 빈 글자."""
    if seen["fingerprint"] and seen["fingerprint"] == now["fingerprint"]:
        return ""
    cut = [True if len(row["body"] or "") >= STORED_LEN else row["cut"] for row in (seen, now)]
    change = what_changed(
        seen["title"].removeprefix(EDITED),
        seen["body"] or "",
        now["title"].removeprefix(EDITED),
        now["body"] or "",
        now["published"] or "",
        known=seen["deadline"] or "",
        old_cut=cut[0],
        new_cut=cut[1],
        known_now=now["deadline"] or "",
    )
    # 끝까지 저장하지 못한 글은 뒤쪽이 바뀌었을 수 있다.
    return change or (unsure if any(cut) else "")
