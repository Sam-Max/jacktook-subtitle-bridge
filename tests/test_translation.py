from __future__ import annotations

import pytest
import requests

from app import translation
from app.errors import BridgeError

SRT = (
    "1\n"
    "00:00:01,000 --> 00:00:02,000\n"
    "Hello\n"
    "\n"
    "2\n"
    "00:00:03,000 --> 00:00:04,500\n"
    "<i>World</i>\n"
)


@pytest.fixture(autouse=True)
def clean_environment(monkeypatch, tmp_path):
    for key in (
        "DEEPL_API_KEY",
        "DEEPL_API_URL",
        "BRIDGE_TRANSLATE_TIMEOUT",
        "BRIDGE_MAX_SUBTITLE_BYTES",
        "BRIDGE_CACHE_DIR",
        "BRIDGE_CACHE_TTL_HOURS",
    ):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("BRIDGE_CACHE_DIR", str(tmp_path / "cache"))


class FakeDeepLResponse:
    def __init__(self, status_code=200, payload=None):
        self.status_code = status_code
        self._payload = payload

    def json(self):
        return self._payload


def test_parse_and_build_srt_preserve_headers_and_timecodes():
    cues = translation.parse_srt(SRT)
    assert [cue["header"] for cue in cues] == [
        ["1", "00:00:01,000 --> 00:00:02,000"],
        ["2", "00:00:03,000 --> 00:00:04,500"],
    ]
    assert [cue["text"] for cue in cues] == ["Hello", "<i>World</i>"]
    rebuilt = translation.build_srt(cues, ["Hola", "<i>Mundo</i>"])
    assert rebuilt == (
        "1\n00:00:01,000 --> 00:00:02,000\nHola\n\n"
        "2\n00:00:03,000 --> 00:00:04,500\n<i>Mundo</i>\n"
    )


def test_parse_srt_rejects_non_srt_text():
    with pytest.raises(BridgeError) as exc:
        translation.parse_srt("just some text")
    assert (exc.value.status_code, exc.value.code) == (422, "invalid_srt")


def test_translate_srt_requires_deepl_key():
    with pytest.raises(BridgeError) as exc:
        translation.translate_srt(SRT, "es")
    assert (exc.value.status_code, exc.value.code) == (503, "translation_not_configured")


def test_translate_srt_preserves_timing_and_maps_target(monkeypatch):
    monkeypatch.setenv("DEEPL_API_KEY", "deepl-secret")
    calls = []

    def fake_post(url, json=None, headers=None, timeout=None):
        calls.append({"url": url, "json": json, "headers": headers, "timeout": timeout})
        return FakeDeepLResponse(
            200,
            {"translations": [{"text": f"ES:{text}"} for text in json["text"]]},
        )

    monkeypatch.setattr(translation.requests, "post", fake_post)
    result = translation.translate_srt(SRT, "pt", "en")
    assert result == (
        "1\n00:00:01,000 --> 00:00:02,000\nES:Hello\n\n"
        "2\n00:00:03,000 --> 00:00:04,500\nES:<i>World</i>\n"
    )
    assert len(calls) == 1
    assert calls[0]["url"] == "https://api-free.deepl.com/v2/translate"
    assert calls[0]["headers"]["Authorization"] == "DeepL-Auth-Key deepl-secret"
    assert calls[0]["json"]["target_lang"] == "PT-BR"
    assert calls[0]["json"]["source_lang"] == "EN"
    assert calls[0]["json"]["tag_handling"] == "html"
    assert calls[0]["timeout"] == 20.0


def test_translate_srt_batches_large_cue_lists(monkeypatch):
    monkeypatch.setenv("DEEPL_API_KEY", "deepl-secret")
    monkeypatch.setattr(translation, "_MAX_BATCH_ITEMS", 2)
    calls = []

    def fake_post(url, json=None, headers=None, timeout=None):
        calls.append(json["text"])
        return FakeDeepLResponse(
            200,
            {"translations": [{"text": f"T:{text}"} for text in json["text"]]},
        )

    monkeypatch.setattr(translation.requests, "post", fake_post)
    cues = []
    for index in range(1, 6):
        cues.append(
            f"{index}\n00:00:0{index},000 --> 00:00:0{index},500\nLine {index}"
        )
    result = translation.translate_srt("\n\n".join(cues) + "\n", "es")
    assert [len(batch) for batch in calls] == [2, 2, 1]
    assert "T:Line 5" in result
    assert "00:00:03,000 --> 00:00:03,500" in result


def test_translate_srt_maps_deepl_failures_without_leaking_body(monkeypatch):
    monkeypatch.setenv("DEEPL_API_KEY", "deepl-secret")
    monkeypatch.setattr(
        translation.requests,
        "post",
        lambda *args, **kwargs: FakeDeepLResponse(
            500, {"message": "https://secret.example?token=TOPSECRET"}
        ),
    )
    with pytest.raises(BridgeError) as exc:
        translation.translate_srt(SRT, "es")
    assert (exc.value.status_code, exc.value.code) == (502, "translation_failed")
    assert "TOPSECRET" not in str(exc.value)


def test_translate_srt_maps_transport_errors(monkeypatch):
    monkeypatch.setenv("DEEPL_API_KEY", "deepl-secret")

    def raise_transport(*args, **kwargs):
        raise requests.ConnectionError("https://secret.example?token=TOPSECRET")

    monkeypatch.setattr(translation.requests, "post", raise_transport)
    with pytest.raises(BridgeError) as exc:
        translation.translate_srt(SRT, "es")
    assert (exc.value.status_code, exc.value.code) == (502, "translation_failed")
    assert "TOPSECRET" not in str(exc.value)


def test_translate_srt_rejects_invalid_language_and_oversized_input(monkeypatch):
    monkeypatch.setenv("DEEPL_API_KEY", "deepl-secret")
    with pytest.raises(BridgeError) as exc:
        translation.translate_srt(SRT, "spanish!")
    assert (exc.value.status_code, exc.value.code) == (422, "invalid_target_language")

    monkeypatch.setenv("BRIDGE_MAX_SUBTITLE_BYTES", "10")
    with pytest.raises(BridgeError) as exc:
        translation.translate_srt(SRT, "es")
    assert (exc.value.status_code, exc.value.code) == (413, "subtitle_too_large")


def test_translate_srt_caches_result_and_skips_deepl_on_repeat(monkeypatch):
    monkeypatch.setenv("DEEPL_API_KEY", "deepl-secret")
    calls = []

    def fake_post(url, json=None, headers=None, timeout=None):
        calls.append(json)
        return FakeDeepLResponse(
            200,
            {"translations": [{"text": f"ES:{text}"} for text in json["text"]]},
        )

    monkeypatch.setattr(translation.requests, "post", fake_post)
    first = translation.translate_srt(SRT, "es", "en")
    second = translation.translate_srt(SRT, "es", "en")
    assert first == second
    assert len(calls) == 1

    progress = []
    cached = translation.translate_srt(
        SRT,
        "es",
        "en",
        on_progress=lambda percent, stage: progress.append((percent, stage)),
    )
    assert cached == first
    assert len(calls) == 1
    assert progress == [(100.0, "cached")]

    translation.translate_srt(SRT, "fr", "en")
    assert len(calls) == 2
    translation.translate_srt(SRT, "es", None)
    assert len(calls) == 3
    assert translation.translate_srt(SRT, "es", None) == translation.translate_srt(
        SRT, "es", None
    )
    assert len(calls) == 3


def test_translation_cache_entry_expires_with_ttl(monkeypatch):
    import os
    import time

    monkeypatch.setenv("DEEPL_API_KEY", "deepl-secret")
    monkeypatch.setenv("BRIDGE_CACHE_TTL_HOURS", "1")
    calls = []

    def fake_post(url, json=None, headers=None, timeout=None):
        calls.append(json)
        return FakeDeepLResponse(
            200,
            {"translations": [{"text": f"ES:{text}"} for text in json["text"]]},
        )

    monkeypatch.setattr(translation.requests, "post", fake_post)
    translation.translate_srt(SRT, "es", "en")
    assert len(calls) == 1

    settings = translation.get_settings()
    key = translation._translation_cache_key(
        SRT, translation._normalize_target_language("es"), "EN"
    )
    path = translation._translation_cache_path(settings, key)
    stale = time.time() - 4000
    os.utime(path, (stale, stale))
    translation.translate_srt(SRT, "es", "en")
    assert len(calls) == 2
