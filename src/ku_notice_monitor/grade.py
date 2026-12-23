"""해마다 바뀌는 학년을 따라간다.

학년은 가입할 때 한 번 묻는다. 3월이 지나면 틀린 값이 되므로 한 번 확인을 부탁하고,
답하기 전에는 다닐 수 있는 학년의 공지를 모두 보낸다."""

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


def told(p: dict) -> int:
    """학년을 적거나 확인한 학년도."""
    value = p.get("year_of")
    return value if isinstance(value, int) else _FIRST_YEAR


def _number(p: dict) -> int | None:
    m = re.fullmatch(r"([1-6])\s*학년", str(p.get("year") or "").strip())
    return int(m[1]) if m else None


def _grades(p: dict, now_year: int) -> list[int]:
    """그 학년도에 다닐 수 있는 학년. 휴학했을 수도 있으니 적은 학년부터 한 해씩 올린 학년까지다."""
    year = _number(p)
    if year is None:
        return []
    top = {"건축대학": 5, "수의과대학": 6}.get(str(p.get("college") or ""), 4)
    behind = 0 if p.get("status") == "졸업" else now_year - told(p)
    return [year, *range(year + 1, min(year + behind, top) + 1)]


def possible(p: dict, published: str) -> list[dict]:
    """공지가 올라온 학년도에 다닐 수 있는 학년마다 하나씩. 적은 학년이 먼저다."""
    if not re.match(r"20\d\d-\d\d-\d\d", published):
        return [p]
    grades = _grades(p, int(published[:4]) - (published[5:7] < "03"))
    return [p, *({**p, "year": f"{y}학년"} for y in grades[1:])]


def question(p: dict, today: date, note: str = "") -> dict | None:
    """새 학년도에 아직 확인하지 않은 사람에게 보여 줄 질문. 물을 필요가 없으면 None."""
    now_year = school_year(today)
    if not _number(p) or told(p) >= now_year or p.get("status") == "졸업":
        return None
    year, *later = _grades(p, now_year)
    options = [(f"{y}학년이 됐어요", f"grade:{y}:{now_year}") for y in later]
    options.append((f"그대로 {year}학년이에요", f"grade:{year}:{now_year}"))
    if year + len(later) >= 4 or p.get("status") == "졸업예정":
        options.append(("졸업했어요", f"grade:left:{now_year}"))
    options.append(("학적 바꾸기", "field:status"))
    state = f" · {p['status']}" if p.get("status") else ""
    until = ""
    if later:
        both = "·".join(str(y) for y in (year, *later))
        until = f"\n\n답하기 전까지는 놓치는 공지가 없도록 {both}학년 공지를 모두 보내드려요."
    return reply(
        f"{note}🌱 {now_year}학년도가 시작됐어요.\n지금 {year}학년{state}으로 저장돼 있어요. "
        f"올해는 몇 학년이세요?{until}",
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
    # 차단한 사이 포기한 질문은 돌아온 뒤에 다시 보낸다.
    for row in db.execute(
        """select chat,profile from people where state='active' and profile is not null and not exists(
           select 1 from mail join posts on posts.id=mail.post
           where mail.chat=people.chat and posts.key=? and (mail.sent is not null or mail.attempts<8))""",
        (key,),
    ):
        try:
            p = json.loads(row["profile"])
        except ValueError:
            continue
        if isinstance(p, dict) and (asking := question(p, local.date())):
            rows.append((row["chat"], json.dumps(asking, ensure_ascii=False), _due(local)))
    if not rows:
        return 0
    with db:
        db.execute(
            "insert or ignore into posts(key,title,board,published) values(?,'','학년 확인',?)",
            (key, local.date().isoformat()),
        )
        post = db.execute("select id from posts where key=?", (key,)).fetchone()["id"]
        db.executemany(
            """insert into mail(chat,post,reason,payload,due) values(?,?,'',?,?)
               on conflict(chat,post) do update set payload=excluded.payload, due=excluded.due, attempts=0""",
            [(chat, post, payload, due) for chat, payload, due in rows],
        )
    return len(rows)


def answer(db: sqlite3.Connection, uid: int, p: dict, data: str) -> dict:
    _, choice, asked = data.split(":")
    profile_button = ("내 정보", "/profile")
    if not _number(p) or told(p) >= int(asked):
        return reply("이미 확인한 내용이에요. 바꾸려면 내 정보에서 고쳐 주세요.", profile_button)
    updated = {**p, "year_of": int(asked)}
    if choice == "left":
        updated["status"] = "졸업"
    else:
        updated["year"] = f"{choice}학년"
    db.execute("update people set profile=? where chat=?", (json.dumps(updated, ensure_ascii=False), uid))
    if choice == "left":
        return reply(
            "졸업을 축하해요! 학적을 졸업으로 바꿨어요. 이제 졸업생도 볼 수 있는 공지만 보내드려요.",
            ("알림 설정", "/settings"),
            profile_button,
        )
    return reply(
        f"고마워요. {choice}학년으로 맞춰 보내드릴게요. 휴학이나 복학을 했다면 학적도 바꿔 주세요.",
        ("학적 바꾸기", "field:status"),
        ("맞춤 공지 보기", "personal"),
        profile_button,
    )
