"""수정된 공지에서 무엇이 바뀌었는지 한 줄로 적는다. 다시 알릴 만큼 바뀌지 않았으면 빈 글자."""

import re
from difflib import SequenceMatcher

from .brief import clip
from .deadline import find_deadline

_TRIVIAL_LEN = 15
_WEIGHTY_RE = re.compile(r"\d|취소|마감|연장|연기|중단|종료|불가|제외|가능|추가|변경|정정|대상|필수|않|없|못")


def _squeeze(text: str) -> tuple[str, list[int]]:
    """RSS와 상세 페이지는 띄어쓰기가 다르다. 빈칸을 빼고 견주고, 보여 줄 때는 원래 자리에서 옮긴다."""
    places = [i for i, char in enumerate(text) if not char.isspace()]
    return "".join(text[i] for i in places), places


def _body_change(old: str, new: str) -> str:
    before, old_places = _squeeze(old)
    after, new_places = _squeeze(new)
    if not before or not after:
        # 한쪽을 못 읽었으면 견줄 수 없다. 놓치는 것보다 한 번 더 알리는 게 낫다.
        return "" if before == after else "공지가 고쳐졌어요. 달라진 내용은 원문에서 확인해 주세요."
    # 저장한 글은 잘려 있을 수 있다. 그 뒤쪽은 견주지 않는다.
    cut = min(len(before), len(after)) if max(len(before), len(after)) >= 200 else 0
    if cut and before[:cut] == after[:cut]:
        return ""
    if cut:
        before, after = before[: cut + 200], after[: cut + 200]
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


def what_changed(old_title: str, old_body: str, new_title: str, new_body: str, published: str) -> str:
    before = find_deadline(old_title, old_body, published)
    after = find_deadline(new_title, new_body, published)
    if after and before and after != before:
        return f"마감이 바뀌었어요: {before} → {after}"
    if "".join(old_title.split()) != "".join(new_title.split()):
        return f"제목이 바뀌었어요. 이전 제목: {clip(old_title, 80)}"
    return _body_change(old_body, new_body)
