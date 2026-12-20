from __future__ import annotations

import functools
import http.server
import shutil
import socketserver
import subprocess
import threading

import pytest

from app import media
from app.errors import BridgeError


def _have_ffmpeg() -> bool:
    return bool(shutil.which("ffmpeg") and shutil.which("ffprobe"))


pytestmark = pytest.mark.skipif(
    not _have_ffmpeg(), reason="ffmpeg/ffprobe not available"
)


@pytest.fixture
def media_url(tmp_path, monkeypatch):
    monkeypatch.setenv("BRIDGE_CACHE_DIR", str(tmp_path / "cache"))
    monkeypatch.setenv("BRIDGE_ALLOW_PRIVATE_URLS", "true")
    subtitle = tmp_path / "source.srt"
    subtitle.write_text(
        "1\n00:00:00,000 --> 00:00:00,800\nHello embedded world\n",
        encoding="utf-8",
    )
    video = tmp_path / "movie.mkv"
    result = subprocess.run(
        [
            "ffmpeg",
            "-y",
            "-v",
            "error",
            "-f",
            "lavfi",
            "-i",
            "color=c=black:s=64x64:d=1",
            "-i",
            str(subtitle),
            "-c:v",
            "mpeg4",
            "-c:s",
            "srt",
            "-metadata:s:s:0",
            "language=eng",
            "-shortest",
            str(video),
        ],
        capture_output=True,
        timeout=30,
    )
    assert result.returncode == 0, result.stderr.decode(errors="replace")

    handler = functools.partial(
        http.server.SimpleHTTPRequestHandler,
        directory=str(tmp_path),
    )

    class QuietServer(socketserver.ThreadingTCPServer):
        allow_reuse_address = True

        def handle_error(self, request, client_address):
            return

    class QuietHandler(http.server.SimpleHTTPRequestHandler):
        def log_message(self, format, *args):
            return

    quiet_handler = functools.partial(QuietHandler, directory=str(tmp_path))
    server = QuietServer(("127.0.0.1", 0), quiet_handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    port = server.server_address[1]
    try:
        yield f"http://127.0.0.1:{port}/movie.mkv"
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def test_probe_and_extract_embedded_subtitle_end_to_end(media_url):
    tracks = media.probe_media(media_url)
    assert any(
        track["language"] == "eng" and track["text"] and track["codec"] == "subrip"
        for track in tracks
    )
    result = media.extract_subtitle(
        media_url,
        0,
        video_hash="integration-hash",
        filename="movie.mkv",
        size=123,
    )
    assert result["language"] == "eng"
    assert "Hello embedded world" in result["subtitle"]
    assert "-->" in result["subtitle"]


def test_extract_rejects_track_without_subtitles(media_url, monkeypatch, tmp_path):
    with pytest.raises(BridgeError) as exc:
        media.extract_subtitle(media_url, 9, video_hash="missing-track")
    assert exc.value.status_code in (404, 422)
