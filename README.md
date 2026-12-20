# Jacktook Subtitle Bridge

Self-hosted Docker service that implements the HTTP contract expected by
Jacktook's subtitle bridge client
(`lib/clients/subtitle/bridge.py` in the addon repository).

It probes media URLs for embedded subtitle tracks with `ffprobe`, extracts one
track to SRT with `ffmpeg`, caches the result by stable media hints
(`video_hash` / `filename` / `size`) and optionally translates SRT cues with
DeepL. ffmpeg and translation run here, not on the Android Kodi device. The
same container and port also serve a React status dashboard for running and
recent tasks, persisted in SQLite.

## Endpoints

| Method | Path | Purpose |
| --- | --- | --- |
| `GET` | `/` and `/dashboard` | React status dashboard (same container/port) |
| `GET` | `/api/status` | Dashboard JSON: service, active/recent jobs, counters, cache, extracted subtitles |
| `DELETE` | `/api/jobs` | Clear finished/failed task history and reset counters (token required when configured) |
| `GET` | `/api/settings` | Current effective settings (secrets masked, token required when configured) |
| `PUT` | `/api/settings` | Update runtime settings (token required when configured) |
| `DELETE` | `/api/settings` | Reset runtime overrides to environment defaults (token required) |
| `GET` | `/api/subtitles` | List cached extracted subtitles: file name, language, cues, size, age |
| `GET` | `/api/subtitles/{id}` | View one cached subtitle (JSON with SRT text) |
| `GET` | `/api/subtitles/{id}/download` | Download one cached subtitle as `.srt` |
| `DELETE` | `/api/subtitles/{id}` | Delete one cached subtitle (token required when configured) |
| `GET` | `/health` | Liveness and capability check (`ffmpeg`, `ffprobe`, `translation`) |
| `POST` | `/lookup` | Fast path: return a cached extracted subtitle for the media hints without running ffprobe/ffmpeg: `{"url", optional "video_hash", "filename", "size"}` → `{"cached": false}` or `{"cached": true, "subtitle", "language"}` |
| `POST` | `/probe` | List subtitle tracks: `{"url": "..."}` → `{"tracks": [...]}` |
| `POST` | `/extract` | Extract one track to SRT: `{"url", "track_index", "format": "srt", optional hints}` → `{"subtitle", "language"}` |
| `POST` | `/translate` | Translate SRT cues: `{"subtitle", "target_language", optional "source_language"}` → `{"subtitle"}` |

When `BRIDGE_TOKEN` is set, `/lookup`, `/probe`, `/extract`, `/translate`,
`/api/settings` (read/write/reset) and the destructive dashboard actions
(`DELETE /api/jobs`, `DELETE /api/subtitles/{id}`) require
`Authorization: Bearer <token>`. The read-only dashboard endpoints (`/`,
`/dashboard`, `/api/status`, `GET /api/subtitles*`, `/health`) do not require
the token. Error responses are
JSON `{"error": "<code>"}` only; request bodies, media URLs and tokens are
never logged or echoed.

The full addon-side contract lives in the addon repository at
`lib/clients/subtitle/subtitle-bridge.md`.

## Status dashboard

Open `http://<docker-host-lan-ip>:8765/` in a browser. The page is part of the
same FastAPI service and the same container/port (no extra container or port):

- FastAPI serves the built React + Vite single-page app from `web/dist` and the
  JSON endpoint `GET /api/status`.
- The frontend polls `/api/status` every 2 seconds and shows service health
  (ffprobe, ffmpeg, DeepL, token), running `probe`/`extract`/`translate` tasks
  with their file name, stage and live progress bar (`ffmpeg` progress against
  the probed duration), recent completed/failed tasks, per-operation counters,
  subtitle cache statistics and the list of extracted subtitles.
- The **Extracted subtitles** panel lists cached SRT files (file name,
  language, cues, size, age) and offers **View** (in-page SRT viewer),
  **Download** (`.srt` attachment) and **Delete** (removes the entry from the
  cache after confirmation) actions backed by `/api/subtitles`.
- **Recent tasks** is paginated (5 per page by default; selector 5/10/25/50,
  Previous/Next buttons and page indicator) and includes a **Clear history**
  button that deletes completed/failed tasks and resets counters after
  confirmation. Destructive actions use the bridge token stored from the
  Settings window when `BRIDGE_TOKEN` is configured.
- The **Settings** button opens a settings window backed by `/api/settings`.
  It edits the translation provider (`DeepL` or `Disabled`), DeepL API URL and
  write-only API key (with an option to remove the stored key), timeouts
  (`probe`, `extract`, `translate`), `allow private URLs`, cache TTL, max
  subtitle size, job history limit and log level. Changes apply immediately and
  are persisted as overrides in `/data/settings.json` inside the volume; **Reset
  to defaults** clears them and falls back to the `.env`/environment values.
  When `BRIDGE_TOKEN` is set, the window asks for the token (stored only in
  the browser's local storage) before reading or saving settings.
- Task history and counters are persisted in SQLite at `/data/bridge.db`
  inside the `bridge-cache` volume, limited to the last `BRIDGE_JOB_HISTORY_LIMIT`
  tasks. Jobs left running after a restart are marked `failed` (`interrupted`).
- `/`, `/dashboard`, `/api/status`, `/api/subtitles*` and `/health` are
  read-only and do not require the bearer token. They never record or display
  media URLs, video hashes or tokens; they do show the media file basename, job
  metadata (operation, stage, progress, timings, error codes), cache counts and
  the extracted subtitle text for viewing/download.

## Quick start

```bash
# Create a local .env file with your token (and optionally DEEPL_API_KEY):
#   BRIDGE_TOKEN=$(openssl rand -hex 32)
#   DEEPL_API_KEY=
docker compose up -d --build
docker compose ps
curl http://127.0.0.1:8765/health
```

Then configure Jacktook → Settings → Subtitles → **Subtitle Bridge**:

- Enable subtitle bridge: on
- Subtitle bridge URL: `http://<docker-host-lan-ip>:8765`
- Subtitle bridge token: same value as `BRIDGE_TOKEN`
- Timeout: 30 (seconds; keep it above the service timeouts in `.env`)
- Subtitle translation source: `Auto (bridge first, DeepL fallback)` (or
  `Subtitle bridge only` / `Local DeepL only`)

## Translation

`POST /translate` translates only the cue text and preserves indices,
timecodes, blank-line structure and HTML-like tags (`<i>`, etc.).

- Configure `DEEPL_API_KEY` (and `DEEPL_API_URL` for DeepL Pro or a compatible
  proxy).
- The addon sends ISO 639-1 codes; `en` maps to `EN-US`, `pt` to `PT-BR` and
  `zh` to `ZH-HANS` for DeepL.
- Without a key `/translate` returns `503 {"error": "translation_not_configured"}`;
  the addon's `auto` mode then falls back to its local DeepL settings.
- Translations are cached in `/data/cache/translations` keyed by target/source
  language and the SRT content hash, using the cache TTL; repeated requests for
  the same subtitle return the cached SRT without calling DeepL again.

## Configuration

| Variable | Default | Description |
| --- | --- | --- |
| `BRIDGE_TOKEN` | empty | Bearer token required when non-empty |
| `BRIDGE_PORT` | `8765` | Host port published by Docker Compose |
| `DEEPL_API_KEY` | empty | Enables `/translate` (base default; overridable in the Settings window) |
| `BRIDGE_TRANSLATION_PROVIDER` | `deepl` | `deepl` or `disabled` (base default; overridable in the Settings window) |
| `BRIDGE_SETTINGS_PATH` | `<db dir>/settings.json` | Path of the runtime settings overrides file |
| `DEEPL_API_URL` | `https://api-free.deepl.com/v2/translate` | DeepL endpoint |
| `BRIDGE_ALLOW_PRIVATE_URLS` | `true` | Allow private/loopback media URLs (needed for a co-located TorrServer); set `false` to reject them |
| `BRIDGE_PROBE_TIMEOUT` | `10` | ffprobe timeout (seconds) |
| `BRIDGE_EXTRACT_TIMEOUT` | `180` | ffmpeg extraction timeout (seconds). Extracting an embedded subtitle demuxes the whole container, so remote debrid links can take minutes |
| `BRIDGE_TRANSLATE_TIMEOUT` | `20` | DeepL request timeout (seconds) |
| `BRIDGE_MAX_SUBTITLE_BYTES` | `10485760` | Maximum SRT size (UTF-8 bytes) |
| `BRIDGE_MAX_REQUEST_BYTES` | `12582912` | Maximum HTTP request body |
| `BRIDGE_CACHE_DIR` | `/data/cache` | Cache directory inside the container |
| `BRIDGE_CACHE_TTL_HOURS` | `168` | Extracted subtitle cache TTL |
| `BRIDGE_DB_PATH` | `/data/bridge.db` | SQLite database path for task history and counters |
| `BRIDGE_JOB_HISTORY_LIMIT` | `100` | Maximum recent tasks retained in SQLite |
| `BRIDGE_LOG_LEVEL` | `INFO` | Log level |
| `BRIDGE_FFMPEG_BIN` / `BRIDGE_FFPROBE_BIN` | `ffmpeg` / `ffprobe` | Binary names or paths |

The extracted subtitle cache (`cache/subtitles` plus its media index in
`cache/subtitles-index`), the translation cache (`cache/translations`), the
SQLite task history (`bridge.db`) and the runtime settings overrides
(`settings.json`) live in the named Docker volume `bridge-cache` (mounted at
`/data`). Delete the volume to clear the caches, job history and settings
overrides. `POST /lookup` uses the media index to return a cached extracted
subtitle (keyed by `video_hash`/`filename`/`size`, falling back to the URL)
without running `ffprobe` or `ffmpeg`; entries cached before the index existed
are indexed on their next `/extract` cache hit. `settings.json` stores the DeepL API key in
plain text when configured from the UI, so keep the volume private; the
`/api/settings` response only reports whether a key is configured.

## Security and network notes

- Intended for a trusted LAN. Put it behind a TLS reverse proxy (or restrict
  it to your LAN firewall) if the network is untrusted; plain HTTP exposes the
  bearer token and signed media URLs to observers on the path.
- `/`, `/dashboard`, `/api/status`, `/api/subtitles*` and `/health` are
  unauthenticated read-only views. They never expose media URLs or tokens, but
  they do disclose the processed file basenames, operation activity and the
  extracted subtitle text. Keep the port on the LAN (or put the service behind
  an authenticating TLS reverse proxy) if that content is sensitive.
- `/api/settings` mutations require the bearer token whenever `BRIDGE_TOKEN`
  is configured; keep that token secret. UI-entered settings overrides
  (including the DeepL API key) are stored in `/data/settings.json` in plain
  text.
- Link-local and cloud metadata addresses are always rejected. Prefer
  `BRIDGE_ALLOW_PRIVATE_URLS=false` unless you stream from a LAN TorrServer.
- Media URLs are usually IP-bound by debrid providers. Run the service on the
  same public IP as Kodi; co-locating it with TorrServer makes torrent
  extraction fast and avoids remote container reads.
- The container runs as an unprivileged user and uses `no-new-privileges`.
- Service timeouts should stay below the addon timeout so the addon gets a clean
  error response and falls back to the embedded track. Because `ffprobe` reads
  container metadata quickly but `ffmpeg` must demux the entire file to collect
  every subtitle packet, allow for slow debrid links: keep
  `BRIDGE_EXTRACT_TIMEOUT` (default 180 s) below the addon's subtitle bridge
  timeout (set it to 200-240 s; the addon slider allows up to 300 s).

## Development and tests

Tests run inside the `test` build stage (includes ffmpeg/ffprobe for the
end-to-end extraction test and the built React dashboard):

```bash
docker build --target test -t jacktook-subtitle-bridge:test .
docker run --rm jacktook-subtitle-bridge:test
```

Frontend sources live in `web/` (React + Vite). Docker builds `web/dist` and
copies it into the image; for local frontend work run `cd web && npm ci && npm
run build` (or `npm run dev` for the Vite dev server) before running tests
outside Docker.

Local unit tests without Docker require Python 3.12, `ffmpeg`/`ffprobe` for
the integration test (it is skipped when absent), and a built `web/dist`:

```bash
python3 -m venv .venv
. .venv/bin/activate
pip install -r requirements-dev.txt
cd web && npm ci && npm run build && cd ..
pytest -q
```

## Troubleshooting

- `docker compose logs -f subtitle-bridge` shows only paths, status codes and
  error classes; media URLs and tokens are deliberately not logged.
- Open `http://127.0.0.1:8765/` (or `/dashboard`) for the task status page;
  `GET /api/status` returns the same data as JSON.
- `curl http://127.0.0.1:8765/health` reports whether `ffmpeg`/`ffprobe` are
  available and whether translation is configured.
- `401`/`403`: token missing or different from `BRIDGE_TOKEN`.
- `404`/`422`: media has no usable text subtitle track, or the requested track
  index is invalid.
- `504`: ffprobe/ffmpeg exceeded its timeout. Probing only reads container
  metadata, but extraction demuxes the whole file, so on slow debrid links a
  1-4 GB movie can take minutes. Increase `BRIDGE_EXTRACT_TIMEOUT` and the
  addon's subtitle bridge timeout together (for example 180 s and 240 s), or
  move the service closer to the media (for example same host as TorrServer).
