from __future__ import annotations

import json
import re

import pytest
from fastapi.testclient import TestClient

from app import main as main_module
from app.errors import BridgeError

ENV_KEYS = (
    "BRIDGE_TOKEN",
    "BRIDGE_PROBE_TIMEOUT",
    "BRIDGE_EXTRACT_TIMEOUT",
    "BRIDGE_TRANSLATE_TIMEOUT",
    "BRIDGE_MAX_REQUEST_BYTES",
    "BRIDGE_MAX_SUBTITLE_BYTES",
    "BRIDGE_CACHE_DIR",
    "BRIDGE_CACHE_TTL_HOURS",
    "BRIDGE_DB_PATH",
    "BRIDGE_JOB_HISTORY_LIMIT",
    "BRIDGE_ALLOW_PRIVATE_URLS",
    "DEEPL_API_KEY",
    "DEEPL_API_URL",
)


@pytest.fixture(autouse=True)
def clean_environment(monkeypatch, tmp_path):
    for key in ENV_KEYS:
        monkeypatch.delenv(key, raising=False)
    db_path = str(tmp_path / "bridge.db")
    monkeypatch.setenv("BRIDGE_DB_PATH", db_path)
    monkeypatch.setenv("BRIDGE_JOB_HISTORY_LIMIT", "25")
    monkeypatch.setenv("BRIDGE_CACHE_DIR", str(tmp_path / "cache"))
    yield
    tracker = main_module._trackers.pop(db_path, None)
    if tracker is not None:
        tracker.close()


@pytest.fixture
def client():
    return TestClient(main_module.app, raise_server_exceptions=False)


def test_health_reports_status_and_tools(client):
    response = client.get("/health")
    assert response.status_code == 200
    body = response.json()
    assert body["status"] == "ok"
    assert set(body) == {"status", "ffmpeg", "ffprobe", "translation"}
    assert body["translation"] is False


def test_health_reports_translation_enabled(monkeypatch, client):
    monkeypatch.setenv("DEEPL_API_KEY", "deepl-key")
    assert client.get("/health").json()["translation"] is True


def test_auth_is_enforced_when_token_is_configured(monkeypatch, client):
    monkeypatch.setenv("BRIDGE_TOKEN", "secret-token")
    missing = client.post("/probe", json={"url": "https://example.com/v.mkv"})
    assert missing.status_code == 401
    assert missing.json() == {"error": "unauthorized"}

    wrong = client.post(
        "/probe",
        json={"url": "https://example.com/v.mkv"},
        headers={"Authorization": "Bearer wrong"},
    )
    assert wrong.status_code == 403
    assert wrong.json() == {"error": "forbidden"}


def test_probe_returns_tracks_with_valid_token(monkeypatch, client):
    monkeypatch.setenv("BRIDGE_TOKEN", "secret-token")
    tracks = [
        {"index": 0, "language": "eng", "codec": "subrip", "text": True},
    ]
    calls = []
    monkeypatch.setattr(
        main_module.media,
        "probe_media",
        lambda url: calls.append(url) or tracks,
    )
    response = client.post(
        "/probe",
        json={"url": "https://example.com/v.mkv?token=abc"},
        headers={"Authorization": "Bearer secret-token"},
    )
    assert response.status_code == 200
    assert response.json() == {"tracks": tracks}
    assert calls == ["https://example.com/v.mkv?token=abc"]


def test_probe_validation_errors_use_json_error_shape(client):
    response = client.post("/probe", json={"url": ""})
    assert response.status_code == 422
    assert response.json() == {"error": "invalid_request"}


def test_probe_maps_bridge_errors(client, monkeypatch):
    def fail(_url):
        raise BridgeError(404, "no_subtitle_tracks")

    monkeypatch.setattr(main_module.media, "probe_media", fail)
    response = client.post("/probe", json={"url": "https://example.com/v.mkv"})
    assert response.status_code == 404
    assert response.json() == {"error": "no_subtitle_tracks"}
    assert "example.com" not in response.text


def test_extract_returns_subtitle_and_language(monkeypatch, client):
    monkeypatch.setattr(
        main_module.media,
        "extract_subtitle",
        lambda url, track_index, **kwargs: {
            "subtitle": "1\n00:00:01,000 --> 00:00:02,000\nHello\n",
            "language": "eng",
        },
    )
    response = client.post(
        "/extract",
        json={
            "url": "https://example.com/v.mkv",
            "track_index": 0,
            "format": "srt",
            "video_hash": "hash",
            "filename": "Movie.mkv",
            "size": 10,
        },
    )
    assert response.status_code == 200
    assert response.json() == {
        "subtitle": "1\n00:00:01,000 --> 00:00:02,000\nHello\n",
        "language": "eng",
    }


def test_extract_rejects_non_srt_format_and_bool_index(client):
    response = client.post(
        "/extract",
        json={"url": "https://example.com/v.mkv", "track_index": 0, "format": "vtt"},
    )
    assert response.status_code == 422
    assert response.json() == {"error": "invalid_request"}

    response = client.post(
        "/extract",
        json={"url": "https://example.com/v.mkv", "track_index": True},
    )
    assert response.status_code == 422
    assert response.json() == {"error": "invalid_request"}


def test_translate_returns_translated_subtitle(monkeypatch, client):
    calls = []
    monkeypatch.setattr(
        main_module.translation,
        "translate_srt",
        lambda subtitle, target, source=None, on_progress=None: calls.append(
            (subtitle, target, source)
        )
        or "1\n00:00:01,000 --> 00:00:02,000\nHola\n",
    )
    response = client.post(
        "/translate",
        json={
            "subtitle": "1\n00:00:01,000 --> 00:00:02,000\nHello\n",
            "source_language": "en",
            "target_language": "es",
        },
    )
    assert response.status_code == 200
    assert response.json()["subtitle"].endswith("Hola\n")
    assert calls == [
        ("1\n00:00:01,000 --> 00:00:02,000\nHello\n", "es", "en")
    ]


def test_request_body_size_limit_returns_json_413(monkeypatch, client):
    monkeypatch.setenv("BRIDGE_MAX_REQUEST_BYTES", "64")
    response = client.post(
        "/translate",
        json={"subtitle": "x" * 200, "target_language": "es"},
    )
    assert response.status_code == 413
    assert response.json() == {"error": "request_too_large"}


def test_unexpected_errors_return_generic_json_500(monkeypatch, client):
    def boom(_url):
        raise RuntimeError("https://secret.example/v.mkv?token=TOPSECRET failed")

    monkeypatch.setattr(main_module.media, "probe_media", boom)
    response = client.post("/probe", json={"url": "https://example.com/v.mkv"})
    assert response.status_code == 500
    assert response.json() == {"error": "internal_error"}
    assert "TOPSECRET" not in response.text


def test_dashboard_serves_built_react_spa(client):
    if not (main_module.WEB_DIST_DIR / "index.html").is_file():
        pytest.skip("web/dist not built")
    response = client.get("/")
    assert response.status_code == 200
    assert 'id="root"' in response.text
    assert client.get("/dashboard").status_code == 200
    asset_paths = re.findall(r'(?:src|href)="(/assets/[^"]+)"', response.text)
    assert asset_paths
    for path in asset_paths:
        assert client.get(path).status_code == 200


def test_status_exposes_jobs_cache_and_no_media_url(monkeypatch, client):
    monkeypatch.setattr(
        main_module.media,
        "probe_media",
        lambda url: [
            {"index": 0, "language": "eng", "codec": "subrip", "text": True}
        ],
    )
    monkeypatch.setattr(
        main_module.media,
        "cache_stats",
        lambda: {
            "entries": 2,
            "bytes": 2048,
            "ttl_hours": 168.0,
            "newest_age_seconds": 5.0,
        },
    )
    response = client.post(
        "/probe",
        json={"url": "https://secret.example/v.mkv?token=TOPSECRET"},
    )
    assert response.status_code == 200

    status_response = client.get("/api/status")
    assert status_response.status_code == 200
    body = status_response.json()
    assert body["service"]["name"] == "jacktook-subtitle-bridge"
    assert body["service"]["history"] == {"backend": "sqlite", "limit": 25}
    assert body["cache"]["entries"] == 2
    assert body["jobs"]["counters"]["probe"] == {
        "total": 1,
        "succeeded": 1,
        "failed": 0,
    }
    recent = body["jobs"]["recent"]
    assert len(recent) == 1
    assert recent[0]["operation"] == "probe"
    assert recent[0]["status"] == "completed"
    assert recent[0]["error"] is None
    assert recent[0]["duration_ms"] >= 0
    serialized = json.dumps(body)
    assert "secret.example" not in serialized
    assert "TOPSECRET" not in serialized


def test_status_records_failed_job_error_code(monkeypatch, client):
    def fail(_url):
        raise BridgeError(404, "no_subtitle_tracks")

    monkeypatch.setattr(main_module.media, "probe_media", fail)
    response = client.post("/probe", json={"url": "https://example.com/v.mkv"})
    assert response.status_code == 404
    body = client.get("/api/status").json()
    assert body["jobs"]["counters"]["probe"] == {
        "total": 1,
        "succeeded": 0,
        "failed": 1,
    }
    recent = body["jobs"]["recent"]
    assert recent[0]["status"] == "failed"
    assert recent[0]["error"] == "no_subtitle_tracks"
    assert "example.com" not in json.dumps(body)


def test_status_records_translate_metadata(monkeypatch, client):
    monkeypatch.setattr(
        main_module.translation,
        "translate_srt",
        lambda subtitle, target, source=None, on_progress=None: "translated",
    )
    response = client.post(
        "/translate",
        json={"subtitle": "Hello", "source_language": "en", "target_language": "es"},
    )
    assert response.status_code == 200
    recent = client.get("/api/status").json()["jobs"]["recent"]
    job = recent[0]
    assert job["operation"] == "translate"
    assert job["status"] == "completed"
    assert job["target_language"] == "es"
    assert job["source_language"] == "en"
    assert job["characters"] == 5


def test_status_and_dashboard_stay_public_when_token_configured(monkeypatch, client):
    monkeypatch.setenv("BRIDGE_TOKEN", "secret-token")
    assert client.get("/api/status").status_code == 200
    assert client.get("/health").status_code == 200
    assert client.post("/probe", json={"url": "https://example.com/v.mkv"}).status_code == 401


def test_display_filename_uses_basename_only():
    assert main_module._display_filename("/tmp/x/Movie.mkv", None) == "Movie.mkv"
    assert main_module._display_filename("C:\\videos\\Series.S01E01.mkv", None) == "Series.S01E01.mkv"
    assert (
        main_module._display_filename(
            None, "https://secret.example/signed/Movie.mkv?token=TOPSECRET99"
        )
        == "Movie.mkv"
    )
    assert main_module._display_filename(None, "https://secret.example/") is None
    assert main_module._display_filename("bad\x00name.mkv", None) == "badname.mkv"
    assert main_module._display_filename("", "https://x.example/web%20movie.mkv") == "web movie.mkv"


def test_extract_reports_live_filename_progress_and_stage(monkeypatch, client):
    observed = {}

    def fake_extract(url, track_index, on_progress=None, **kwargs):
        on_progress(42.5, "extracting")
        active = main_module.get_tracker().snapshot()["active"]
        observed["active"] = active
        on_progress(100.0, "done")
        return {"subtitle": "1\n00:00:01,000 --> 00:00:02,000\nHello\n", "language": "eng"}

    monkeypatch.setattr(main_module.media, "extract_subtitle", fake_extract)
    response = client.post(
        "/extract",
        json={
            "url": "https://secret.example/v.mkv?token=TOPSECRET99",
            "track_index": 0,
            "format": "srt",
            "filename": "/downloads/Movie.2024.mkv",
        },
    )
    assert response.status_code == 200
    active = observed["active"]
    assert len(active) == 1
    assert active[0]["operation"] == "extract"
    assert active[0]["filename"] == "Movie.2024.srt"
    assert active[0]["progress"] == 42.5
    assert active[0]["stage"] == "extracting"
    assert "TOPSECRET99" not in json.dumps(active)

    status_body = client.get("/api/status").json()
    recent = status_body["jobs"]["recent"][0]
    assert recent["filename"] == "Movie.2024.srt"
    assert recent["progress"] == 100.0
    assert recent["stage"] is None
    serialized = json.dumps(status_body)
    assert "TOPSECRET99" not in serialized
    assert "secret.example" not in serialized


def test_extracted_subtitles_list_view_download_and_status(client):
    from app import media as media_module

    settings = media_module.get_settings()
    cache_id = "a" * 64
    media_module._write_cache(
        settings,
        cache_id,
        {
            "subtitle": "1\n00:00:01,000 --> 00:00:02,000\nHello\n",
            "language": "eng",
            "track_index": 0,
            "filename": "Movie.2024.mkv",
        },
    )

    listing = client.get("/api/subtitles").json()["subtitles"]
    assert len(listing) == 1
    item = listing[0]
    assert item["id"] == cache_id
    assert item["filename"] == "Movie.2024.mkv"
    assert item["language"] == "eng"
    assert item["cues"] == 1
    assert item["size_bytes"] > 0
    assert item["age_seconds"] >= 0

    view = client.get(f"/api/subtitles/{cache_id}")
    assert view.status_code == 200
    body = view.json()
    assert body["id"] == cache_id
    assert body["filename"] == "Movie.2024.mkv"
    assert body["language"] == "eng"
    assert body["track_index"] == 0
    assert body["subtitle"].startswith("1\n00:00:01,000")

    download = client.get(f"/api/subtitles/{cache_id}/download")
    assert download.status_code == 200
    assert download.text.startswith("1\n")
    disposition = download.headers["content-disposition"]
    assert "attachment" in disposition
    assert "Movie.2024.mkv.srt" in disposition

    status_body = client.get("/api/status").json()
    assert status_body["subtitles"][0]["id"] == cache_id
    assert "token=" not in json.dumps(status_body)


def test_cached_subtitle_unknown_and_invalid_ids(client):
    assert client.get("/api/subtitles/" + "b" * 64).status_code == 404
    assert client.get("/api/subtitles/not-an-id").status_code == 404
    assert client.get("/api/subtitles/not-an-id/download").status_code == 404
    assert client.get("/api/subtitles/../../etc/passwd").status_code == 404


def test_extract_builds_episode_filename_from_title_and_season(monkeypatch, client):
    monkeypatch.setattr(
        main_module.media,
        "extract_subtitle",
        lambda url, track_index, **kwargs: {
            "subtitle": "1\n00:00:00,000 --> 00:00:01,000\nHi\n",
            "language": "eng",
        },
    )
    response = client.post(
        "/extract",
        json={
            "url": "https://secret.example/v.mkv?token=TOPSECRET99",
            "track_index": 0,
            "format": "srt",
            "title": "Mi Serie",
            "season": 1,
            "episode": 4,
        },
    )
    assert response.status_code == 200
    recent = client.get("/api/status").json()["jobs"]["recent"][0]
    assert recent["filename"] == "Mi Serie S01E04.srt"
    assert "TOPSECRET99" not in json.dumps(recent)


def test_extract_rejects_negative_season_or_episode(client):
    response = client.post(
        "/extract",
        json={
            "url": "https://example.com/v.mkv",
            "track_index": 0,
            "season": -1,
        },
    )
    assert response.status_code == 422
    assert response.json() == {"error": "invalid_request"}


def test_clear_jobs_endpoint_removes_recent_tasks(monkeypatch, client):
    monkeypatch.setattr(
        main_module.media,
        "probe_media",
        lambda url: [{"index": 0, "language": "eng", "codec": "subrip", "text": True}],
    )
    assert client.post("/probe", json={"url": "https://example.com/v.mkv"}).status_code == 200
    assert len(client.get("/api/status").json()["jobs"]["recent"]) == 1

    response = client.delete("/api/jobs")
    assert response.status_code == 200
    body = response.json()
    assert body["cleared"] == 1
    assert body["jobs"]["recent"] == []
    assert body["jobs"]["counters"]["probe"] == {
        "total": 0,
        "succeeded": 0,
        "failed": 0,
    }
    assert client.get("/api/status").json()["jobs"]["recent"] == []


def test_clear_jobs_requires_token_when_configured(monkeypatch, client):
    monkeypatch.setenv("BRIDGE_TOKEN", "jobs-token")
    assert client.delete("/api/jobs").status_code == 401
    assert (
        client.delete("/api/jobs", headers={"Authorization": "Bearer wrong"}).status_code
        == 403
    )
    assert (
        client.delete(
            "/api/jobs", headers={"Authorization": "Bearer jobs-token"}
        ).status_code
        == 200
    )


def test_delete_cached_subtitle_endpoint(client):
    from app import media as media_module

    settings = media_module.get_settings()
    cache_id = "c" * 64
    media_module._write_cache(
        settings,
        cache_id,
        {
            "subtitle": "1\n00:00:01,000 --> 00:00:02,000\nHello\n",
            "language": "eng",
            "filename": "Movie.srt",
        },
    )
    assert client.get(f"/api/subtitles/{cache_id}").status_code == 200

    response = client.delete(f"/api/subtitles/{cache_id}")
    assert response.status_code == 200
    assert response.json() == {"deleted": True}
    assert client.get("/api/subtitles").json()["subtitles"] == []
    assert client.get(f"/api/subtitles/{cache_id}").status_code == 404
    assert client.get(f"/api/subtitles/{cache_id}/download").status_code == 404
    assert client.delete(f"/api/subtitles/{cache_id}").status_code == 404
    assert client.delete("/api/subtitles/not-an-id").status_code == 404


def test_delete_cached_subtitle_requires_token_when_configured(monkeypatch, client):
    from app import media as media_module

    monkeypatch.setenv("BRIDGE_TOKEN", "subs-token")
    settings = media_module.get_settings()
    cache_id = "d" * 64
    media_module._write_cache(
        settings,
        cache_id,
        {"subtitle": "1\n00:00:01,000 --> 00:00:02,000\nHi\n", "language": "eng"},
    )
    assert client.delete(f"/api/subtitles/{cache_id}").status_code == 401
    assert (
        client.delete(
            f"/api/subtitles/{cache_id}",
            headers={"Authorization": "Bearer subs-token"},
        ).status_code
        == 200
    )


def test_lookup_endpoint_reports_cache_miss_and_hit(monkeypatch, client):
    assert client.post("/lookup", json={"url": "https://example.com/v.mkv"}).json() == {
        "cached": False
    }
    monkeypatch.setattr(
        main_module.media,
        "lookup_cached_subtitle",
        lambda url, **kwargs: {
            "cache_id": "a" * 64,
            "subtitle": "1\n00:00:00,000 --> 00:00:01,000\nHi\n",
            "language": "eng",
        },
    )
    response = client.post(
        "/lookup",
        json={
            "url": "https://secret.example/v.mkv?token=TOPSECRET99",
            "video_hash": "h",
            "filename": "Movie.mkv",
            "size": 10,
        },
    )
    assert response.status_code == 200
    body = response.json()
    assert body["cached"] is True
    assert body["language"] == "eng"
    assert body["subtitle"].startswith("1\n00:00:00,000")
    assert "TOPSECRET99" not in json.dumps(body)


def test_lookup_requires_token_when_configured(monkeypatch, client):
    monkeypatch.setenv("BRIDGE_TOKEN", "lookup-token")
    assert client.post("/lookup", json={"url": "https://example.com/v.mkv"}).status_code == 401
    assert (
        client.post(
            "/lookup",
            json={"url": "https://example.com/v.mkv"},
            headers={"Authorization": "Bearer lookup-token"},
        ).status_code
        == 200
    )
