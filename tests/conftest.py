import socket
import time
from datetime import datetime, timedelta

import pytest

from ku_notice_monitor import select
from ku_notice_monitor.store import KST


def pytest_configure(config):
    """시험 도중 한국 날짜가 바뀌면 "며칠 남음"이 어긋난다. 자정 직전이면 넘긴 뒤에 시작한다."""
    now = datetime.now(KST)
    left = (datetime.combine(now.date() + timedelta(days=1), datetime.min.time(), KST) - now).total_seconds()
    if left < 90:
        time.sleep(left + 1)


@pytest.fixture(autouse=True)
def _fresh_gemini_minute():
    """1분 호출 제한은 프로세스에 남는다. 앞 시험의 호출이 뒤 시험의 호출을 막지 않게 한다."""
    select._summary_burst_log.clear()


@pytest.fixture(autouse=True)
def _no_school_lookup(monkeypatch):
    """시험은 학교 주소를 진짜로 찾지 않는다. 찾지 못한 호스트는 자기 연결로 묻는다."""
    real = socket.getaddrinfo

    def lookup(host, *args, **kwargs):
        if str(host).endswith(".konkuk.ac.kr"):
            raise socket.gaierror("시험")
        return real(host, *args, **kwargs)

    monkeypatch.setattr(socket, "getaddrinfo", lookup)
