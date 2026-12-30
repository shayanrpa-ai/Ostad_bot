"""Configuration loader for Unfold News Public v4 (Groq + Gemini 2-agent pipeline)."""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml
from dotenv import load_dotenv


def _parse_bool(value: str | None, default: bool = False) -> bool:
    if value is None:
        return default
    return value.strip().lower() in {"1", "true", "yes", "y", "on"}


def _parse_int(value: str | None, default: int) -> int:
    if value is None or not value.strip():
        return default
    try:
        return int(value.strip())
    except ValueError:
        return default


def _parse_float(value: str | None, default: float) -> float:
    if value is None or not value.strip():
        return default
    try:
        return float(value.strip())
    except ValueError:
        return default


def _parse_csv(value: str | None, default: list[str]) -> list[str]:
    if value is None or not value.strip():
        return list(default)
    return [item.strip() for item in value.split(",") if item.strip()]


DEFAULT_GEMINI_MODEL = "gemini-3.5-flash-lite"
DEFAULT_GEMINI_FALLBACK_MODELS = ["gemini-3.1-flash-lite", "gemini-3.8-flash"]
DEFAULT_GROQ_MODEL = "qwen/qwen3-32b"
DEFAULT_GROQ_FALLBACK_MODELS = ["llama-3.3-70b-versatile", "openai/gpt-oss-120b"]
DEFAULT_CHANNEL_SIGNATURE = "@Unfold_News"


@dataclass(frozen=True)
class Config:
    # Telegram settings
    telegram_bot_token: str = ""
    telegram_channel_id: str = ""
    admin_chat_id: str = ""
    auto_publish: bool = True
    channel_signature: str = DEFAULT_CHANNEL_SIGNATURE

    # Agent 1: Groq API settings (Stage-1 ranking + Stage-2 failover)
    groq_api_key: str = ""
    groq_model: str = DEFAULT_GROQ_MODEL
    groq_fallback_models: list[str] = field(
        default_factory=lambda: list(DEFAULT_GROQ_FALLBACK_MODELS)
    )
    groq_timeout_sec: int = 30

    # Agent 2: Gemini API settings (Stage-2 translation/gatekeeper + Stage-1 failover)
    gemini_api_key: str = ""
    gemini_model: str = DEFAULT_GEMINI_MODEL
    gemini_fallback_models: list[str] = field(
        default_factory=lambda: list(DEFAULT_GEMINI_FALLBACK_MODELS)
    )
    gemini_timeout_sec: int = 30
    gemini_max_retries: int = 2

    # Image & media settings
    enable_images: bool = True
    fetch_og_image: bool = False
    og_image_timeout_sec: int = 5
    recent_images_window: int = 100

    # Category & source toggles
    enable_tech_news: bool = True
    enable_thinktanks: bool = True
    enable_iran_agencies: bool = True
    enable_telegram_channels: bool = True

    # Optional X/Twitter settings
    x_bearer_token: str = ""
    x_enabled: bool = False

    # Pipeline & runtime settings
    sources_file: str = "sources.yaml"
    db_path: str = "data/news_bot.db"
    dry_run: bool = True
    poll_interval_sec: int = 900
    max_posts_per_run: int = 3
    max_posts_per_source: int = 1
    delay_between_posts_sec: float = 5.0
    max_items_per_feed: int = 20
    title_similarity_threshold: float = 0.78
    http_timeout_sec: int = 20
    user_agent: str = (
        "UnfoldNewsBot/4.0 (+https://github.com/example/unfold-news)"
    )
    log_level: str = "INFO"

    # Loaded from sources.yaml
    rss_feeds: list[dict[str, Any]] = field(default_factory=list)
    telegram_channels: list[dict[str, Any]] = field(default_factory=list)
    x_api_accounts: list[dict[str, Any]] = field(default_factory=list)
    x_rss_bridges: list[dict[str, Any]] = field(default_factory=list)
    include_keywords_iran: list[str] = field(default_factory=list)
    include_keywords_tech: list[str] = field(default_factory=list)
    exclude_keywords: list[str] = field(default_factory=list)

    @property
    def target_chat_id(self) -> str:
        if self.auto_publish:
            return self.telegram_channel_id
        return self.admin_chat_id or self.telegram_channel_id

    def is_category_enabled(self, category: str) -> bool:
        cat = (category or "").strip().lower()
        if cat == "tech":
            return self.enable_tech_news
        if cat == "thinktank":
            return self.enable_thinktanks
        if cat == "iran_agency":
            return self.enable_iran_agencies
        return True


def load_sources_yaml(path: str | Path) -> dict[str, Any]:
    file_path = Path(path)
    if not file_path.exists():
        raise FileNotFoundError(f"Sources configuration file not found: {file_path}")
    with file_path.open("r", encoding="utf-8") as f:
        data = yaml.safe_load(f) or {}
    if not isinstance(data, dict):
        raise ValueError("sources.yaml root element must be a mapping.")
    return data


def _flatten_x_accounts(x_cfg: dict[str, Any]) -> list[dict[str, Any]]:
    accounts: list[dict[str, Any]] = []
    for key in (
        "official_world",
        "official_iran",
        "geopolitics_analysts",
        "tech_analysts",
        "api_accounts",
    ):
        group = x_cfg.get(key)
        if isinstance(group, list):
            for entry in group:
                if isinstance(entry, dict):
                    item = dict(entry)
                    item.setdefault("group", key)
                    accounts.append(item)
    return accounts


def load_config(env_path: str | None = None, sources_path: str | None = None) -> Config:
    if env_path:
        load_dotenv(env_path, override=False)
    else:
        load_dotenv(override=False)

    resolved_sources = sources_path or os.getenv("SOURCES_FILE", "sources.yaml")
    raw_sources = load_sources_yaml(resolved_sources) if Path(resolved_sources).exists() else {}
    filters_cfg = raw_sources.get("filters") or {}
    x_cfg = raw_sources.get("x_accounts") or raw_sources.get("x_sources") or {}

    iran_kws = list(
        filters_cfg.get("include_keywords_iran")
        or filters_cfg.get("include_keywords")
        or []
    )
    tech_kws = list(filters_cfg.get("include_keywords_tech") or [])

    raw_sig = os.getenv("CHANNEL_SIGNATURE")
    channel_sig = raw_sig.strip() if (raw_sig and raw_sig.strip()) else DEFAULT_CHANNEL_SIGNATURE

    return Config(
        telegram_bot_token=os.getenv("TELEGRAM_BOT_TOKEN", "").strip(),
        telegram_channel_id=os.getenv("TELEGRAM_CHANNEL_ID", "").strip(),
        admin_chat_id=os.getenv("ADMIN_CHAT_ID", "").strip(),
        auto_publish=_parse_bool(os.getenv("AUTO_PUBLISH"), default=True),
        channel_signature=channel_sig,
        groq_api_key=os.getenv("GROQ_API_KEY", "").strip(),
        groq_model=os.getenv("GROQ_MODEL", DEFAULT_GROQ_MODEL).strip() or DEFAULT_GROQ_MODEL,
        groq_fallback_models=_parse_csv(
            os.getenv("GROQ_FALLBACK_MODELS"),
            DEFAULT_GROQ_FALLBACK_MODELS,
        ),
        groq_timeout_sec=_parse_int(os.getenv("GROQ_TIMEOUT_SEC"), 30),
        gemini_api_key=os.getenv("GEMINI_API_KEY", "").strip(),
        gemini_model=os.getenv("GEMINI_MODEL", DEFAULT_GEMINI_MODEL).strip() or DEFAULT_GEMINI_MODEL,
        gemini_fallback_models=_parse_csv(
            os.getenv("GEMINI_FALLBACK_MODELS"),
            DEFAULT_GEMINI_FALLBACK_MODELS,
        ),
        gemini_timeout_sec=_parse_int(os.getenv("GEMINI_TIMEOUT_SEC"), 30),
        gemini_max_retries=_parse_int(os.getenv("GEMINI_MAX_RETRIES"), 2),
        enable_images=_parse_bool(os.getenv("ENABLE_IMAGES"), default=True),
        fetch_og_image=_parse_bool(os.getenv("FETCH_OG_IMAGE"), default=False),
        og_image_timeout_sec=_parse_int(os.getenv("OG_IMAGE_TIMEOUT_SEC"), 5),
        recent_images_window=_parse_int(os.getenv("RECENT_IMAGES_WINDOW"), 100),
        enable_tech_news=_parse_bool(os.getenv("ENABLE_TECH_NEWS"), default=True),
        enable_thinktanks=_parse_bool(os.getenv("ENABLE_THINKTANKS"), default=True),
        enable_iran_agencies=_parse_bool(os.getenv("ENABLE_IRAN_AGENCIES"), default=True),
        enable_telegram_channels=_parse_bool(os.getenv("ENABLE_TELEGRAM_CHANNELS"), default=True),
        x_bearer_token=os.getenv("X_BEARER_TOKEN", "").strip(),
        x_enabled=_parse_bool(os.getenv("X_ENABLED"), default=False),
        sources_file=resolved_sources,
        db_path=os.getenv("DB_PATH", "data/news_bot.db").strip() or "data/news_bot.db",
        dry_run=_parse_bool(os.getenv("DRY_RUN"), default=True),
        poll_interval_sec=_parse_int(os.getenv("POLL_INTERVAL_SEC"), 900),
        max_posts_per_run=_parse_int(os.getenv("MAX_POSTS_PER_RUN"), 3),
        max_posts_per_source=_parse_int(os.getenv("MAX_POSTS_PER_SOURCE"), 1),
        delay_between_posts_sec=_parse_float(os.getenv("DELAY_BETWEEN_POSTS_SEC"), 5.0),
        max_items_per_feed=_parse_int(os.getenv("MAX_ITEMS_PER_FEED"), 20),
        title_similarity_threshold=_parse_float(
            os.getenv("TITLE_SIMILARITY_THRESHOLD"), 0.78
        ),
        http_timeout_sec=_parse_int(os.getenv("HTTP_TIMEOUT_SEC"), 20),
        user_agent=os.getenv(
            "HTTP_USER_AGENT",
            "UnfoldNewsBot/4.0 (+https://github.com/example/unfold-news)",
        ).strip(),
        log_level=os.getenv("LOG_LEVEL", "INFO").strip().upper() or "INFO",
        rss_feeds=list(raw_sources.get("rss_feeds") or []),
        telegram_channels=list(raw_sources.get("telegram_channels") or []),
        x_api_accounts=_flatten_x_accounts(x_cfg),
        x_rss_bridges=list(x_cfg.get("rss_bridges") or []),
        include_keywords_iran=iran_kws,
        include_keywords_tech=tech_kws,
        exclude_keywords=list(filters_cfg.get("exclude_keywords") or []),
    )
