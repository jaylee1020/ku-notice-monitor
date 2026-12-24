"""복수전공생, 편입생, 대학원생처럼 버튼만으로는 다 말하지 못하는 사람이 가입한다."""

import asyncio
import json
import time
from datetime import date, timedelta
from unittest.mock import AsyncMock

import pytest
from test_first_chat import Chat
from test_scenarios import BOARDS, TODAY, Phone, School

from ku_notice_monitor import crawl, majors
from ku_notice_monitor.__main__ import Failure, drain
from ku_notice_monitor.catchup import CatchupSession
from ku_notice_monitor.onboarding import _normalize_major
from ku_notice_monitor.select import Notice, local_facts, match
from ku_notice_monitor.store import connect


@pytest.fixture
def chat():
    with connect(":memory:") as db:
        chat = Chat(db, 801)
        chat.send("/start")
        chat.send("edit", button=True)
        yield chat


@pytest.mark.parametrize(
    ("typed", "expected"),
    [
        ("수교과", "수학교육과"),
        ("영교과", "영어교육과"),
        ("전자과", "전기전자공학부"),
        ("전기과", "전기전자공학부"),
        ("행정과", "행정학과"),
        ("경제과", "경제학과"),
        ("건축과", "건축학부"),
        ("부동산과", "부동산학과"),
        ("신방과", "미디어커뮤니케이션학과"),
        ("컴과", "컴퓨터공학부"),
        ("컴퓨터공학부(복전 경영)", "컴퓨터공학부, 경영학과"),
        ("경영학과 (부전공: 컴공)", "경영학과, 컴퓨터공학부"),
        ("컴공+경영", "컴퓨터공학부, 경영학과"),
        ("경영&컴공", "경영학과, 컴퓨터공학부"),
        ("컴공(3학년)", "컴퓨터공학부"),
        ("전자과요", "전기전자공학부"),
        # 우리 학교에 없는 학과는 짐작하지 않는다.
        ("간호학과", "간호학과"),
        ("에너지공학과", "에너지공학과"),
    ],
)
def test_names_students_use(typed, expected):
    assert _normalize_major(typed)[0] == expected


def test_short_names_are_not_read_in_notices():
    assert majors.named("행정과") and not majors.find("행정과")


def test_every_department_is_still_found_by_its_own_name():
    for major in majors.MAJORS:
        assert majors.parse(major.name) == [major]


def test_shows_which_department_was_understood(chat):
    assert "학과: 경영학과, 컴퓨터공학부" in chat.send("경영학과인데 컴공 복수전공해요")


def test_department_can_be_corrected_right_away(chat):
    assert "‘간호’를 학과 목록에서 찾지 못해" in chat.send("간호")
    screen = chat.send("전자과")
    assert "[2/5]" in screen and "학과: 전기전자공학부" in screen
    chat.send("3학년")
    chat.send("재학")
    chat.send("장학")
    chat.send("건너뛰기")
    saved = json.loads(chat.db.execute("select profile from people").fetchone()[0])
    assert (saved["major"], saved["college"], saved["year"]) == ("전기전자공학부", "공과대학", "3학년")


def test_editing_only_the_year_never_touches_the_department(chat):
    for answer in ("컴공", "3학년", "재학", "장학", "건너뛰기"):
        chat.send(answer)
    chat.send("field:year", button=True)
    assert "학년 항목을 골라" in chat.send("경영학과")
    chat.send("4학년")
    saved = json.loads(chat.db.execute("select profile from people").fetchone()[0])
    assert (saved["major"], saved["year"]) == ("컴퓨터공학부", "4학년")


@pytest.mark.parametrize(
    "typed", ["공대", "공과대학", "공대예요", "공과대학이에요", "공대생", "공대 3학년", "공대 학생이에요."]
)
def test_college_alone_opens_its_departments(chat, typed):
    screen = chat.send(typed)
    assert "[1/5]" in screen and "공과대학에서 학과를 골라" in screen
    assert "컴퓨터공학부" in chat.buttons()


def test_college_name_is_not_mistaken_for_a_department(chat):
    assert "경영대학에서 학과를 골라" in chat.send("경영대학")
    assert "기술경영학과" in chat.buttons()


def test_college_alone_can_still_be_registered(chat):
    chat.send("공대")
    assert "학과: 공과대학" in chat.tap("학과 미정, 단과대 소식만")
    for answer in ("1학년", "재학", "장학", "건너뛰기"):
        chat.send(answer)
    saved = json.loads(chat.db.execute("select profile from people").fetchone()[0])
    assert (saved["major"], saved["college"]) == ("공과대학", "공과대학")


@pytest.mark.parametrize("major", ["철학과", "부동산학과", "영상학과, 사학과"])
def test_department_without_a_board_needs_an_interest(chat, major):
    chat.send(major)
    chat.send("2학년")
    chat.send("재학")
    screen = chat.send("없어요")
    assert "[4/5]" in screen and "보내드릴 공지가 거의 없어요" in screen
    assert "[5/5]" in chat.send("장학")


def test_changing_only_the_department_also_asks_for_an_interest(chat):
    for answer in ("컴공", "2학년", "재학", "없어요", "건너뛰기"):
        chat.send(answer)
    chat.send("field:major", button=True)
    screen = chat.send("철학과")
    assert "저장 완료" in screen and "보내드릴 공지가 거의 없어요" in screen
    assert "관심 분야" in chat.tap("관심 분야 고르기")
    assert "저장 완료" in chat.send("장학")
    chat.send("field:major", button=True)
    assert "거의 없어요" not in chat.send("사학과")


def test_mistyped_department_without_interests_is_still_reported(chat):
    for answer in ("컴공", "2학년", "재학", "없어요", "건너뛰기"):
        chat.send(answer)
    chat.db.execute("update people set state='paused'")
    chat.send("field:major", button=True)
    screen = chat.send("컴퓨더공학과")
    assert "목록에서 찾지 못해" in screen and "다시 적어 주세요" in screen and "관심 분야를 골라 주세요" in screen
    assert {"관심 분야 고르기", "다시 받기"} <= set(chat.buttons())


def test_keeping_empty_interests_with_a_department_without_a_board(chat):
    for answer in ("컴공", "2학년", "재학", "없어요", "건너뛰기"):
        chat.send(answer)
    chat.send("edit", button=True)
    for answer in ("철학과", "2학년", "재학"):
        chat.send(answer)
    screen = chat.send("step:keep", button=True)
    assert "[4/5]" in screen and "보내드릴 공지가 거의 없어요" in screen


def test_the_way_back_to_the_department_from_each_step(chat):
    chat.send("컴공")
    assert "‘◀ 이전’을 눌러" in chat.send("경영 3학년")
    chat.send("3학년")
    assert "‘◀ 이전’을 두 번 눌러" in chat.send("경영학과")
    chat.tap("◀ 이전")
    assert "[1/5]" in chat.tap("◀ 이전")


@pytest.mark.parametrize("major", ["컴공", "철학과, 경영", "첨단융합공학부", "공과대학자유전공학부"])
def test_department_with_a_board_does_not(chat, major):
    chat.send(major)
    chat.send("2학년")
    chat.send("재학")
    assert "[5/5]" in chat.send("없어요")


def test_college_notice_copied_by_every_department_is_sent_once():
    with connect(":memory:") as db:
        phone, school = Phone(db), School()
        phone.join("컴퓨터공학부", "1학년", "재학", "장학")
        with db:
            db.execute(
                "update people set profile=json_set(profile,'$.major','공과대학','$.interests',json('[]')) where chat=7"
            )
        boards = (401, 407, 755)
        for board in boards:
            school.write(board, "이전 공지")
        school.visit(db, *boards)
        for board in boards:
            school.write(board, "2026학년도 2학기 ‘공과대학 학·석·박사통합연계과정’ 예비선발 모집 안내")
            school.visit(db, board)
        assert len(phone.receive()) == 1


def test_unknown_second_major_in_brackets_is_reported(chat):
    assert "간호학과’를 학과 목록에서 찾지 못해" in chat.send("컴공(부전공 간호학과)")


def test_repeating_one_of_two_majors_keeps_both(chat):
    chat.send("컴공, 경영")
    assert "[2/5]" in chat.send("경영")
    assert json.loads(chat.db.execute("select draft from people").fetchone()[0])["major"] == "컴공, 경영"


def test_college_name_in_the_year_answer(chat):
    chat.send("컴공")
    assert "경영대학에서 학과를 골라" in chat.send("경영대학")
    chat.tap("기술경영학과")
    assert "[3/5]" in chat.send("경영대 3학년")


@pytest.mark.parametrize("typed", ["수의대생", "수의대", "상허교양대학"])
def test_small_college_opens_its_list_too(chat, typed):
    assert "대학에서 학과를 골라" in chat.send(typed)


def test_college_that_changes_its_name_in_march():
    assert majors.college("생명대", date(2027, 2, 28)) == "생명과학대학"
    assert majors.college("생명대", majors.RENAME_DAY) == "융합생명과학대학"


@pytest.mark.parametrize("typed", ["컴공 3학년이에요", "경영 컴공 3학년", "컴퓨터공학부 3학년"])
def test_year_said_together_with_the_department_keeps_both_majors(chat, typed):
    chat.send("경영, 컴공")
    assert "[3/5]" in chat.send(typed)
    draft = json.loads(chat.db.execute("select draft from people").fetchone()[0])
    assert (_normalize_major(draft["major"])[0], draft["year"]) == ("경영학과, 컴퓨터공학부", "3학년")


@pytest.mark.parametrize("typed", ["저는 경영 3학년", "경영 3학년"])
def test_other_departments_in_the_year_answer_never_replace_the_major(chat, typed):
    chat.send("컴공")
    screen = chat.send(typed)
    assert "[2/5]" in screen and "학과를 고치려면 ‘◀ 이전’을" in screen
    draft = json.loads(chat.db.execute("select draft from people").fetchone()[0])
    assert draft["major"] == "컴공" and "year" not in draft


@pytest.mark.parametrize(
    ("typed", "major"),
    [
        ("아니, 경영", "경영학과"),
        ("아뇨 전자과요", "전기전자공학부"),
        ("경영/컴공", "경영학과, 컴퓨터공학부"),
        ("경영 + 컴공", "경영학과, 컴퓨터공학부"),
        ("경영,", "경영학과"),
        ("아니, 전자과(복전 경영)", "전기전자공학부, 경영학과"),
        ("경영 복수전공 전자과", "경영학과, 전기전자공학부"),
        ("복수전공은 경영이에요", "컴퓨터공학부, 경영학과"),
        ("컴공 복전 경영", "컴퓨터공학부, 경영학과"),
        # 복수전공이라는 말을 뒤에 붙여도 주전공은 그대로다.
        ("경영 복수전공", "컴퓨터공학부, 경영학과"),
        ("경영 복전이요", "컴퓨터공학부, 경영학과"),
        ("경영학과 부전공", "컴퓨터공학부, 경영학과"),
        ("경영 복전, 통계 부전공", "컴퓨터공학부, 경영학과, 응용통계학과"),
    ],
)
def test_department_corrected_in_the_year_answer(chat, typed, major):
    chat.send("컴공")
    screen = chat.send(typed)
    assert "[2/5]" in screen and f"학과: {major}\n" in screen + "\n"


@pytest.mark.parametrize(
    ("typed", "major"),
    [
        ("아니, 복수전공은 통계", "컴퓨터공학부, 응용통계학과"),
        ("통계 부전공", "컴퓨터공학부, 경영학과, 응용통계학과"),
        ("아니, 전자과", "전기전자공학부"),
        ("전자과, 복수전공 통계", "전기전자공학부, 응용통계학과"),
    ],
)
def test_second_major_corrected_in_the_year_answer(chat, typed, major):
    chat.send("컴공, 경영")
    assert f"학과: {major}\n" in chat.send(typed) + "\n"


@pytest.mark.parametrize(
    "first", ["복수전공은 경영, 주전공은 컴공", "경영 복전 컴공", "컴공, 경영, 통계", "경영, 주전공은 컴공"]
)
def test_unclear_correction_asks_for_every_major_again(chat, first):
    """어느 쪽이 복수전공이었는지 짐작하다가 주전공을 지우면 안 된다."""
    chat.send(first)
    assert "[1/5]" in chat.send("아니, 복전은 경제")
    assert "학과: 컴퓨터공학부, 경제학과\n" in chat.send("컴공, 복수전공 경제") + "\n"


@pytest.mark.parametrize(
    "first", ["컴공, 복수전공 경영", "컴공(복전 경영)", "컴공, 경영", "주전공은 컴공, 복수전공은 경영"]
)
def test_clear_correction_replaces_only_the_second_major(chat, first):
    chat.send(first)
    assert "학과: 컴퓨터공학부, 경제학과\n" in chat.send("아니, 복전은 경제") + "\n"


def test_label_alone_is_not_a_department(chat):
    assert "학과: 컴퓨터공학부\n" in chat.send("컴공, 복수전공") + "\n"
    assert "학과: 컴퓨터공학부, 경영학과\n" in chat.send("경영, 복수전공") + "\n"
    chat.tap("◀ 이전")
    assert "[1/5]" in chat.send("복수전공")


@pytest.mark.parametrize("typed", ["공과대학 (컴공)", "공대, 컴공", "공과대학 컴퓨터공학부"])
def test_college_said_with_its_department_is_dropped(typed):
    assert _normalize_major(typed) == ("컴퓨터공학부", "공과대학")


@pytest.mark.parametrize("typed", ["컴공 + 미정", "컴공(복전 미정)", "컴공+복전 미정", "컴공, 복수전공 미정"])
def test_undecided_second_major_keeps_the_first(chat, typed):
    screen = chat.send(typed)
    assert "학과: 컴퓨터공학부\n" in screen + "\n" and "찾지 못해" not in screen


@pytest.mark.parametrize(
    ("typed", "year"),
    [
        ("대학원생이에요", ""),
        ("석사 2학기", ""),
        ("석박통합과정 3년차입니다", ""),
        ("박사과정", ""),
        ("졸업생이에요", ""),
        ("석사과정생이에요", ""),
        ("박사수료", ""),
        ("교육대학원생", ""),
        ("3학년에 편입했어요", "3학년"),
        ("3학년으로 편입했어요", "3학년"),
        ("3학년 편입생", "3학년"),
    ],
)
def test_year_of_graduate_and_transfer_students(chat, typed, year):
    chat.send("컴공")
    assert "[3/5]" in chat.send(typed)
    assert json.loads(chat.db.execute("select draft from people").fetchone()[0])["year"] == year


def test_graduate_students_learn_how_to_get_graduate_notices(chat):
    chat.send("컴공")
    chat.send("대학원생이에요")
    assert "‘대학원, 장학’처럼" in chat.send("재학")
    chat.send("대학원, 장학")
    chat.send("건너뛰기")
    saved = json.loads(chat.db.execute("select profile from people").fetchone()[0])
    saved["year_of"] = TODAY.year
    for title in ("2026학년도 2학기 대학원 강의평가 및 성적공개 안내", "대학원 학위청구논문 심사비 납부 안내"):
        notice = Notice(f"234:{title}", title, "일반대학원", TODAY.isoformat(), "https://a", "대상: 대학원생")
        assert match(saved, notice, local_facts(notice))
        assert not match({**saved, "year": "3학년", "interests": ["장학"]}, notice, local_facts(notice))


def test_undergraduates_do_not_see_the_graduate_hint(chat):
    chat.send("컴공")
    chat.send("3학년")
    assert "대학원" not in chat.send("재학")


class TestEditedBeforeDelivery:
    """요약이나 방해 금지가 끝나기를 기다리는 사이에 학교가 글을 고친다."""

    @pytest.fixture
    def phone(self):
        with connect(":memory:") as db:
            yield Phone(db)

    def notice(self, phone: Phone, school: School) -> None:
        phone.join("컴퓨터공학부", "1학년", "재학", "장학")
        school.write(235, "이전 공지")
        school.visit(phone.db, 235)
        school.write(235, "재단 장학생 모집", self.body(20))
        school.visit(phone.db, 235)

    def body(self, days: int) -> str:
        return f"대상: 재학생\n신청기간: {TODAY + timedelta(days=days):%Y. %m. %d.}까지"

    def test_only_the_latest_version_is_sent(self, phone):
        school = School()
        self.notice(phone, school)
        for days in (25, 30):
            school.edit(235, body=self.body(days))
            school.visit(phone.db, 235)
        got = phone.receive()
        assert len(got) == 1 and "D-30" in got[0]
        assert phone.receive() == []

    def test_a_delivered_notice_still_gets_its_correction(self, phone):
        school = School()
        self.notice(phone, school)
        assert len(phone.receive()) == 1
        school.edit(235, body=self.body(25))
        school.visit(phone.db, 235)
        assert "마감이 바뀌었어요" in phone.receive()[0]

    def test_other_students_and_records_stay(self, phone):
        school = School()
        self.notice(phone, school)
        sent = Phone(phone.db, 8)
        with phone.db:
            phone.db.execute("insert into people(chat,state,profile) select 8,state,profile from people where chat=7")
            phone.db.execute("insert into mail(chat,post,reason,sent) select 8,post,reason,1 from mail where chat=7")
        school.edit(235, body=self.body(25))
        school.visit(phone.db, 235)
        assert len(phone.receive()) == 2  # 7은 고친 글 한 통, 8은 이미 받은 글의 수정 알림 한 통
        assert sent.db.execute("select count(*) from mail where chat=8 and sent is not null").fetchone()[0] == 2
        assert phone.db.execute("select count(*) from mail").fetchone()[0] == 4

    def test_summary_after_an_outage_lists_it_once(self, phone):
        school = School()
        self.notice(phone, school)
        with phone.db:
            phone.db.execute("update posts set published='2026-01-01' where key like '235:%' and title!='이전 공지'")
        CatchupSession(now=time.time()).hold_backlog(phone.db)
        school.edit(235, body=self.body(25))
        school.visit(phone.db, 235, after_outage=True)
        assert "\n".join(phone.receive()).count("재단 장학생 모집") == 1

    def test_a_missed_deadline_change_is_not_hidden_by_a_later_edit(self, phone):
        school = School()
        self.notice(phone, school)
        phone.receive()
        school.edit(235, body=self.body(10))
        school.visit(phone.db, 235)
        school.edit(235, body=self.body(10) + "\n문의: 학생복지팀 3번 창구로 변경")
        school.visit(phone.db, 235)
        got = phone.receive()
        assert len(got) == 1
        assert "마감이 바뀌었어요" in got[0] and "D-10" in got[0]

    def test_two_deadline_changes_become_one(self, phone):
        school = School()
        self.notice(phone, school)
        phone.receive()
        for days in (25, 30):
            school.edit(235, body=self.body(days))
            school.visit(phone.db, 235)
        got = phone.receive()
        first, last = (TODAY + timedelta(days=d) for d in (20, 30))
        assert len(got) == 1 and got[0].count("마감이 바뀌었어요") == 1
        note = next(line for line in got[0].splitlines() if "마감이 바뀌었어요" in line)
        assert all(f"{day.month}월 {day.day}일" in note for day in (first, last))

    def test_never_received_notice_has_no_change_note(self, phone):
        school = School()
        self.notice(phone, school)
        school.edit(235, body=self.body(25))
        school.visit(phone.db, 235)
        assert "바뀌었어요" not in phone.receive()[0]

    def test_waiting_student_gets_the_newest_text_after_the_limit(self, phone):
        school = School()
        self.notice(phone, school)
        for window in range(1, 6):
            school.edit(235, body=f"{self.body(20)}\n문의: {window}번 창구로 변경")
            school.visit(phone.db, 235)
        got = phone.receive()
        assert len(got) == 1
        shown = phone.db.execute(
            "select body from posts join mail on mail.post=posts.id where sent is not null"
        ).fetchone()[0]
        assert "5번 창구" in shown

    def test_edit_does_not_put_off_a_summary_that_is_already_due(self, phone):
        school = School()
        with phone.db:
            phone.db.execute("insert or ignore into people(chat) values(7)")
        self.notice(phone, school)
        late = time.time() - 60
        with phone.db:
            phone.db.execute("update people set mode='weekly' where chat=7")
            phone.db.execute("update mail set due=?", (late,))
        school.edit(235, body=self.body(25))
        school.visit(phone.db, 235)
        assert [row[0] for row in phone.db.execute("select due from mail where bundled is null")] == [late]

    def test_notice_that_turns_out_to_be_for_others_is_dropped(self, phone):
        school = School()
        self.notice(phone, school)
        school.edit(235, body=self.body(20).replace("재학생", "3학년 재학생"))
        school.visit(phone.db, 235)
        assert phone.receive() == []

    def test_notice_is_kept_when_the_edit_only_hides_why_it_was_sent(self, phone):
        school = School()
        self.notice(phone, school)
        school.edit(235, title="재단 안내", body=self.body(20).replace("재학생", "전체"))
        school.visit(phone.db, 235)
        got = phone.receive()
        assert len(got) == 1 and "재단 안내" in got[0]

    def test_paused_student_gets_the_newest_text_later(self, phone):
        school = School()
        self.notice(phone, school)
        with phone.db:
            phone.db.execute("update people set state='paused' where chat=7")
        school.edit(235, body=self.body(25))
        school.visit(phone.db, 235)
        school.write(235, "다른 재단 장학생 모집", self.body(9))
        school.visit(phone.db, 235)
        with phone.db:
            phone.db.execute("update people set state='active' where chat=7")
        got = phone.receive()
        assert len(got) == 1 and "D-25" in got[0]

    def test_restored_text_replaces_the_mistaken_edit(self, phone):
        school = School()
        self.notice(phone, school)
        for days in (25, 30, 25, 20):
            school.edit(235, body=self.body(days))
            school.visit(phone.db, 235)
        got = phone.receive()
        assert len(got) == 1 and "D-20" in got[0]

    def test_mistake_fixed_before_delivery_sends_nothing(self, phone):
        school = School()
        self.notice(phone, school)
        phone.receive()
        for days in (25, 20):
            school.edit(235, body=self.body(days))
            school.visit(phone.db, 235)
        assert phone.receive() == []

    def test_restored_deadline_is_told_to_those_who_saw_the_mistake(self, phone):
        school = School()
        self.notice(phone, school)
        phone.receive()
        for days in (25, 20):
            school.edit(235, body=self.body(days))
            school.visit(phone.db, 235)
            assert "마감이 바뀌었어요" in phone.receive()[0]

    def test_page_that_keeps_switching_stops(self, phone):
        school = School()
        self.notice(phone, school)
        got = phone.receive()
        for days in (25, 20) * 10:
            school.edit(235, body=self.body(days))
            school.visit(phone.db, 235)
            got += phone.receive()
        assert len(got) == 1 + crawl.MAX_VERSIONS

    def test_replaced_text_is_not_listed_as_a_change(self, phone):
        school = School()
        self.notice(phone, school)
        phone.receive()
        for place in ("A관 101호", "B관 202호"):
            school.edit(235, body=f"{self.body(20)}\n설명회 장소: {place}로 변경")
            school.visit(phone.db, 235)
        got = phone.receive()
        assert len(got) == 1 and "B관 202호" in got[0] and "A관 101호" not in got[0]

    def test_deadline_only_ai_could_read_is_not_lost(self, phone):
        school = School()
        self.notice(phone, school)
        with phone.db:
            phone.db.execute(
                "update posts set body='대상: 재학생\n마감은 그림을 보세요' where title='재단 장학생 모집'"
            )
        school.edit(235, body="대상: 재학생\n마감은 그림을 보세요. 문의: 3번 창구로 변경")
        school.visit(phone.db, 235)
        assert any("D-20" in text for text in phone.receive())

    def test_last_text_wins_even_after_switching_twice(self, phone):
        school = School()
        self.notice(phone, school)
        phone.receive()
        for days in (25, 20, 25, 20):
            school.edit(235, body=self.body(days))
            school.visit(phone.db, 235)
        assert phone.receive() == []

    def test_long_notice_restored_before_delivery_sends_nothing(self, phone):
        school = School()
        self.notice(phone, school)
        phone.receive()
        long = "\n학과 사무실에 문의해 주세요." * 200
        school.edit(235, body=self.body(20) + long)
        school.visit(phone.db, 235)
        phone.receive()
        for days in (25, 20):
            school.edit(235, body=self.body(days) + long)
            school.visit(phone.db, 235)
        assert phone.receive() == []

    def test_copy_on_another_board_reaches_a_student_whose_copy_was_withdrawn(self, phone):
        school = School()
        self.notice(phone, school)
        school.write(234, "이전 공지")
        school.visit(phone.db, 234)
        school.edit(235, body=self.body(20).replace("재학생", "3학년 재학생"))
        school.visit(phone.db, 235)
        school.write(234, "재단 장학생 모집", self.body(20))
        school.visit(phone.db, 234)
        assert len(phone.receive()) == 1

    def test_edit_while_the_card_is_being_sent(self, phone):
        school = School()
        self.notice(phone, school)
        phone.receive()
        school.edit(235, body=self.body(25))
        school.visit(phone.db, 235)
        send = phone.call

        async def call(method, **payload):
            phone.call = send
            school.edit(235, body=self.body(20))
            await crawl.collect(phone.db, school, BOARDS[235])
            return await send(method, **payload)

        phone.call = call
        got = phone.receive()
        assert len(got) == 2
        assert "D-25" in got[0] and "마감이 바뀌었어요" in got[1] and "D-20" in got[1]

    def test_title_already_marked_by_the_school(self, phone):
        school = School()
        phone.join("컴퓨터공학부", "1학년", "재학", "장학")
        school.write(235, "이전 공지")
        school.visit(phone.db, 235)
        school.write(235, "[수정] 재단 장학생 모집", self.body(20) + "\n장소: A관 101호")
        school.visit(phone.db, 235)
        phone.receive()
        school.edit(235, body=self.body(20) + "\n장소: B관 202호")
        school.visit(phone.db, 235)
        got = phone.receive()
        assert "제목이" not in got[0] and "202호" in got[0]

    def test_edit_does_not_cut_a_retry_wait_short(self, phone):
        school = School()
        self.notice(phone, school)

        async def busy(method, **payload):
            raise Failure(429, 500)

        phone.call = busy
        asyncio.run(drain(phone.db, phone))
        school.edit(235, body=self.body(25))
        school.visit(phone.db, 235)
        due = phone.db.execute("select due from mail where bundled is null").fetchone()[0]
        assert due > time.time() + 400

    def test_correction_is_kept_when_ai_declines_a_later_small_edit(self, phone, monkeypatch):
        school = School()
        self.notice(phone, school)
        phone.receive()
        school.edit(235, body=self.body(5))
        school.visit(phone.db, 235)
        monkeypatch.setattr(crawl, "judge_notice", AsyncMock(return_value={7: (False, "")}))
        school.edit(235, body=self.body(5) + "\n문의: 3번 창구로 변경")
        school.visit(phone.db, 235)
        got = phone.receive()
        assert len(got) == 1 and "마감이 바뀌었어요" in got[0]

    def test_student_who_paused_hears_everything_that_changed(self, phone):
        school = School()
        self.notice(phone, school)
        phone.receive()
        with phone.db:
            phone.db.execute("update people set state='paused' where chat=7")
        school.edit(235, body=self.body(5))
        school.visit(phone.db, 235)
        with phone.db:
            phone.db.execute("update people set state='active' where chat=7")
        school.edit(235, body=self.body(5) + "\n문의: 3번 창구로 변경")
        school.visit(phone.db, 235)
        assert "마감이 바뀌었어요" in phone.receive()[0]
