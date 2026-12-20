"""Media probing, subtitle extraction and cache backed by ffprobe/ffmpeg."""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import select
import subprocess
import tempfile
import threading
import time
from contextlib import suppress
from typing import Any, Callable
from urllib.parse import unquote, urlsplit

from .config import Settings, get_settings
from .errors import BridgeError
from .net import validate_media_url

log = logging.getLogger("subtitle_bridge.media")

TEXT_SUBTITLE_CODECS = frozenset(
    {
        "ass",
        "jacosub",
        "microdvd",
        "mov_text",
        "mpl2",
        "pjs",
        "realtext",
        "sami",
        "srt",
        "ssa",
        "stl",
        "subrip",
        "subviewer",
        "subviewer1",
        "text",
        "vplayer",
        "webvtt",
    }
)
BITMAP_SUBTITLE_CODECS = frozenset(
    {"hdmv_pgs_subtitle", "dvd_subtitle", "dvb_subtitle", "xsub"}
)
PROBE_STDOUT_LIMIT = 2 * 1024 * 1024
STDERR_LIMIT = 256 * 1024
_index_lock = threading.Lock()

ProgressCallback = Callable[[float | None, str], None]


def _report(on_progress: ProgressCallback | None, progress: float | None, stage: str) -> None:
    if on_progress is None:
        return
    try:
        on_progress(progress, stage)
    except Exception:
        pass


class MediaTimeout(Exception):
    """The external media tool exceeded its timeout."""


class MediaTooLarge(Exception):
    """The external media tool produced more output than allowed."""


def _run_capture(
    command: list[str],
    timeout: float,
    max_bytes: int,
    failure_code: str,
) -> bytes:
    try:
        process = subprocess.Popen(
            command,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
        )
    except OSError:
        raise BridgeError(500, "media_tool_unavailable") from None

    deadline = time.monotonic() + timeout
    chunks: list[bytes] = []
    total = 0
    try:
        if process.stdout is None:
            raise BridgeError(500, "media_tool_unavailable")
        file_descriptor = process.stdout.fileno()
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise MediaTimeout()
            ready, _, _ = select.select([file_descriptor], [], [], remaining)
            if not ready:
                raise MediaTimeout()
            chunk = os.read(file_descriptor, 65536)
            if not chunk:
                break
            total += len(chunk)
            if total > max_bytes:
                raise MediaTooLarge()
            chunks.append(chunk)
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise MediaTimeout()
        try:
            return_code = process.wait(timeout=remaining)
        except subprocess.TimeoutExpired:
            raise MediaTimeout() from None
        if return_code != 0:
            raise BridgeError(502, failure_code)
        return b"".join(chunks)
    finally:
        if process.poll() is None:
            process.kill()
            with suppress(Exception):
                process.wait(timeout=5)
        if process.stdout is not None:
            with suppress(OSError):
                process.stdout.close()



def _parse_out_time_us(line: str) -> float | None:
    for key in ("out_time_us", "out_time_ms"):
        prefix = key + "="
        if line.startswith(prefix):
            value = line[len(prefix) :].strip()
            if value.lstrip("-").isdigit():
                return int(value) / 1_000_000.0
    return None


def _run_ffmpeg_capture(
    command: list[str],
    timeout: float,
    max_bytes: int,
    failure_code: str,
    duration: float | None = None,
    on_progress: Callable[[float], None] | None = None,
) -> bytes:
    """Run ffmpeg reading SRT from stdout and -progress key=value from stderr."""
    try:
        process = subprocess.Popen(
            command,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
    except OSError:
        raise BridgeError(500, "media_tool_unavailable") from None

    deadline = time.monotonic() + timeout
    chunks: list[bytes] = []
    total = 0
    stderr_buffer = b""
    stderr_total = 0
    last_percent = -1.0
    try:
        if process.stdout is None or process.stderr is None:
            raise BridgeError(500, "media_tool_unavailable")
        open_fds = {process.stdout.fileno(), process.stderr.fileno()}
        while open_fds:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise MediaTimeout()
            ready, _, _ = select.select(list(open_fds), [], [], min(remaining, 0.5))
            for file_descriptor in ready:
                chunk = os.read(file_descriptor, 65536)
                if not chunk:
                    open_fds.discard(file_descriptor)
                    continue
                if file_descriptor == process.stdout.fileno():
                    total += len(chunk)
                    if total > max_bytes:
                        raise MediaTooLarge()
                    chunks.append(chunk)
                else:
                    if stderr_total < STDERR_LIMIT:
                        stderr_buffer += chunk
                        stderr_total += len(chunk)
                        while b"\n" in stderr_buffer:
                            raw_line, stderr_buffer = stderr_buffer.split(b"\n", 1)
                            line = raw_line.decode("utf-8", errors="replace").strip()
                            out_time = _parse_out_time_us(line)
                            if out_time is not None and duration and on_progress:
                                fraction = min(1.0, max(0.0, out_time / duration))
                                percent = round(fraction * 100.0, 1)
                                if percent >= last_percent + 1.0:
                                    last_percent = percent
                                    with suppress(Exception):
                                        on_progress(percent)
            if not ready and process.poll() is not None:
                break
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise MediaTimeout()
        try:
            return_code = process.wait(timeout=remaining)
        except subprocess.TimeoutExpired:
            raise MediaTimeout() from None
        if return_code != 0:
            raise BridgeError(502, failure_code)
        return b"".join(chunks)
    finally:
        if process.poll() is None:
            process.kill()
            with suppress(Exception):
                process.wait(timeout=5)
        for stream in (process.stdout, process.stderr):
            if stream is not None:
                with suppress(OSError):
                    stream.close()

def parse_probe_payload(payload: str) -> list[dict[str, Any]]:
    try:
        data = json.loads(payload)
    except ValueError:
        raise BridgeError(502, "media_probe_failed") from None
    streams = data.get("streams") if isinstance(data, dict) else None
    if not isinstance(streams, list):
        raise BridgeError(502, "media_probe_failed")

    tracks: list[dict[str, Any]] = []
    for stream in streams:
        if not isinstance(stream, dict) or stream.get("codec_type") != "subtitle":
            continue
        codec = str(stream.get("codec_name") or "").strip().lower()
        tags = stream.get("tags") if isinstance(stream.get("tags"), dict) else {}
        language = str(tags.get("language") or "und").strip().lower() or "und"
        title = tags.get("title")
        is_text = codec in TEXT_SUBTITLE_CODECS and codec not in BITMAP_SUBTITLE_CODECS
        track: dict[str, Any] = {
            "index": len(tracks),
            "language": language,
            "codec": codec or "unknown",
            "text": is_text,
        }
        if isinstance(title, str) and title.strip():
            track["title"] = title.strip()
        tracks.append(track)
    return tracks


def parse_duration(payload: str) -> float | None:
    try:
        data = json.loads(payload)
    except ValueError:
        return None
    fmt = data.get("format") if isinstance(data, dict) else None
    raw = fmt.get("duration") if isinstance(fmt, dict) else None
    try:
        duration = float(raw)
    except (TypeError, ValueError):
        return None
    return duration if duration > 0 else None


VIDEO_EXTENSIONS = (
    ".mkv", ".mp4", ".avi", ".mov", ".m4v", ".webm", ".ts", ".m2ts",
    ".mpg", ".mpeg", ".wmv", ".flv", ".ogm", ".divx",
)
_EPISODE_PATTERN = re.compile(
    r"(?i)(s\d{1,2}\s*e\d{1,3}|\b\d{1,2}x\d{1,3}\b|episode\s*\d+|\bep\s*\d+)"
)


def _strip_video_extension(name: str) -> str:
    lower = name.lower()
    for extension in VIDEO_EXTENSIONS:
        if lower.endswith(extension):
            return name[: -len(extension)]
    return name


def _clean_display_base(value: Any) -> str:
    if not isinstance(value, str):
        return ""
    text = value.replace("\\", "/").rsplit("/", 1)[-1]
    text = re.sub(r"[\x00-\x1f\x7f]", "", text).strip()
    text = re.sub(r"\s+", " ", text)
    return text


def subtitle_filename(
    filename_hint: Any = None,
    url: Any = None,
    title: Any = None,
    season: Any = None,
    episode: Any = None,
) -> str | None:
    """Build the subtitle display filename preserving the movie or episode name."""
    stem = _strip_video_extension(_clean_display_base(filename_hint))
    title_base = _clean_display_base(title)
    title_name = ""
    has_episode = (
        isinstance(season, int)
        and not isinstance(season, bool)
        and isinstance(episode, int)
        and not isinstance(episode, bool)
    )
    if title_base:
        title_name = (
            f"{title_base} S{season:02d}E{episode:02d}" if has_episode else title_base
        )

    if stem:
        if has_episode and title_name and not _EPISODE_PATTERN.search(stem):
            stem = title_name
    elif title_name:
        stem = title_name
    else:
        url_stem = ""
        if isinstance(url, str):
            try:
                url_stem = _strip_video_extension(
                    _clean_display_base(unquote(urlsplit(url).path))
                )
            except ValueError:
                url_stem = ""
        stem = url_stem

    if not stem or _is_opaque_stem(stem):
        if title_name:
            stem = title_name
    if not stem:
        return None
    return f"{stem[:110]}.srt"


def _is_opaque_stem(stem: str) -> bool:
    """True for hashed/opaque URL path segments not useful as a media name."""
    if len(stem) < 4:
        return True
    has_letter = bool(re.search(r"[A-Za-z]", stem))
    if not has_letter:
        return True
    if re.fullmatch(r"[0-9a-fA-F]{16,}", stem):
        return True
    return False


def _safe_display_name(hint: Any, url: Any = None) -> str | None:
    candidate = ""
    if isinstance(hint, str) and hint.strip():
        candidate = hint.strip()
    elif isinstance(url, str):
        try:
            candidate = unquote(os.path.basename(urlsplit(url).path))
        except ValueError:
            candidate = ""
    candidate = candidate.replace("\\", "/").rsplit("/", 1)[-1]
    candidate = re.sub(r"[\x00-\x1f\x7f]", "", candidate).strip()
    return candidate[:120] or None


def _probe_media_info(
    url: str, settings: Settings
) -> tuple[list[dict[str, Any]], float | None]:
    command = [
        settings.ffprobe_bin,
        "-v",
        "error",
        "-print_format",
        "json",
        "-show_entries",
        "stream=index,codec_name,codec_type:stream_tags=language,title:format=duration",
        "-i",
        url,
    ]
    try:
        raw = _run_capture(
            command,
            settings.probe_timeout,
            PROBE_STDOUT_LIMIT,
            "media_probe_failed",
        )
    except MediaTimeout:
        raise BridgeError(504, "media_probe_timeout") from None
    except MediaTooLarge:
        raise BridgeError(502, "media_probe_failed") from None
    payload = raw.decode("utf-8", errors="replace")
    tracks = parse_probe_payload(payload)
    if not tracks:
        raise BridgeError(404, "no_subtitle_tracks")
    if not any(track["text"] for track in tracks):
        raise BridgeError(422, "no_usable_subtitle_track")
    return tracks, parse_duration(payload)


def _probe_validated(url: str, settings: Settings) -> list[dict[str, Any]]:
    return _probe_media_info(url, settings)[0]


def probe_media(url: str) -> list[dict[str, Any]]:
    """Probe a media URL and return its embedded subtitle tracks."""
    settings = get_settings()
    safe_url = validate_media_url(url, settings.allow_private_urls)
    return _probe_validated(safe_url, settings)


def _cache_identity(
    url: str,
    video_hash: str | None,
    filename: str | None,
    size: int | None,
) -> str:
    hints: dict[str, str] = {}
    if video_hash:
        hints["video_hash"] = str(video_hash)
    if filename:
        hints["filename"] = str(filename)
    if size is not None:
        hints["size"] = str(size)
    return json.dumps(hints, sort_keys=True, separators=(",", ":")) if hints else url


def _media_identity_hash(
    url: str,
    video_hash: str | None,
    filename: str | None,
    size: int | None,
) -> str:
    identity = _cache_identity(url, video_hash, filename, size)
    return hashlib.sha256(identity.encode("utf-8")).hexdigest()


def _cache_key(
    url: str,
    track_index: int,
    video_hash: str | None,
    filename: str | None,
    size: int | None,
) -> str:
    identity = _cache_identity(url, video_hash, filename, size)
    material = f"{identity}|track:{track_index}|format:srt"
    return hashlib.sha256(material.encode("utf-8")).hexdigest()


def _index_path(settings: Settings, media_key: str) -> str:
    return os.path.join(settings.cache_dir, "subtitles-index", f"{media_key}.json")


def _read_index(settings: Settings, media_key: str) -> list[dict[str, Any]]:
    try:
        with open(_index_path(settings, media_key), encoding="utf-8") as handle:
            data = json.load(handle)
    except (OSError, ValueError):
        return []
    entries = data.get("entries") if isinstance(data, dict) else None
    if not isinstance(entries, list):
        return []
    return [entry for entry in entries if isinstance(entry, dict)]


def _write_index(
    settings: Settings, media_key: str, entries: list[dict[str, Any]]
) -> None:
    path = _index_path(settings, media_key)
    if not entries:
        with suppress(OSError):
            os.remove(path)
        return
    directory = os.path.dirname(path)
    temp_path: str | None = None
    try:
        os.makedirs(directory, exist_ok=True)
        file_descriptor, temp_path = tempfile.mkstemp(
            prefix=f".{media_key}.", dir=directory
        )
        with os.fdopen(file_descriptor, "w", encoding="utf-8") as handle:
            json.dump({"entries": entries}, handle)
        os.replace(temp_path, path)
        temp_path = None
    except OSError as error:
        log.warning("subtitle index write skipped (%s)", type(error).__name__)
    finally:
        if temp_path is not None:
            with suppress(OSError):
                os.remove(temp_path)


def _update_index(
    settings: Settings,
    media_key: str,
    cache_id: str,
    track_index: int | None,
    language: str,
) -> None:
    with _index_lock:
        entries = [
            entry
            for entry in _read_index(settings, media_key)
            if entry.get("cache_id") != cache_id
        ]
        entries.insert(
            0,
            {
                "cache_id": cache_id,
                "track_index": track_index,
                "language": language,
                "updated": time.time(),
            },
        )
        _write_index(settings, media_key, entries[:20])


def lookup_cached_subtitle(
    url: str,
    video_hash: str | None = None,
    filename: str | None = None,
    size: int | None = None,
) -> dict[str, Any] | None:
    """Return a live cached extracted subtitle for the media identity, if any."""
    settings = get_settings()
    safe_url = validate_media_url(url, settings.allow_private_urls)
    media_key = _media_identity_hash(safe_url, video_hash, filename, size)
    for meta in _read_index(settings, media_key):
        cache_id = meta.get("cache_id")
        if not _is_cache_id(cache_id):
            continue
        entry = _read_cache(settings, cache_id)
        if entry is None:
            continue
        return {
            "cache_id": cache_id,
            "subtitle": entry["subtitle"],
            "language": entry["language"],
        }
    return None


def _cache_paths(settings: Settings, key: str) -> tuple[str, str]:
    base = os.path.join(settings.cache_dir, "subtitles")
    return base, os.path.join(base, f"{key}.json")


def _read_cache_entry(path: str, settings: Settings) -> dict[str, Any] | None:
    try:
        with open(path, encoding="utf-8") as handle:
            data = json.load(handle)
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict):
        return None
    subtitle = data.get("subtitle")
    language = data.get("language")
    if not isinstance(subtitle, str) or not subtitle.strip():
        return None
    if not isinstance(language, str) or not language.strip():
        return None
    if len(subtitle.encode("utf-8")) > settings.max_subtitle_bytes:
        return None
    entry: dict[str, Any] = {"subtitle": subtitle, "language": language}
    filename = data.get("filename")
    if isinstance(filename, str) and filename.strip():
        entry["filename"] = filename.strip()
    track_index = data.get("track_index")
    if isinstance(track_index, int) and not isinstance(track_index, bool):
        entry["track_index"] = track_index
    media_key = data.get("media_key")
    if _is_cache_id(media_key):
        entry["media_key"] = media_key
    return entry


def _read_cache(settings: Settings, key: str) -> dict[str, Any] | None:
    _, path = _cache_paths(settings, key)
    try:
        age_seconds = time.time() - os.path.getmtime(path)
    except OSError:
        return None
    if age_seconds > settings.cache_ttl_hours * 3600:
        with suppress(OSError):
            os.remove(path)
        return None
    return _read_cache_entry(path, settings)


def _is_cache_id(value: Any) -> bool:
    return isinstance(value, str) and bool(re.fullmatch(r"[0-9a-f]{64}", value))


def _display_cache_filename(cache_id: str, entry: dict[str, Any]) -> str:
    filename = entry.get("filename")
    if isinstance(filename, str) and filename.strip():
        return filename.strip()
    return f"subtitle-{cache_id[:8]}.srt"


def _cache_metadata(
    cache_id: str, entry: dict[str, Any]
) -> dict[str, Any]:
    metadata: dict[str, Any] = {
        "subtitle": entry["subtitle"],
        "language": entry["language"],
    }
    if entry.get("track_index") is not None:
        metadata["track_index"] = entry["track_index"]
    if entry.get("filename"):
        metadata["filename"] = entry["filename"]
    if entry.get("media_key"):
        metadata["media_key"] = entry["media_key"]
    return metadata


def list_cached_subtitles(limit: int = 100) -> list[dict[str, Any]]:
    """List live cached subtitles with display metadata (no paths or URLs)."""
    settings = get_settings()
    base = os.path.join(settings.cache_dir, "subtitles")
    now = time.time()
    items: list[dict[str, Any]] = []
    try:
        names = os.listdir(base)
    except OSError:
        names = []
    for name in names:
        if not name.endswith(".json") or name.startswith("."):
            continue
        cache_id = name[: -len(".json")]
        if not _is_cache_id(cache_id):
            continue
        path = os.path.join(base, name)
        try:
            stat_result = os.stat(path)
        except OSError:
            continue
        age = now - stat_result.st_mtime
        if age > settings.cache_ttl_hours * 3600:
            continue
        entry = _read_cache_entry(path, settings)
        if entry is None:
            continue
        subtitle = entry["subtitle"]
        items.append(
            {
                "id": cache_id,
                "filename": _display_cache_filename(cache_id, entry),
                "language": entry["language"],
                "size_bytes": len(subtitle.encode("utf-8")),
                "cues": subtitle.count("-->"),
                "updated_at": stat_result.st_mtime,
                "age_seconds": round(age, 1),
            }
        )
    items.sort(key=lambda item: item["updated_at"], reverse=True)
    return items[:limit]


def delete_cached_subtitle(cache_id: str) -> bool:
    """Delete one cached subtitle file by its id. Returns False when absent."""
    if not _is_cache_id(cache_id):
        return False
    settings = get_settings()
    _, path = _cache_paths(settings, cache_id)
    entry = _read_cache_entry(path, settings)
    try:
        os.remove(path)
    except FileNotFoundError:
        return False
    except OSError:
        raise BridgeError(500, "subtitle_delete_failed") from None
    media_key = entry.get("media_key") if entry is not None else None
    if isinstance(media_key, str) and _is_cache_id(media_key):
        with _index_lock:
            remaining = [
                item
                for item in _read_index(settings, media_key)
                if item.get("cache_id") != cache_id
            ]
            _write_index(settings, media_key, remaining)
    return True


def get_cached_subtitle(cache_id: str) -> dict[str, Any] | None:
    """Return one cached subtitle entry with display metadata, or None."""
    if not _is_cache_id(cache_id):
        return None
    settings = get_settings()
    entry = _read_cache(settings, cache_id)
    if entry is None:
        return None
    return {
        "id": cache_id,
        "filename": _display_cache_filename(cache_id, entry),
        "language": entry["language"],
        "subtitle": entry["subtitle"],
        "track_index": entry.get("track_index"),
    }


def _write_cache(settings: Settings, key: str, result: dict[str, str]) -> None:
    base, path = _cache_paths(settings, key)
    temp_path: str | None = None
    try:
        os.makedirs(base, exist_ok=True)
        file_descriptor, temp_path = tempfile.mkstemp(prefix=f".{key}.", dir=base)
        with os.fdopen(file_descriptor, "w", encoding="utf-8") as handle:
            json.dump(result, handle)
        os.replace(temp_path, path)
        temp_path = None
    except OSError as error:
        log.warning("subtitle cache write skipped (%s)", type(error).__name__)
    finally:
        if temp_path is not None:
            with suppress(OSError):
                os.remove(temp_path)


def cache_stats() -> dict[str, Any]:
    """Return cache entry counts and sizes without exposing paths or URLs."""
    settings = get_settings()
    base = os.path.join(settings.cache_dir, "subtitles")
    entries = 0
    total_bytes = 0
    newest_age_seconds: float | None = None
    now = time.time()
    try:
        names = os.listdir(base)
    except OSError:
        names = []
    for name in names:
        if not name.endswith(".json") or name.startswith("."):
            continue
        path = os.path.join(base, name)
        try:
            stat_result = os.stat(path)
        except OSError:
            continue
        age = now - stat_result.st_mtime
        if age > settings.cache_ttl_hours * 3600:
            continue
        entries += 1
        total_bytes += stat_result.st_size
        if newest_age_seconds is None or age < newest_age_seconds:
            newest_age_seconds = age
    return {
        "entries": entries,
        "bytes": total_bytes,
        "ttl_hours": settings.cache_ttl_hours,
        "newest_age_seconds": (
            round(newest_age_seconds, 1) if newest_age_seconds is not None else None
        ),
    }


def extract_subtitle(
    url: str,
    track_index: int,
    video_hash: str | None = None,
    filename: str | None = None,
    size: int | None = None,
    title: str | None = None,
    season: int | None = None,
    episode: int | None = None,
    on_progress: ProgressCallback | None = None,
) -> dict[str, str]:
    """Extract one embedded subtitle track as SRT and cache it."""
    settings = get_settings()
    safe_url = validate_media_url(url, settings.allow_private_urls)
    if (
        not isinstance(track_index, int)
        or isinstance(track_index, bool)
        or track_index < 0
    ):
        raise BridgeError(422, "invalid_track_index")

    _report(on_progress, 0.0, "checking-cache")
    media_key = _media_identity_hash(safe_url, video_hash, filename, size)
    key = _cache_key(safe_url, track_index, video_hash, filename, size)
    display_filename = subtitle_filename(
        filename, safe_url, title=title, season=season, episode=episode
    )
    cached = _read_cache(settings, key)
    if cached is not None:
        if display_filename and cached.get("filename") != display_filename:
            refreshed = _cache_metadata(key, cached)
            refreshed["filename"] = display_filename
            _write_cache(settings, key, refreshed)
            cached = refreshed
        _update_index(
            settings,
            media_key,
            key,
            cached.get("track_index", track_index),
            cached["language"],
        )
        _report(on_progress, 100.0, "done")
        return {"subtitle": cached["subtitle"], "language": cached["language"]}

    _report(on_progress, 5.0, "probing")
    tracks, duration = _probe_media_info(safe_url, settings)
    if track_index >= len(tracks):
        raise BridgeError(404, "no_such_track")
    track = tracks[track_index]
    if not track.get("text"):
        raise BridgeError(422, "no_usable_subtitle_track")

    _report(on_progress, 10.0, "extracting")
    command = [
        settings.ffmpeg_bin,
        "-nostdin",
        "-v",
        "error",
        "-progress",
        "pipe:2",
        "-nostats",
        "-i",
        safe_url,
        "-map",
        f"0:s:{track_index}",
        "-c:s",
        "srt",
        "-f",
        "srt",
        "pipe:1",
    ]
    try:
        raw = _run_ffmpeg_capture(
            command,
            settings.extract_timeout,
            settings.max_subtitle_bytes,
            "subtitle_extract_failed",
            duration=duration,
            on_progress=(
                (lambda percent: _report(on_progress, 10.0 + percent * 0.85, "extracting"))
                if on_progress is not None
                else None
            ),
        )
    except MediaTimeout:
        raise BridgeError(504, "subtitle_extract_timeout") from None
    except MediaTooLarge:
        raise BridgeError(422, "subtitle_too_large") from None

    subtitle = (
        raw.decode("utf-8", errors="replace")
        .lstrip("\ufeff")
        .replace("\r\n", "\n")
        .replace("\r", "\n")
        .strip()
    )
    if not subtitle or "-->" not in subtitle:
        raise BridgeError(422, "subtitle_extract_empty")
    result = {
        "subtitle": subtitle + "\n",
        "language": str(track.get("language") or "und"),
    }
    if len(result["subtitle"].encode("utf-8")) > settings.max_subtitle_bytes:
        raise BridgeError(422, "subtitle_too_large")
    cache_entry: dict[str, Any] = {
        "subtitle": result["subtitle"],
        "language": result["language"],
        "track_index": track_index,
        "media_key": media_key,
    }
    if display_filename:
        cache_entry["filename"] = display_filename
    _write_cache(settings, key, cache_entry)
    _update_index(settings, media_key, key, track_index, result["language"])
    _report(on_progress, 100.0, "done")
    return result
