"""Persistent runtime setting overrides stored next to the bridge database."""

from __future__ import annotations

import json
import os
import tempfile
import threading
from contextlib import suppress
from typing import Any

ALLOWED_FIELDS = frozenset(
    {
        "translation_provider",
        "deepl_api_key",
        "deepl_api_url",
        "probe_timeout",
        "extract_timeout",
        "translate_timeout",
        "allow_private_urls",
        "cache_ttl_hours",
        "max_subtitle_bytes",
        "job_history_limit",
        "log_level",
    }
)

_lock = threading.Lock()
_cache: dict[str, tuple[int, dict[str, Any]]] = {}


def settings_override_path(db_path: str) -> str:
    configured = os.environ.get("BRIDGE_SETTINGS_PATH", "").strip()
    if configured:
        return configured
    return os.path.join(os.path.dirname(os.path.abspath(db_path)), "settings.json")


def load_overrides(db_path: str) -> dict[str, Any]:
    path = settings_override_path(db_path)
    try:
        mtime = os.stat(path).st_mtime_ns
    except OSError:
        return {}
    with _lock:
        cached = _cache.get(path)
        if cached is not None and cached[0] == mtime:
            return dict(cached[1])
    try:
        with open(path, encoding="utf-8") as handle:
            data = json.load(handle)
    except (OSError, ValueError):
        data = {}
    if not isinstance(data, dict):
        data = {}
    clean = {key: value for key, value in data.items() if key in ALLOWED_FIELDS}
    with _lock:
        _cache[path] = (mtime, clean)
    return dict(clean)


def save_overrides(db_path: str, overrides: dict[str, Any]) -> None:
    path = settings_override_path(db_path)
    clean = {key: value for key, value in overrides.items() if key in ALLOWED_FIELDS}
    directory = os.path.dirname(os.path.abspath(path))
    os.makedirs(directory, exist_ok=True)
    temp_path: str | None = None
    with _lock:
        try:
            file_descriptor, temp_path = tempfile.mkstemp(
                prefix=".settings.", dir=directory
            )
            with os.fdopen(file_descriptor, "w", encoding="utf-8") as handle:
                json.dump(clean, handle, sort_keys=True)
            os.replace(temp_path, path)
            temp_path = None
            mtime = os.stat(path).st_mtime_ns
            _cache[path] = (mtime, dict(clean))
        finally:
            if temp_path is not None:
                with suppress(OSError):
                    os.remove(temp_path)
