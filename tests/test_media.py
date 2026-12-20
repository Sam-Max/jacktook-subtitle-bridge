from __future__ import annotations

import json
import os
import sys
import time

import pytest

from app import media
from app.errors import BridgeError

PROBE_SAMPLE = json.dumps(
    {
        "streams": [
            {"index": 0, "codec_type": "video", "codec_name": "h264"},
            {
                "index": 1,
                "codec_type": "subtitle",
                "codec_name": "subrip",
                "tags": {"language": "eng", "title": "English"},
            },
            {
                "index": 2,
                "codec_type": "subtitle",
                "codec_name": "hdmv_pgs_subtitle",
                "tags": {"language": "spa"},
            },
        ]
    }
)


@pytest.fixture(autouse=True)
def clean_environment(monkeypatch):
    for key in (
        "BRIDGE_TOKEN",
        "BRIDGE_PROBE_TIMEOUT",
        "BRIDGE_EXTRACT_TIMEOUT",
        "BRIDGE_MAX_SUBTITLE_BYTES",
        "BRIDGE_CACHE_DIR",
        "BRIDGE_CACHE_TTL_HOURS",
        "BRIDGE_ALLOW_PRIVATE_URLS",
        "BRIDGE_FFMPEG_BIN",
        "BRIDGE_FFPROBE_BIN",
    ):
        monkeypatch.delenv(key, raising=False)


def test_parse_probe_payload_flags_text_and_bitmap_tracks():
    tracks = media.parse_probe_payload(PROBE_SAMPLE)
    assert tracks == [
        {
            "index": 0,
            "language": "eng",
            "codec": "subrip",
            "text": True,
            "title": "English",
        },
        {
            "index": 1,
            "language": "spa",
            "codec": "hdmv_pgs_subtitle",
            "text": False,
        },
    ]


def test_parse_probe_payload_uses_und_language_and_rejects_bad_json():
    payload = json.dumps(
        {
            "streams": [
                {"codec_type": "subtitle", "codec_name": "ass"},
            ]
        }
    )
    tracks = media.parse_probe_payload(payload)
    assert tracks[0]["language"] == "und"
    assert tracks[0]["text"] is True

    with pytest.raises(BridgeError) as exc:
        media.parse_probe_payload("not json")
    assert exc.value.status_code == 502
    assert exc.value.code == "media_probe_failed"


@pytest.mark.parametrize(
    "url",
    [
        "",
        "ftp://example.com/v.mkv",
        "file:///tmp/v.mkv",
        "https://169.254.169.254/latest/meta-data",
        "http://metadata.google.internal/computeMetadata/v1",
        "http://[::1]:9999/v.mkv",
    ],
)
def test_validate_media_url_rejects_invalid_or_link_local(url):
    allow_private = url != "http://[::1]:9999/v.mkv"
    with pytest.raises(BridgeError) as exc:
        media.validate_media_url(url, allow_private=allow_private)
    assert exc.value.status_code == 422
    assert exc.value.code == "invalid_url"


def test_validate_media_url_private_policy():
    assert (
        media.validate_media_url("http://192.168.1.20:8080/v.mkv", allow_private=True)
        == "http://192.168.1.20:8080/v.mkv"
    )
    with pytest.raises(BridgeError):
        media.validate_media_url("http://192.168.1.20:8080/v.mkv", allow_private=False)
    with pytest.raises(BridgeError):
        media.validate_media_url("http://localhost:8765/v.mkv", allow_private=False)
    assert (
        media.validate_media_url("https://example.com/v.mkv", allow_private=False)
        == "https://example.com/v.mkv"
    )


def test_probe_media_parses_ffprobe_output(monkeypatch):
    captured = {}

    def fake_run(command, timeout, max_bytes, failure_code):
        captured["command"] = command
        captured["timeout"] = timeout
        captured["max_bytes"] = max_bytes
        return PROBE_SAMPLE.encode()

    monkeypatch.setattr(media, "_run_capture", fake_run)
    tracks = media.probe_media("https://example.com/v.mkv")
    assert len(tracks) == 2
    assert captured["command"][:4] == ["ffprobe", "-v", "error", "-print_format"]
    assert captured["command"][-2:] == ["-i", "https://example.com/v.mkv"]
    assert captured["timeout"] == 10.0
    assert captured["max_bytes"] == media.PROBE_STDOUT_LIMIT


def test_probe_media_errors_map_to_status_codes(monkeypatch):
    def no_tracks(_command, timeout, max_bytes, failure_code):
        return json.dumps({"streams": []}).encode()

    monkeypatch.setattr(media, "_run_capture", no_tracks)
    with pytest.raises(BridgeError) as exc:
        media.probe_media("https://example.com/v.mkv")
    assert (exc.value.status_code, exc.value.code) == (404, "no_subtitle_tracks")

    def bitmap_only(_command, timeout, max_bytes, failure_code):
        return json.dumps(
            {
                "streams": [
                    {"codec_type": "subtitle", "codec_name": "dvd_subtitle"}
                ]
            }
        ).encode()

    monkeypatch.setattr(media, "_run_capture", bitmap_only)
    with pytest.raises(BridgeError) as exc:
        media.probe_media("https://example.com/v.mkv")
    assert (exc.value.status_code, exc.value.code) == (422, "no_usable_subtitle_track")

    def timed_out(_command, timeout, max_bytes, failure_code):
        raise media.MediaTimeout()

    monkeypatch.setattr(media, "_run_capture", timed_out)
    with pytest.raises(BridgeError) as exc:
        media.probe_media("https://example.com/v.mkv")
    assert (exc.value.status_code, exc.value.code) == (504, "media_probe_timeout")


def test_cache_key_uses_stable_hints_and_hashes_url():
    first = media._cache_key(
        "https://debrid.example/v.mkv?token=old",
        0,
        "hash-1",
        "Movie.mkv",
        123,
    )
    second = media._cache_key(
        "https://debrid.example/v.mkv?token=new",
        0,
        "hash-1",
        "Movie.mkv",
        123,
    )
    assert first == second
    assert "old" not in first and "debrid" not in first
    assert first != media._cache_key(
        "https://debrid.example/v.mkv?token=new", 1, "hash-1", "Movie.mkv", 123
    )
    url_key = media._cache_key("https://debrid.example/v.mkv?token=SECRET", 0, None, None, None)
    assert "SECRET" not in url_key


def _configure_extract_env(monkeypatch, tmp_path):
    monkeypatch.setenv("BRIDGE_CACHE_DIR", str(tmp_path / "cache"))


def test_extract_subtitle_runs_ffmpeg_and_hits_cache(monkeypatch, tmp_path):
    _configure_extract_env(monkeypatch, tmp_path)
    commands = []

    progress = []

    def fake_probe(url, settings):
        return (
            [{"index": 0, "language": "eng", "codec": "subrip", "text": True}],
            100.0,
        )

    def fake_run(command, timeout, max_bytes, failure_code, duration=None, on_progress=None):
        commands.append(command)
        assert duration == 100.0
        if on_progress is not None:
            on_progress(50.0)
        return b"1\r\n00:00:01,000 --> 00:00:02,000\r\nHello\r\n"

    monkeypatch.setattr(media, "_probe_media_info", fake_probe)
    monkeypatch.setattr(media, "_run_ffmpeg_capture", fake_run)

    result = media.extract_subtitle(
        "https://debrid.example/v.mkv?token=1",
        0,
        video_hash="hash-1",
        filename="Movie.mkv",
        size=42,
        on_progress=lambda percent, stage: progress.append((percent, stage)),
    )
    assert result == {
        "subtitle": "1\n00:00:01,000 --> 00:00:02,000\nHello\n",
        "language": "eng",
    }
    assert commands[0][:4] == ["ffmpeg", "-nostdin", "-v", "error"]
    assert "-progress" in commands[0]
    assert "-map" in commands[0]
    assert commands[0][commands[0].index("-map") + 1] == "0:s:0"
    assert commands[0][-1] == "pipe:1"
    assert (0.0, "checking-cache") in progress
    assert (5.0, "probing") in progress
    assert (10.0, "extracting") in progress
    assert (52.5, "extracting") in progress
    assert progress[-1] == (100.0, "done")

    cached_progress = []
    again = media.extract_subtitle(
        "https://debrid.example/v.mkv?token=changed",
        0,
        video_hash="hash-1",
        filename="Movie.mkv",
        size=42,
        on_progress=lambda percent, stage: cached_progress.append((percent, stage)),
    )
    assert again == result
    assert len(commands) == 1
    assert cached_progress[-1] == (100.0, "done")


def test_extract_subtitle_validates_track_and_output(monkeypatch, tmp_path):
    _configure_extract_env(monkeypatch, tmp_path)
    monkeypatch.setattr(
        media,
        "_probe_media_info",
        lambda url, settings: (
            [{"index": 0, "language": "eng", "codec": "subrip", "text": True}],
            None,
        ),
    )

    with pytest.raises(BridgeError) as exc:
        media.extract_subtitle("https://example.com/v.mkv", 4)
    assert (exc.value.status_code, exc.value.code) == (404, "no_such_track")

    with pytest.raises(BridgeError) as exc:
        media.extract_subtitle("https://example.com/v.mkv", True)
    assert (exc.value.status_code, exc.value.code) == (422, "invalid_track_index")

    monkeypatch.setattr(
        media,
        "_run_ffmpeg_capture",
        lambda *args, **kwargs: b"not a subtitle",
    )
    with pytest.raises(BridgeError) as exc:
        media.extract_subtitle("https://example.com/v.mkv", 0)
    assert (exc.value.status_code, exc.value.code) == (422, "subtitle_extract_empty")


def test_cache_stats_counts_only_live_entries(monkeypatch, tmp_path):
    monkeypatch.setenv("BRIDGE_CACHE_DIR", str(tmp_path / "cache"))
    monkeypatch.setenv("BRIDGE_CACHE_TTL_HOURS", "1")
    settings = media.get_settings()
    media._write_cache(settings, "live", {"subtitle": "x" * 100, "language": "eng"})
    media._write_cache(settings, "expired", {"subtitle": "old", "language": "eng"})
    base, _ = media._cache_paths(settings, "expired")
    expired_path = os.path.join(base, "expired.json")
    stale_time = time.time() - 7200
    os.utime(expired_path, (stale_time, stale_time))

    stats = media.cache_stats()
    assert stats["entries"] == 1
    assert stats["bytes"] > 100
    assert stats["ttl_hours"] == 1.0
    assert stats["newest_age_seconds"] is not None


@pytest.mark.parametrize(
    "raised,expected",
    [
        (media.MediaTimeout(), (504, "subtitle_extract_timeout")),
        (media.MediaTooLarge(), (422, "subtitle_too_large")),
    ],
)
def test_extract_subtitle_maps_run_capture_failures(monkeypatch, tmp_path, raised, expected):
    _configure_extract_env(monkeypatch, tmp_path)
    monkeypatch.setattr(
        media,
        "_probe_media_info",
        lambda url, settings: (
            [{"index": 0, "language": "eng", "codec": "subrip", "text": True}],
            None,
        ),
    )

    def fail(*args, **kwargs):
        raise raised

    monkeypatch.setattr(media, "_run_ffmpeg_capture", fail)
    with pytest.raises(BridgeError) as exc:
        media.extract_subtitle("https://example.com/v.mkv", 0)
    assert (exc.value.status_code, exc.value.code) == expected


def test_run_capture_success_timeout_limit_and_failure():
    stdout = media._run_capture(
        [sys.executable, "-c", "print('ok')"],
        5,
        1000,
        "cmd_failed",
    )
    assert stdout.strip() == b"ok"

    with pytest.raises(media.MediaTimeout):
        media._run_capture(
            [sys.executable, "-c", "import time; time.sleep(5)"],
            0.2,
            1000,
            "cmd_failed",
        )

    with pytest.raises(media.MediaTooLarge):
        media._run_capture(
            [sys.executable, "-c", "print('x' * 10000)"],
            5,
            100,
            "cmd_failed",
        )

    with pytest.raises(BridgeError) as exc:
        media._run_capture(
            [sys.executable, "-c", "import sys; sys.exit(3)"],
            5,
            1000,
            "cmd_failed",
        )
    assert (exc.value.status_code, exc.value.code) == (502, "cmd_failed")


def test_parse_duration_reads_format_duration():
    assert media.parse_duration('{"format": {"duration": "123.45"}}') == 123.45
    assert media.parse_duration('{"format": {"duration": "N/A"}}') is None
    assert media.parse_duration('{"format": {"duration": "-1"}}') is None
    assert media.parse_duration("not json") is None


def test_parse_out_time_us_handles_microsecond_keys():
    assert media._parse_out_time_us("out_time_us=1500000") == 1.5
    assert media._parse_out_time_us("out_time_ms=2500000") == 2.5
    assert media._parse_out_time_us("out_time_us=N/A") is None
    assert media._parse_out_time_us("progress=continue") is None


def test_run_ffmpeg_capture_reports_progress_and_returns_stdout():
    script = (
        "import sys, time\n"
        "sys.stdout.write('SRT-BODY'); sys.stdout.flush()\n"
        "for i in (1, 2, 3):\n"
        "    sys.stderr.write('out_time_us=%d\\nprogress=continue\\n' % (i * 250000)); sys.stderr.flush()\n"
        "    time.sleep(0.01)\n"
        "sys.stderr.write('progress=end\\n'); sys.stderr.flush()\n"
    )
    seen = []
    raw = media._run_ffmpeg_capture(
        [sys.executable, "-c", script],
        5,
        1000,
        "ffmpeg_failed",
        duration=1.0,
        on_progress=seen.append,
    )
    assert raw == b"SRT-BODY"
    assert seen == [25.0, 50.0, 75.0]


def test_list_and_get_cached_subtitles(monkeypatch, tmp_path):
    monkeypatch.setenv("BRIDGE_CACHE_DIR", str(tmp_path / "cache"))
    monkeypatch.setenv("BRIDGE_CACHE_TTL_HOURS", "1")
    settings = media.get_settings()
    first_id = "1" * 64
    second_id = "2" * 64
    media._write_cache(
        settings,
        first_id,
        {
            "subtitle": "1\n00:00:00,000 --> 00:00:01,000\nOne\n",
            "language": "eng",
            "track_index": 0,
            "filename": "Movie.mkv",
        },
    )
    media._write_cache(
        settings,
        second_id,
        {"subtitle": "1\n00:00:00,000 --> 00:00:01,000\nTwo\n", "language": "spa"},
    )
    expired_id = "3" * 64
    media._write_cache(
        settings,
        expired_id,
        {"subtitle": "old", "language": "eng"},
    )
    base, expired_path = media._cache_paths(settings, expired_id)
    stale_time = time.time() - 7200
    os.utime(expired_path, (stale_time, stale_time))
    # Non-cache files are ignored.
    with open(os.path.join(base, "notes.json"), "w", encoding="utf-8") as handle:
        handle.write("{}")

    listing = media.list_cached_subtitles()
    by_id = {item["id"]: item for item in listing}
    assert set(by_id) == {first_id, second_id}
    assert by_id[first_id]["filename"] == "Movie.mkv"
    assert by_id[first_id]["language"] == "eng"
    assert by_id[first_id]["cues"] == 1
    assert by_id[second_id]["filename"] == f"subtitle-{second_id[:8]}.srt"

    entry = media.get_cached_subtitle(first_id)
    assert entry is not None
    assert entry["filename"] == "Movie.mkv"
    assert entry["subtitle"].startswith("1\n00:00:00,000")
    assert entry["track_index"] == 0
    assert media.get_cached_subtitle(expired_id) is None
    assert media.get_cached_subtitle("../../etc/passwd") is None
    assert media.get_cached_subtitle("f" * 64) is None


def test_extract_stores_display_filename_in_cache(monkeypatch, tmp_path):
    _configure_extract_env(monkeypatch, tmp_path)
    monkeypatch.setattr(
        media,
        "_probe_media_info",
        lambda url, settings: (
            [{"index": 0, "language": "eng", "codec": "subrip", "text": True}],
            10.0,
        ),
    )
    monkeypatch.setattr(
        media,
        "_run_ffmpeg_capture",
        lambda *args, **kwargs: b"1\n00:00:00,000 --> 00:00:01,000\nHi\n",
    )
    result = media.extract_subtitle(
        "https://secret.example/signed/video.mkv?token=TOPSECRET99",
        0,
        filename="/downloads/Movie.2024.mkv",
        video_hash="hash-x",
    )
    assert result == {
        "subtitle": "1\n00:00:00,000 --> 00:00:01,000\nHi\n",
        "language": "eng",
    }
    listing = media.list_cached_subtitles()
    assert len(listing) == 1
    assert listing[0]["filename"] == "Movie.2024.srt"
    assert "TOPSECRET99" not in str(listing)


def test_safe_display_name_strips_directories_and_control_chars():
    assert media._safe_display_name("/a/b/Movie.mkv", None) == "Movie.mkv"
    assert media._safe_display_name(None, "https://x.example/p/Movie%202024.mkv?token=S") == "Movie 2024.mkv"
    assert media._safe_display_name("bad\x00name.mkv", None) == "badname.mkv"
    assert media._safe_display_name("", "https://x.example/") is None


def test_subtitle_filename_keeps_movie_or_episode_name():
    assert media.subtitle_filename("Movie.mkv") == "Movie.srt"
    assert (
        media.subtitle_filename(
            "Show.S01E01.1080p.WEB-DL.mkv",
            "https://x/v.mkv?token=S",
            title="Show",
            season=1,
            episode=1,
        )
        == "Show.S01E01.1080p.WEB-DL.srt"
    )
    assert (
        media.subtitle_filename(
            "Movie.mkv", None, title="A Movie", season=None, episode=None
        )
        == "Movie.srt"
    )
    assert (
        media.subtitle_filename(
            None, "https://x/movie.mkv?token=S", title="A Movie"
        )
        == "A Movie.srt"
    )
    assert (
        media.subtitle_filename(None, None, title="Series", season=2, episode=3)
        == "Series S02E03.srt"
    )
    assert (
        media.subtitle_filename(
            "Movie.mkv", None, title="Series", season=2, episode=3
        )
        == "Series S02E03.srt"
    )
    assert media.subtitle_filename(None, "https://secret.example/") is None
    assert (
        media.subtitle_filename(
            "0123456789abcdef0123456789abcdef.mkv",
            None,
            title="Some Movie",
        )
        == "Some Movie.srt"
    )


def test_cache_hit_refreshes_missing_subtitle_filename(monkeypatch, tmp_path):
    monkeypatch.setenv("BRIDGE_CACHE_DIR", str(tmp_path / "cache"))
    settings = media.get_settings()
    key = media._cache_key(
        "https://debrid.example/v.mkv?token=old", 0, "hash-9", "Show.S01E02.mkv", 5
    )
    media._write_cache(
        settings,
        key,
        {"subtitle": "1\n00:00:00,000 --> 00:00:01,000\nHi\n", "language": "eng"},
    )
    assert media.list_cached_subtitles()[0]["filename"] == f"subtitle-{key[:8]}.srt"

    result = media.extract_subtitle(
        "https://debrid.example/v.mkv?token=new",
        0,
        video_hash="hash-9",
        filename="Show.S01E02.mkv",
        size=5,
        title="Show",
        season=1,
        episode=2,
    )
    assert result["language"] == "eng"
    assert media.list_cached_subtitles()[0]["filename"] == "Show.S01E02.srt"


def test_lookup_cached_subtitle_uses_media_index(monkeypatch, tmp_path):
    monkeypatch.setenv("BRIDGE_CACHE_DIR", str(tmp_path / "cache"))
    monkeypatch.setattr(
        media,
        "_probe_media_info",
        lambda url, settings: (
            [{"index": 0, "language": "eng", "codec": "subrip", "text": True}],
            10.0,
        ),
    )
    monkeypatch.setattr(
        media,
        "_run_ffmpeg_capture",
        lambda *args, **kwargs: b"1\n00:00:00,000 --> 00:00:01,000\nHi\n",
    )
    url = "https://debrid.example/v.mkv?token=old"
    result = media.extract_subtitle(
        url,
        0,
        video_hash="hash-lookup",
        filename="Movie.mkv",
        size=42,
    )
    assert result["language"] == "eng"
    looked_up = media.lookup_cached_subtitle(
        "https://debrid.example/v.mkv?token=new",
        video_hash="hash-lookup",
        filename="Movie.mkv",
        size=42,
    )
    assert looked_up is not None
    assert looked_up["subtitle"] == result["subtitle"]
    assert looked_up["language"] == "eng"

    assert (
        media.lookup_cached_subtitle(url, video_hash="other-hash", filename="Movie.mkv", size=42)
        is None
    )

    assert media.delete_cached_subtitle(looked_up["cache_id"]) is True
    assert (
        media.lookup_cached_subtitle(
            url, video_hash="hash-lookup", filename="Movie.mkv", size=42
        )
        is None
    )


def test_lookup_cached_subtitle_falls_back_to_url_identity_and_skips_expired(
    monkeypatch, tmp_path
):
    monkeypatch.setenv("BRIDGE_CACHE_DIR", str(tmp_path / "cache"))
    monkeypatch.setenv("BRIDGE_CACHE_TTL_HOURS", "1")
    settings = media.get_settings()
    url = "https://debrid.example/url-only/v.mkv?token=abc"
    media_key = media._media_identity_hash(url, None, None, None)
    cache_id = "e" * 64
    media._write_cache(
        settings,
        cache_id,
        {
            "subtitle": "1\n00:00:00,000 --> 00:00:01,000\nURL\n",
            "language": "eng",
            "media_key": media_key,
        },
    )
    media._update_index(settings, media_key, cache_id, 0, "eng")
    found = media.lookup_cached_subtitle(url)
    assert found is not None and found["language"] == "eng"

    base, path = media._cache_paths(settings, cache_id)
    os.utime(path, (time.time() - 7200, time.time() - 7200))
    assert media.lookup_cached_subtitle(url) is None
