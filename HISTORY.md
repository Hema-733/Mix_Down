# Project History

## 2026-11-29

- `app.py`: replaced Spotify playlist scraping and third-party audio searching with a multipart upload endpoint for user-provided audio files. It validates supported audio extensions, strips client-side path components, preserves same-named uploads as separate ZIP entries, and returns the original files without conversion.
- `index.html`: replaced the playlist URL form with a multi-file audio picker and added upload progress, success, and error messages.
- `requirements.txt`: declared FastAPI, Uvicorn, and the multipart parser required for file uploads.
- `.gitignore`: excluded the local virtual environment and Python cache files from version control.
- Verified ZIP contents for multiple uploads, duplicate filenames, and client-supplied paths; verified unsupported file types are rejected.

### Working-copy update (pending commit)

- `app.py`: added streamed playlist and per-track status events, metadata tagging, playlist-folder ZIP creation, and a job-based ZIP download endpoint.
- `index.html`: added a playlist header, live track list, per-track status badges, progress count, and completion feedback.
- These backend and UI edits are currently uncommitted; validation has not been run on them.

## 2026-12-02

- Made the app deployment-ready for hosted Python web services with absolute database and HTML paths, a complete dependency manifest, and Render/Procfile start configuration.
- Added downloadable YouTube MP4 subtitles, with an English-subtitle embedding option in the interface.
- Fixed the download button so switching sections cancels stale operations and restores the button immediately.
- Added temporary-file cleanup after browser downloads to improve reliability for large and repeated jobs.
- Improved YouTube download error handling so server-side downloader/FFmpeg/network failures are returned as readable messages instead of opaque internal errors.

## 2026-12-03

- `app.py`: added Start/Pause/Resume/Cancel playlist job controls (`/api/playlist/{job_id}/pause`, `/resume`, `/cancel`), bounded concurrent playlist workers, `ZIP_STORED` with `allowZip64=True`, expired temp cleanup, client-disconnect cancellation, and proper SQLite connection closing (`get_db` + `DB_LOCK`).
- `app.py`: fixed audio-track skipping by detecting FFmpeg (`find_ffmpeg_dir`) and JS runtimes (`node`/`deno`), escaping `%` and invalid Windows filename characters (`sanitize_filename`), stripping quotes from `save_dir` (`normalize_save_dir`), adding a YouTube search fallback in `download_spotify_mp3`, and surfacing exact skip reasons instead of swallowing exceptions.
- `app.py` & `index.html`: added a `skipped_files` SQLite table (`GET /api/skipped`), a live **Skipped Files** panel in the downloader workspace, and combined Downloaded + Skipped records in **Data List** (`GET /api/history`, `GET /api/history/export`) with Status (`All` / `Downloaded` / `Skipped`), Source, and keyword search filters.
- `app.py` & `index.html`: implemented the missing `POST /api/note` endpoint, persisted `customSaveDir` in `localStorage`, added `Cache-Control: no-store` on `/`, guarded abort-controller cleanup on section switches, and handled `401` session expiration cleanly.
- `app.py` & `index.html`: upgraded YouTube MP4 subtitle handling to pick the best English/manual track (including custom IDs like `en-*` and `en-orig`), report HTTP `429` rate-limits accurately, support **Burn into video** (`libx264` + `yuv420p`), **Embed track in MP4**, and **Video + `.srt` in ZIP**, and download/save the matching `.srt` file alongside the `.mp4` with a clickable fallback link.
- Verified with mocked 120-track playlist, pause/resume, skipped-list, filtering, CSV export, and live Spotify/YouTube MP3 & MP4 (`burn`, `embed`, `srt`) downloads.
