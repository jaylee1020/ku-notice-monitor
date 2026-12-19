"""Stage 1 offline tests: boards.yaml catalog, HTML/RSS parsers with saved fixtures, and polite crawling."""

from __future__ import annotations

import asyncio
import json
from datetime import datetime
from pathlib import Path
from unittest.mock import patch

import pytest

from ku_notice_monitor.boards import (
    DEFAULT_COLLEGE_NAME,
    board_infos_from_feeds,
    default_board_ids,
    group_boards_by_college,
    load_boards_file,
)
from ku_notice_monitor.config import (
    BOARDS_PATH,
    _resolve_boards_into_config,
    load_config,
    validate_config,
)
from ku_notice_monitor.feeds import (
    BoardCircuitBreaker,
    FeedParseError,
    MemoryFeedStateStore,
    fetch_all_feeds_detailed,
    parse_article_page,
    parse_html_board_list,
    parse_itsp_list_html,
    parse_k2web_list_html,
    parse_pub_date,
    resolve_board_url,
)
from ku_notice_monitor.net import (
    DownloadError,
    HostRateLimiter,
    RobotsChecker,
    RobotsDisallowedError,
    allowed_hosts_from_config,
)

FIXTURES_DIR = Path(__file__).resolve().parent / "fixtures" / "boards"


def _fixture_bytes(name: str) -> bytes:
    return (FIXTURES_DIR / name).read_bytes()


def _fixture_text(name: str) -> str:
    return (FIXTURES_DIR / name).read_text(encoding="utf-8")


def _zero_limiter() -> HostRateLimiter:
    async def noop_sleep(_seconds: float) -> None:
        return None

    return HostRateLimiter(max_concurrent_per_host=2, min_interval_seconds=0.0, sleep=noop_sleep)


# ---------------------------------------------------------------------------
# Catalog (boards.yaml / JSON) validation
# ---------------------------------------------------------------------------


def test_repository_boards_yaml_extends_coverage_and_preserves_original_eight(monkeypatch):
    monkeypatch.delenv("PROFILE_TEXT", raising=False)
    with patch("ku_notice_monitor.config.load_dotenv"):
        cfg = load_config()

    enabled = {name: feed for name, feed in cfg.feeds.items() if feed.enabled}
    disabled = {name: feed for name, feed in cfg.feeds.items() if not feed.enabled}

    # Extends well beyond the original 8 enabled boards across university + colleges/departments
    assert len(enabled) >= 35
    assert len(disabled) >= 4

    # Original 8 enabled boards keep exact names and IDs
    original_eight = {
        "학사공지": 234,
        "장학공지": 235,
        "국제교류": 237,
        "학생생활": 238,
        "일반공지": 240,
        "학사서식공지": 247,
        "대학일자리플러스": 4083,
        "컴퓨터공학부": 775,
    }
    for name, expected_id in original_eight.items():
        assert name in enabled
        assert enabled[name].id == expected_id

    # Every disabled board documents a clear reason
    for name, feed in disabled.items():
        assert feed.disabled_reason and feed.disabled_reason.strip(), f"{name} missing disabled_reason"

    # Every enabled HTML board specifies list_url and a supported parser
    html_boards = [feed for feed in enabled.values() if feed.source_type == "html"]
    assert html_boards
    for feed in html_boards:
        assert feed.list_url is not None and feed.list_url.startswith("https://")
        assert feed.parser in {"k2web_list", "itsp_list"}

    # Grouping covers 대학 공통 plus multiple colleges/departments
    groups = group_boards_by_college(cfg.model_dump()["feeds"])
    assert groups[0].name == DEFAULT_COLLEGE_NAME
    assert len(groups) >= 10
    college_names = {g.name for g in groups}
    assert {"문과대학", "이과대학", "공과대학", "사회과학대학", "경영대학", "사범대학"}.issubset(college_names)

    # Default selection for new users starts with core university boards (including 234 학사공지)
    defaults = default_board_ids(cfg.model_dump()["feeds"])
    assert {234, 235, 237, 238, 240, 247, 4083}.issubset(defaults)
    assert 407 not in defaults  # department boards are opt-in during onboarding


def test_load_boards_file_supports_yaml_json_and_dict_format(tmp_path):
    # JSON list format
    json_path = tmp_path / "boards.json"
    json_path.write_text(
        json.dumps(
            {
                "version": 1,
                "boards": [
                    {
                        "name": "전기전자공학부",
                        "id": 407,
                        "college": "공과대학",
                        "department": "전기전자공학부",
                        "category": "department",
                        "source_type": "html",
                        "parser": "k2web_list",
                        "list_url": "https://ee.konkuk.ac.kr/bbs/ee/407/artclList.do",
                        "enabled": True,
                    }
                ],
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    loaded = load_boards_file(json_path)
    assert loaded["전기전자공학부"]["id"] == 407
    assert loaded["전기전자공학부"]["source_type"] == "html"

    # Dict-keyed format
    dict_yaml = tmp_path / "boards_dict.yaml"
    dict_yaml.write_text(
        "boards:\n  학사공지:\n    id: 234\n    enabled: true\n",
        encoding="utf-8",
    )
    assert load_boards_file(dict_yaml)["학사공지"]["id"] == 234

    # Inline override merges on top of boards_file
    merged = _resolve_boards_into_config(
        {
            "boards_file": str(json_path),
            "feeds": {"전기전자공학부": {"enabled": False, "disabled_reason": "점검 중"}},
        },
        base_dir=tmp_path,
    )
    assert merged["feeds"]["전기전자공학부"]["enabled"] is False
    assert merged["feeds"]["전기전자공학부"]["id"] == 407


def test_config_validation_rejects_duplicate_ids_and_html_without_list_url():
    base = {
        "feeds": {
            "A": {"id": 234, "enabled": True},
            "B": {"id": 234, "enabled": True},
        },
        "ai": {"model": "gpt-6-luna"},
        "classification": {"action_window_days": 21},
        "notifications": {"digest_hour_kst": 21},
        "settings": {
            "base_url": "https://www.konkuk.ac.kr",
            "rss_url_template": "https://www.konkuk.ac.kr/bbs/konkuk/{board_id}/rssList.do",
            "allowed_download_hosts": ["konkuk.ac.kr"],
        },
    }
    with pytest.raises(ValueError, match="중복된 게시판 ID"):
        validate_config(base)

    base["feeds"] = {"HTML보드": {"id": 407, "enabled": True, "source_type": "html"}}
    with pytest.raises(ValueError, match="list_url"):
        validate_config(base)


def test_allowed_hosts_from_config_includes_list_url_hosts():
    cfg = {
        "feeds": {
            "창업": {
                "id": 51095,
                "source_type": "html",
                "list_url": "https://startup.konkuk.ac.kr/BoardList.do?menuSeq=46652&configSeq=51095",
            }
        },
        "settings": {
            "base_url": "https://www.konkuk.ac.kr",
            "allowed_download_hosts": ["konkuk.ac.kr"],
        },
    }
    hosts = allowed_hosts_from_config(cfg)
    assert "startup.konkuk.ac.kr" in hosts
    assert "konkuk.ac.kr" in hosts


# ---------------------------------------------------------------------------
# Saved fixture parser validation (no live network)
# ---------------------------------------------------------------------------


def test_k2web_list_parser_fixture_ee_deduplicates_pinned_and_strips_badges():
    html = _fixture_text("k2web_list_ee.html")
    articles = parse_k2web_list_html(
        html,
        board_name="전기전자공학부",
        board_id=407,
        base_url="https://ee.konkuk.ac.kr",
    )

    # Row 1215120 appears in both tr.notice and normal row -> deduplicated into 1 pinned item
    assert len(articles) == 2
    first, second = articles
    assert first.id == "1215120"
    assert first.title == "전기전자공학부 연구실 학부연구생 모집 안내"
    assert "새글" not in first.title
    assert first.link == "https://ee.konkuk.ac.kr/bbs/ee/407/1215120/artclView.do"
    assert first.author == "공과대학 행정실"
    assert first.pub_date == "2026-12-18 00:00:00"
    assert parse_pub_date(first.pub_date) == datetime(2026, 12, 18, 0, 0, 0)
    assert first.view_count == 65
    assert first.is_pinned is True
    assert first.attachment_count == 2

    assert second.id == "1214585"
    assert second.title == "2026학년도 동계 계절학기 수업료 환불 안내"
    assert "새글" not in second.title
    assert second.link == "https://ee.konkuk.ac.kr/bbs/ee/407/1214585/artclView.do"
    assert second.is_pinned is False
    assert second.attachment_count == 0
    assert second.view_count == 142


def test_k2web_list_parser_fixture_kbs_preserves_category_prefix():
    html = _fixture_text("k2web_list_kbs.html")
    articles = parse_k2web_list_html(
        html,
        board_name="경영대학",
        board_id=437,
        base_url="https://kbs.konkuk.ac.kr",
    )
    assert len(articles) == 2
    assert articles[0].title == "[장학] 2027학년도 1학기 경영대학 장학생 선발 안내"
    assert articles[0].is_pinned is True
    assert articles[0].attachment_count == 1
    assert articles[1].title == "[기타] 2026 정기학술세미나 참가 안내"
    assert articles[1].is_pinned is False
    assert articles[1].attachment_count == 0


def test_k2web_list_parser_empty_fixture_returns_empty_list():
    html = _fixture_text("k2web_list_empty.html")
    articles = parse_k2web_list_html(
        html,
        board_name="빈게시판",
        board_id=999,
        base_url="https://www.konkuk.ac.kr",
    )
    assert articles == []


def test_itsp_list_and_detail_parser_fixtures_startup():
    list_url = "https://startup.konkuk.ac.kr/BoardList.do?menuSeq=46652&configSeq=51095"
    html = _fixture_text("itsp_list_startup.html")
    articles = parse_itsp_list_html(
        html,
        board_name="창업지원본부",
        board_id=51095,
        base_url="https://startup.konkuk.ac.kr",
        list_url=list_url,
    )
    assert len(articles) == 2
    pinned, normal = articles
    assert pinned.id == "332275"
    assert pinned.title == "창의관 회의실 사용 관련 안내 [창업보육센터]"
    assert pinned.link == "https://startup.konkuk.ac.kr/BoardView.do?menuSeq=46652&configSeq=51095&seq=332275"
    assert pinned.author == "창업지원본부"
    assert pinned.pub_date == "2024-12-17 00:00:00"
    assert pinned.is_pinned is True
    assert pinned.attachment_count == 0

    assert normal.id == "395553"
    assert normal.title == "CES 2026 서울통합관 참여 학생기업 모집"
    assert normal.link == "https://startup.konkuk.ac.kr/BoardView.do?menuSeq=46652&configSeq=51095&seq=395553"
    assert normal.author == "창업교육센터"
    assert normal.pub_date == "2026-03-24 00:00:00"
    assert normal.is_pinned is False
    assert normal.attachment_count == 1

    # Detail page fixture parses cleanly via div.post_view_body
    detail_html = _fixture_text("itsp_detail_startup.html")
    page = parse_article_page(
        detail_html,
        base_url="https://startup.konkuk.ac.kr",
        allowed_hosts={"konkuk.ac.kr"},
    )
    assert page is not None
    assert page.body_source == "div.post_view_body"
    assert "학생 창업기업을 모집합니다" in page.body


def test_unparseable_spa_fixture_raises_parse_error_and_is_disabled_in_catalog():
    spa_html = _fixture_text("unparseable_spa_library.html")
    with pytest.raises(FeedParseError):
        parse_html_board_list(
            spa_html,
            parser="k2web_list",
            board_name="상허기념도서관",
            board_id=9001,
            base_url="https://library.konkuk.ac.kr",
            list_url="https://library.konkuk.ac.kr/",
        )
    with pytest.raises(FeedParseError):
        parse_html_board_list(
            spa_html,
            parser="itsp_list",
            board_name="상허기념도서관",
            board_id=9001,
            base_url="https://library.konkuk.ac.kr",
            list_url="https://library.konkuk.ac.kr/",
        )
    with pytest.raises(FeedParseError, match="지원하지 않는"):
        parse_html_board_list(
            spa_html,
            parser="unknown_parser",
            board_name="테스트",
            board_id=9999,
            base_url="https://library.konkuk.ac.kr",
            list_url="https://library.konkuk.ac.kr/",
        )

    boards = load_boards_file(BOARDS_PATH)
    assert boards["상허기념도서관"]["enabled"] is False
    assert "SPA" in str(boards["상허기념도서관"]["disabled_reason"])


def test_parse_pub_date_accepts_date_only_formats():
    assert parse_pub_date("2026.12.18") == datetime(2026, 12, 18, 0, 0, 0)
    assert parse_pub_date("2026-12-18") == datetime(2026, 12, 18, 0, 0, 0)


# ---------------------------------------------------------------------------
# Polite crawler integration for RSS + HTML boards (offline)
# ---------------------------------------------------------------------------


def test_fetch_all_feeds_detailed_handles_mixed_rss_and_html_with_etag_robots_and_breaker():
    cfg = {
        "feeds": {
            "학사공지": {
                "id": 234,
                "enabled": True,
                "source_type": "rss",
                "parser": "k2web_rss",
                "rss_url": "https://www.konkuk.ac.kr/bbs/konkuk/234/rssList.do",
            },
            "전기전자공학부": {
                "id": 407,
                "enabled": True,
                "source_type": "html",
                "parser": "k2web_list",
                "list_url": "https://ee.konkuk.ac.kr/bbs/ee/407/artclList.do",
            },
            "창업지원본부": {
                "id": 51095,
                "enabled": True,
                "source_type": "html",
                "parser": "itsp_list",
                "list_url": "https://startup.konkuk.ac.kr/BoardList.do?menuSeq=46652&configSeq=51095",
            },
            "로봇차단보드": {
                "id": 9901,
                "enabled": True,
                "source_type": "html",
                "parser": "k2web_list",
                "list_url": "https://blocked.konkuk.ac.kr/bbs/blocked/9901/artclList.do",
            },
            "비활성보드": {
                "id": 9001,
                "enabled": False,
                "source_type": "html",
                "list_url": "https://library.konkuk.ac.kr/",
                "disabled_reason": "SPA",
            },
        },
        "settings": {
            "ssl_verify": True,
            "base_url": "https://www.konkuk.ac.kr",
            "rss_url_template": "https://www.konkuk.ac.kr/bbs/konkuk/{board_id}/rssList.do",
            "allowed_download_hosts": ["konkuk.ac.kr"],
        },
    }

    rss_bytes = _fixture_bytes("k2web_rss.xml")
    ee_bytes = _fixture_bytes("k2web_list_ee.html")
    startup_bytes = _fixture_bytes("itsp_list_startup.html")
    requests_seen: list[tuple[str, dict | None]] = []

    async def fake_download(_session, url, *, headers=None, response_meta=None, **_kwargs):
        requests_seen.append((url, dict(headers) if headers else None))
        if "blocked.konkuk.ac.kr" in url:
            raise RobotsDisallowedError(url)
        if "rssList.do" in url:
            if headers and headers.get("If-None-Match") == '"rss-234"':
                if response_meta is not None:
                    response_meta["not_modified"] = True
                return None
            if response_meta is not None:
                response_meta["etag"] = '"rss-234"'
            return rss_bytes
        if "ee.konkuk.ac.kr" in url:
            if headers and headers.get("If-None-Match") == '"html-407"':
                if response_meta is not None:
                    response_meta["not_modified"] = True
                return None
            if response_meta is not None:
                response_meta["etag"] = '"html-407"'
            return ee_bytes
        if "startup.konkuk.ac.kr" in url:
            return startup_bytes
        raise DownloadError("HTTP 404 응답", status=404)

    store = MemoryFeedStateStore()
    breaker = BoardCircuitBreaker(failure_threshold=2, cooldown_seconds=600)

    with patch("ku_notice_monitor.feeds.download_bytes", side_effect=fake_download):
        batch1 = asyncio.run(
            fetch_all_feeds_detailed(
                cfg,
                state_store=store,
                circuit_breaker=breaker,
                rate_limiter=_zero_limiter(),
                robots_checker=RobotsChecker(),
            )
        )
        # Second run hits 304 Not Modified on both RSS and HTML board
        batch2 = asyncio.run(
            fetch_all_feeds_detailed(
                cfg,
                state_store=store,
                circuit_breaker=breaker,
                rate_limiter=_zero_limiter(),
                robots_checker=RobotsChecker(),
            )
        )

    # Disabled board is never fetched
    assert not any("library.konkuk.ac.kr" in u for u, _ in requests_seen)
    # 3 succeeded (2 RSS + 2 EE HTML + 2 Startup HTML = 6 articles), 1 robots-disallowed
    assert batch1.successful_count == 3
    assert batch1.failed_count == 1
    assert len(batch1.articles) == 6
    assert any(ev.kind == "robots_disallowed" and ev.board_id == 9901 for ev in batch1.events)

    # Second run reuses cached HTML + RSS articles via 304
    by_name = {s.name: s for s in batch2.statuses}
    assert by_name["학사공지"].not_modified is True
    assert by_name["학사공지"].article_count == 2
    assert by_name["전기전자공학부"].not_modified is True
    assert by_name["전기전자공학부"].article_count == 2
    assert any(
        "ee.konkuk.ac.kr" in url and hdrs == {"If-None-Match": '"html-407"'}
        for url, hdrs in requests_seen
    )


def test_resolve_board_url_and_board_infos_edge_cases():
    cfg = {
        "settings": {"rss_url_template": "https://www.konkuk.ac.kr/bbs/konkuk/{board_id}/rssList.do"}
    }
    assert resolve_board_url({"id": 234}, cfg) == (
        "rss",
        "https://www.konkuk.ac.kr/bbs/konkuk/234/rssList.do",
    )
    assert resolve_board_url(
        {"id": 407, "source_type": "html", "list_url": "https://ee.konkuk.ac.kr/bbs/ee/407/artclList.do"},
        cfg,
    ) == ("html", "https://ee.konkuk.ac.kr/bbs/ee/407/artclList.do")

    with pytest.raises(FeedParseError):
        resolve_board_url({"id": 407, "source_type": "html"}, cfg)

    infos = board_infos_from_feeds(
        {
            "A": {"id": 1, "source_type": "html", "list_url": "https://example.com/list"},
            "B": {"id": 2, "source_type": "rss"},
        }
    )
    assert infos[0].parser == "k2web_list"
    assert infos[1].parser == "k2web_rss"
