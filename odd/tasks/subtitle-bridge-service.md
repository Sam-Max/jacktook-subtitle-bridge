# Feature: External subtitle bridge Docker service

Self-hosted HTTP service that probes media URLs for embedded subtitle tracks,
extracts them to SRT with ffprobe/ffmpeg, caches results by stable hints and
translates SRT text (DeepL). It implements the contract consumed by the
Jacktook addon client (`lib/clients/subtitle/bridge.py`).

## Specs

- S1: "correr un servicio externo en docker que se encargue de extrer la pista, y cuando la tenga se la envia a jacktook, y luego da la opcion de traducirla".
- S2: "Repo o servicio aparte" — service lives outside the addon repository, at `/srv/projects/dev/jacktook-work/jacktook-subtitle-bridge`.
- S3: Contract endpoints `/probe`, `/extract`, `/translate`, optional bearer token, JSON bodies, no signed media URL or token logging.
- S4: Service keeps ffmpeg/ffprobe and translation off the Android Kodi device; cache extracted subtitles by `video_hash`/`filename`/`size`.

## Tasks

- [x] T1 — Scaffold FastAPI service (config, auth, request size limit, error handling, health) + tests.
- [x] T2 — Implement probe/extract with ffprobe/ffmpeg and file cache + tests.
- [x] T3 — Implement DeepL SRT translation with cue-preserving logic + tests.
- [x] T4 — Dockerfile, docker-compose, README and build/run verification.
- [x] T5 — Add status dashboard in the same container/port: FastAPI `/api/status`, SQLite job history/counters in `/data/bridge.db`, React + Vite SPA served at `/` (polling every 2 s), tests and README.
- [x] T6 — Show file name, stage and live ffmpeg progress per task (SQLite migration for `progress`/`stage` columns; `-progress pipe:2` parsing; UI progress bars) and add extracted-subtitle library: `/api/subtitles` list, `/api/subtitles/{id}` viewer, `/api/subtitles/{id}/download` SRT download, cached display filename metadata and UI panel with viewer modal.

## Log

- L1 (user): "primero vamos a crear el docker"
- L2 (user location choice): "Directorio hermano del repo" — `/srv/projects/dev/jacktook-work/jacktook-subtitle-bridge`.
- L3 (evidence): `docker build --target test` and `--target production` OK; `docker run --rm jacktook-subtitle-bridge:test` -> `38 passed` (includes live ffmpeg/ffprobe integration test); `docker compose config --quiet` OK; production container smoke test passed: `/health` `{status:ok, ffmpeg:true, ffprobe:true, translation:false}`, runs as uid 10001, 401 without token, 503 `translation_not_configured` without DeepL key, live `/probe` returned `eng/subrip/text:true` and `/extract` returned the SRT text against a temporary HTTP-served MKV. `.env.example` was not written because the safety guard blocks `.env.*` paths; README documents creating `.env` instead. No git repository created and no commits made.
- L4 (user stack choices for dashboard): Backend "FastAPI (mismo servicio)"; Frontend "React + Vite (SPA)"; Tiempo real "Polling cada 2 s"; Persistencia "SQLite en /data".
- L5 (evidence dashboard): Vite build OK (`dist/index.html` + hashed assets); test container after changes -> `48 passed`; production smoke test passed: `/` and `/dashboard` serve the React SPA and `/assets/*.js` 200; live MKV `probe`+`extract` recorded in SQLite; failed probe with `TOPSECRET99` in URL recorded as `media_probe_failed` with no URL/secret/filename in `/api/status`; translate without DeepL key recorded failed `translation_not_configured` with `target_language:es`; `/data/bridge.db` present owned by `bridge` uid 10001; counters probe 2 (1 ok/1 failed), extract 1 ok, translate 1 failed; restarting the container with the same `bridge-cache` volume preserved recent jobs and counters. No commits made.
- L6 (deployment): deployed to `192.168.50.26` (host `mirrorbot`) at `/opt/jacktook-subtitle-bridge`, port 8765, token in `/root/jacktook-bridge-token` (root-only), volume `jacktook-subtitle-bridge_bridge-cache`; health/browser/API/auth verified remotely.
- L7 (field failure): real playback: `/probe` succeeded (622 ms) but `/extract` failed `subtitle_extract_timeout` after 25.6 s. Measurement confirmed ffmpeg demuxes the whole container to collect subtitle packets (165 MB file: server sent 164.8 MB; localhost 0.28 s), so debrid links need minutes. Fix: default `BRIDGE_EXTRACT_TIMEOUT` 25 -> 180 in app/config.py + compose, README updated (addon timeout must exceed service timeout, slider max 300). Remote redeployed and healthy; `/api/status` reports `extract_seconds: 180`. Addon Kodi setting `subtitle_bridge_timeout` still needs raising by user (default 30).
- L8 (incident): first remote redeploy left `/opt/jacktook-subtitle-bridge/app/config.py` at 0 bytes from a streamed tar extraction and the container crash-looped with `ImportError: cannot import name 'Settings'`; recopied via file tar with sha256 verification and recreated container (healthy).

- L9 (user): "la ui no muestra el proceso de extracion ni el nombre dle archivo que se esta procesando" -> T6 progress/filename.
- L10 (user): "tambien añade para poder ver los subtitulos que pudo extraer y poder descargarlos desde la UI" -> T6 subtitle library/view/download.
- L11 (evidence T6): test container `60 passed`; Vite build OK; legacy SQLite DB without progress/stage migrated; endpoints verified by API tests; README updated about exposed basename/subtitle content.

- [x] T7 — Subtitle naming keeps movie or series episode name (`Movie.srt`, `Series S01E02.srt`; optional `title`/`season`/`episode` extract hints from addon; cache-hit metadata refresh).
- [x] T8 — Settings window in UI: `/api/settings` GET/PUT/DELETE (bearer token protected), runtime overrides in `/data/settings.json` (translation provider, DeepL URL/key, timeouts, allow private URLs, cache TTL, max subtitle bytes, job history limit, log level), React Settings modal with token field, save and reset.
- L12 (user): "el nombre del subtitulo debe manterner el nomber de la pelicula o seris con su episodio" -> T7 (+ addon extract hints `title`/`season`/`episode`, review-61712dfbcb992ff3 approved/burned).
- L13 (user): "tambien podrias añadir en la UI una ventana de settings donde se configuran los parametos como el proveedor de traduccion, etc" -> T8.
- L14 (evidence T7): remote smoke: `Movie.2024.srt` and `Mi Serie S01E04.srt` listed and downloaded with correct Content-Disposition; addon suite 3180 passed; RDD lineage review-61712dfbcb992ff3 approved.
- L15 (evidence T8): test container `77 passed`; Vite build OK; remote redeployed healthy. Verified remotely: `/api/settings` returns 401 without token and 200 with `/root/jacktook-bridge-token`; PUT `{extract_timeout:200, log_level:WARNING}` reflected immediately in `/api/status` timeouts and persisted to `/data/settings.json`; DELETE reset restored 180 s and wrote `{}`; dashboard React root served. Secrets never returned (only `deepl_api_key_configured`). No commits.
- L16 (user): "en Recent tasks solo muestra 5 entradas, y una paginacion para con un boton ir moviendose atras y adelante".
- L17 (change/evidence): Recent tasks table paginated in React: per-page selector 5 (default)/10/25/50, Previous/Next buttons with disabled bounds, "Page X / Y" indicator and total count; page resets/clamps when data or page size changes. Test container 77 passed; remote redeployed healthy; bundle `/assets/index-DwL1HGxi.js` contains pagination; `/api/status` returns 16 recent tasks.

- L18 (user): "añade un boton para poder limpiar las Recent tasks y en Extracted subtitles un boton para poder eliminar cada entrada individual".
- L19 (change): `DELETE /api/jobs` (JobTracker.clear_history keeps running jobs and resets counters) and `DELETE /api/subtitles/{id}` (media.delete_cached_subtitle); both require bearer token when configured; UI Clear history + per-row Delete buttons with confirm and auth/token error feedback.
- L20 (evidence): test container `82 passed`; Vite build OK; remote redeployed healthy with bundle `/assets/index-CBHz0jr_.js` containing Clear history/Delete; DELETE endpoints return 401 without token; live smoke: created `Delete.Me.srt`, DELETE with token returned 200 `{"deleted":true}`, entry gone, second DELETE 404. Real user history preserved (no live DELETE /api/jobs). Library also shows `Tulsa.King.S04E09...srt` confirming episode-aware naming in real playback. No commits.
