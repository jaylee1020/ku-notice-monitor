"""수정된 공지에서 무엇이 바뀌었는지 한 줄로 적는다. 다시 알릴 만큼 바뀌지 않았으면 빈 글자."""

import re
from difflib import SequenceMatcher

from .brief import clip
from .deadline import BY_GRADE, find_deadline, tidy

STORED_LEN = 2000
RSS_CUT_LEN = 270
_TRIVIAL_LEN = 15
_WEIGHTY_RE = re.compile(r"\d|취소|마감|연장|연기|중단|종료|불가|제외|가능|추가|변경|정정|대상|필수|않|없|못")


def _squeeze(text: str) -> tuple[str, list[int]]:
    """RSS와 상세 페이지는 띄어쓰기가 다르다. 빈칸을 빼고 견주고, 보여 줄 때는 원래 자리에서 옮긴다."""
    places = [i for i, char in enumerate(text) if not char.isspace()]
    return "".join(text[i] for i in places), places


def _is_cut(text: str) -> bool:
    """저장할 때 2000자에서, RSS는 300자에서 잘린다. RSS는 그 뒤에 태그를 지워 조금 더 짧다."""
    return len(text) >= STORED_LEN or RSS_CUT_LEN <= len(text) <= 310


def _body_change(old: str, new: str) -> str:
    before, old_places = _squeeze(old)
    after, new_places = _squeeze(new)
    if not before or not after:
        # 한쪽을 못 읽었으면 견줄 수 없다. 놓치는 것보다 한 번 더 알리는 게 낫다.
        return "" if before == after else "공지가 고쳐졌어요. 달라진 내용은 원문에서 확인해 주세요."
    # 짧은 쪽이 잘린 글이면 그 뒤쪽은 견주지 않는다. 다 읽은 글이면 끝에 덧붙인 말도 바뀐 점이다.
    cut = min(len(before), len(after)) if _is_cut(min(old, new, key=len)) else 0
    if cut and before[:cut] == after[:cut]:
        return ""
    if cut:
        before, after = before[: cut + 200], after[: cut + 200]
    after = after[: len(before) + 2000]
    added: list[str] = []
    removed: list[str] = []
    for op, a1, a2, b1, b2 in SequenceMatcher(None, before, after, autojunk=False).get_opcodes():
        at_end = cut and a2 == len(before) and b2 == len(after)
        if op == "equal" or (at_end and (a1 == a2 or b1 == b2)):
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


def _deadlines(title: str, body: str, published: str, other: str) -> set[str]:
    """본문에서 읽은 마감. 상대 글이 잘렸으면 같은 길이까지만 읽은 마감도 함께 준다."""
    found = {find_deadline(title, body, published)}
    if _is_cut(other) and len(other) < len(body):
        places = _squeeze(body)[1]
        length = len(_squeeze(other)[0])
        # 앞쪽에 몇 글자를 더하거나 빼면 날짜가 잘린 자리에 걸린다. 조금 더 읽은 것도 견준다.
        for end in (length, length + 40):
            found.add(find_deadline(title, body[: (places[:end] or [0])[-1] + 1], published))
    return found


def what_changed(old_title: str, old_body: str, new_title: str, new_body: str, published: str, known: str = "") -> str:
    """known은 이전 글을 처음 읽을 때 본문 전체에서 찾아 저장한 마감이다."""
    known = tidy(known, published)
    before = known or find_deadline(old_title, old_body, published)
    after = find_deadline(new_title, new_body, published)
    # 저장한 글은 잘려 있어서, 그 뒤에 적힌 마감이 새로 생긴 것처럼 보일 수 있다.
    seen = {known} | _deadlines(old_title, old_body, published, new_body)
    still = _deadlines(new_title, new_body, published, old_body)
    if before and after and BY_GRADE not in (before, after) and after not in seen and before not in still:
        return f"마감이 바뀌었어요: {before} → {after}"
    if "".join(old_title.split()) != "".join(new_title.split()):
        return f"제목이 바뀌었어요. 이전 제목: {clip(old_title, 80)}"
    return _body_change(old_body, new_body)
