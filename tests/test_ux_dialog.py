import json

import pytest

from ku_notice_monitor.dialog import COMMANDS, MAX_EXCLUDE_LEN, MAX_EXCLUDES, _normalize_major, handle
from ku_notice_monitor.select import Facts, Notice, match
from ku_notice_monitor.store import connect


@pytest.fixture
def db():
    conn = connect(":memory:")
    yield conn
    conn.close()


def msg(text: str, *, button: bool = False, uid: int = 1, mid: int | None = None) -> dict:
    chat = {"type": "private", "id": uid}
    m: dict[str, object] = {"chat": chat, "text": text}
    if mid is not None:
        m["message_id"] = mid
    if button:
        return {"callback_query": {"from": chat, "message": m, "data": text, "id": "cb"}}
    return {"message": m}


def flat_buttons(res: dict) -> list[dict]:
    markup = res.get("reply_markup") or {}
    return [btn for row in markup.get("inline_keyboard", []) for btn in row]


def callback_datas(res: dict) -> list[str]:
    return [str(b["callback_data"]) for b in flat_buttons(res) if "callback_data" in b]


def send(db, text: str, *, button: bool = False, uid: int = 1, mid: int | None = None) -> dict:
    out = handle(db, msg(text, button=button, uid=uid, mid=mid))
    assert out is not None
    return out[1]


# ---------------------------------------------------------------------------
# 1. Onboarding step progress, back, cancel, keep
# ---------------------------------------------------------------------------


def test_onboarding_progress_back_and_cancel(db):
    start = send(db, "/start")
    assert "안녕" in start["text"]
    assert "edit" in callback_datas(start)

    # Step 1 [1/5]: cancel shown, back hidden
    s1 = send(db, "edit", button=True, mid=10)
    assert "[1/5]" in s1["text"]
    assert "학과" in s1["text"]
    assert s1["message_id"] == 10
    cbs1 = callback_datas(s1)
    assert "step:cancel" in cbs1
    assert "step:back" not in cbs1
    assert "step:keep" not in cbs1

    # Back on step 1 stays safely at step 1
    s1_back = send(db, "step:back", button=True, mid=10)
    assert "[1/5]" in s1_back["text"]
    assert "첫 단계" in s1_back["text"]

    # Step 2 [2/5]: back and cancel both present
    s2 = send(db, "컴공")
    assert "[2/5]" in s2["text"]
    assert "학년" in s2["text"]
    assert {"step:back", "step:cancel"}.issubset(callback_datas(s2))

    # Back returns to step 1 and removes saved draft step
    back_to_1 = send(db, "step:back", button=True, mid=10)
    assert "[1/5]" in back_to_1["text"]
    assert json.loads(db.execute("select draft from people where chat=1").fetchone()[0]) == {}

    # Walk forward to step 5 and verify progress markers
    assert "[2/5]" in send(db, "컴공")["text"]
    assert "[3/5]" in send(db, "year:3학년", button=True, mid=10)["text"]
    assert "[4/5]" in send(db, "status:재학", button=True, mid=10)["text"]
    s5 = send(db, "장학, 인턴, 장학")
    assert "[5/5]" in s5["text"]
    assert "한 줄" in s5["text"]
    draft = json.loads(db.execute("select draft from people where chat=1").fetchone()[0])
    assert draft["interests"] == ["장학", "인턴"]

    # Cancel clears draft cleanly for new user
    cancelled = send(db, "step:cancel", button=True)
    assert "취소" in cancelled["text"]
    assert db.execute("select draft from people where chat=1").fetchone()[0] is None
    assert db.execute("select profile from people where chat=1").fetchone()[0] is None
    assert "edit" in callback_datas(cancelled)

    # Back/keep with no active draft prompt restart safely
    assert "/start" in send(db, "step:back", button=True)["text"]
    assert "/start" in send(db, "step:keep", button=True)["text"]


def test_edit_existing_profile_keep_single_field_and_cancel_preserves(db):
    initial = {
        "major": "수학과",
        "college": "이과대학",
        "year": "2학년",
        "status": "재학",
        "interests": ["장학", "인턴"],
        "bio": "교환학생 준비",
        "excludes": ["봉사"],
        "boards": [234, 727],
    }
    with db:
        db.execute("insert into people(chat,profile) values(1,?)", (json.dumps(initial, ensure_ascii=False),))

    # Start edit: shows current saved major & keep button
    s1 = send(db, "edit", button=True, mid=20)
    assert "[1/5]" in s1["text"]
    assert "수학과" in s1["text"]
    assert "step:keep" in callback_datas(s1)

    # Keep major, change only year -> keep status, interests, bio
    s2 = send(db, "step:keep", button=True, mid=20)
    assert "[2/5]" in s2["text"]
    assert "2학년" in s2["text"]

    s3 = send(db, "year:3학년", button=True, mid=20)
    assert "[3/5]" in s3["text"]
    assert "재학" in s3["text"]

    s4 = send(db, "step:keep", button=True, mid=20)
    assert "[4/5]" in s4["text"]
    assert "장학, 인턴" in s4["text"]

    s5 = send(db, "step:keep", button=True, mid=20)
    assert "[5/5]" in s5["text"]
    assert "교환학생 준비" in s5["text"]

    saved = send(db, "step:keep", button=True, mid=20)
    assert "저장" in saved["text"]
    assert "수학과 (이과대학)" in saved["text"]
    assert "3학년 · 재학" in saved["text"]
    assert "장학, 인턴" in saved["text"]
    assert "봉사" in saved["text"]

    stored = json.loads(db.execute("select profile from people where chat=1").fetchone()[0])
    assert stored["major"] == "수학과"
    assert stored["college"] == "이과대학"
    assert stored["year"] == "3학년"
    assert stored["status"] == "재학"
    assert stored["interests"] == ["장학", "인턴"]
    assert stored["bio"] == "교환학생 준비"
    assert stored["excludes"] == ["봉사"]
    assert "boards" not in stored

    # Starting edit and canceling keeps saved profile intact
    send(db, "edit", button=True)
    send(db, "경영")
    aborted = send(db, "step:cancel", button=True)
    assert "유지" in aborted["text"]
    assert db.execute("select draft from people where chat=1").fetchone()[0] is None
    after = json.loads(db.execute("select profile from people where chat=1").fetchone()[0])
    assert after["major"] == "수학과"


def test_legacy_boards_dropped_on_save_and_preserved_on_cancel(db):
    legacy = {"major": "", "year": "", "status": "", "interests": [], "bio": "", "boards": [234], "excludes": ["홍보"]}
    with db:
        db.execute("insert into people(chat,profile) values(1,?)", (json.dumps(legacy, ensure_ascii=False),))

    # Canceling edit keeps legacy boards intact and shows edit-cancelled message
    send(db, "edit", button=True)
    send(db, "컴퓨터공학부")
    cancelled = send(db, "step:cancel", button=True)
    assert "수정을 취소했어요. 기존 정보는 그대로 유지돼요." in cancelled["text"]
    kept = json.loads(db.execute("select profile from people where chat=1").fetchone()[0])
    assert kept["boards"] == [234]

    # Completing edit drops legacy boards so new major's board (775) matches, while keeping excludes
    send(db, "edit", button=True)
    send(db, "컴퓨터공학부")
    send(db, "year:3학년", button=True)
    send(db, "status:재학", button=True)
    send(db, "장학")
    send(db, "bio:건너뛰기", button=True)
    updated = json.loads(db.execute("select profile from people where chat=1").fetchone()[0])
    assert "boards" not in updated
    assert updated["excludes"] == ["홍보"]
    cse_notice = Notice(
        "775:1",
        "컴퓨터공학부 장학 안내",
        "컴퓨터공학부",
        "2026-12-20",
        "https://www.konkuk.ac.kr/1",
        college="공과대학",
    )
    assert match(updated, cse_notice, Facts("장학 안내"))


def test_keep_without_existing_profile_prompts_input(db):
    send(db, "edit", button=True)
    res = send(db, "step:keep", button=True)
    assert "[1/5]" in res["text"]
    assert "유지할 기존 값이 없어요" in res["text"]


# ---------------------------------------------------------------------------
# 2. Major alias normalization & college resolution
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "raw,expected_major,expected_college",
    [
        ("컴공", "컴퓨터공학부", "공과대학"),
        ("전전", "전기전자공학부", "공과대학"),
        ("경영", "경영학과", "경영대학"),
        ("기공", "기계·로봇·자동차공학부", "공과대학"),
        ("기계항공공학부", "기계·로봇·자동차공학부", "공과대학"),
        ("산공", "산업공학과", "공과대학"),
        ("화공", "화공·생명·에너지공학부", "공과대학"),
        ("국문", "국어국문학과", "문과대학"),
        ("영문", "영어영문학과", "문과대학"),
        ("수교", "수학교육과", "사범대학"),
        ("수학과", "수학과", "이과대학"),
        ("수학과, 컴퓨터공학부", "수학과, 컴퓨터공학부", "이과대학"),
        ("컴공 / 수학, 컴공", "컴퓨터공학부, 수학과", "공과대학"),
        ("자유전공학부", "KU자유전공학부", "상허교양대학"),
        ("학사공지", "학사공지", ""),
        ("", "", ""),
    ],
)
def test_normalize_major_and_college(raw, expected_major, expected_college):
    assert _normalize_major(raw) == (expected_major, expected_college)


def test_onboarding_normalizes_alias_and_summarizes_on_save(db):
    send(db, "edit", button=True)
    send(db, "컴공")
    send(db, "year:3학년", button=True)
    send(db, "status:재학", button=True)
    send(db, "장학")
    done = send(db, "bio:건너뛰기", button=True)
    assert "저장" in done["text"]
    assert "컴퓨터공학부 (공과대학)" in done["text"]
    assert "3학년 · 재학" in done["text"]
    assert "장학" in done["text"]
    p = json.loads(db.execute("select profile from people where chat=1").fetchone()[0])
    assert p["major"] == "컴퓨터공학부"
    assert p["college"] == "공과대학"


# ---------------------------------------------------------------------------
# 3. Exclude keyword management (/exclude)
# ---------------------------------------------------------------------------


def test_exclude_registered_in_commands_and_help(db):
    assert "exclude" in COMMANDS
    help_res = send(db, "/help")
    assert "/exclude" in help_res["text"]
    assert "/start" in help_res["text"]
    assert "exclude:menu" in callback_datas(help_res)


def test_exclude_before_start_does_not_break_start_or_profile(db):
    # Adding excludes before onboarding stores them safely
    res = send(db, "/exclude 홍보, 설문")
    assert "홍보" in res["text"] and "설문" in res["text"]
    assert "내 정보가 없어요" in res["text"]

    # /start still greets as a new user
    start = send(db, "/start")
    assert "안녕" in start["text"]

    # /profile clearly reports profile isn't registered yet while showing excludes
    prof = send(db, "/profile")
    assert "내 정보가 없어요" in prof["text"]
    assert "홍보, 설문" in prof["text"]

    # Completing onboarding keeps excludes
    send(db, "edit", button=True)
    send(db, "경영")
    send(db, "year:2학년", button=True)
    send(db, "status:재학", button=True)
    send(db, "인턴")
    saved = send(db, "bio:건너뛰기", button=True)
    assert "저장" in saved["text"]
    assert "홍보, 설문" in saved["text"]
    p = json.loads(db.execute("select profile from people where chat=1").fetchone()[0])
    assert p["excludes"] == ["홍보", "설문"]
    assert p["major"] == "경영학과"
    assert p["college"] == "경영대학"

    # select.match honors saved excludes
    n = Notice("234:1", "인턴 설문 조사 참여", "일반공지", "2026-12-20", "https://www.konkuk.ac.kr/1")
    assert not match(p, n, Facts("설문"))


def test_exclude_add_dedup_reject_limit_remove_clear_and_callbacks(db):
    # Empty menu
    empty = send(db, "/exclude")
    assert "없어요" in empty["text"]
    assert "exclude:clear" not in callback_datas(empty)

    # Empty separators rejected
    bad_empty = send(db, "/exclude , , ")
    assert "추가할 키워드를 입력" in bad_empty["text"]

    # Add valid + duplicate + slash + too long
    too_long = "가" * (MAX_EXCLUDE_LEN + 1)
    added = send(db, f"/exclude 홍보, 홍보, /cmd, {too_long}, 설문")
    assert "홍보" in added["text"] and "설문" in added["text"]
    assert "건너뛰었어요" in added["text"]
    assert "추가하지 않았어요" in added["text"]
    p = json.loads(db.execute("select profile from people where chat=1").fetchone()[0])
    assert p["excludes"] == ["홍보", "설문"]

    # Remove via Korean and English commands, plus error cases
    assert "입력해 주세요" in send(db, "/exclude 삭제")["text"]
    assert "찾지 못했어요" in send(db, "/exclude 삭제 없는단어")["text"]
    rem_ko = send(db, "/exclude 삭제 홍보")
    assert "1개를 삭제" in rem_ko["text"]
    assert json.loads(db.execute("select profile from people where chat=1").fetchone()[0])["excludes"] == ["설문"]

    rem_en = send(db, "/exclude remove 설문")
    assert "1개를 삭제" in rem_en["text"]
    assert "excludes" not in json.loads(db.execute("select profile from people where chat=1").fetchone()[0])

    # Max 20 limit enforced
    many = ", ".join(f"키{i}" for i in range(MAX_EXCLUDES + 3))
    cap_res = send(db, f"/exclude {many}")
    assert f"최대 {MAX_EXCLUDES}개" in cap_res["text"]
    p_cap = json.loads(db.execute("select profile from people where chat=1").fetchone()[0])
    assert len(p_cap["excludes"]) == MAX_EXCLUDES

    # Callback: delete single item & stale index & menu edit-in-place
    menu = send(db, "exclude:menu", button=True, mid=44)
    assert menu["message_id"] == 44
    assert "exclude:del:0" in callback_datas(menu)
    assert "exclude:clear" in callback_datas(menu)

    deleted = send(db, "exclude:del:0", button=True, mid=44)
    assert deleted["message_id"] == 44
    assert "‘키0’ 단어를 삭제했어요" in deleted["text"]
    stale = send(db, "exclude:del:99", button=True, mid=44)
    assert "만료된" in stale["text"]

    # Unknown exclude callback
    assert "알 수 없는" in send(db, "exclude:weird", button=True)["text"]

    # Callback clear & command clear when empty
    cleared = send(db, "exclude:clear", button=True, mid=44)
    assert "모두 삭제" in cleared["text"]
    assert "지울 제외 키워드가 없어요" in send(db, "/exclude 초기화")["text"]
    assert "지울 제외 키워드가 없어요" in send(db, "/exclude clear")["text"]
    assert "지울 제외 키워드가 없어요" in send(db, "exclude:clear", button=True)["text"]


# ---------------------------------------------------------------------------
# 4. Rich /profile, settings, and compatibility copy checks
# ---------------------------------------------------------------------------


def test_rich_profile_and_legacy_boards_only_format(db):
    full = {
        "major": "경영대학",
        "college": "경영대학",
        "year": "4학년",
        "status": "졸업예정",
        "interests": ["취업", "장학"],
        "excludes": ["홍보"],
        "bio": "금융권 준비 중",
    }
    with db:
        db.execute(
            "insert into people(chat,profile,mode,digest_hour,start,end) values(1,?,'daily',21,22,8)",
            (json.dumps(full, ensure_ascii=False),),
        )
    prof = send(db, "/profile")
    text = prof["text"]
    assert "학과/단과대: 경영대학" in text
    assert "경영대학 (경영대학)" not in text
    assert "학년·학적: 4학년 · 졸업예정" in text
    assert "관심 분야: 취업, 장학" in text
    assert "제외 키워드: 홍보" in text
    assert "한 줄 소개: 금융권 준비 중" in text
    assert "하루 요약 (매일 21시)" in text
    assert "방해 금지 22시~8시" in text
    assert {"edit", "exclude:menu", "/settings", "/preview"}.issubset(callback_datas(prof))

    # Legacy boards-only profile
    legacy = {"major": "", "year": "", "status": "", "interests": [], "bio": "", "boards": [234, 235, 240]}
    with db:
        db.execute("insert into people(chat,profile) values(2,?)", (json.dumps(legacy),))
    leg = send(db, "/profile", uid=2)
    assert "구독 게시판 3개" in leg["text"]
    assert "·  ·" not in leg["text"]


def test_settings_preview_stop_and_unknown_input(db):
    # Settings validation & quick buttons
    assert "다르게" in send(db, "/settings 22-22")["text"]
    s = send(db, "/settings")
    assert "수신 중" in s["text"]
    assert "exclude:menu" in callback_datas(s)
    assert "일시정지" in send(db, "pause", button=True)["text"]
    assert "22시" in send(db, "night", button=True)["text"]
    assert "꺼짐" in send(db, "off", button=True)["text"]
    assert "수신 중" in send(db, "resume", button=True)["text"]

    # Preview & unknown command
    assert "예시" in send(db, "/preview")["text"]
    assert "/help" in send(db, "아무말이나")["text"]

    # /stop remains immediate deletion containing "삭제"
    assert "삭제" in send(db, "/stop")["text"]
    assert db.execute("select count(*) from people where chat=1").fetchone()[0] == 0
