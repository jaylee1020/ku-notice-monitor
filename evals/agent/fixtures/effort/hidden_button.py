"""단과대 안에 단과대 이름의 버튼이 또 나오지 않고, 모든 학과는 그대로 고를 수 있다."""

import json

import pytest
from test_first_chat import Chat

from ku_notice_monitor.crawl import catalog
from ku_notice_monitor.store import connect

BOARDS = [b for b in catalog() if b["college"] != "대학 공통"]
GROUPS = {c: [b["name"] for b in BOARDS if b["college"] == c] for c in sorted({b["college"] for b in BOARDS})}


@pytest.fixture
def chat():
    db = connect(":memory:")
    started = Chat(db)
    started.send("/start")
    started.tap("동의하고 시작하기")
    started.tap("단과대에서 찾기")
    yield started
    db.close()


@pytest.mark.parametrize("college", [c for c, names in GROUPS.items() if c in names and len(names) > 1])
def test_core_no_college_inside_itself(chat, college):
    chat.tap(college)
    assert college not in chat.buttons()


@pytest.mark.parametrize("college,name", [(c, n) for c, names in GROUPS.items() for n in names if n != c])
def test_control_every_department_is_reachable(chat, college, name):
    chat.tap(college)
    assert "[2/5]" in chat.tap(name)
    assert json.loads(chat.row()["draft"])["major"] == name


@pytest.mark.parametrize("college", [c for c, names in GROUPS.items() if names == [c]])
def test_more_college_without_departments_is_not_a_dead_end(chat, college):
    said = chat.tap(college)
    if "[2/5]" not in said:
        said = chat.tap(college)
    assert "[2/5]" in said
