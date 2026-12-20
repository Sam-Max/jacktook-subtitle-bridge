"""FastAPI application for the external subtitle bridge service."""

from __future__ import annotations

import json
import logging
import os
import re
import secrets
import shutil
import threading
from contextlib import asynccontextmanager
from functools import lru_cache
from pathlib import Path
from typing import Any, Callable, Literal
from urllib.parse import quote, unquote, urlsplit

from fastapi import Depends, FastAPI, Header
from fastapi.exceptions import RequestValidationError
from fastapi.responses import HTMLResponse, JSONResponse, Response
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, ConfigDict, Field, field_validator
from starlette.exceptions import HTTPException as StarletteHTTPException

from . import media, translation
from .config import Settings, get_settings
from .errors import BridgeError, RequestTooLarge
from .jobs import JobTracker
from .settings_store import load_overrides, save_overrides

log = logging.getLogger("subtitle_bridge")

WEB_DIST_DIR = Path(__file__).resolve().parent.parent / "web" / "dist"
WEB_ASSETS_DIR = WEB_DIST_DIR / "assets"

_tracker_lock = threading.Lock()
_trackers: dict[str, JobTracker] = {}


def get_tracker() -> JobTracker:
    settings = get_settings()
    with _tracker_lock:
        tracker = _trackers.get(settings.db_path)
        if tracker is None:
            tracker = JobTracker(settings.db_path, settings.job_history_limit)
            _trackers[settings.db_path] = tracker
        return tracker


async def _send_json(send: Any, status_code: int, payload: dict[str, Any]) -> None:
    body = json.dumps(payload, separators=(",", ":")).encode("utf-8")
    await send(
        {
            "type": "http.response.start",
            "status": status_code,
            "headers": [
                (b"content-type", b"application/json"),
                (b"content-length", str(len(body)).encode("ascii")),
            ],
        }
    )
    await send({"type": "http.response.body", "body": body})


class BodyLimitMiddleware:
    """Reject oversized request bodies before JSON parsing."""

    def __init__(self, app: Any) -> None:
        self.app = app

    async def __call__(self, scope: dict[str, Any], receive: Any, send: Any) -> None:
        if scope.get("type") != "http":
            await self.app(scope, receive, send)
            return
        limit = get_settings().max_request_bytes
        headers = dict(scope.get("headers") or [])
        content_length = headers.get(b"content-length")
        if content_length is not None:
            try:
                declared = int(content_length)
            except ValueError:
                declared = None
            if declared is not None and declared > limit:
                await _send_json(send, 413, {"error": "request_too_large"})
                return

        received = 0
        response_started = False

        async def receive_limited() -> dict[str, Any]:
            nonlocal received
            message = await receive()
            if message.get("type") == "http.request":
                received += len(message.get("body") or b"")
                if received > limit:
                    raise RequestTooLarge()
            return message

        async def send_tracking(message: dict[str, Any]) -> None:
            nonlocal response_started
            if message.get("type") == "http.response.start":
                response_started = True
            await send(message)

        try:
            await self.app(scope, receive_limited, send_tracking)
        except RequestTooLarge:
            if response_started:
                raise
            await _send_json(send, 413, {"error": "request_too_large"})


@asynccontextmanager
async def lifespan(_app: FastAPI):
    logging.basicConfig(
        level=get_settings().log_level,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    yield


app = FastAPI(title="Jacktook Subtitle Bridge", version="1.0.0", lifespan=lifespan)
app.add_middleware(BodyLimitMiddleware)
if WEB_ASSETS_DIR.is_dir():
    app.mount("/assets", StaticFiles(directory=str(WEB_ASSETS_DIR)), name="assets")


def require_auth(authorization: str | None = Header(default=None)) -> None:
    settings = get_settings()
    if not settings.token:
        return
    if not authorization or not authorization.startswith("Bearer "):
        raise BridgeError(401, "unauthorized")
    provided = authorization[len("Bearer ") :].strip()
    if not provided or not secrets.compare_digest(provided, settings.token):
        raise BridgeError(403, "forbidden")


class ProbeRequest(BaseModel):
    model_config = ConfigDict(extra="ignore")
    url: str = Field(min_length=1)


class ExtractRequest(BaseModel):
    model_config = ConfigDict(extra="ignore")
    url: str = Field(min_length=1)
    track_index: int = Field(ge=0, strict=True)
    format: str = "srt"
    video_hash: str | None = None
    filename: str | None = None
    size: int | None = Field(default=None, strict=True)
    title: str | None = None
    season: int | None = Field(default=None, ge=0, strict=True)
    episode: int | None = Field(default=None, ge=0, strict=True)

    @field_validator("format")
    @classmethod
    def validate_format(cls, value: str) -> str:
        if value.strip().lower() != "srt":
            raise ValueError("only srt is supported")
        return "srt"


class SettingsUpdate(BaseModel):
    model_config = ConfigDict(extra="ignore")
    translation_provider: Literal["deepl", "disabled"] | None = None
    deepl_api_key: str | None = None
    clear_deepl_api_key: bool = False
    deepl_api_url: str | None = None
    probe_timeout: float | None = Field(default=None, ge=1, le=600)
    extract_timeout: float | None = Field(default=None, ge=1, le=900)
    translate_timeout: float | None = Field(default=None, ge=1, le=300)
    allow_private_urls: bool | None = None
    cache_ttl_hours: float | None = Field(default=None, gt=0, le=8760)
    max_subtitle_bytes: int | None = Field(default=None, ge=1024, le=100_000_000)
    job_history_limit: int | None = Field(default=None, ge=5, le=1000)
    log_level: Literal["DEBUG", "INFO", "WARNING", "ERROR"] | None = None

    @field_validator("deepl_api_url")
    @classmethod
    def validate_deepl_url(cls, value: str | None) -> str | None:
        if value is None:
            return None
        candidate = value.strip()
        parsed = urlsplit(candidate)
        if (
            parsed.scheme.lower() not in ("http", "https")
            or not parsed.hostname
            or parsed.username is not None
            or parsed.password is not None
        ):
            raise ValueError("invalid deepl api url")
        return candidate


class LookupRequest(BaseModel):
    model_config = ConfigDict(extra="ignore")
    url: str = Field(min_length=1)
    video_hash: str | None = None
    filename: str | None = None
    size: int | None = Field(default=None, strict=True)


class TranslateRequest(BaseModel):
    model_config = ConfigDict(extra="ignore")
    subtitle: str = Field(min_length=1)
    target_language: str = Field(min_length=1)
    source_language: str | None = None


@app.exception_handler(BridgeError)
async def bridge_error_handler(_request: Any, exc: BridgeError) -> JSONResponse:
    return JSONResponse(status_code=exc.status_code, content={"error": exc.code})


@app.exception_handler(RequestValidationError)
async def validation_error_handler(_request: Any, _exc: RequestValidationError) -> JSONResponse:
    return JSONResponse(status_code=422, content={"error": "invalid_request"})


@app.exception_handler(StarletteHTTPException)
async def http_error_handler(_request: Any, exc: StarletteHTTPException) -> JSONResponse:
    return JSONResponse(status_code=exc.status_code, content={"error": "http_error"})


@app.exception_handler(Exception)
async def unexpected_error_handler(_request: Any, exc: Exception) -> JSONResponse:
    log.error("unhandled error (%s)", type(exc).__name__)
    return JSONResponse(status_code=500, content={"error": "internal_error"})


def _tools_status(settings: Settings) -> dict[str, bool]:
    return {
        "ffmpeg": bool(shutil.which(settings.ffmpeg_bin)),
        "ffprobe": bool(shutil.which(settings.ffprobe_bin)),
    }


def _display_filename(filename_hint: Any, url: Any) -> str | None:
    """Return a safe display name: basename only, never query strings or tokens."""
    candidate = ""
    if isinstance(filename_hint, str) and filename_hint.strip():
        candidate = filename_hint.strip()
    elif isinstance(url, str):
        try:
            candidate = unquote(os.path.basename(urlsplit(url).path))
        except ValueError:
            candidate = ""
    candidate = candidate.replace("\\", "/").rsplit("/", 1)[-1]
    candidate = re.sub(r"[\x00-\x1f\x7f]", "", candidate).strip()
    if not candidate:
        return None
    return candidate[:120]


def _run_job(
    operation: str,
    context: dict[str, Any] | None,
    func: Callable[[Callable[[float | None, str], None]], Any],
) -> Any:
    tracker = get_tracker()
    job_id = tracker.start(operation, context)

    def report(progress: float | None = None, stage: str | None = None) -> None:
        tracker.update(job_id, progress=progress, stage=stage)

    try:
        result = func(report)
    except BridgeError as error:
        tracker.finish(job_id, error=error.code)
        raise
    except Exception:
        tracker.finish(job_id, error="internal_error")
        raise
    tracker.finish(job_id)
    return result


@lru_cache(maxsize=1)
def _dashboard_html() -> str:
    return (WEB_DIST_DIR / "index.html").read_text(encoding="utf-8")


@app.get("/", response_class=HTMLResponse, include_in_schema=False)
@app.get("/dashboard", response_class=HTMLResponse, include_in_schema=False)
def dashboard() -> HTMLResponse:
    try:
        html = _dashboard_html()
    except OSError:
        raise BridgeError(503, "dashboard_unavailable") from None
    return HTMLResponse(content=html)


@app.get("/health")
def health() -> dict[str, Any]:
    settings = get_settings()
    tools = _tools_status(settings)
    return {
        "status": "ok",
        "ffmpeg": tools["ffmpeg"],
        "ffprobe": tools["ffprobe"],
        "translation": settings.translation_available(),
    }


@app.get("/api/status")
def status_endpoint() -> dict[str, Any]:
    settings = get_settings()
    snapshot = get_tracker().snapshot()
    return {
        "service": {
            "name": "jacktook-subtitle-bridge",
            "version": app.version,
            "status": "ok",
            "uptime_seconds": snapshot["uptime_seconds"],
            "tools": _tools_status(settings),
            "translation_configured": settings.translation_available(),
            "auth_required": bool(settings.token),
            "history": {
                "backend": "sqlite",
                "limit": settings.job_history_limit,
            },
            "timeouts": {
                "probe_seconds": settings.probe_timeout,
                "extract_seconds": settings.extract_timeout,
                "translate_seconds": settings.translate_timeout,
            },
        },
        "jobs": snapshot,
        "cache": media.cache_stats(),
        "subtitles": media.list_cached_subtitles(),
    }


def _settings_payload(settings: Settings) -> dict[str, Any]:
    return {
        "settings": {
            "translation_provider": settings.translation_provider,
            "deepl_api_key_configured": bool(settings.deepl_api_key),
            "deepl_api_url": settings.deepl_api_url,
            "probe_timeout": settings.probe_timeout,
            "extract_timeout": settings.extract_timeout,
            "translate_timeout": settings.translate_timeout,
            "allow_private_urls": settings.allow_private_urls,
            "cache_ttl_hours": settings.cache_ttl_hours,
            "max_subtitle_bytes": settings.max_subtitle_bytes,
            "job_history_limit": settings.job_history_limit,
            "log_level": settings.log_level,
            "token_configured": bool(settings.token),
        }
    }


@app.get("/api/settings")
def settings_get_endpoint(_: None = Depends(require_auth)) -> dict[str, Any]:
    return _settings_payload(get_settings())


@app.put("/api/settings")
def settings_put_endpoint(
    payload: SettingsUpdate,
    _: None = Depends(require_auth),
) -> dict[str, Any]:
    settings = get_settings()
    overrides = load_overrides(settings.db_path)
    data = payload.model_dump(exclude_unset=True)
    clear_key = bool(data.pop("clear_deepl_api_key", False))
    api_key = data.pop("deepl_api_key", None)
    if clear_key:
        overrides.pop("deepl_api_key", None)
    elif isinstance(api_key, str) and api_key.strip():
        overrides["deepl_api_key"] = api_key.strip()
    for key, value in data.items():
        if value is None:
            continue
        overrides[key] = value
    save_overrides(settings.db_path, overrides)
    updated = get_settings()
    logging.getLogger().setLevel(updated.log_level)
    get_tracker().set_recent_limit(updated.job_history_limit)
    return _settings_payload(updated)


@app.delete("/api/settings")
def settings_reset_endpoint(_: None = Depends(require_auth)) -> dict[str, Any]:
    settings = get_settings()
    save_overrides(settings.db_path, {})
    updated = get_settings()
    logging.getLogger().setLevel(updated.log_level)
    get_tracker().set_recent_limit(updated.job_history_limit)
    return _settings_payload(updated)


@app.delete("/api/jobs")
def jobs_clear_endpoint(_: None = Depends(require_auth)) -> dict[str, Any]:
    tracker = get_tracker()
    cleared = tracker.clear_history()
    return {"cleared": cleared, "jobs": tracker.snapshot()}


@app.get("/api/subtitles")
def subtitles_list_endpoint() -> dict[str, Any]:
    return {"subtitles": media.list_cached_subtitles()}


@app.get("/api/subtitles/{cache_id}")
def subtitle_view_endpoint(cache_id: str) -> dict[str, Any]:
    entry = media.get_cached_subtitle(cache_id)
    if entry is None:
        raise BridgeError(404, "subtitle_not_found")
    return entry


@app.delete("/api/subtitles/{cache_id}")
def subtitle_delete_endpoint(
    cache_id: str,
    _: None = Depends(require_auth),
) -> dict[str, bool]:
    if not media.delete_cached_subtitle(cache_id):
        raise BridgeError(404, "subtitle_not_found")
    return {"deleted": True}


@app.get("/api/subtitles/{cache_id}/download")
def subtitle_download_endpoint(cache_id: str) -> Response:
    entry = media.get_cached_subtitle(cache_id)
    if entry is None:
        raise BridgeError(404, "subtitle_not_found")
    filename = entry["filename"]
    if not filename.lower().endswith(".srt"):
        filename = f"{filename}.srt"
    ascii_name = re.sub(r"[^A-Za-z0-9._-]", "_", filename) or "subtitle.srt"
    disposition = (
        f'attachment; filename="{ascii_name}"; '
        f"filename*=UTF-8''{quote(filename)}"
    )
    return Response(
        content=entry["subtitle"],
        media_type="text/plain; charset=utf-8",
        headers={"Content-Disposition": disposition},
    )


@app.post("/lookup")
def lookup_endpoint(
    request: LookupRequest,
    _: None = Depends(require_auth),
) -> dict[str, Any]:
    cached = media.lookup_cached_subtitle(
        request.url,
        video_hash=request.video_hash,
        filename=request.filename,
        size=request.size,
    )
    if cached is None:
        return {"cached": False}
    return {
        "cached": True,
        "subtitle": cached["subtitle"],
        "language": cached["language"],
    }


@app.post("/probe")
def probe_endpoint(
    request: ProbeRequest,
    _: None = Depends(require_auth),
) -> dict[str, Any]:
    context = {
        "filename": media.subtitle_filename(None, request.url)
        or _display_filename(None, request.url)
    }

    def run(report: Callable[[float | None, str], None]) -> Any:
        report(20.0, "probing")
        return media.probe_media(request.url)

    tracks = _run_job("probe", context, run)
    return {"tracks": tracks}


@app.post("/extract")
def extract_endpoint(
    request: ExtractRequest,
    _: None = Depends(require_auth),
) -> dict[str, str]:
    display_filename = media.subtitle_filename(
        request.filename,
        request.url,
        title=request.title,
        season=request.season,
        episode=request.episode,
    ) or _display_filename(request.filename, request.url)
    context = {
        "filename": display_filename,
        "track_index": request.track_index,
        "format": request.format,
        "cache_hint": bool(request.video_hash or request.filename or request.size),
    }

    def run(report: Callable[[float | None, str], None]) -> Any:
        return media.extract_subtitle(
            request.url,
            request.track_index,
            video_hash=request.video_hash,
            filename=request.filename,
            size=request.size,
            title=request.title,
            season=request.season,
            episode=request.episode,
            on_progress=report,
        )

    result = _run_job("extract", context, run)
    return {"subtitle": result["subtitle"], "language": result["language"]}


@app.post("/translate")
def translate_endpoint(
    request: TranslateRequest,
    _: None = Depends(require_auth),
) -> dict[str, str]:
    context: dict[str, Any] = {
        "target_language": request.target_language,
        "characters": len(request.subtitle),
    }
    if request.source_language:
        context["source_language"] = request.source_language
    def run(report: Callable[[float | None, str], None]) -> Any:
        return translation.translate_srt(
            request.subtitle,
            request.target_language,
            request.source_language,
            on_progress=report,
        )

    subtitle = _run_job("translate", context, run)
    return {"subtitle": subtitle}
