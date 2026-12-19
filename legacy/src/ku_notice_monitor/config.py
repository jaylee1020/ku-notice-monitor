"""설정 로딩 및 유효성 검증 모듈.

config.yaml을 읽고 환경변수 PROFILE_TEXT로 개인정보를
덮어쓴 뒤 Pydantic 모델 하나로 구조와 범위를 검증한다.
"""

import logging
import os
from pathlib import Path
from typing import Any, Literal

import yaml
from dotenv import load_dotenv
from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    StrictBool,
    StrictInt,
    ValidationError,
    field_validator,
    model_validator,
)

from .boards import DEFAULT_BOARDS_FILE, DEFAULT_COLLEGE_NAME, load_boards_file

logger = logging.getLogger(__name__)

PROJECT_ROOT = Path(__file__).resolve().parents[2]
CONFIG_PATH = PROJECT_ROOT / "config.yaml"
BOARDS_PATH = PROJECT_ROOT / DEFAULT_BOARDS_FILE


class _Section(BaseModel):
    # 오타 난 설정 키가 조용히 무시되지 않게 한다.
    model_config = ConfigDict(extra="forbid")


class FeedConfig(_Section):
    id: StrictInt
    enabled: StrictBool = True
    rss_url: str | None = None
    list_url: str | None = None
    source_type: Literal["rss", "html"] = "rss"
    parser: Literal["k2web_rss", "k2web_list", "itsp_list"] | None = None
    college: str = DEFAULT_COLLEGE_NAME
    department: str | None = None
    category: Literal["university", "college", "department"] = "university"
    default_selected: StrictBool | None = None
    disabled_reason: str | None = None

    @field_validator("college")
    @classmethod
    def _college_not_blank(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("college는 비어 있을 수 없습니다")
        return value.strip()

    @field_validator("rss_url", "list_url")
    @classmethod
    def _optional_http_url(cls, value: str | None) -> str | None:
        if value is None:
            return None
        cleaned = value.strip()
        if not cleaned:
            return None
        if not cleaned.startswith(("http://", "https://")):
            raise ValueError("http(s) URL이어야 합니다")
        return cleaned

    @model_validator(mode="after")
    def _validate_source(self) -> "FeedConfig":
        if self.enabled and self.source_type == "html" and not self.list_url:
            raise ValueError("source_type='html'인 활성 게시판은 list_url이 필요합니다")
        return self


class AIConfig(_Section):
    model: str = Field(min_length=1)
    reasoning_effort: Literal["none", "low", "medium", "high", "xhigh", "max"] = "medium"
    max_concurrency: StrictInt = Field(default=4, ge=1, le=20)
    request_timeout_seconds: StrictInt = Field(default=45, ge=5, le=120)
    image_detail: Literal["low", "high", "auto"] = "low"
    file_detail: Literal["low", "high", "auto"] = "low"

    @field_validator("model")
    @classmethod
    def _model_not_blank(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("model은 비어 있을 수 없습니다")
        return value.strip()


class ClassificationConfig(_Section):
    action_window_days: StrictInt = Field(default=21, ge=0, le=90)
    suppress_speculative_opportunities: StrictBool = True


class NotificationConfig(_Section):
    digest_hour_kst: StrictInt = Field(default=21, ge=0, le=23)
    notify_empty_runs: StrictBool = False
    # 알림을 보낸 공지의 행동 마감 며칠 전에 다시 알릴지. 빈 목록이면 리마인더를 끈다.
    reminder_days_before: list[StrictInt] = Field(default_factory=lambda: [3, 1], max_length=5)
    reminder_hour_kst: StrictInt = Field(default=9, ge=0, le=23)
    # 일요일 요약 시각에 한 주의 실행·알림·알림 안 한 공지를 정리해 보낸다.
    weekly_report: StrictBool = True
    # 공지 알림에 완료·피드백 버튼을 달고 다음 실행에서 눌린 버튼을 반영한다.
    feedback_buttons: StrictBool = True
    # 마감·행사 날짜가 있는 공지에 Google Calendar 일정 추가 링크를 붙인다.
    calendar_links: StrictBool = True

    @field_validator("reminder_days_before")
    @classmethod
    def _valid_reminder_days(cls, value: list[int]) -> list[int]:
        if any(day < 0 or day > 30 for day in value):
            raise ValueError("0~30일 사이여야 합니다")
        if len(set(value)) != len(value):
            raise ValueError("같은 날짜를 두 번 넣을 수 없습니다")
        return sorted(value, reverse=True)


class RuntimeConfig(_Section):
    state_file: str = "state.json"
    base_url: str
    rss_url_template: str
    allowed_download_hosts: list[str] = Field(min_length=1)
    ssl_verify: StrictBool = True
    seed_on_first_run: StrictBool = True
    max_new_articles_per_run: StrictInt = Field(default=60, ge=1, le=500)
    min_feed_success_ratio: float = Field(default=0.7, gt=0, le=1)
    detail_refresh_interval_hours: StrictInt = Field(default=6, ge=1, le=24)
    detail_refresh_days: StrictInt = Field(default=14, ge=1, le=90)
    detail_refresh_max_articles: StrictInt = Field(default=30, ge=1, le=100)
    # 모든 피드가 서버 무응답으로 실패하면 잠시 기다렸다 한 번 더 수집한다.
    source_outage_retry_seconds: StrictInt = Field(default=90, ge=0, le=600)
    # 학교 서버 장애가 이 횟수만큼 연속될 때만 텔레그램으로 알린다.
    source_outage_alert_after_runs: StrictInt = Field(default=2, ge=1, le=48)

    @field_validator("base_url")
    @classmethod
    def _http_url(cls, value: str) -> str:
        if not value.startswith(("http://", "https://")):
            raise ValueError("http(s) URL이어야 합니다")
        return value

    @field_validator("rss_url_template")
    @classmethod
    def _has_board_placeholder(cls, value: str) -> str:
        if "{board_id}" not in value:
            raise ValueError("{board_id} 자리표시자가 필요합니다")
        return value

    @field_validator("allowed_download_hosts")
    @classmethod
    def _non_blank_hosts(cls, value: list[str]) -> list[str]:
        if not all(host.strip() for host in value):
            raise ValueError("빈 호스트 이름은 허용되지 않습니다")
        return value


class AppConfig(_Section):
    profile_text: str = Field(default="", max_length=12_000)
    boards_file: str | None = None
    feeds: dict[str, FeedConfig]
    ai: AIConfig
    classification: ClassificationConfig
    notifications: NotificationConfig
    settings: RuntimeConfig

    @field_validator("feeds")
    @classmethod
    def _unique_board_ids(cls, value: dict[str, FeedConfig]) -> dict[str, FeedConfig]:
        seen: dict[int, str] = {}
        for name, feed in value.items():
            if feed.id in seen:
                raise ValueError(f"중복된 게시판 ID({feed.id})가 있습니다: {seen[feed.id]}, {name}")
            seen[feed.id] = name
        return value


def _load_text_env(var_name: str, fallback: str = "") -> str:
    """자연어 설정을 내용 로깅 없이 환경변수에서 읽는다."""
    raw = os.environ.get(var_name)
    return raw.strip() if raw is not None else fallback


def _format_validation_error(error: ValidationError) -> str:
    lines = []
    for item in error.errors():
        location = ".".join(str(part) for part in item["loc"]) or "(root)"
        lines.append(f"- {location}: {item['msg']}")
    return "config.yaml 설정이 올바르지 않습니다:\n" + "\n".join(lines)


def validate_config(config: dict[str, Any]) -> AppConfig:
    """설정 구조를 검증해 타입화된 설정을 반환한다. 오류 시 ValueError."""
    try:
        return AppConfig.model_validate(config)
    except ValidationError as exc:
        raise ValueError(_format_validation_error(exc)) from None


def _warn_runtime_environment(config: AppConfig) -> None:
    """구조 오류는 아니지만 운영상 주의가 필요한 항목을 경고 로그로 남긴다."""
    for env_var, message in (
        ("OPENAI_API_KEY", "OPENAI_API_KEY가 설정되지 않았습니다. 규칙 기반 분류로 대체됩니다."),
        ("TELEGRAM_BOT_TOKEN", "TELEGRAM_BOT_TOKEN이 설정되지 않았습니다. 알림은 outbox에 보존됩니다."),
    ):
        if not os.environ.get(env_var):
            logger.warning(message)

    if not any(feed.enabled for feed in config.feeds.values()):
        logger.warning("활성화된 RSS 피드가 없습니다. config.yaml의 feeds 설정을 확인하세요.")


def _resolve_boards_into_config(raw: dict[str, Any], *, base_dir: Path = PROJECT_ROOT) -> dict[str, Any]:
    """boards_file이 지정되었거나 feeds가 비어 있으면 게시판 데이터 파일을 읽어 병합한다."""
    data = dict(raw)
    boards_file = data.get("boards_file")
    inline_feeds = data.get("feeds")

    if boards_file is None and inline_feeds is None and (base_dir / DEFAULT_BOARDS_FILE).is_file():
        boards_file = DEFAULT_BOARDS_FILE

    if boards_file:
        path = Path(str(boards_file))
        if not path.is_absolute():
            path = base_dir / path
        loaded_boards = load_boards_file(path)
        if isinstance(inline_feeds, dict):
            for name, override in inline_feeds.items():
                if name in loaded_boards and isinstance(override, dict):
                    loaded_boards[name] = {**loaded_boards[name], **override}
                elif isinstance(override, dict):
                    loaded_boards[name] = dict(override)
        data["feeds"] = loaded_boards

    return data


def load_config() -> AppConfig:
    """config.yaml과 게시판 데이터 파일(boards.yaml)을 로드한 뒤 환경변수로 개인정보를 오버라이드한다."""
    load_dotenv(PROJECT_ROOT / ".env.local")
    load_dotenv(PROJECT_ROOT / ".env")
    with open(CONFIG_PATH, encoding="utf-8") as f:
        raw = yaml.safe_load(f) or {}

    raw = _resolve_boards_into_config(raw, base_dir=PROJECT_ROOT)
    raw["profile_text"] = _load_text_env("PROFILE_TEXT", str(raw.get("profile_text") or ""))

    config = validate_config(raw)
    _warn_runtime_environment(config)
    logger.info(
        "설정 로드 완료: 활성 게시판 %d개(전체 %d개), OpenAI 모델: %s, 행동 알림 창: %d일",
        sum(feed.enabled for feed in config.feeds.values()),
        len(config.feeds),
        config.ai.model,
        config.classification.action_window_days,
    )
    return config
