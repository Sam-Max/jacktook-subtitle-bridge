"""Runtime configuration for the subtitle bridge service."""

from __future__ import annotations

import os
from dataclasses import dataclass, replace

from .settings_store import load_overrides

DEFAULT_MAX_SUBTITLE_BYTES = 10 * 1024 * 1024
DEFAULT_MAX_REQUEST_BYTES = 12 * 1024 * 1024


def _env_str(name: str, default: str = "") -> str:
    return os.environ.get(name, default).strip()


def _env_int(name: str, default: int) -> int:
    raw = _env_str(name)
    if not raw:
        return default
    try:
        value = int(raw)
    except ValueError:
        return default
    return value if value > 0 else default


def _env_float(name: str, default: float) -> float:
    raw = _env_str(name)
    if not raw:
        return default
    try:
        value = float(raw)
    except ValueError:
        return default
    return value if value > 0 else default


def _env_bool(name: str, default: bool) -> bool:
    raw = _env_str(name).lower()
    if raw in ("1", "true", "yes", "on"):
        return True
    if raw in ("0", "false", "no", "off"):
        return False
    return default


@dataclass(frozen=True)
class Settings:
    token: str
    ffmpeg_bin: str
    ffprobe_bin: str
    probe_timeout: float
    extract_timeout: float
    translate_timeout: float
    max_subtitle_bytes: int
    max_request_bytes: int
    cache_dir: str
    cache_ttl_hours: float
    allow_private_urls: bool
    deepl_api_key: str
    deepl_api_url: str
    translation_provider: str
    log_level: str
    db_path: str
    job_history_limit: int

    def translation_available(self) -> bool:
        return self.translation_provider != "disabled" and bool(self.deepl_api_key)


def get_settings() -> Settings:
    """Read settings from the environment on each call (cheap and testable)."""
    settings = Settings(
        token=_env_str("BRIDGE_TOKEN"),
        ffmpeg_bin=_env_str("BRIDGE_FFMPEG_BIN", "ffmpeg"),
        ffprobe_bin=_env_str("BRIDGE_FFPROBE_BIN", "ffprobe"),
        probe_timeout=_env_float("BRIDGE_PROBE_TIMEOUT", 10.0),
        extract_timeout=_env_float("BRIDGE_EXTRACT_TIMEOUT", 180.0),
        translate_timeout=_env_float("BRIDGE_TRANSLATE_TIMEOUT", 20.0),
        max_subtitle_bytes=_env_int("BRIDGE_MAX_SUBTITLE_BYTES", DEFAULT_MAX_SUBTITLE_BYTES),
        max_request_bytes=_env_int("BRIDGE_MAX_REQUEST_BYTES", DEFAULT_MAX_REQUEST_BYTES),
        cache_dir=_env_str("BRIDGE_CACHE_DIR", "/data/cache"),
        cache_ttl_hours=_env_float("BRIDGE_CACHE_TTL_HOURS", 168.0),
        allow_private_urls=_env_bool("BRIDGE_ALLOW_PRIVATE_URLS", True),
        deepl_api_key=_env_str("DEEPL_API_KEY"),
        deepl_api_url=_env_str(
            "DEEPL_API_URL", "https://api-free.deepl.com/v2/translate"
        ),
        translation_provider=_translation_provider_env(),
        log_level=_env_str("BRIDGE_LOG_LEVEL", "INFO").upper(),
        db_path=_env_str("BRIDGE_DB_PATH", "/data/bridge.db"),
        job_history_limit=_env_int("BRIDGE_JOB_HISTORY_LIMIT", 100),
    )
    overrides = load_overrides(settings.db_path)
    if not overrides:
        return settings
    return _apply_overrides(settings, overrides)


def _translation_provider_env() -> str:
    value = _env_str("BRIDGE_TRANSLATION_PROVIDER", "deepl").lower()
    return value if value in ("deepl", "disabled") else "deepl"


def _apply_overrides(settings: Settings, overrides: dict) -> Settings:
    updates: dict = {}
    provider = overrides.get("translation_provider")
    if isinstance(provider, str) and provider.lower() in ("deepl", "disabled"):
        updates["translation_provider"] = provider.lower()
    for key in ("deepl_api_key", "deepl_api_url"):
        value = overrides.get(key)
        if isinstance(value, str) and value.strip():
            updates[key] = value.strip()
    for key, maximum in (
        ("probe_timeout", 600.0),
        ("extract_timeout", 900.0),
        ("translate_timeout", 300.0),
        ("cache_ttl_hours", 8760.0),
    ):
        value = overrides.get(key)
        if isinstance(value, bool):
            continue
        try:
            number = float(value)
        except (TypeError, ValueError):
            continue
        if 0 < number <= maximum:
            updates[key] = number
    allow_private = overrides.get("allow_private_urls")
    if isinstance(allow_private, bool):
        updates["allow_private_urls"] = allow_private
    for key in ("max_subtitle_bytes", "job_history_limit"):
        value = overrides.get(key)
        if isinstance(value, bool):
            continue
        try:
            number = int(value)
        except (TypeError, ValueError):
            continue
        if 0 < number <= 100_000_000:
            updates[key] = number
    log_level = overrides.get("log_level")
    if isinstance(log_level, str) and log_level.upper() in (
        "DEBUG",
        "INFO",
        "WARNING",
        "ERROR",
    ):
        updates["log_level"] = log_level.upper()
    return replace(settings, **updates) if updates else settings
