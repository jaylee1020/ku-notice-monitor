import asyncio
import hashlib
import logging
import re
import socket
import sqlite3
import time
from dataclasses import replace
from datetime import date, datetime
from email.utils import parsedate_to_datetime
from functools import cache as cached
from pathlib import Path
from urllib.parse import urljoin, urlsplit
from urllib.robotparser import RobotFileParser

import aiohttp
import yaml
from bs4 import BeautifulSoup, Tag

from .brief import brief
from .catchup import CatchupSession, catchup_enabled
from .revise import EDITED, STORED_LEN, change_since, what_changed, with_note
from .select import Facts, Notice, analyze, has_subscribers, judge_notice, local_facts, publish
from .store import KST

logger = logging.getLogger("ku_notice_monitor")
AGENT = "KUNoticeBot/2.0 (+https://github.com/jaylee1020/ku-notice-monitor)"
STALE_DAYS = 30
# Resends per notice, unless the deadline moved. Then the number of versions is the limit.
MAX_REVISIONS = 2
MAX_VERSIONS = 10
MAX_BODY_BYTES = 2_000_000
_BLOCK_PAGE = ("웹 공격 차단 페이지", "웹 방화벽에 의해 차단")
# One notice can trip a rule. Three pages in a row mean that the host refuses the bot.
_BLOCKS_BEFORE_REST = 3
_BLOCK_REST_SEC = 1800
_BLOCK_REST_MAX_SEC = 6 * 3600
# Visits that wait for an unreadable notice page before the notice goes out with what the list shows.
_BODY_RETRIES = 2
# The same for all notices of a board together, so that a queue of unreadable pages does not wait for days.
_BOARD_WAITS = 4
# A longer Crawl-delay would hold up every other board.
_LONGEST_PAUSE_SEC = 60
_ROBOTS_SEC = 24 * 3600  # The longest that RFC 9309 allows.
# The name that a shared connection asks a certificate for. No such site exists, so only a certificate for
# *.konkuk.ac.kr passes, and that one covers every host that shares the connection.
_SHARED_NAME = "ku-notice-bot.konkuk.ac.kr"
_ALONE_SEC = 3600  # How long a host keeps to its own connection after the shared one failed it.
# Without a handshake before each host, requests would reach the server twice as fast as they used to.
_SHARED_GAP_SEC = 0.25
_DATE_RE = re.compile(r"^(\d{4})[-./](\d{1,2})[-./](\d{1,2})(?:\D|$)")
_DATETIME_RE = re.compile(r"^(\d{4})[-./](\d{1,2})[-./](\d{1,2})[T\s]+(\d{1,2}):(\d{2})(?::(\d{2}))?")
_CHARSET_RE = re.compile(
    rb"""(?:encoding\s*=\s*["']?([A-Za-z0-9._-]+)|charset\s*=\s*["']?([A-Za-z0-9._-]+))""",
    re.IGNORECASE,
)
# RSS cuts the description at 300 characters, tags and trailing spaces included.
_RSS_CUT_LEN = 270
# How far back to look when the bot was away: one long RSS page, or some more list pages.
_GAP_RSS_ROWS = 200
_GAP_PAGES = 6
_GAP_RETRIES = 3
# Then once per visit, about three days at the usual interval. Time while the bot is off does not count.
_GAP_LATER_RETRIES = 288
# A cache row with this ending keeps the last notice before an unread gap and the later retries.
_GAP_MARK = "#gap"
_DETAIL_SELECTORS = ".artclView,.view-con,.board-view-content,.post_view_body,.board_view_con,.bbs_view"


def _normalize_date(raw: str) -> str:
    text = " ".join((raw or "").split())
    if not text:
        return ""
    found = _DATE_RE.match(text)
    if found:
        try:
            return date(int(found[1]), int(found[2]), int(found[3])).isoformat()
        except ValueError:
            return ""
    try:
        dt = parsedate_to_datetime(text)
    except (TypeError, ValueError, IndexError, OverflowError):
        return ""
    if dt.tzinfo is not None:
        dt = dt.astimezone(KST)
    return dt.date().isoformat()


def _parse_published_ts(raw: str) -> float | None:
    text = " ".join((raw or "").split())
    if not text:
        return None
    if ":" in text:
        try:
            parsed = datetime.fromisoformat(text)
            return (parsed if parsed.tzinfo else parsed.replace(tzinfo=KST)).timestamp()
        except ValueError:
            pass
    dt_match = _DATETIME_RE.match(text)
    if dt_match:
        try:
            dt = datetime(
                int(dt_match[1]),
                int(dt_match[2]),
                int(dt_match[3]),
                int(dt_match[4]),
                int(dt_match[5]),
                int(dt_match[6] or 0),
                tzinfo=KST,
            )
            return dt.timestamp()
        except ValueError:
            return None
    if _DATE_RE.match(text):
        return None
    try:
        dt = parsedate_to_datetime(text)
    except (TypeError, ValueError, IndexError, OverflowError):
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=KST)
    return dt.timestamp()


def _decode(data: bytes) -> str:
    try:
        return data.decode("utf-8-sig")
    except UnicodeDecodeError:
        pass
    candidates: list[str] = []
    match = _CHARSET_RE.search(data[:2048])
    if match:
        sniffed = (match[1] or match[2]).decode("ascii", errors="ignore").strip().lower()
        if sniffed in {"euc-kr", "euckr", "ks_c_5601-1987"}:
            candidates.append("cp949")
        elif sniffed and sniffed not in {"utf-8", "utf8", "ascii", "latin-1", "iso-8859-1"}:
            candidates.append(sniffed)
    if "cp949" not in candidates:
        candidates.append("cp949")
    for enc in candidates:
        try:
            return data.decode(enc)
        except (LookupError, UnicodeDecodeError):
            continue
    return data.decode("utf-8-sig", errors="replace")


@cached
def catalog() -> list[dict]:
    path = Path("boards.yaml")
    if not path.is_file():
        path = Path(__file__).resolve().parents[2] / "boards.yaml"
    return [b for b in yaml.safe_load(path.read_text(encoding="utf-8"))["boards"] if b["enabled"]]


def listing(b: dict) -> str:
    return b["rss_url"] if b["parser"] == "k2web_rss" else b["list_url"]


def fingerprint(n: Notice) -> str:
    raw = f"{n.title.strip()}\n{n.published.strip()}\n{n.body.strip()}".encode()
    return hashlib.sha256(raw).hexdigest()


def parse(b: dict, data: bytes) -> list[Notice]:
    rss = b["parser"] == "k2web_rss"
    doc = BeautifulSoup(_decode(data), "xml" if rss else "html.parser")
    result: dict[str, Notice] = {}
    base = listing(b)

    def read(row: Tag, selector: str) -> str:
        el = row.select_one(selector)
        return el.get_text(" ", strip=True) if el else ""

    for row in doc.select("item" if rss else "tr"):
        body = ""
        cut = False
        if rss:
            link = read(row, "link")
            title = read(row, "title")
            published = read(row, "pubDate")
            raw = read(row, "description")
            body = BeautifulSoup(raw, "html.parser").get_text("\n", strip=True)
            cut = len(raw) >= _RSS_CUT_LEN
        elif b["parser"] == "itsp_list":
            a = row.select_one("a[data-itsp-view-link]")
            if not a:
                continue
            seq = str(a.get("data-itsp-view-link"))
            if not seq.isdigit():
                continue
            link = base.replace("BoardList.do", "BoardView.do") + "&seq=" + seq
            title = a.get_text(" ", strip=True)
            published = read(row, ".write_date")
        else:
            a = row.select_one('a[href*="artclView.do"]')
            if not a:
                continue
            link = str(a.get("href"))
            title = read(a, "strong") or a.get_text(" ", strip=True)
            published = read(row, ".td-date")
        if b["parser"] != "itsp_list":
            found = re.fullmatch(rf"/bbs/[\w-]+/{b['id']}/(\d+)/artclView\.do", urlsplit(urljoin(base, link)).path)
            if not found:
                continue
            seq = found[1]
            link = urlsplit(urljoin(base, link)).path
        title = " ".join(title.split())
        if title:
            # A pinned notice can show up twice. Keep its regular position, so that the last
            # entry is the oldest regular notice of the page.
            result.pop(seq, None)
            result[seq] = Notice(
                f"{b['id']}:{seq}",
                title,
                b["name"],
                _normalize_date(published),
                urljoin(base, link),
                body,
                b["college"],
                published_at=_parse_published_ts(published),
                cut=cut,
            )
    if not result and not (doc.select_one(".no-data") or (rss and doc.channel and not doc.item)):
        raise ValueError("목록 형식 변경")
    return list(result.values())


class Missing(OSError):
    """The page is gone. Asking again will not help."""


class Unasked(TimeoutError):
    """The host is resting after failures, so the page was not requested at all."""


class Blocked(OSError):
    """The university firewall answered in place of the site. Asking again soon only prolongs that."""


class StillBlocked(Blocked, Unasked):
    """The host is resting because of the firewall."""


def _is_block_page(data: bytes) -> bool:
    # It arrives as an ordinary 200, so it reads as a changed list or as a robots.txt that allows everything.
    return len(data) < 5000 and any(words in _decode(data) for words in _BLOCK_PAGE)


class Reader:
    def __init__(self, http: aiohttp.ClientSession):
        self.http = http
        self.rules: dict[str, tuple[float, RobotFileParser]] = {}
        self.next: dict[str, float] = {}
        self.failures: dict[str, int] = {}
        self.page_failures: dict[int, int] = {}
        self.blocked: dict[str, int] = {}
        self.body_waits: dict[str, int] = {}
        self.unread_pages: dict[str, int] = {}
        self.addresses: dict[str, str] = {}
        self.alone: dict[str, float] = {}

    async def _shared_address(self, host: str) -> str:
        """The address of this host if another host has the same one, so that both can use one connection."""
        if host.count(".") != 3 or self.alone.get(host, 0) > time.monotonic():
            return ""  # A wildcard certificate covers one label only.
        try:
            async with asyncio.timeout(5):
                found = await asyncio.get_running_loop().getaddrinfo(host, 443, family=socket.AF_INET)
        except OSError:
            return ""
        address = self.addresses[host] = min(str(entry[4][0]) for entry in found)
        return address if list(self.addresses.values()).count(address) > 1 else ""

    async def fetch(self, url: str, headers: dict, robots: bool = False) -> tuple[bytes | None, str, str]:
        parsed = urlsplit(url)
        host = parsed.netloc
        safe_host = parsed.hostname or host
        if not host.endswith(".konkuk.ac.kr") or parsed.scheme != "https":
            raise ValueError(f"허용되지 않은 URL: {parsed.scheme}://{safe_host}")
        if not robots:
            if host not in self.rules or self.rules[host][0] < time.monotonic():
                data, _, _ = await self.fetch("https://" + host + "/robots.txt", {}, True)
                policy = RobotFileParser()
                policy.parse(_decode(data or b"").splitlines())
                # An error or a maintenance page also allows everything. Ask again soon after one of those.
                keep = _ROBOTS_SEC if b"user-agent" in (data or b"").lower() else 3600
                self.rules[host] = (time.monotonic() + keep, policy)
            if not self.rules[host][1].can_fetch(AGENT, url):
                raise PermissionError(f"robots.txt 수집 차단 ({safe_host}: {parsed.path})")
        wait = self.next.get(host, 0) - time.monotonic()
        if wait > 10 and self.blocked.get(host):
            raise StillBlocked(f"학교 웹 방화벽이 봇을 막아 쉬는 중 ({safe_host}: {wait / 60:.0f}분 남음)")
        if wait > 10 and self.failures.get(host):
            raise Unasked(f"요청 대기 시간 초과 ({safe_host}: {wait:.1f}s)")
        if wait > _LONGEST_PAUSE_SEC:
            raise TimeoutError(f"요청 간격이 너무 김 ({safe_host}: {wait:.1f}s)")
        if wait > 0:
            await asyncio.sleep(wait)
        # Each host answers for its own rules, so robots.txt always takes its own connection.
        shared = "" if robots else await self._shared_address(host)
        if shared:
            await asyncio.sleep(max(0, self.next.get(shared, 0) - time.monotonic()))
            self.next[shared] = time.monotonic() + _SHARED_GAP_SEC
        target = parsed._replace(netloc=shared).geturl() if shared else url
        sent = {"User-Agent": AGENT, **headers, **({"Host": host} if shared else {})}
        name = _SHARED_NAME if shared else None
        delay = 1 if robots else self.rules[host][1].crawl_delay(AGENT) or 1
        self.next[host] = time.monotonic() + int(delay)
        try:
            async with self.http.get(target, headers=sent, allow_redirects=False, server_hostname=name) as r:
                if robots and 400 <= r.status < 500:
                    self.failures[host] = 0
                    return b"", "", ""
                if r.status == 304 and not robots:
                    self.failures[host] = self.blocked[host] = 0
                    return None, "", ""
                if r.status != 200:
                    retry = r.headers.get("Retry-After", "")
                    if isinstance(retry, str) and retry.isdigit():
                        self.next[host] = max(self.next[host], time.monotonic() + int(retry))
                    raise (Missing if r.status in (404, 410) else OSError)(f"HTTP {r.status} ({safe_host})")
                content_length = r.headers.get("Content-Length", "")
                if isinstance(content_length, str) and content_length.strip().isdigit():
                    if int(content_length.strip()) > MAX_BODY_BYTES:
                        raise ValueError(f"응답 크기 초과 ({safe_host}: Content-Length={content_length.strip()})")
                buf = bytearray()
                async for chunk in r.content.iter_chunked(65536):
                    buf.extend(chunk)
                    if len(buf) > MAX_BODY_BYTES:
                        raise ValueError(f"응답 크기 초과 ({safe_host}: >{MAX_BODY_BYTES} bytes)")
                if _is_block_page(bytes(buf)):
                    self.blocked[host] = self.blocked.get(host, 0) + 1
                    if self.blocked[host] >= _BLOCKS_BEFORE_REST:
                        rest = _BLOCK_REST_SEC * 2 ** min(10, self.blocked[host] - _BLOCKS_BEFORE_REST)
                        self.next[host] = time.monotonic() + min(_BLOCK_REST_MAX_SEC, rest)
                    raise Blocked(f"학교 웹 방화벽이 봇을 막음 ({safe_host})")
                if shared and "/".join(parsed.path.split("/")[:4]).encode() not in buf:
                    raise OSError(f"다른 사이트의 응답 ({safe_host})")  # Every page names its own board.
                self.failures[host] = 0
                if not robots:
                    self.blocked[host] = 0  # The firewall may let robots.txt through and still block the boards.
                return bytes(buf), r.headers.get("ETag", ""), r.headers.get("Last-Modified", "")
        except (OSError, aiohttp.ClientError) as error:
            if not isinstance(error, Blocked):
                self.blocked[host] = 0  # An outage is not the firewall. The operator must look elsewhere.
            self.failures[host] = min(10, self.failures.get(host, 0) + 1)
            self.next[host] = max(self.next[host], time.monotonic() + 2 ** self.failures[host])
            if not shared:
                raise
            # The shared connection may be the reason, so this host goes back to its own one for a while.
            self.alone[host] = time.monotonic() + _ALONE_SEC
            if isinstance(error, (Blocked, TimeoutError)) or self.next[host] - time.monotonic() > 10:
                raise  # The server wants fewer requests. The next visit is soon enough.
        try:
            return await self.fetch(url, headers)
        except Missing:
            self.alone.pop(host, None)  # The page is gone on its own connection too.
            raise


def _block_text(content: Tag) -> str:
    """Break lines at blocks only. Editors wrap every few letters in a span, as in "3<span>학년</span>"."""
    for tag in content.select("br, p, div, li, tr, h1, h2, h3, h4, h5, h6"):
        tag.insert_before("\0")
        tag.insert_after("\0")
    for cell in content.select("td, th"):
        cell.insert_after(" ")
    lines = (" ".join(line.split()) for line in content.get_text().split("\0"))
    return "\n".join(line for line in lines if line)


def _count_text(reader: Reader, board: str, found: bool) -> None:
    """Pages in a row without their text: on this board, and on all boards together (the empty key)."""
    for key in (board, ""):
        reader.unread_pages[key] = 0 if found else reader.unread_pages.get(key, 0) + 1


async def _enrich_body(reader: Reader, n: Notice) -> None:
    """Read the whole text. Raise if it is better to come back for this notice at the next visit."""
    # RSS often cuts the text before the eligibility line.
    if n.body and not n.cut:
        return
    board = n.key.partition(":")[0]
    try:
        detail, _, _ = await reader.fetch(n.url, {})
    except (PermissionError, ValueError):
        return  # It will not be readable later either.
    except Missing:
        # One deleted notice is nothing. Many in a row mean that the links have moved.
        _count_text(reader, board, False)
        return
    except (aiohttp.ClientError, OSError, TimeoutError) as error:
        # Without its text a notice has no deadline and no eligibility, and it is never read again.
        # Notices are recorded oldest first, so stopping here loses none. A page that keeps failing must not
        # hold the board back, but a page that was not even requested tells nothing.
        if isinstance(error, Unasked):
            raise
        waits = reader.body_waits
        if waits.get(n.key, 0) < _BODY_RETRIES and waits.get(board, 0) < _BOARD_WAITS:
            waits[n.key], waits[board] = waits.get(n.key, 0) + 1, waits.get(board, 0) + 1
            raise
        waits.pop(n.key, None)
        _count_text(reader, board, False)
        return
    for key in (n.key, board):
        reader.body_waits.pop(key, None)
    if not detail:
        return
    soup = BeautifulSoup(_decode(detail), "html.parser")
    for tag in soup.select("script, style, noscript"):
        tag.decompose()
    content = soup.select_one(_DETAIL_SELECTORS)
    # A new page design would leave every notice without its text, and nothing else would show it.
    _count_text(reader, board, bool(content))
    if content:
        full = _block_text(content)
        if len("".join(full.split())) >= len("".join(n.body.split())):
            n.body, n.cut = full, False


async def _facts(db: sqlite3.Connection, reader: Reader, n: Notice) -> Facts:
    # Do not spend Gemini quota on a notice that nobody can receive.
    return await analyze(db, reader.http, n) if has_subscribers(db) else local_facts(n)


def _day(published: str) -> date | None:
    try:
        return date.fromisoformat(published[:10])
    except ValueError:
        return None


def _seq(n: Notice) -> int:
    return int(n.key.partition(":")[2])


async def _pushed_off(
    db: sqlite3.Connection, reader: Reader, b: dict, notices: list[Notice], gap: sqlite3.Row | None
) -> tuple[list[Notice], bool]:
    """Notices that left the first page before this visit, oldest page last, and whether that was all.

    The last entry of a page is its oldest regular notice. If even that one is newer than
    everything recorded, there is a gap between the page and the records. `gap` is one that
    an earlier visit could not read.
    """
    newest = db.execute(
        "select max(cast(substr(key,?) as integer)) from posts where key>=? and key<?",
        (len(str(b["id"])) + 2, f"{b['id']}:", f"{b['id']};"),
    ).fetchone()[0]
    if gap:
        newest = int(gap["etag"])
    elif not newest or not notices or _seq(notices[-1]) <= newest:
        return [], True
    url = listing(b)
    if b["parser"] == "k2web_rss":
        pages = [f"{url}?row={_GAP_RSS_ROWS}"]
    elif b["parser"] == "k2web_list":
        pages = [f"{url}?page={page}" for page in range(2, 2 + _GAP_PAGES)]
    else:
        return [], True
    complete = True
    seen = {n.key for n in notices}
    found: list[Notice] = []
    try:
        for page in pages:
            data, _, _ = await reader.fetch(page, {})
            older = [n for n in parse(b, data or b"") if n.key not in seen]
            # Anything below the newest record was already there before the first visit.
            found.extend(n for n in older if _seq(n) > newest)
            seen.update(n.key for n in older)
            if not older or _seq(older[-1]) <= newest:
                break
    except PermissionError:
        pass  # robots.txt will not allow it later either.
    except (OSError, TimeoutError, ValueError, aiohttp.ClientError):
        # A ValueError is a page that is not a list, e.g. a maintenance notice.
        # Retry the whole board next time, so that everything arrives together. A page that keeps
        # failing must not hold back new notices: remember where the gap starts and go on.
        failures = reader.page_failures[b["id"]] = reader.page_failures.get(b["id"], 0) + 1
        if not gap and failures < _GAP_RETRIES:
            raise
        tries = int(gap["modified"]) + 1 if gap else 0
        complete = tries >= _GAP_LATER_RETRIES
        if complete or not gap:
            logger.warning("밀려난 공지 확인 " + ("포기" if complete else "미룸"), extra={"board_id": b["id"]})
        with db:
            db.execute("insert or replace into cache values(?,?,?)", (url + _GAP_MARK, str(newest), str(tries)))
    reader.page_failures.pop(b["id"], None)
    if found:
        logger.info("밀려난 공지 확인", extra={"board_id": b["id"], "count": len(found)})
    return found, complete


async def collect(
    db: sqlite3.Connection,
    reader: Reader,
    b: dict,
    *,
    catchup: CatchupSession | None = None,
) -> None:
    url = listing(b)
    cache = db.execute("select etag,modified from cache where url=?", (url,)).fetchone()
    gap = db.execute("select etag,modified from cache where url=?", (url + _GAP_MARK,)).fetchone()
    headers = {k: v for k, v in zip(("If-None-Match", "If-Modified-Since"), cache or (), strict=False) if v}
    if gap:
        headers = {}  # The gap is still open even when the first page has not changed.
    data, etag, modified = await reader.fetch(url, headers)
    if data is None:
        return
    notices = parse(b, data)
    complete = True
    late: set[str] = set()
    if cache:
        pushed_off, complete = await _pushed_off(db, reader, b, notices, gap)
        notices += pushed_off
        late = {n.key for n in pushed_off}
    late_guard = CatchupSession() if late and catchup_enabled() else None
    days = [d for n in notices if (d := _day(n.published))]
    newest = max(days) if days else None
    for n in reversed(notices):
        fp = fingerprint(n)
        existing = db.execute("select fingerprint from posts where key=?", (n.key,)).fetchone()
        if existing is not None:
            stored_fp = str(existing["fingerprint"] or "")
            if not stored_fp:
                # An imported baseline row holds only the key. Fill in what the listing shows so
                # that search and the personal view work right after a migration.
                with db:
                    db.execute(
                        """update posts set fingerprint=?,
                           title=coalesce(nullif(title,''),?), board=coalesce(nullif(board,''),?),
                           published=coalesce(nullif(published,''),?), url=coalesce(nullif(url,''),?),
                           cut=case when body='' then ? else cut end,
                           body=coalesce(nullif(body,''),?), summary=coalesce(nullif(summary,''),?)
                           where key=?""",
                        (
                            fp,
                            n.title,
                            n.board,
                            n.published,
                            n.url,
                            n.cut,
                            n.body[:STORED_LEN],
                            brief(n.title, n.body, n.published),
                            n.key,
                        ),
                    )
                continue
            # Keep the original fingerprint immutable. Revision posts record
            # subsequent versions only after publish commits the queued mail.
            latest = db.execute(
                """select fingerprint from posts where key=?1 or (key>=?1||'#rev:' and key<?1||'#rev;')
                   order by id desc limit 1""",
                (n.key,),
            ).fetchone()
            if not cache or latest["fingerprint"] == fp:
                continue
            rev_key = f"{n.key}#rev:{fp[:12]}"
            versions = db.execute(
                """select key,title,body,published,deadline,cut,fingerprint,exists(
                       select 1 from mail m left join posts newer on newer.id=m.bundled
                       where m.post=posts.id and not (m.sent is null and coalesce(newer.key,'') like ?1||'#rev:%')
                   ) as told from posts
                   where key=?1 or (key>=?1||'#rev:' and key<?1||'#rev;') order by id desc""",
                (n.key,),
            ).fetchall()
            before = [v for v in versions if v["fingerprint"] == fp or v["key"].startswith(rev_key)]
            if len(versions) > MAX_VERSIONS or versions[0] in before:
                continue
            if before:
                # The school put an earlier text back. A page that switches between two trivial variants is not news.
                if not change_since(versions[0], before[0], unsure=""):
                    continue
                rev_key += f"-{len(before) + 1}"
            missed = catchup is not None and not catchup.is_recent(n)
            if not missed:
                await _enrich_body(reader, n)
            rev_title = n.title if n.title.startswith("[수정]") else EDITED + n.title
            rev = replace(n, key=rev_key, title=rev_title)
            old = versions[0]
            change = what_changed(
                old["title"].removeprefix(EDITED),
                old["body"] or "",
                n.title.removeprefix(EDITED) if old["title"].startswith(EDITED) else n.title,
                n.body,
                n.published,
                known=old["deadline"] or "",
                old_cut=None if old["cut"] is None else bool(old["cut"]),
                new_cut=n.cut,
            )
            told = sum(bool(v["told"]) for v in versions if "#rev:" in v["key"])
            if not change:
                publish(db, rev, local_facts(rev), True, fingerprint=fp)
                continue
            if told >= MAX_REVISIONS and not change.startswith("마감"):
                # Keep the new text for search, but do not send another card. A card that still waits gets the new text.
                facts = local_facts(rev)
                facts = replace(facts, summary=with_note(change, facts.summary))
                publish(db, rev, facts, bundle=missed, fingerprint=fp, only_waiting=True)
                continue
            if missed:
                publish(db, rev, local_facts(rev), bundle=True, fingerprint=fp)
                continue
            rev_facts = await _facts(db, reader, rev)
            rev_verdicts = await judge_notice(db, reader.http, rev, rev_facts)
            rev_facts = replace(rev_facts, summary=with_note(change, rev_facts.summary))
            publish(db, rev, rev_facts, fingerprint=fp, verdicts=rev_verdicts)
            continue
        day = _day(n.published)
        if not cache or (newest and day and (newest - day).days > STALE_DAYS):
            # First crawl of a board, or an old pinned notice we never recorded: remember, do not send.
            publish(db, n, Facts(""), True, fingerprint=fp)
            continue
        guard = catchup or (late_guard if n.key in late else None)
        if guard is not None and not guard.is_recent(n):
            publish(db, n, local_facts(n), bundle=True, fingerprint=fp)
            continue
        await _enrich_body(reader, n)
        facts = await _facts(db, reader, n)
        verdicts = await judge_notice(db, reader.http, n, facts)
        publish(db, n, facts, fingerprint=fp, verdicts=verdicts)
    reader.body_waits.pop(str(b["id"]), None)
    with db:
        db.execute("insert or replace into cache values(?,?,?)", (url, etag, modified))
        if complete:
            db.execute("delete from cache where url=?", (url + _GAP_MARK,))
