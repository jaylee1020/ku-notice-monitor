"""게시판 카탈로그 데이터 파일(YAML/JSON) 로딩 및 단과대학/학과 그룹화."""

from __future__ import annotations

import json
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yaml

DEFAULT_BOARDS_FILE = "boards.yaml"
DEFAULT_COLLEGE_NAME = "대학 공통"


@dataclass(frozen=True)
class BoardInfo:
    """단과대학/학과 선택 UI와 수집 계층에서 공유하는 게시판 메타데이터."""

    id: int
    name: str
    college: str
    department: str | None
    category: str
    source_type: str
    parser: str | None
    enabled: bool
    default_selected: bool
    rss_url: str | None = None
    list_url: str | None = None
    disabled_reason: str | None = None


@dataclass(frozen=True)
class CollegeGroup:
    """단과대학(또는 대학 공통) 단위 게시판 묶음."""

    index: int
    name: str
    boards: tuple[BoardInfo, ...]

    @property
    def board_ids(self) -> set[int]:
        return {board.id for board in self.boards}


def load_boards_file(path: Path) -> dict[str, dict[str, Any]]:
    """YAML 또는 JSON 게시판 데이터 파일을 읽어 ``{게시판명: 설정dict}``로 변환한다."""
    if not path.is_file():
        raise FileNotFoundError(f"게시판 데이터 파일을 찾을 수 없습니다: {path}")

    raw_text = path.read_text(encoding="utf-8")
    if path.suffix.lower() == ".json":
        parsed = json.loads(raw_text)
    else:
        parsed = yaml.safe_load(raw_text)

    if not isinstance(parsed, dict):
        raise ValueError(f"게시판 데이터 파일 최상위 구조는 매핑이어야 합니다: {path}")

    raw_boards = parsed.get("boards", parsed.get("feeds"))
    if raw_boards is None:
        raise ValueError(f"게시판 데이터 파일에 'boards' 항목이 없습니다: {path}")

    result: dict[str, dict[str, Any]] = {}
    if isinstance(raw_boards, list):
        for idx, item in enumerate(raw_boards):
            if not isinstance(item, dict):
                raise ValueError(f"boards[{idx}]는 매핑이어야 합니다")
            name = str(item.get("name") or "").strip()
            if not name:
                raise ValueError(f"boards[{idx}].name은 비어 있을 수 없습니다")
            if name in result:
                raise ValueError(f"중복된 게시판 이름입니다: {name}")
            entry = {k: v for k, v in item.items() if k != "name"}
            result[name] = entry
        return result

    if isinstance(raw_boards, dict):
        for name, item in raw_boards.items():
            clean_name = str(name).strip()
            if not clean_name:
                raise ValueError("게시판 이름은 비어 있을 수 없습니다")
            if not isinstance(item, dict):
                raise ValueError(f"boards.{clean_name}은 매핑이어야 합니다")
            result[clean_name] = dict(item)
        return result

    raise ValueError(f"boards 항목은 리스트 또는 매핑이어야 합니다: {path}")


def _is_default_selected(feed: Mapping[str, Any]) -> bool:
    explicit = feed.get("default_selected")
    if explicit is not None:
        return bool(explicit)
    category = str(feed.get("category") or "university")
    return category == "university"


def board_infos_from_feeds(feeds: Mapping[str, Mapping[str, Any]]) -> list[BoardInfo]:
    """설정 dict의 ``feeds`` 섹션에서 ``BoardInfo`` 목록을 구성한다."""
    items: list[BoardInfo] = []
    for name, raw in feeds.items():
        source_type = str(raw.get("source_type") or "rss")
        parser = raw.get("parser")
        if parser is None:
            parser = "k2web_list" if source_type == "html" else "k2web_rss"
        items.append(
            BoardInfo(
                id=int(raw["id"]),
                name=str(name),
                college=str(raw.get("college") or DEFAULT_COLLEGE_NAME),
                department=str(raw["department"]) if raw.get("department") else None,
                category=str(raw.get("category") or "university"),
                source_type=source_type,
                parser=str(parser) if parser is not None else None,
                enabled=bool(raw.get("enabled", True)),
                default_selected=_is_default_selected(raw),
                rss_url=str(raw["rss_url"]) if raw.get("rss_url") else None,
                list_url=str(raw["list_url"]) if raw.get("list_url") else None,
                disabled_reason=str(raw["disabled_reason"]) if raw.get("disabled_reason") else None,
            )
        )
    return items


def default_board_ids(feeds: Mapping[str, Mapping[str, Any]]) -> set[int]:
    """신규 구독자 온보딩 시작 시 기본으로 선택할 활성 게시판 ID 집합."""
    infos = [b for b in board_infos_from_feeds(feeds) if b.enabled]
    selected = {b.id for b in infos if b.default_selected}
    return selected or {b.id for b in infos}


def group_boards_by_college(
    feeds: Mapping[str, Mapping[str, Any]],
    *,
    enabled_only: bool = True,
) -> list[CollegeGroup]:
    """게시판을 단과대학(대학 공통 우선)별로 묶어 선언 순서를 유지해 반환한다."""
    grouped: dict[str, list[BoardInfo]] = {}
    for info in board_infos_from_feeds(feeds):
        if enabled_only and not info.enabled:
            continue
        grouped.setdefault(info.college, []).append(info)

    ordered_names: list[str] = []
    if DEFAULT_COLLEGE_NAME in grouped:
        ordered_names.append(DEFAULT_COLLEGE_NAME)
    for college in grouped:
        if college != DEFAULT_COLLEGE_NAME:
            ordered_names.append(college)

    return [
        CollegeGroup(index=idx, name=college, boards=tuple(grouped[college]))
        for idx, college in enumerate(ordered_names)
    ]
