"""Cue-preserving SRT translation via the DeepL API."""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import tempfile
import time
from contextlib import suppress
from typing import Any, Callable, Iterator

import requests

from .config import Settings, get_settings
from .errors import BridgeError

log = logging.getLogger("subtitle_bridge.translation")

_TARGET_OVERRIDES = {
    "EN": "EN-US",
    "PT": "PT-BR",
    "ZH": "ZH-HANS",
}
_MAX_BATCH_ITEMS = 50
_MAX_BATCH_CHARS = 25_000


def _normalize_target_language(value: str | None) -> str:
    language = str(value or "").strip().upper()
    if not re.fullmatch(r"[A-Z]{2}(-[A-Z]{2})?", language):
        raise BridgeError(422, "invalid_target_language")
    return _TARGET_OVERRIDES.get(language, language)


def _normalize_source_language(value: str | None) -> str | None:
    language = str(value or "").strip().upper()
    if not language:
        return None
    if not re.fullmatch(r"[A-Z]{2}(-[A-Z]{2})?", language):
        raise BridgeError(422, "invalid_source_language")
    return language.split("-")[0]


def parse_srt(text: str) -> list[dict[str, Any]]:
    """Parse SRT blocks into headers (index/timecode lines) and cue text."""
    normalized = (
        text.lstrip("\ufeff").replace("\r\n", "\n").replace("\r", "\n").strip()
    )
    blocks = re.split(r"\n[ \t]*\n+", normalized)
    cues: list[dict[str, Any]] = []
    for block in blocks:
        if not block.strip():
            continue
        lines = block.split("\n")
        timing_index = next((index for index, line in enumerate(lines) if "-->" in line), None)
        if timing_index is None:
            raise BridgeError(422, "invalid_srt")
        header = lines[: timing_index + 1]
        if not header:
            raise BridgeError(422, "invalid_srt")
        cues.append({"header": header, "text": "\n".join(lines[timing_index + 1 :])})
    if not cues:
        raise BridgeError(422, "invalid_srt")
    return cues


def build_srt(cues: list[dict[str, Any]], translations: list[str]) -> str:
    blocks: list[str] = []
    for cue, translated in zip(cues, translations):
        header = "\n".join(cue["header"])
        if translated.strip():
            blocks.append(f"{header}\n{translated.strip()}")
        else:
            blocks.append(header)
    return "\n\n".join(blocks).strip() + "\n"


def _iter_batches(items: list[tuple[int, str]]) -> Iterator[list[tuple[int, str]]]:
    batch: list[tuple[int, str]] = []
    characters = 0
    for item in items:
        text = item[1]
        if batch and (
            len(batch) >= _MAX_BATCH_ITEMS or characters + len(text) > _MAX_BATCH_CHARS
        ):
            yield batch
            batch = []
            characters = 0
        batch.append(item)
        characters += len(text)
    if batch:
        yield batch


def _call_deepl(
    texts: list[str],
    target_language: str,
    source_language: str | None,
    settings: Settings,
) -> list[str]:
    headers = {
        "Authorization": f"DeepL-Auth-Key {settings.deepl_api_key}",
        "Content-Type": "application/json",
    }
    payload: dict[str, Any] = {
        "text": texts,
        "target_lang": target_language,
        "tag_handling": "html",
    }
    if source_language:
        payload["source_lang"] = source_language
    try:
        response = requests.post(
            settings.deepl_api_url,
            json=payload,
            headers=headers,
            timeout=settings.translate_timeout,
        )
    except requests.RequestException as error:
        log.warning("DeepL request failed (%s)", type(error).__name__)
        raise BridgeError(502, "translation_failed") from None
    if response.status_code != 200:
        log.warning("DeepL returned HTTP %s", response.status_code)
        raise BridgeError(502, "translation_failed")
    try:
        data = response.json()
    except ValueError:
        raise BridgeError(502, "translation_failed") from None
    translations = data.get("translations") if isinstance(data, dict) else None
    if not isinstance(translations, list) or len(translations) != len(texts):
        raise BridgeError(502, "translation_failed")
    results: list[str] = []
    for entry in translations:
        if not isinstance(entry, dict) or not isinstance(entry.get("text"), str):
            raise BridgeError(502, "translation_failed")
        results.append(entry["text"])
    return results


def _translation_cache_path(settings: Settings, key: str) -> str:
    return os.path.join(settings.cache_dir, "translations", f"{key}.json")


def _translation_cache_key(subtitle: str, target: str, source: str | None) -> str:
    text_hash = hashlib.sha256(subtitle.encode("utf-8")).hexdigest()
    material = f"v1|{target}|{source or ''}|{text_hash}"
    return hashlib.sha256(material.encode("utf-8")).hexdigest()


def _read_translation_cache(settings: Settings, key: str) -> str | None:
    path = _translation_cache_path(settings, key)
    try:
        age_seconds = time.time() - os.path.getmtime(path)
    except OSError:
        return None
    if age_seconds > settings.cache_ttl_hours * 3600:
        with suppress(OSError):
            os.remove(path)
        return None
    try:
        with open(path, encoding="utf-8") as handle:
            data = json.load(handle)
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict):
        return None
    subtitle = data.get("subtitle")
    if not isinstance(subtitle, str) or not subtitle.strip():
        return None
    if len(subtitle.encode("utf-8")) > settings.max_subtitle_bytes:
        return None
    return subtitle


def _write_translation_cache(settings: Settings, key: str, subtitle: str) -> None:
    path = _translation_cache_path(settings, key)
    directory = os.path.dirname(path)
    os.makedirs(directory, exist_ok=True)
    temp_path: str | None = None
    try:
        file_descriptor, temp_path = tempfile.mkstemp(
            prefix=f".{key}.", dir=directory
        )
        with os.fdopen(file_descriptor, "w", encoding="utf-8") as handle:
            json.dump({"subtitle": subtitle}, handle)
        os.replace(temp_path, path)
        temp_path = None
    except OSError as error:
        log.warning("translation cache write skipped (%s)", type(error).__name__)
    finally:
        if temp_path is not None:
            with suppress(OSError):
                os.remove(temp_path)


def translate_srt(
    subtitle: str,
    target_language: str,
    source_language: str | None = None,
    on_progress: Callable[[float | None, str], None] | None = None,
) -> str:
    """Translate the text of SRT cues, preserving indices and timecodes."""
    settings = get_settings()
    if not settings.translation_available():
        raise BridgeError(503, "translation_not_configured")
    if not isinstance(subtitle, str) or not subtitle.strip():
        raise BridgeError(422, "invalid_subtitle")
    if len(subtitle.encode("utf-8")) > settings.max_subtitle_bytes:
        raise BridgeError(413, "subtitle_too_large")

    target = _normalize_target_language(target_language)
    source = _normalize_source_language(source_language)
    cache_key = _translation_cache_key(subtitle, target, source)
    cached = _read_translation_cache(settings, cache_key)
    if cached is not None:
        if on_progress is not None:
            try:
                on_progress(100.0, "cached")
            except Exception:
                pass
        return cached
    cues = parse_srt(subtitle)
    translations = [str(cue["text"]) for cue in cues]
    pending = [
        (index, text)
        for index, text in enumerate(translations)
        if text.strip()
    ]
    batches = list(_iter_batches(pending))
    for batch_index, batch in enumerate(batches):
        if on_progress is not None:
            percent = round(batch_index * 100.0 / max(1, len(batches)), 1)
            try:
                on_progress(percent, "translating")
            except Exception:
                pass
        translated = _call_deepl(
            [text for _, text in batch],
            target,
            source,
            settings,
        )
        for (cue_index, _), value in zip(batch, translated):
            translations[cue_index] = value
    result = build_srt(cues, translations)
    if len(result.encode("utf-8")) > settings.max_subtitle_bytes:
        raise BridgeError(413, "subtitle_too_large")
    _write_translation_cache(settings, cache_key, result)
    if on_progress is not None:
        try:
            on_progress(100.0, "done")
        except Exception:
            pass
    return result
