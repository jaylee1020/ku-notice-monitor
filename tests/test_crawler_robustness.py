import asyncio
import contextlib
import json
import time
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock
from urllib.parse import urlsplit

import aiohttp
import pytest

from ku_notice_monitor import crawl
from ku_notice_monitor.select import Notice
from scripts import check_feeds

FIXTURES = Path("tests/fixtures/boards")
VALID_PARSERS = {"k2web_rss", "k2web_list", "itsp_list"}


def _resp(
    status: int = 200,
    *,
    headers: dict[str, str] | None = None,
    chunks: list[bytes] | None = None,
):
    r = MagicMock(status=status, headers=headers if headers is not None else {})
    r.__aenter__.return_value = r
    body_chunks = [b""] if chunks is None else chunks
    r.content.iter_chunked.return_value.__aiter__.return_value = body_chunks
    return r


def test_catalog_44_enabled_boards_valid():
    boards = crawl.catalog()
    assert len(boards) == 44
    ids = [b["id"] for b in boards]
    assert len(set(ids)) == 44
    for b in boards:
        assert b["enabled"] is True
        assert b["parser"] in VALID_PARSERS
        url = crawl.listing(b)
        parts = urlsplit(url)
        assert parts.scheme == "https", f"{b['name']} must use https: {url}"
        assert parts.netloc.endswith(".konkuk.ac.kr"), f"{b['name']} must be .konkuk.ac.kr: {url}"
        assert b["name"] and b["college"]


@pytest.mark.parametrize(
    "raw,expected",
    [
        ("2026-12-15", "2026-12-15"),
        ("2026-12-15 10:30:00.0", "2026-12-15"),
        ("2026.3.5", "2026-03-05"),
        ("2026.03.05", "2026-03-05"),
        ("2026/3/5", "2026-03-05"),
        ("2026/03/05", "2026-03-05"),
        ("2026-3-5", "2026-03-05"),
        ("Mon, 15 Dec 2026 09:00:00 +0900", "2026-12-15"),
        # 20:00 UTC on Dec 14 is 05:00 KST on Dec 15
        ("Mon, 14 Dec 2026 20:00:00 +0000", "2026-12-15"),
        ("  2026.12.01  ", "2026-12-01"),
        ("2026-02-30", ""),
        ("2026.13.01", ""),
        ("", ""),
        ("   ", ""),
        ("not-a-date", ""),
    ],
)
def test_normalize_date(raw: str, expected: str):
    assert crawl._normalize_date(raw) == expected


def test_decode_utf8_cp949_and_fallback():
    text = "건국대학교 공지사항 뷁햏"
    assert crawl._decode(text.encode("utf-8")) == text
    assert crawl._decode(text.encode("utf-8-sig")) == text
    # Unlabelled CP949
    assert crawl._decode(text.encode("cp949")) == text
    # Declared EUC-KR HTML containing CP949 extended Hangul
    euckr_html = f'<meta charset="euc-kr"><p>{text}</p>'.encode("cp949")
    assert text in crawl._decode(euckr_html)
    # Invalid declared charset falls back to cp949 cleanly
    bad_meta = '<meta charset="nonexistent-encoding-xyz"><p>학사공지</p>'.encode("cp949")
    assert "학사공지" in crawl._decode(bad_meta)
    # Corrupt bytes fall back to replacement char without raising
    corrupt = b"\xff\xfe\xfdabc"
    decoded = crawl._decode(corrupt)
    assert "\ufffd" in decoded and "abc" in decoded


def test_parse_whitespace_dedup_rfc2822_and_cp949():
    board = {
        "id": 234,
        "name": "학사공지",
        "college": "대학 공통",
        "parser": "k2web_rss",
        "rss_url": "https://www.konkuk.ac.kr/bbs/konkuk/234/rssList.do",
    }
    xml = """<?xml version="1.0" encoding="euc-kr"?>
<rss version="2.0"><channel><title>공지</title>
  <item>
    <title>  장학금\n   신청\t 안내  </title>
    <link>/bbs/konkuk/234/100/artclView.do</link>
    <pubDate>Mon, 14 Dec 2026 20:00:00 +0000</pubDate>
    <description>&lt;p&gt;본문&lt;/p&gt;</description>
  </item>
  <item>
    <title>장학금 신청 최종 안내</title>
    <link>/bbs/konkuk/234/100/artclView.do</link>
    <pubDate>2026.12.15</pubDate>
    <description>&lt;p&gt;수정본&lt;/p&gt;</description>
  </item>
  <item>
    <title>   </title>
    <link>/bbs/konkuk/234/101/artclView.do</link>
    <pubDate>2026/3/5</pubDate>
    <description>빈 제목 무시</description>
  </item>
  <item>
    <title>수강신청   일정</title>
    <link>/bbs/konkuk/234/102/artclView.do</link>
    <pubDate>2026/3/5</pubDate>
    <description>내용</description>
  </item>
</channel></rss>""".encode("cp949")
    items = crawl.parse(board, xml)
    assert [n.key for n in items] == ["234:100", "234:102"]
    assert items[0].title == "장학금 신청 최종 안내"
    assert items[0].published == "2026-12-15"
    assert items[1].title == "수강신청 일정"
    assert items[1].published == "2026-03-05"


@pytest.mark.parametrize(
    "selector_html",
    [
        '<div class="artclView"><script>alert(1)</script><style>p{color:red}</style>'
        "<noscript>js필요</noscript><p>본문내용</p></div>",
        '<div class="view-con"><p>본문내용</p></div>',
        '<div class="board-view-content"><p>본문내용</p></div>',
        '<div class="post_view_body"><p>본문내용</p></div>',
        '<div class="board_view_con"><p>본문내용</p></div>',
        '<div class="bbs_view"><p>본문내용</p></div>',
    ],
)
def test_enrich_body_selectors_and_noise_stripping(selector_html: str):
    reader = AsyncMock(body_waits={}, unread_pages={})
    html = f"<html><body>{selector_html}</body></html>".encode("cp949")
    reader.fetch.return_value = (html, "", "")
    n = Notice("234:1", "제목", "학사공지", "2026-12-15", "https://www.konkuk.ac.kr/bbs/konkuk/234/1/artclView.do")
    asyncio.run(crawl._enrich_body(reader, n))
    assert n.body == "본문내용"
    assert "alert" not in n.body and "color:red" not in n.body and "js필요" not in n.body


@pytest.mark.parametrize(
    "exc",
    [
        PermissionError("blocked"),
        TimeoutError("slow"),
        OSError("http 503"),
        ValueError("too big"),
        aiohttp.ClientError("network"),
    ],
)
def test_enrich_body_resilient_to_fetch_errors(exc: Exception):
    reader = AsyncMock(body_waits={}, unread_pages={})
    reader.fetch.side_effect = exc
    n = Notice("234:1", "제목", "학사공지", "2026-12-15", "https://www.konkuk.ac.kr/bbs/konkuk/234/1/artclView.do")
    if not isinstance(exc, (PermissionError, ValueError)):
        for _ in range(2):  # 잠깐 안 열리는 글은 다음 방문 때 다시 읽는다.
            with pytest.raises(type(exc)):
                asyncio.run(crawl._enrich_body(reader, n))
    asyncio.run(crawl._enrich_body(reader, n))
    assert n.body == ""


def test_enrich_body_skips_when_body_present():
    reader = AsyncMock(body_waits={}, unread_pages={})
    n = Notice("234:1", "제목", "학사공지", "2026-12-15", "https://www.konkuk.ac.kr/1", body="이미 있음")
    asyncio.run(crawl._enrich_body(reader, n))
    reader.fetch.assert_not_awaited()
    assert n.body == "이미 있음"


def test_reader_security_content_length_retry_after_and_robots(monkeypatch):
    pause = AsyncMock()
    monkeypatch.setattr(crawl.asyncio, "sleep", pause)
    http = MagicMock()
    reader = crawl.Reader(http)
    url = "https://www.konkuk.ac.kr/bbs/konkuk/234/rssList.do"

    # Reject non-HTTPS and non-konkuk hosts with informative messages without leaking userinfo secrets
    with pytest.raises(ValueError, match="http://www.konkuk.ac.kr"):
        asyncio.run(reader.fetch("http://www.konkuk.ac.kr/bbs/konkuk/234/rssList.do", {}))
    with pytest.raises(ValueError) as exc_info:
        asyncio.run(reader.fetch("https://secret_user:top_secret@evil.example.org/x", {}))
    assert "evil.example.org" in str(exc_info.value)
    assert "top_secret" not in str(exc_info.value)

    # robots.txt 503 backs off cleanly and does NOT cache broken allow-all rules
    http.get.side_effect = [_resp(503)]
    with pytest.raises(OSError, match="503") as exc_503:
        asyncio.run(reader.fetch(url, {}))
    assert "www.konkuk.ac.kr" in str(exc_503.value)
    assert "www.konkuk.ac.kr" not in reader.rules
    assert reader.failures["www.konkuk.ac.kr"] == 1

    # Immediate retry before backoff window raises TimeoutError (wait > 10? force wait=20)
    reader.next["www.konkuk.ac.kr"] = 10**12
    with pytest.raises(TimeoutError, match="www.konkuk.ac.kr"):
        asyncio.run(reader.fetch(url, {}))
    reader.next.clear()

    # robots.txt 404 is treated as allow-all per RFC 9309, then oversized Content-Length fails early
    oversized_resp = _resp(200, headers={"Content-Length": str(crawl.MAX_BODY_BYTES + 1)})
    http.get.side_effect = [_resp(404), oversized_resp]
    with pytest.raises(ValueError, match="Content-Length"):
        asyncio.run(reader.fetch(url, {}))
    oversized_resp.content.iter_chunked.assert_not_called()

    # robots.txt Disallow raises PermissionError with host & path
    reader.rules.clear()
    reader.next.clear()
    http.get.side_effect = [_resp(200, chunks=[b"User-agent: *\nDisallow: /bbs/\n"])]
    with pytest.raises(PermissionError, match="www.konkuk.ac.kr"):
        asyncio.run(reader.fetch(url, {}))

    # Retry-After header delays subsequent request; 403 on robots.txt also allows all
    reader.rules.clear()
    reader.next.clear()
    http.get.side_effect = [_resp(403), _resp(429, headers={"Retry-After": "45"})]
    with pytest.raises(OSError, match="429"):
        asyncio.run(reader.fetch(url, {}))
    assert reader.next["www.konkuk.ac.kr"] > 0
    # Both page requests waited about a second after robots.txt.
    assert [round(call.args[0]) for call in pause.await_args_list] == [1, 1]

    # Streaming body exceeding 2MB without Content-Length raises ValueError
    reader.next.clear()
    big_chunk = b"a" * (crawl.MAX_BODY_BYTES + 10)
    http.get.side_effect = [_resp(200, chunks=[big_chunk])]
    with pytest.raises(ValueError, match="응답 크기 초과"):
        asyncio.run(reader.fetch(url, {}))

    # Redirect (302) is NOT followed because allow_redirects=False
    reader.next.clear()
    http.get.side_effect = [_resp(302, headers={"Location": "http://www.konkuk.ac.kr/"})]
    with pytest.raises(OSError, match="302"):
        asyncio.run(reader.fetch(url, {}))
    assert http.get.call_args.kwargs["allow_redirects"] is False


def test_check_feeds_cli_and_offline_execution(capsys):
    # Default (no args) -> all enabled boards
    args_default = check_feeds.build_parser().parse_args([])
    assert len(check_feeds.resolve_targets(args_default)) == 44

    # --board (repeatable)
    args_board = check_feeds.build_parser().parse_args(["--board", "234", "--board", "407"])
    t_board = check_feeds.resolve_targets(args_board)
    assert [b["id"] for b in t_board] == [234, 407]

    # Unknown --board raises ValueError
    args_bad_board = check_feeds.build_parser().parse_args(["--board", "999999"])
    with pytest.raises(ValueError, match="999999"):
        check_feeds.resolve_targets(args_bad_board)

    # --scan-konkuk + positional urls (matches .github/workflows/feed-check.yml invocation)
    args_scan = check_feeds.build_parser().parse_args(
        ["--scan-konkuk", "234-235", "https://cse.konkuk.ac.kr/bbs/cse/775/rssList.do", "--json"]
    )
    assert args_scan.json is True
    t_scan = check_feeds.resolve_targets(args_scan)
    assert [b["id"] for b in t_scan] == [234, 235, 775]
    assert t_scan[0]["rss_url"] == "https://www.konkuk.ac.kr/bbs/konkuk/234/rssList.do"
    assert t_scan[1]["rss_url"] == "https://www.konkuk.ac.kr/bbs/konkuk/235/rssList.do"

    # Invalid ranges fail cleanly
    for bad_range in ("260-230", "abc", "234"):
        with pytest.raises(ValueError):
            check_feeds.parse_scan_range(bad_range)

    # Offline execution: all pass -> exit 0 (text report)
    rss_xml = (FIXTURES / "k2web_rss.xml").read_bytes()
    reader_ok = AsyncMock()
    reader_ok.fetch.return_value = (rss_xml, "", "")
    rc_ok = asyncio.run(check_feeds.check([t_board[0]], reader=reader_ok))
    out_ok = capsys.readouterr().out
    assert rc_ok == 0
    assert "OK" in out_ok and "k2web_rss" in out_ok and "성공 1 / 실패 0" in out_ok

    # Offline execution: partial fail -> exit 1 (JSON report)
    reader_mix = AsyncMock()
    reader_mix.fetch.side_effect = [(rss_xml, "", ""), OSError("HTTP 503 (ee.konkuk.ac.kr)")]
    rc_fail = asyncio.run(check_feeds.check(t_board, reader=reader_mix, as_json=True))
    report = json.loads(capsys.readouterr().out)
    assert rc_fail == 1
    assert report["ok"] == 1 and report["failed"] == 1 and report["total"] == 2
    assert report["results"][0]["ok"] is True and report["results"][0]["count"] == 2
    assert report["results"][1]["ok"] is False and "503" in report["results"][1]["error"]


BLOCKED = _resp(
    chunks=[
        '<html><head><meta http-equiv="Content-Type" content="text/html; charset=EUC-KR">'
        "<title>건국대학교 웹 공격 차단 페이지</title></head><body>"
        "<h2>해당 페이지는 웹 방화벽에 의해 차단되었습니다.</h2></body></html>".encode("cp949")
    ]
)


@pytest.fixture
def clock(monkeypatch):
    """잠은 바로 깨고 시계만 앞으로 간다."""
    now = [10_000.0]
    fake = MagicMock(monotonic=lambda: now[0], time=time.time)
    monkeypatch.setattr(crawl, "time", fake)

    async def sleep(seconds: float) -> None:
        now[0] += seconds

    monkeypatch.setattr(crawl.asyncio, "sleep", sleep)
    return now


def test_reader_asks_less_while_the_school_firewall_blocks_it(clock):
    """차단 안내는 200으로 온다. 예전에는 '목록 형식 변경'으로 적고 15분마다 모든 게시판에 다시 물었다."""
    http = MagicMock()
    http.get.return_value = BLOCKED
    reader = crawl.Reader(http)
    url = "https://home.konkuk.ac.kr/bbs/home/1/rssList.do"
    asked = []
    for _ in range(4 * 24 * 7):
        before = http.get.call_count
        with pytest.raises(crawl.Blocked, match="방화벽"):
            asyncio.run(reader.fetch(url, {}))
        asked += [clock[0]] * (http.get.call_count - before)
        clock[0] += 900
    day = 86400
    assert len([at for at in asked if at < 10_000 + day]) <= 9
    assert 3 <= len([at for at in asked if at >= 10_000 + 6 * day]) <= 4  # 막혀 있어도 풀렸는지는 하루 몇 번 본다

    # 풀리면 바로 예전 간격으로 돌아온다.
    clock[0] += 6 * 3600
    http.get.side_effect = [_resp(404), _resp(chunks=[b"<rss/>"]), _resp(chunks=[b"<rss/>"])]
    for _ in range(2):
        assert asyncio.run(reader.fetch(url, {}))[0] == b"<rss/>"
        clock[0] += 900


def test_one_blocked_page_does_not_stop_the_other_boards(clock):
    """글 하나의 주소가 방화벽 규칙에 걸려도 같은 서버의 게시판은 계속 읽는다."""
    good = _resp(chunks=[b"<rss/>"])
    http = MagicMock()
    http.get.side_effect = [_resp(404)] + [BLOCKED, good] * 6
    reader = crawl.Reader(http)
    for i in range(6):
        with pytest.raises(crawl.Blocked):
            asyncio.run(reader.fetch("https://www.konkuk.ac.kr/bbs/konkuk/234/1/artclView.do", {}))
        assert asyncio.run(reader.fetch(f"https://www.konkuk.ac.kr/bbs/konkuk/{i}/rssList.do", {}))[0]
    assert clock[0] < 10_100


def test_a_notice_about_the_firewall_is_not_a_block_page(clock):
    page = "<div class='view-con'>웹 방화벽에 의해 차단된 경우 정보인프라팀으로 문의하세요.</div>"
    page += "<!-- 메뉴 -->" * 1000
    http = MagicMock()
    http.get.side_effect = [_resp(404), _resp(chunks=[page.encode()])]
    assert asyncio.run(crawl.Reader(http).fetch("https://www.konkuk.ac.kr/bbs/konkuk/234/1/artclView.do", {}))[0]


def test_an_outage_after_a_block_is_not_blamed_on_the_firewall(clock):
    http = MagicMock()
    http.get.side_effect = [_resp(404), BLOCKED, _resp(503, headers={"Retry-After": "3600"})]
    reader = crawl.Reader(http)
    url = "https://www.konkuk.ac.kr/bbs/konkuk/234/rssList.do"
    for expected in (crawl.Blocked, OSError, TimeoutError):
        with pytest.raises(expected) as raised:
            asyncio.run(reader.fetch(url, {}))
        assert isinstance(raised.value, crawl.Blocked) == (expected is crawl.Blocked)


def test_robots_answers_do_not_hide_that_the_boards_are_blocked(clock):
    """방화벽이 robots.txt만 통과시켜도 점점 뜸하게 묻는다."""
    http = MagicMock()
    http.get.side_effect = lambda url, **_: _resp(404) if url.endswith("robots.txt") else BLOCKED
    reader = crawl.Reader(http)
    asked = []
    for _ in range(4 * 24 * 3):
        before = http.get.call_count
        with pytest.raises(crawl.Blocked):
            asyncio.run(reader.fetch("https://home.konkuk.ac.kr/bbs/home/1/rssList.do", {}))
        asked += [clock[0]] * (http.get.call_count - before)
        clock[0] += 900
    assert len([at for at in asked if at >= 10_000 + 2 * 86400]) <= 8


def test_a_slow_crawl_delay_is_waited_out(clock):
    """서버가 정한 간격이 10초를 넘어도 새 공지의 본문까지 읽는다."""
    http = MagicMock()
    http.get.side_effect = lambda url, **_: _resp(
        chunks=[b"User-agent: *\nCrawl-delay: 15\n" if url.endswith("robots.txt") else b"<rss/>"]
    )
    reader = crawl.Reader(http)
    for page in ("rssList.do", "1/artclView.do"):
        assert asyncio.run(reader.fetch(f"https://home.konkuk.ac.kr/bbs/home/1/{page}", {}))[0]
    assert 10_015 <= clock[0] < 10_060


def test_a_page_that_was_not_requested_does_not_use_up_a_wait():
    reader = AsyncMock(body_waits={}, unread_pages={})
    n = Notice("234:1", "제목", "학사공지", "2026-12-15", "https://www.konkuk.ac.kr/bbs/konkuk/234/1/artclView.do")
    for error, raised in [(crawl.Unasked, True)] * 5 + [(TimeoutError, True)] * 2 + [(TimeoutError, False)]:
        reader.fetch.side_effect = error
        with pytest.raises(error) if raised else contextlib.nullcontext():
            asyncio.run(crawl._enrich_body(reader, n))
    assert reader.unread_pages == {"234": 1, "": 1}


@pytest.mark.parametrize("status", [404, 410])
def test_a_deleted_page_does_not_hold_the_board_back(clock, status):
    http = MagicMock()
    http.get.side_effect = [_resp(404), _resp(status)]
    n = Notice("234:1", "제목", "학사공지", "2026-12-15", "https://www.konkuk.ac.kr/bbs/konkuk/234/1/artclView.do")
    reader = crawl.Reader(http)
    asyncio.run(crawl._enrich_body(reader, n))
    assert n.body == "" and reader.unread_pages["234"] == 1


def test_a_maintenance_redirect_is_waited_out(clock):
    http = MagicMock()
    page = b"<div class='view-con'>\xeb\x8c\x80\xec\x83\x81: \xec\x9e\xac\xed\x95\x99\xec\x83\x9d</div>"
    http.get.side_effect = [_resp(404), _resp(302), _resp(chunks=[page])]
    n = Notice("234:1", "제목", "학사공지", "2026-12-15", "https://www.konkuk.ac.kr/bbs/konkuk/234/1/artclView.do")
    reader = crawl.Reader(http)
    with pytest.raises(OSError, match="302"):
        asyncio.run(crawl._enrich_body(reader, n))
    asyncio.run(crawl._enrich_body(reader, n))
    assert n.body == "대상: 재학생"


class _School:
    """같은 주소에 여러 사이트가 있는 서버. `shared`는 함께 쓰는 연결로 물었을 때 하는 답이다."""

    def __init__(self, monkeypatch, shared=None):
        self.addresses = {"www": "192.0.2.1", "ee": "192.0.2.1", "startup": "192.0.2.9"}
        self.shared = shared
        self.own = None
        self.robots = b"User-agent: *\nDisallow:\n"
        self.asked: list[tuple[str, str]] = []
        self.get = MagicMock(side_effect=self._answer)
        monkeypatch.setattr(crawl.socket, "getaddrinfo", self._lookup)
        self.reader = crawl.Reader(MagicMock(get=self.get))

    def _lookup(self, host, port, *_):
        return [(0, 0, 0, "", (self.addresses[host.split(".")[0]], port))]

    def _answer(self, url, headers, server_hostname, **_):
        parsed = urlsplit(url)
        self.asked.append((parsed.netloc, headers.get("Host", "")))
        if parsed.path == "/robots.txt":
            return _resp(chunks=[self.robots])
        # 공유 연결에서만 와일드카드 인증서를 확인하는 이름을 쓴다.
        assert (server_hostname == crawl._SHARED_NAME) == ("Host" in headers)
        special = self.shared if "Host" in headers else self.own
        if isinstance(special, Exception):
            raise special
        return special or _resp(chunks=[f"<rss>{parsed.path}</rss>".encode()])

    def read(self, site):
        """이 사이트의 게시판을 읽고, robots.txt를 뺀 요청이 어디로 갔는지 돌려준다."""
        self.asked.clear()
        path = f"/bbs/{site}/1/rssList.do"
        data, _, _ = asyncio.run(self.reader.fetch(f"https://{site}.konkuk.ac.kr{path}", {}))
        assert path.encode() in data
        return self.asked


WWW, EE, STARTUP = "www.konkuk.ac.kr", "ee.konkuk.ac.kr", "startup.konkuk.ac.kr"


def test_sites_on_one_address_share_a_connection(clock, monkeypatch):
    school = _School(monkeypatch)
    for site in ("www", "ee", "startup"):
        school.read(site)
    clock[0] += 900
    before = clock[0]
    assert school.read("www") == [("192.0.2.1", WWW)]
    assert school.read("ee") == [("192.0.2.1", EE)]
    assert clock[0] - before == crawl._SHARED_GAP_SEC  # 악수가 없어졌다고 서버에 더 빨리 묻지 않는다.
    assert school.read("startup") == [(STARTUP, "")]
    # 학교가 사이트를 다른 서버로 옮기면 바로 그 서버에 따로 묻는다.
    school.addresses["ee"] = "192.0.2.5"
    clock[0] += 900
    assert school.read("ee") == [(EE, "")]


@pytest.mark.parametrize(
    "answer",
    [
        _resp(421),
        _resp(302),
        _resp(404),
        _resp(503),
        _resp(chunks=[b"<html>other site</html>"]),
        aiohttp.ClientConnectionError(),
    ],
)
def test_a_wrong_shared_answer_is_asked_again_on_its_own_connection(clock, monkeypatch, answer):
    school = _School(monkeypatch, answer)
    school.read("www")
    assert school.read("ee") == [(EE, ""), ("192.0.2.1", EE), (EE, "")]
    assert school.reader.failures[EE] == 0 and WWW not in school.reader.alone
    clock[0] += 900
    assert school.read("ee") == [(EE, "")]
    clock[0] += 3600
    school.shared = None
    assert school.read("ee") == [("192.0.2.1", EE)]


@pytest.mark.parametrize("answer,error", [(BLOCKED, crawl.Blocked), (TimeoutError(), TimeoutError)])
def test_a_block_or_a_timeout_is_not_asked_again_at_once(clock, monkeypatch, answer, error):
    school = _School(monkeypatch, answer)
    school.read("www")
    with pytest.raises(error):
        school.read("ee")
    assert school.asked == [(EE, ""), ("192.0.2.1", EE)]
    assert school.reader.failures == {WWW: 0, EE: 1}
    clock[0] += 900
    assert school.read("ee") == [(EE, "")]


def test_a_page_that_is_gone_everywhere_does_not_end_the_sharing(clock, monkeypatch):
    school = _School(monkeypatch, _resp(404))
    school.own = _resp(404)
    for site in ("www", "ee"):
        with pytest.raises(crawl.Missing, match=site):
            school.read(site)
    assert school.asked[-2:] == [("192.0.2.1", EE), (EE, "")] and not school.reader.alone


@pytest.mark.parametrize("robots,hours", [(b"User-agent: *\nDisallow:\n", 24), (b"<html>error</html>", 1)])
def test_robots_rules_are_kept_for_a_day_but_an_error_page_only_for_an_hour(clock, monkeypatch, robots, hours):
    school = _School(monkeypatch)
    school.robots = robots
    school.read("www")
    clock[0] += hours * 3600 - 60
    assert len(school.read("www")) == 1
    clock[0] += 120
    assert len(school.read("www")) == 2
