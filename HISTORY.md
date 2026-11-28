# Project History

## 2026-11-29

- Replaced playlist scraping and third-party audio searching with ZIP creation from user-selected audio files.
- The ZIP preserves selected files without converting them, rejects unsupported file types explicitly, and keeps duplicate filenames as separate entries.
- Added the multipart upload dependency required by the upload endpoint.
