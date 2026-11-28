# Project History

## 2026-11-29

- `app.py`: replaced Spotify playlist scraping and third-party audio searching with a multipart upload endpoint for user-provided audio files. It validates supported audio extensions, strips client-side path components, preserves same-named uploads as separate ZIP entries, and returns the original files without conversion.
- `index.html`: replaced the playlist URL form with a multi-file audio picker and added upload progress, success, and error messages.
- `requirements.txt`: declared FastAPI, Uvicorn, and the multipart parser required for file uploads.
- `.gitignore`: excluded the local virtual environment and Python cache files from version control.
- Verified ZIP contents for multiple uploads, duplicate filenames, and client-supplied paths; verified unsupported file types are rejected.
