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
