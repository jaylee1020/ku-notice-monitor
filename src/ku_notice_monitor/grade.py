"""해마다 바뀌는 학년을 따라간다.

학년은 가입할 때 한 번 묻는다. 3월이 지나면 틀린 값이 되므로 한 번 확인을 부탁하고,
답하기 전에는 두 학년의 공지를 모두 보낸다."""

import json
import re
import sqlite3
import time
from datetime import date, datetime, timedelta

from .messages import reply
from .store import KST

# year_of를 저장하기 전에 가입한 사람과 옛 DB에서 옮겨 온 사람은 2026학년도에 학년을 적었다.
_FIRST_YEAR = 2026
_ASK_HOURS = (10, 21)


def school_year(day: date) -> int:
    return day.year - (day.month < 3)


def _told(p: dict) -> int:
    value = p.get("year_of")
    return value if isinstance(value, int) else _FIRST_YEAR


def _number(p: dict) -> int | None:
    m = re.fullmatch(r"([1-6])\s*학년", str(p.get("year") or "").strip())
    return int(m[1]) if m else None


def possible(p: dict, published: str) -> list[dict]:
    """공지가 올라온 학년도에 이 사람이 다닐 수 있는 학년마다 하나씩. 적은 학년이 먼저다."""
    year = _number(p)
    if year is None or not re.match(r"20\d\d-\d\d-\d\d", published):
        return [p]
    behind = int(published[:4]) - (published[5:7] < "03") - _told(p)
    return [p, *({**p, "year": f"{y}학년"} for y in range(year + 1, min(year + behind, 6) + 1))]


def _question(p: dict, now_year: int) -> dict:
    year = _number(p) or 1
    behind = now_year - _told(p)
    top = {"건축대학": 5, "수의과대학": 6}.get(str(p.get("college") or ""), 4)
    options = []
    if year < top:
        options.append((f"{min(year + behind, top)}학년이 됐어요", f"grade:up:{now_year}"))
    options.append((f"그대로 {year}학년이에요", f"grade:keep:{now_year}"))
    if year >= 4 or p.get("status") == "졸업예정":
        options.append(("졸업했어요", f"grade:left:{now_year}"))
    options.append(("학적 바꾸기", "field:status"))
    state = f" · {p['status']}" if p.get("status") else ""
    return reply(
        f"🌱 {now_year}학년도가 시작됐어요.\n지금 {year}학년{state}으로 저장돼 있어요. 올해는 몇 학년이세요?\n\n"
        "답하기 전까지는 놓치는 공지가 없도록 두 학년의 공지를 모두 보내드려요.",
        *options,
    )


def _due(now: datetime) -> float:
    first, last = _ASK_HOURS
    if first <= now.hour < last:
        return 0.0
    day = now.date() + timedelta(days=now.hour >= last)
    return datetime(day.year, day.month, day.day, first, tzinfo=KST).timestamp()


def ask(db: sqlite3.Connection, now: float | None = None) -> int:
    """새 학년도에 한 번씩 학년을 묻는다. mail에 넣으므로 다시 불러도 한 사람에게 한 번만 간다."""
    local = datetime.fromtimestamp(time.time() if now is None else now, KST)
    year = school_year(local.date())
    if year <= _FIRST_YEAR:
        return 0
    key = f"grade:{year}"
    rows = []
    for row in db.execute(
        """select chat,profile from people where state='active' and profile is not null and not exists(
           select 1 from mail join posts on posts.id=mail.post where mail.chat=people.chat and posts.key=?)""",
        (key,),
    ):
        try:
            p = json.loads(row["profile"])
        except ValueError:
            continue
        if isinstance(p, dict) and _number(p) and _told(p) < year and p.get("status") != "졸업":
            rows.append((row["chat"], json.dumps(_question(p, year), ensure_ascii=False), _due(local)))
    if not rows:
        return 0
    with db:
        db.execute(
            "insert or ignore into posts(key,title,board,published) values(?,'','학년 확인',?)",
            (key, local.date().isoformat()),
        )
        post = db.execute("select id from posts where key=?", (key,)).fetchone()["id"]
        db.executemany(
            "insert or ignore into mail(chat,post,reason,payload,due) values(?,?,'',?,?)",
            [(chat, post, payload, due) for chat, payload, due in rows],
        )
    return len(rows)


def answer(db: sqlite3.Connection, uid: int, p: dict, data: str) -> dict:
    choice, asked = re.fullmatch(r"grade:(up|keep|left):(20\d\d)", data).groups()  # type: ignore[union-attr]
    year, asked_year = _number(p), int(asked)
    profile_button = ("내 정보", "/profile")
    if year is None or _told(p) >= asked_year:
        return reply("이미 확인한 내용이에요. 바꾸려면 내 정보에서 고쳐 주세요.", profile_button)
    updated = {**p, "year_of": asked_year}
    if choice == "up":
        updated["year"] = f"{min(year + asked_year - _told(p), 6)}학년"
    elif choice == "left":
        updated["status"] = "졸업"
    db.execute("update people set profile=? where chat=?", (json.dumps(updated, ensure_ascii=False), uid))
    if choice == "left":
        return reply(
            "졸업을 축하해요! 학적을 졸업으로 바꿨어요. 이제 졸업생도 볼 수 있는 공지만 보내드려요.",
            ("알림 설정", "/settings"),
            profile_button,
        )
    return reply(
        f"고마워요. {updated['year']}으로 맞춰 보내드릴게요. 휴학이나 복학을 했다면 학적도 바꿔 주세요.",
        ("학적 바꾸기", "field:status"),
        ("맞춤 공지 보기", "personal"),
        profile_button,
    )
