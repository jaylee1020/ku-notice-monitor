"""한 시간에 한 번만 목록을 통째로 읽고, 그 사이에는 새 글이 있는지만 묻는다."""

import asyncio
import time
from datetime import timedelta

import pytest
from test_gap_and_reposts import db, phone  # noqa: F401
from test_scenarios import BOARDS, TODAY, School

from ku_notice_monitor import crawl
from ku_notice_monitor.catchup import CatchupSession

RSS, LIST = 235, 262
PROBE = {RSS: "?row=1", LIST: "?row=1&page=2"}
BODY = "신청 대상: 재학생. 신청기간: 2026. 12. 1. ~ 2027. 12. 30."


class OddSchool(School):
    """`answers`에 적은 주소에는 그 답을 주거나 그 오류를 낸다."""

    def __init__(self) -> None:
        super().__init__()
        self.answers: dict[str, bytes | Exception] = {}

    async def fetch(self, url: str, headers: dict, robots: bool = False) -> tuple[bytes, str, str]:
        for ending, answer in self.answers.items():
            if url.endswith(ending):
                self.calls.append(url)
                if isinstance(answer, Exception):
                    raise answer
                return answer, "", ""
        return await super().fetch(url, headers, robots)


def opened(db, board: int) -> OddSchool:  # noqa: F811
    school = OddSchool()
    for i in range(5):
        school.write(board, f"예전 장학생 모집 {i}", BODY, days_ago=3)
    school.visit(db, board)
    school.calls.clear()
    return school


def asked(school: School) -> list[str]:
    calls = [url.rpartition("/")[2].partition("?") for url in school.calls]
    school.calls.clear()
    return [mark + query for page, mark, query in calls if page != "artclView.do"]


@pytest.mark.parametrize("board", [RSS, LIST])
def test_a_quiet_visit_asks_once_and_a_new_notice_comes_at_the_next_visit(phone, board):  # noqa: F811
    school = opened(phone.db, board)
    school.visit(phone.db, board)
    assert asked(school) == [PROBE[board]]
    school.write(board, "새 장학생 모집", BODY)
    school.visit(phone.db, board)
    assert asked(school) == [PROBE[board], ""]
    assert len(phone.receive()) == 1
    school.visit(phone.db, board)
    assert asked(school) == [PROBE[board]] and phone.receive() == []


def test_a_notice_that_appears_further_down_a_list_is_found_at_once(phone):  # noqa: F811
    school = opened(phone.db, LIST)
    school.posts[LIST].append(dict(seq=500, title="늦게 공개한 장학생 모집", body=BODY, day=TODAY - timedelta(days=1)))
    school.visit(phone.db, LIST)
    assert len(phone.receive()) == 1


@pytest.mark.parametrize("board", [RSS, LIST])
def test_an_edit_is_found_by_the_hourly_full_read(phone, board):  # noqa: F811
    school = opened(phone.db, board)
    school.posts[board][1].update(title="예전 장학생 모집 1(기간 연장)")
    school.visit(phone.db, board)
    assert asked(school) == [PROBE[board]] and phone.receive() == []
    read_at, mark = school.full_reads[board]
    school.full_reads[board] = read_at - crawl._FULL_READ_SEC, mark
    school.visit(phone.db, board)
    assert asked(school) == [""]  # An interval of an hour or more never adds a probe.
    assert "기간 연장" in "".join(phone.receive())


def test_an_unfinished_read_is_followed_by_a_full_read(phone):  # noqa: F811
    school = opened(phone.db, LIST)
    school.write(LIST, "새 장학생 모집", BODY)
    school.answers["artclView.do"] = TimeoutError()
    school.visit(phone.db, LIST)
    assert asked(school) == [PROBE[LIST], ""] and phone.receive() == []
    school.answers.clear()
    school.visit(phone.db, LIST)
    assert asked(school) == [""]
    assert len(phone.receive()) == 1


@pytest.mark.parametrize("board", [RSS, LIST])
@pytest.mark.parametrize(
    "answer", [b"", b"<html>maintenance</html>", b"<rss><channel></channel></rss>", crawl.Missing(), ValueError()]
)
def test_an_odd_answer_leads_to_a_full_read(phone, board, answer):  # noqa: F811
    school = opened(phone.db, board)
    school.write(board, "새 장학생 모집", BODY)
    school.answers[PROBE[board]] = answer
    school.visit(phone.db, board)
    assert asked(school) == [PROBE[board], ""]
    assert len(phone.receive()) == 1


def test_an_outage_is_reported_without_a_second_request(phone):  # noqa: F811
    school = opened(phone.db, RSS)
    school.broken.add(RSS)
    for request in (PROBE[RSS], ""):
        with pytest.raises(TimeoutError):
            asyncio.run(crawl.collect(phone.db, school, BOARDS[RSS]))  # type: ignore[arg-type]
        assert asked(school) == [request]


def test_catch_up_and_a_clock_set_back_read_fully(phone):  # noqa: F811
    school = opened(phone.db, RSS)
    asyncio.run(crawl.collect(phone.db, school, BOARDS[RSS], catchup=CatchupSession()))  # type: ignore[arg-type]
    assert asked(school) == [""]
    school.full_reads[RSS] = time.time() + 7200, school.full_reads[RSS][1]
    school.visit(phone.db, RSS)
    assert asked(school) == [""]


def test_a_list_without_a_second_regular_notice_is_always_read_fully(phone):  # noqa: F811
    school = School()
    school.write(LIST, "하나뿐인 장학생 모집", BODY)
    for _ in range(2):
        school.visit(phone.db, LIST)
    assert asked(school) == ["", ""]
