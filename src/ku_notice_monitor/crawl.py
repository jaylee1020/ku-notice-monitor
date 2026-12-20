import asyncio
import hashlib
import re
import sqlite3
import time
from datetime import date
from functools import cache as cached
from pathlib import Path
from urllib.parse import urljoin, urlsplit
from urllib.robotparser import RobotFileParser

import aiohttp
import yaml
from bs4 import BeautifulSoup, Tag

from .select import Facts, Notice, analyze, judge_notice, publish

AGENT = "KUNoticeBot/2.0 (+https://github.com/jaylee1020/ku-notice-monitor)"
STALE_DAYS = 30
MAX_REVISIONS = 2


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
    doc = BeautifulSoup(data.decode("utf-8-sig", errors="replace"), "xml" if rss else "html.parser")
    result = {}
    base = listing(b)

    def read(row: Tag, selector: str) -> str:
        el = row.select_one(selector)
        return el.get_text(" ", strip=True) if el else ""

    for row in doc.select("item" if rss else "tr"):
        body = ""
        if rss:
            link = read(row, "link")
            title = read(row, "title")
            date = read(row, "pubDate")
            body = BeautifulSoup(read(row, "description"), "html.parser").get_text("\n", strip=True)
        elif b["parser"] == "itsp_list":
            a = row.select_one("a[data-itsp-view-link]")
            if not a:
                continue
            seq = str(a.get("data-itsp-view-link"))
            if not seq.isdigit():
                continue
            link = base.replace("BoardList.do", "BoardView.do") + "&seq=" + seq
            title = a.get_text(" ", strip=True)
            date = read(row, ".write_date")
        else:
            a = row.select_one('a[href*="artclView.do"]')
            if not a:
                continue
            link = str(a.get("href"))
            title = read(a, "strong") or a.get_text(" ", strip=True)
            date = read(row, ".td-date")
        if b["parser"] != "itsp_list":
            found = re.fullmatch(rf"/bbs/[\w-]+/{b['id']}/(\d+)/artclView\.do", urlsplit(urljoin(base, link)).path)
            if not found:
                continue
            seq = found[1]
            link = urlsplit(urljoin(base, link)).path
        if title:
            result[seq] = Notice(
                f"{b['id']}:{seq}",
                title,
                b["name"],
                date[:10].replace(".", "-"),
                urljoin(base, link),
                body,
                b["college"],
            )
    if not result and not (doc.select_one(".no-data") or (rss and doc.channel and not doc.item)):
        raise ValueError("목록 형식 변경")
    return list(result.values())


class Reader:
    def __init__(self, http: aiohttp.ClientSession):
        self.http = http
        self.rules: dict[str, tuple[float, RobotFileParser]] = {}
        self.next: dict[str, float] = {}
        self.failures: dict[str, int] = {}

    async def fetch(self, url: str, headers: dict, robots: bool = False) -> tuple[bytes | None, str, str]:
        host = urlsplit(url).netloc
        if not host.endswith(".konkuk.ac.kr") or urlsplit(url).scheme != "https":
            raise ValueError
        if not robots:
            if host not in self.rules or self.rules[host][0] < time.monotonic():
                data, _, _ = await self.fetch("https://" + host + "/robots.txt", {}, True)
                policy = RobotFileParser()
                policy.parse((data or b"").decode("utf-8", errors="replace").splitlines())
                self.rules[host] = (time.monotonic() + 3600, policy)
            if not self.rules[host][1].can_fetch(AGENT, url):
                raise PermissionError
        wait = self.next.get(host, 0) - time.monotonic()
        if wait > 10:
            raise TimeoutError
        if wait > 0:
            await asyncio.sleep(wait)
        delay = 1 if robots else self.rules[host][1].crawl_delay(AGENT) or 1
        self.next[host] = time.monotonic() + int(delay)
        try:
            async with self.http.get(url, headers={"User-Agent": AGENT, **headers}, allow_redirects=False) as r:
                if robots and 400 <= r.status < 500:
                    return b"", "", ""
                if r.status == 304 and not robots:
                    return None, "", ""
                if r.status != 200:
                    retry = r.headers.get("Retry-After", "")
                    if retry.isdigit():
                        self.next[host] = max(self.next[host], time.monotonic() + int(retry))
                    raise OSError
                buf = bytearray()
                async for chunk in r.content.iter_chunked(65536):
                    buf.extend(chunk)
                    if len(buf) > 2_000_000:
                        raise ValueError
                self.failures[host] = 0
                return bytes(buf), r.headers.get("ETag", ""), r.headers.get("Last-Modified", "")
        except (OSError, aiohttp.ClientError):
            self.failures[host] = min(10, self.failures.get(host, 0) + 1)
            self.next[host] = max(self.next[host], time.monotonic() + 2 ** self.failures[host])
            raise


async def _enrich_body(reader: Reader, n: Notice) -> None:
    if n.body:
        return
    try:
        detail, _, _ = await reader.fetch(n.url, {})
    except (aiohttp.ClientError, OSError, ValueError):
        # One unavailable detail page must not starve the entire board.
        detail = None
    content = BeautifulSoup((detail or b"").decode("utf-8-sig", errors="replace"), "html.parser").select_one(
        ".artclView,.view-con,.board-view-content,.post_view_body"
    )
    if content:
        n.body = content.get_text("\n", strip=True)


def _day(published: str) -> date | None:
    try:
        return date.fromisoformat(published[:10])
    except ValueError:
        return None


async def collect(db: sqlite3.Connection, reader: Reader, b: dict) -> None:
    url = listing(b)
    cache = db.execute("select etag,modified from cache where url=?", (url,)).fetchone()
    headers = {k: v for k, v in zip(("If-None-Match", "If-Modified-Since"), cache or (), strict=False) if v}
    data, etag, modified = await reader.fetch(url, headers)
    if data is None:
        return
    notices = parse(b, data)
    days = [d for n in notices if (d := _day(n.published))]
    newest = max(days) if days else None
    for n in reversed(notices):
        fp = fingerprint(n)
        existing = db.execute("select fingerprint from posts where key=?", (n.key,)).fetchone()
        if existing is not None:
            stored_fp = str(existing["fingerprint"] or "")
            if not stored_fp:
                with db:
                    db.execute("update posts set fingerprint=? where key=?", (fp, n.key))
                continue
            if stored_fp == fp:
                continue
            # Keep the original fingerprint immutable. Revision posts record
            # subsequent versions only after publish commits the queued mail.
            if not cache:
                continue
            rev_key = f"{n.key}#rev:{fp[:12]}"
            revisions = db.execute(
                "select count(*) from posts where key like ?", (n.key + "#rev:%",)
            ).fetchone()[0]
            if revisions >= MAX_REVISIONS or db.execute("select 1 from posts where key=?", (rev_key,)).fetchone():
                continue
            await _enrich_body(reader, n)
            rev_title = n.title if n.title.startswith("[수정]") else f"[수정] {n.title}"
            rev = Notice(rev_key, rev_title, n.board, n.published, n.url, n.body, n.college)
            rev_facts = await analyze(db, reader.http, rev)
            rev_verdicts = await judge_notice(db, reader.http, rev, rev_facts)
            publish(db, rev, rev_facts, fingerprint=fp, verdicts=rev_verdicts)
            continue
        day = _day(n.published)
        if not cache or (newest and day and (newest - day).days > STALE_DAYS):
            # First crawl of a board, or an old pinned notice we never recorded: remember, do not send.
            publish(db, n, Facts(""), True, fingerprint=fp)
            continue
        await _enrich_body(reader, n)
        facts = await analyze(db, reader.http, n)
        verdicts = await judge_notice(db, reader.http, n, facts)
        publish(db, n, facts, fingerprint=fp, verdicts=verdicts)
    with db:
        db.execute("insert or replace into cache values(?,?,?)", (url, etag, modified))
