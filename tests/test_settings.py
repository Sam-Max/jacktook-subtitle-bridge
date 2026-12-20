from __future__ import annotations

import json

import pytest
from fastapi.testclient import TestClient

from app import main as main_module
from app.config import get_settings

ENV_KEYS = (
    "BRIDGE_TOKEN",
    "BRIDGE_DB_PATH",
    "BRIDGE_SETTINGS_PATH",
    "BRIDGE_CACHE_DIR",
    "BRIDGE_TRANSLATION_PROVIDER",
    "DEEPL_API_KEY",
    "DEEPL_API_URL",
    "BRIDGE_EXTRACT_TIMEOUT",
)


@pytest.fixture(autouse=True)
def settings_environment(monkeypatch, tmp_path):
    for key in ENV_KEYS:
        monkeypatch.delenv(key, raising=False)
    db_path = str(tmp_path / "bridge.db")
    monkeypatch.setenv("BRIDGE_DB_PATH", db_path)
    monkeypatch.setenv("BRIDGE_CACHE_DIR", str(tmp_path / "cache"))
    yield
    tracker = main_module._trackers.pop(db_path, None)
    if tracker is not None:
        tracker.close()


@pytest.fixture
def client():
    return TestClient(main_module.app, raise_server_exceptions=False)


def test_settings_defaults_expose_no_secret(client):
    response = client.get("/api/settings")
    assert response.status_code == 200
    body = response.json()["settings"]
    assert body == {
        "translation_provider": "deepl",
        "deepl_api_key_configured": False,
        "deepl_api_url": "https://api-free.deepl.com/v2/translate",
        "probe_timeout": 10.0,
        "extract_timeout": 180.0,
        "translate_timeout": 20.0,
        "allow_private_urls": True,
        "cache_ttl_hours": 168.0,
        "max_subtitle_bytes": 10485760,
        "job_history_limit": 100,
        "log_level": "INFO",
        "token_configured": False,
    }
    assert "deepl_api_key" not in body


def test_settings_update_persists_and_applies_live(client):
    response = client.put(
        "/api/settings",
        json={
            "translation_provider": "disabled",
            "deepl_api_url": "https://api.deepl.com/v2/translate",
            "probe_timeout": 15,
            "extract_timeout": 240,
            "translate_timeout": 30,
            "allow_private_urls": False,
            "cache_ttl_hours": 24,
            "max_subtitle_bytes": 5000000,
            "job_history_limit": 50,
            "log_level": "DEBUG",
        },
    )
    assert response.status_code == 200
    body = response.json()["settings"]
    assert body["translation_provider"] == "disabled"
    assert body["deepl_api_url"] == "https://api.deepl.com/v2/translate"
    assert body["extract_timeout"] == 240.0
    assert body["allow_private_urls"] is False
    assert body["cache_ttl_hours"] == 24.0
    assert body["max_subtitle_bytes"] == 5000000
    assert body["job_history_limit"] == 50
    assert body["log_level"] == "DEBUG"

    settings = get_settings()
    assert settings.extract_timeout == 240.0
    assert settings.allow_private_urls is False
    assert settings.log_level == "DEBUG"
    assert settings.translation_available() is False
    assert main_module.get_tracker()._recent_limit == 50

    # Persisted on disk next to the database.
    stored = json.loads(
        open(main_module.get_settings().db_path.replace("bridge.db", "settings.json")).read()
    )
    assert stored["extract_timeout"] == 240
    assert stored["translation_provider"] == "disabled"


def test_settings_api_key_is_write_only_and_can_be_cleared(client, monkeypatch):
    response = client.put("/api/settings", json={"deepl_api_key": "  sk-secret-key  "})
    assert response.status_code == 200
    body = response.json()
    assert body["settings"]["deepl_api_key_configured"] is True
    assert "sk-secret-key" not in json.dumps(body)
    assert get_settings().deepl_api_key == "sk-secret-key"
    assert get_settings().translation_available() is True

    cleared = client.put("/api/settings", json={"clear_deepl_api_key": True})
    assert cleared.status_code == 200
    assert cleared.json()["settings"]["deepl_api_key_configured"] is False
    assert get_settings().deepl_api_key == ""

    # Environment key still works as the base default when no override exists.
    monkeypatch.setenv("DEEPL_API_KEY", "env-key")
    assert client.get("/api/settings").json()["settings"]["deepl_api_key_configured"] is True
    assert get_settings().deepl_api_key == "env-key"


def test_settings_reset_restores_environment_defaults(client, monkeypatch):
    monkeypatch.setenv("BRIDGE_EXTRACT_TIMEOUT", "90")
    client.put("/api/settings", json={"extract_timeout": 300, "log_level": "DEBUG"})
    assert client.get("/api/settings").json()["settings"]["extract_timeout"] == 300.0

    response = client.delete("/api/settings")
    assert response.status_code == 200
    body = response.json()["settings"]
    assert body["extract_timeout"] == 90.0
    assert body["log_level"] == "INFO"
    assert get_settings().extract_timeout == 90.0


def test_settings_require_token_when_configured(monkeypatch, client):
    monkeypatch.setenv("BRIDGE_TOKEN", "settings-token")
    assert client.get("/api/settings").status_code == 401
    assert client.put("/api/settings", json={"extract_timeout": 200}).status_code == 401
    assert client.delete("/api/settings").status_code == 401

    wrong = {"Authorization": "Bearer nope"}
    assert client.get("/api/settings", headers=wrong).status_code == 403

    headers = {"Authorization": "Bearer settings-token"}
    assert client.get("/api/settings", headers=headers).status_code == 200
    assert (
        client.put("/api/settings", json={"extract_timeout": 200}, headers=headers).status_code
        == 200
    )
    assert get_settings().extract_timeout == 200.0


@pytest.mark.parametrize(
    "payload",
    [
        {"translation_provider": "google"},
        {"deepl_api_url": "ftp://example.com/translate"},
        {"deepl_api_url": "http://user:pass@example.com/translate"},
        {"probe_timeout": 0},
        {"extract_timeout": 1000},
        {"log_level": "TRACE"},
        {"max_subtitle_bytes": 10},
    ],
)
def test_invalid_settings_are_rejected(client, payload):
    response = client.put("/api/settings", json=payload)
    assert response.status_code == 422
    assert response.json() == {"error": "invalid_request"}


def test_translation_disabled_provider_blocks_translate_and_health(monkeypatch, client):
    monkeypatch.setenv("DEEPL_API_KEY", "sk-env")
    assert client.get("/health").json()["translation"] is True

    client.put("/api/settings", json={"translation_provider": "disabled"})
    assert client.get("/health").json()["translation"] is False
    assert client.get("/api/status").json()["service"]["translation_configured"] is False

    response = client.post(
        "/translate",
        json={
            "subtitle": "1\n00:00:01,000 --> 00:00:02,000\nHello\n",
            "target_language": "es",
        },
    )
    assert response.status_code == 503
    assert response.json() == {"error": "translation_not_configured"}
