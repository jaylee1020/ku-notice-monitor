"""Exercise actual rendered Telegram buttons, including an interrupted setup."""

import asyncio
import json
import re
import sqlite3
from collections import Counter
from datetime import datetime, timedelta
from unittest.mock import AsyncMock, MagicMock

import aiohttp
import pytest

from ku_notice_monitor import __main__ as runtime
from ku_notice_monitor import majors
from ku_notice_monitor.dialog import COMMANDS, handle
from ku_notice_monitor.grade import school_year
from ku_notice_monitor.messages import BOT_ABOUT, BOT_DESCRIPTION
from ku_notice_monitor.select import Facts, Notice, publish
from ku_notice_monitor.store import KST, connect


class Chat:
    def __init__(self, db: sqlite3.Connection, uid: int = 90):
        self.db = db
        self.uid = uid
        self.screen: dict = {}

    def row(self):
        return self.db.execute("select * from people where chat=?", (self.uid,)).fetchone()

    def buttons(self) -> dict[str, str]:
        return {
            btn["text"]: btn["callback_data"]
            for row in self.screen.get("reply_markup", {}).get("inline_keyboard", [])
            for btn in row
            if "callback_data" in btn
        }

    def send(self, text: str, *, button: bool = False) -> str:
        chat = {"id": self.uid, "type": "private"}
        message = {"chat": chat, "text": text, "message_id": 123}
        update = (
            {"callback_query": {"message": message, "from": chat, "data": text}} if button else {"message": message}
        )
        result = handle(self.db, update)
        assert result and result[0] == self.uid
        self.screen = result[1]
        assert 0 < len(self.screen["text"].encode("utf-16-le")) // 2 <= 4096
        assert all(0 < len(data.encode()) <= 64 for data in self.buttons().values())
        if button and text != "notify:test" and not text.startswith(("up:", "down:")):
            assert self.screen["message_id"] == 123
        return self.screen["text"]

    def tap(self, label: str) -> str:
        assert label in self.buttons(), (label, self.buttons())
        return self.send(self.buttons()[label], button=True)


@pytest.fixture
def chat():
    db = connect(":memory:")
    try:
        yield Chat(db)
    finally:
        db.close()


def test_first_contact_through_first_real_notification(chat):
    assert len(BOT_ABOUT) <= 120 and len(BOT_DESCRIPTION) <= 512
    assert "시작" in BOT_DESCRIPTION
    assert all(re.fullmatch("[a-z0-9_]{1,32}", name) and 1 <= len(desc) <= 256 for name, desc in COMMANDS.items())
    assert "stop" not in COMMANDS  # Never make one menu tap destructive.
    assert "안녕하세요" in chat.send("/start@ku_notice_bot campus")
    first = chat.tap("알림 예시 보기")
    assert "실제 공지가 아니에요" in first
    due = datetime.now(KST).date() + timedelta(days=5)
    assert f"{due.month}월 {due.day}일" in first
    assert not any(cb.startswith(("up:", "down:")) for cb in chat.buttons().values())
    assert chat.row()["profile"] is None
    assert "Gemini" in chat.tap("시작 화면으로")
    assert "[1/5]" in chat.tap("동의하고 시작하기")
    chat.tap("단과대에서 찾기")
    chat.tap("공과대학")
    assert "[2/5]" in chat.tap("컴퓨터공학부")
    assert "[3/5]" in chat.tap("2학년")
    assert "[4/5]" in chat.tap("재학")
    chat.tap("장학")
    chat.tap("인턴")
    chat.tap("✓ 장학")
    assert "장학" not in chat.tap("1개 선택 완료")
    chat.tap("◀ 이전")
    assert "✓ 인턴" in chat.buttons()
    chat.tap("1개 선택 완료")
    assert chat.row()["profile"] is None
    assert "컴퓨터공학부 (공과대학)" in chat.tap("건너뛰기")
    assert chat.row()["draft"] is None
    assert "인턴" in chat.tap("알림 예시")
    chat.tap("내 정보")
    assert "아직" in chat.tap("맞춤 공지 보기")
    today = datetime.now(KST).date().isoformat()
    n = Notice("234:7", "인턴 모집", "학사공지", today, "https://www.konkuk.ac.kr/7")
    assert publish(chat.db, n, Facts("지원 안내")) == 1
    assert publish(chat.db, n, Facts("지원 안내")) == 0
    api = AsyncMock()
    assert asyncio.run(runtime.drain(chat.db, api))
    assert not asyncio.run(runtime.drain(chat.db, api))
    assert api.call.await_count == 1
    chat.screen = api.call.call_args.kwargs
    assert chat.screen["chat_id"] == chat.uid
    assert "인턴" in chat.screen["text"] and "왜 나에게" in chat.screen["text"]
    assert chat.screen["reply_markup"]["inline_keyboard"][0][0]["url"] == n.url
    assert "기록" in chat.tap("👎 관련 없어요")
    assert "message_id" not in chat.screen
    chat.tap("제외할 단어 추가")
    assert "추가했어요" in chat.send("세미나, 설문")
    assert json.loads(chat.row()["profile"])["excludes"] == ["세미나", "설문"]


def test_all_colleges_and_departments_can_be_selected_from_buttons(chat):
    chat.send("안녕")
    chat.tap("동의하고 시작하기")
    offered = majors.offered(datetime.now(KST).date())
    sizes = Counter(college for _name, college in offered)
    for college in ("공과대학", "사범대학"):
        chat.tap("단과대에서 찾기")
        chat.tap(college)
        assert college not in chat.buttons()
        chat.tap("다른 단과대 찾기")
        chat.tap("취소")
        chat.tap("동의하고 시작하기")

    for name, college in offered:
        chat.tap("단과대에서 찾기")
        if sizes[college] > 1:
            chat.tap(college)
        assert "[2/5]" in chat.tap(name)
        assert json.loads(chat.row()["draft"])["major"] == name
        chat.tap("◀ 이전")


def test_draft_survives_restart_and_browsing_without_treating_queries_as_bio(tmp_path):
    path = str(tmp_path / "test.db")
    db = connect(path)
    c = Chat(db)
    c.send("/start")
    c.tap("동의하고 시작하기")
    c.send("컴공, 수학")
    assert "[2/5]" in c.send("9")
    c.send("3")
    c.send("재학생")
    c.tap("취업")
    c.send("인턴, 취업")
    c.send("/profile")
    db.close()
    db = connect(path)
    try:
        c = Chat(db)
        assert "저장하지 않았어요" in c.send("의도치 않은 입력")
        assert "[5/5]" in c.tap("설정 이어하기")
        c.send("/help")
        c.tap("공지 검색")
        c.tap("검색어 입력")
        assert "공지가 없어요" in c.send("구인")
        assert c.row()["profile"] is None
        assert "[5/5]" in c.tap("처음 화면")
        c.tap("건너뛰기")
        p = json.loads(c.row()["profile"])
        assert p["bio"] == "" and p["major"] == "컴퓨터공학부, 수학과"
        assert p["year"] == "3학년" and p["status"] == "재학" and p["interests"] == ["취업", "인턴"]
    finally:
        db.close()


def test_edit_one_field_preserves_legacy_board_scope_and_paused_settings(chat):
    initial = dict(
        major="수학과",
        college="이과대학",
        interests=["장학", "교내연구"],
        year="2학년",
        status="휴학",
        bio="내년 복학",
        boards=[727, 235],
        excludes=["설문"],
    )
    with chat.db:
        chat.db.execute(
            "insert into people(chat,profile,state,start,end,mode) values(?,?,'paused',23,7,'weekly')",
            (chat.uid, json.dumps(initial)),
        )
    chat.send("/profile")
    chat.tap("한 항목 수정")
    chat.tap("학년")
    assert "일시정지" in chat.tap("3학년")
    edited = dict(initial, year="3학년", year_of=school_year(datetime.now(KST).date()))
    assert json.loads(chat.row()["profile"]) == edited
    assert (chat.row()["start"], chat.row()["end"], chat.row()["mode"]) == (23, 7, "weekly")
    chat.tap("내 정보 수정")
    chat.tap("한 항목 수정")
    chat.tap("관심 분야")
    chat.tap("✓ 장학")
    chat.tap("인턴")
    chat.tap("2개 선택 완료")
    assert json.loads(chat.row()["profile"]) == dict(edited, interests=["교내연구", "인턴"])
    chat.tap("내 정보 수정")
    chat.tap("한 항목 수정")
    chat.tap("한 줄 소개")
    chat.tap("한 줄 소개 지우기")
    assert json.loads(chat.row()["profile"])["bio"] == ""
    chat.tap("내 정보 수정")
    chat.tap("한 항목 수정")
    assert "게시판" in chat.tap("학과")
    chat.tap("취소")
    assert json.loads(chat.row()["profile"])["boards"] == [727, 235]
    chat.send("/profile")
    chat.tap("한 항목 수정")
    chat.tap("학과")
    chat.send("컴공")
    saved = json.loads(chat.row()["profile"])
    assert "boards" not in saved and saved["college"] == "공과대학" and saved["excludes"] == ["설문"]
    assert chat.row()["state"] == "paused"
    assert "수신 중" in chat.tap("다시 받기")


def test_personal_browsing_uses_latest_versions_and_never_sends(chat):
    day = datetime.now(KST).date()
    chat.send("/start")
    chat.tap("동의하고 시작하기")
    chat.tap("학과 미정")
    chat.tap("1학년")
    chat.tap("재학")
    chat.send("장학")
    chat.tap("건너뛰기")
    chat.send("/exclude 설문")
    for key, title, age in [
        ("235:1", "장학 초안", 1),
        ("235:1#rev:abc", "장학 수정", 1),
        ("235:2", "장학 설문", 2),
        ("235:3", "장학 과거", 31),
        ("235:4", "장학 안내", 0),
        ("legacy:delivery:1", "장학 개인 기록", 1),
        ("catchup:1", "장학 밀린 공지", 1),
        ("727:1", "장학 수학과", 1),
        ("235:5", "인턴 모집", 0),
    ]:
        n = Notice(
            key,
            title,
            "수학과" if key == "727:1" else "장학공지" if "장학" in title else "학사공지",
            (day - timedelta(days=age)).isoformat(),
            "https://www.konkuk.ac.kr/" + key,
        )
        publish(chat.db, n, Facts(""), baseline=True)
    chat.send("/profile")
    result = chat.tap("맞춤 공지 보기")
    assert "장학 수정" in result and "장학 안내" in result
    assert not any(term in result for term in ("초안", "설문", "과거", "개인 기록", "밀린 공지", "수학과", "인턴"))
    full = chat.tap("전체 공지 보기")
    assert "장학 설문" in full and "장학 초안" not in full and "총 5건" in full
    assert "공지가 없어요" in chat.send("/search 초안")
    for table in ("mail", "receipts", "reservations", "judgments"):
        assert not chat.db.execute(f"select 1 from {table}").fetchone()


def test_newcomer_privacy_and_non_text_input(chat):
    assert (
        "버튼" in handle(chat.db, {"message": {"chat": {"type": "private", "id": 1}, "sticker": {"id": 1}}})[1]["text"]
    )
    assert handle(chat.db, {"message": {"chat": {"type": "group", "id": 1}, "text": "/start"}}) is None
    assert (
        handle(
            chat.db,
            {"callback_query": {"from": {"id": 2}, "data": "edit", "message": {"chat": {"type": "private", "id": 1}}}},
        )
        is None
    )
    assert chat.db.execute("select count(*) from people").fetchone()[0] == 0
    assert "Gemini" in chat.send("도와주세요")
    chat.tap("최근 공지 둘러보기")
    chat.tap("처음 화면")
    assert chat.row()["draft"] is None and chat.row()["profile"] is None
    chat.send("/exclude 홍보")
    chat.tap("제외할 단어 추가")
    chat.send("초기화")
    assert json.loads(chat.row()["profile"])["excludes"] == ["홍보", "초기화"]
    chat.send("/unsubscribe")
    assert "되돌릴 수 없어요" in chat.screen["text"]
    assert chat.row()
    chat.tap("돌아가기")
    assert chat.row()
    chat.send("/stop")
    assert chat.row() is None


def test_all_five_steps_edit_cancel_and_expired_buttons(chat):
    chat.send("/start")
    chat.tap("동의하고 시작하기")
    assert "목록이 바뀌었어요" in chat.send("dept:0", button=True)
    assert "입력" in chat.send(",,")
    chat.send("수학")
    assert "이전 단계" in chat.send("pick:장학", button=True)
    chat.send("2")
    assert "학적" in chat.send("애매")
    chat.send("군 휴학")
    assert "관심 분야" in chat.send("pick:done", button=True)
    chat.tap("공모전")
    chat.tap("다시 고르기")
    chat.send("장학, 인턴")
    chat.send("취업 준비")
    assert "이미 끝난" in chat.send("bio:건너뛰기", button=True)
    before = chat.row()["profile"]
    chat.send("/profile")
    chat.tap("한 항목 수정")
    chat.tap("학적")
    chat.send("/help")
    chat.tap("설정 이어하기")
    chat.send("/cancel")
    assert chat.row()["profile"] == before
    chat.send("/profile")
    chat.tap("한 항목 수정")
    chat.tap("학적")
    chat.tap("졸업예정")
    assert json.loads(chat.row()["profile"]) == dict(json.loads(before), status="졸업예정")
    chat.send("/digest weekly 월 9")
    assert "매주 월요일 09시" in chat.send("/preview")
    assert "장학" in chat.screen["text"]


def test_duplicate_updates_and_uneditable_prompts(chat):
    chat.send("/start")
    chat.tap("동의하고 시작하기")
    chat.send("수학과")
    chat.send("3")
    chat.send("재학")
    cb = {
        "id": "abc",
        "from": {"id": chat.uid},
        "data": chat.buttons()["장학"],
        "message": {"message_id": 123, "chat": {"id": chat.uid, "type": "private"}},
    }
    event = {"update_id": 17, "callback_query": cb}
    api = AsyncMock()
    api.call.side_effect = [[event, event], runtime.Failure(400), True, True]
    asyncio.run(runtime.poll(chat.db, api))
    calls = api.call.await_args_list
    assert [call.args[0] for call in calls] == ["getUpdates", "editMessageText", "sendMessage", "answerCallbackQuery"]
    assert "message_id" not in calls[2].kwargs
    assert json.loads(chat.row()["draft"])["_picked"] == ["장학"]
    assert chat.db.execute("select offset from cursor_state").fetchone()[0] == 18


def test_already_edited_response_and_transient_telegram_failures(monkeypatch):
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "local-test")
    http = MagicMock()
    response = MagicMock()
    response.__aenter__.return_value = response
    response.json = AsyncMock(
        return_value={"ok": False, "error_code": 400, "description": "Bad Request: message is not modified"}
    )
    http.post.return_value = response
    asyncio.run(runtime._deliver_reply(runtime.Telegram(http), 9, {"message_id": 7, "text": "hello"}))
    assert http.post.call_count == 1
    for code, body in ((429, {"text": "hello"}), (503, {"message_id": 4, "text": "hello"})):
        api = AsyncMock()
        api.call.side_effect = [runtime.Failure(code), True]
        asyncio.run(runtime._deliver_reply(api, 9, body))
        assert api.call.await_count == 2
        assert api.call.await_args_list[0] == api.call.await_args_list[1]
    api = AsyncMock()
    api.call.side_effect = runtime.Failure(503)
    with pytest.raises(runtime.Failure):
        asyncio.run(runtime._deliver_reply(api, 9, {"text": "hello"}))
    assert api.call.await_count == 1


REFUSED = aiohttp.ClientConnectorError(MagicMock(), OSError("refused"))


@pytest.mark.parametrize(
    "answers,sends",
    [
        ([REFUSED, {"ok": True, "result": {}}], 2),
        ([aiohttp.ConnectionTimeoutError(), {"ok": True, "result": {}}], 2),
        ([REFUSED, REFUSED], 2),
        # 텔레그램이 이미 받았을 수 있으면 같은 답을 두 번 보내지 않는다.
        ([aiohttp.ServerDisconnectedError()], 1),
        ([TimeoutError()], 1),
        ([aiohttp.ContentTypeError(MagicMock(), (), status=502)], 1),
        ([{"ok": False, "error_code": 500}], 1),
        ([{}], 1),
        ([REFUSED, aiohttp.ServerDisconnectedError()], 2),
    ],
)
def test_an_answer_that_never_left_is_sent_once_more(chat, monkeypatch, answers, sends):
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "local-test")
    monkeypatch.setattr(runtime, "_RECONNECT_SEC", 0)
    sent = []

    def post(url, json, **_):
        update = {
            "update_id": 5,
            "message": {"text": "/help", "from": {"id": 90}, "chat": {"id": 90, "type": "private"}},
        }
        answer = {"ok": True, "result": [update]}
        if not url.endswith("/getUpdates"):
            sent.append((url.rpartition("/")[2], json))
            answer = answers[len(sent) - 1]
        if isinstance(answer, Exception):
            raise answer
        response = MagicMock()
        response.__aenter__.return_value.json = AsyncMock(return_value=answer)
        return response

    asyncio.run(runtime.poll(chat.db, runtime.Telegram(MagicMock(post=post))))
    assert len(sent) == sends and sent[0][0] == "sendMessage"
    assert all(again == sent[0] for again in sent)


def test_a_refused_answer_after_a_failed_edit_is_sent_once_more(monkeypatch):
    monkeypatch.setattr(runtime, "_RECONNECT_SEC", 0)
    call = AsyncMock(side_effect=[runtime.Failure(400), runtime.Failure(503, unsent=True), {}])
    asyncio.run(runtime._deliver_reply(MagicMock(call=call), 90, {"text": "답", "message_id": 7}))
    assert [c.args[0] for c in call.await_args_list] == ["editMessageText", "sendMessage", "sendMessage"]
    assert call.await_args.kwargs == {"chat_id": 90, "text": "답"}


@pytest.mark.parametrize("limited", [True, False])
def test_a_slow_screen_does_not_keep_the_button_loading(chat, monkeypatch, limited):
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "local-test")
    monkeypatch.setattr(runtime, "_BUTTON_SEC", 0.02, raising=False)
    monkeypatch.setattr(runtime, "handle", lambda *_: (90, {"text": "화면", "message_id": 7}))
    done = []

    def post(url, **_):
        method = url.rpartition("/")[2]

        async def answer():
            if method == "getUpdates":
                return {"ok": True, "result": [{"update_id": 5, "callback_query": {"id": "tap"}}]}
            if method == "editMessageText" and not limited:
                await asyncio.sleep(0.3)
            done.append(method)
            if limited and done == ["editMessageText"]:
                return {"ok": False, "error_code": 429, "parameters": {"retry_after": 0.3}}
            return {"ok": True, "result": True}

        response = MagicMock()
        response.__aenter__.return_value.json = answer
        return response

    asyncio.run(runtime.poll(chat.db, runtime.Telegram(MagicMock(post=post))))
    edits = ["editMessageText"] if limited else []
    assert done == [*edits, "answerCallbackQuery", "editMessageText"]


def test_notification_check_is_explicit_and_does_not_change_delivery_or_create_mail(chat):
    assert "내 정보를 저장" in chat.send("/check")
    assert "지금 테스트 받기" not in chat.buttons()
    chat.send("/start")
    chat.tap("동의하고 시작하기")
    chat.tap("학과 미정")
    chat.tap("해당 없음")
    chat.tap("재학")
    chat.send("수강신청")
    chat.tap("건너뛰기")
    chat.tap("알림 확인·테스트")
    assert "한 건" in chat.screen["text"]
    chat.tap("알림 설정")
    chat.tap("일시정지")
    chat.send("/digest weekly 금 12")
    chat.send("/settings 21-9")
    before = dict(chat.row())
    assert "일시정지" in chat.tap("알림 확인·테스트")
    assert "테스트 메시지" in chat.tap("지금 테스트 받기")
    assert "message_id" not in chat.screen
    assert dict(chat.row()) == before
    assert not chat.db.execute("select 1 from mail").fetchone()
    chat.send("/check")
    chat.tap("다시 받기")
    assert "요약 시각" in chat.tap("알림 확인·테스트")
    now = datetime.now(KST).hour
    chat.send(f"/settings {now}-{(now + 3) % 24}")
    assert "지금은 방해 금지" in chat.tap("알림 확인·테스트")


def test_expired_or_cancelled_prompts_cannot_overwrite_draft(chat, monkeypatch):
    chat.send("/start")
    chat.tap("동의하고 시작하기")
    chat.send("컴공")
    chat.send("/search")
    chat.tap("검색어 입력")
    chat.send("/cancel")
    assert "검색어 입력" in chat.buttons()
    assert json.loads(chat.row()["draft"])["major"] == "컴공"
    chat.send("/exclude")
    chat.tap("제외할 단어 추가")
    monkeypatch.setattr("ku_notice_monitor.dialog.time.time", lambda: 4_000_000_000)
    assert "시간이 지났어요" in chat.send("설문")
    assert chat.row()["profile"] is None
    assert "[2/5]" in chat.tap("처음 화면")


def test_old_exclusion_menus_do_not_delete_a_different_word(chat):
    old_menu = chat.send("/exclude 홍보, 설문")
    chat.send("/exclude 삭제 홍보")
    for button in ("exclude:del:0", "exclude:clear"):
        result = handle(
            chat.db,
            {
                "callback_query": {
                    "from": {"id": chat.uid},
                    "data": button,
                    "message": {"message_id": 77, "chat": {"type": "private", "id": chat.uid}, "text": old_menu},
                }
            },
        )
        assert result and "목록이 바뀌었어요" in result[1]["text"]
        assert json.loads(chat.row()["profile"])["excludes"] == ["설문"]


def test_recent_search_includes_today_and_previous_six_days_only(chat):
    today = datetime.now(KST).date()
    for delta in (-7, -6, 0, 1):
        day = (today + timedelta(days=delta)).isoformat()
        publish(chat.db, Notice(f"234:{delta}", f"글 {delta}", "학사공지", day, ""), Facts(""), baseline=True)
    chat.send("/start")
    assert "총 2건" in chat.tap("최근 공지 둘러보기")
    assert "글 -6" in chat.screen["text"] and "글 0" in chat.screen["text"]
    chat.send("/search")
    assert "총 2건" in chat.tap("최근 7일 공지")
    assert "총 1건" in chat.send("/search 기간:오늘")
