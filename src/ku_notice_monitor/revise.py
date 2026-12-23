"""수정된 공지에서 무엇이 바뀌었는지 한 줄로 적는다. 다시 알릴 만큼 바뀌지 않았으면 빈 글자."""

import re
from difflib import SequenceMatcher

from .brief import clip
from .deadline import BY_GRADE, find_deadline, tidy

STORED_LEN = 2000  # 이만큼만 저장한다.
_NOTE = "✏️ "
_MOVED_RE = re.compile(r"마감이 바뀌었어요: (.+) → (.+)")
_TRIVIAL_LEN = 15
_WEIGHTY_RE = re.compile(r"\d|취소|마감|연장|연기|중단|종료|불가|제외|가능|추가|변경|정정|대상|필수|않|없|못")


def _squeeze(text: str) -> tuple[str, list[int]]:
    """RSS와 상세 페이지는 띄어쓰기가 다르다. 빈칸을 빼고 견주고, 보여 줄 때는 원래 자리에서 옮긴다."""
    places = [i for i, char in enumerate(text) if not char.isspace()]
    return "".join(text[i] for i in places), places


def _is_cut(text: str, other: str, known: bool | None) -> bool:
    """RSS는 태그까지 세어 300자에서 자른다. 기록이 없는 옛 글은 길이로 짐작한다."""
    if known is not None:
        return known
    return len(text) <= 310 and (len(text) >= 200 or len(other) > len(text) + 100)


def _body_change(old: str, new: str, old_cut: bool, new_cut: bool) -> str:
    before, old_places = _squeeze(old)
    after, new_places = _squeeze(new)
    if not before or not after:
        # 한쪽을 못 읽었으면 견줄 수 없다. 놓치는 것보다 한 번 더 알리는 게 낫다.
        return "" if before == after else "공지가 고쳐졌어요. 달라진 내용은 원문에서 확인해 주세요."
    # 잘린 글의 뒤쪽은 견주지 않는다. 다 읽은 글이면 끝에 덧붙이거나 뺀 말도 바뀐 점이다.
    if (old_cut and after.startswith(before)) or (new_cut and before.startswith(after)):
        return ""
    after = after[: len(before) + (200 if old_cut else 2000)]
    added: list[str] = []
    removed: list[str] = []
    for op, a1, a2, b1, b2 in SequenceMatcher(None, before, after, autojunk=False).get_opcodes():
        at_end = a2 == len(before) and b2 == len(after)
        if op == "equal" or (at_end and ((op == "insert" and old_cut) or (op == "delete" and new_cut))):
            continue
        if a2 > a1:
            removed.append(old[old_places[a1] : old_places[a2 - 1] + 1])
        if b2 > b1:
            # 바뀐 글자만 보여 주면 알아볼 수 없으니 그 낱말의 처음과 끝까지 넓힌다.
            start, end = new_places[b1], new_places[b2 - 1] + 1
            start = max(new.rfind(" ", 0, start), new.rfind("\n", 0, start)) + 1
            tail = re.search(r"\s", new[end:])
            added.append(new[start : end + tail.start() if tail else len(new)])
    changed = " ".join(added + removed)
    if len(changed) <= _TRIVIAL_LEN and not _WEIGHTY_RE.search(changed):
        return ""
    if added:
        return f"본문이 바뀌었어요: “{clip(max(added, key=len), 80)}”"
    return f"본문에서 빠졌어요: “{clip(max(removed, key=len), 80)}”"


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


def _split_note(summary: str) -> tuple[str, str]:
    first, _, rest = summary.partition("\n")
    return (first.removeprefix(_NOTE), rest) if first.startswith(_NOTE) else ("", summary)


def since_last_seen(summary: str, unsent: list[tuple[str, str]]) -> str:
    """학생이 마지막으로 본 글부터 바뀐 점을 모두 적는다. unsent는 고친 글로 갈음해 보내지 않은 앞의 글이다."""
    if not unsent:
        return summary
    note, rest = _split_note(summary)
    if any("#rev:" not in key for key, _ in unsent):
        return rest  # 처음 올라온 글도 받지 못했다. 바뀐 점을 알릴 까닭이 없다.
    moved: list[str] = []
    others: list[str] = []
    for each in (*(_split_note(old)[0] for _, old in unsent), note):
        found = _MOVED_RE.fullmatch(each)
        if found:
            moved = [moved[0] if moved else found[1], found[2]]
        elif each:
            others.append(each)
    if moved and moved[0] != moved[1]:
        others.insert(0, f"마감이 바뀌었어요: {moved[0]} → {moved[1]}")
    return "\n".join([*(_NOTE + each for each in dict.fromkeys(others)), rest]).strip()


def what_changed(
    old_title: str,
    old_body: str,
    new_title: str,
    new_body: str,
    published: str,
    known: str = "",
    old_cut: bool | None = None,
    new_cut: bool | None = None,
) -> str:
    """known은 이전 글을 본문 전체로 읽었을 때 저장한 마감, cut은 본문이 앞부분만 있는지다."""
    old_cut = len(old_body) >= STORED_LEN or _is_cut(old_body, new_body, old_cut)
    new_cut = _is_cut(new_body, old_body, new_cut)
    known = tidy(known, published)
    before = known or find_deadline(old_title, old_body, published)
    after = find_deadline(new_title, new_body, published)
    # 저장한 글은 잘려 있어서, 그 뒤에 적힌 마감이 새로 생긴 것처럼 보일 수 있다.
    seen = {known} | _deadlines(old_title, old_body, published, new_body, new_cut)
    still = _deadlines(new_title, new_body, published, old_body, old_cut)
    if before and after and BY_GRADE not in (before, after) and after not in seen and before not in still:
        return f"마감이 바뀌었어요: {before} → {after}"
    if "".join(old_title.split()) != "".join(new_title.split()):
        return f"제목이 바뀌었어요. 이전 제목: {clip(old_title, 80)}"
    return _body_change(old_body, new_body, old_cut, new_cut)
