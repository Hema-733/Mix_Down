import asyncio
from contextlib import closing
import csv
import io
import json
import os
import re
import shutil
import sqlite3
import subprocess
import tempfile
import threading
import time
import uuid
import zipfile
from datetime import datetime
import requests
from bs4 import BeautifulSoup
from fastapi import BackgroundTasks, FastAPI, Header, HTTPException, Request
from fastapi.responses import FileResponse, HTMLResponse, Response, StreamingResponse
from pydantic import BaseModel
import yt_dlp
from mutagen.id3 import ID3, APIC, TIT2, TPE1, TPE2, TALB, TRCK, TCON, TDRC, ID3NoHeaderError

app = FastAPI()

VALID_USERNAME = os.getenv("APP_USERNAME", "hema")
VALID_PASSWORD = os.getenv("APP_PASSWORD", "1234")
BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DB_PATH = os.path.join(BASE_DIR, "history.db")
READY_FILE_TTL_SECONDS = 2 * 60 * 60
MAX_PLAYLIST_WORKERS = 3
WINDOWS_RESERVED_NAMES = {
    "CON", "PRN", "AUX", "NUL",
    *(f"COM{i}" for i in range(1, 10)),
    *(f"LPT{i}" for i in range(1, 10)),
}

ACTIVE_TOKENS = set()
READY_FILES = {}
PLAYLIST_JOBS = {}
DB_LOCK = threading.Lock()


class LoginRequest(BaseModel):
    username: str
    password: str


class SingleDownloadRequest(BaseModel):
    url: str
    mode: str
    save_dir: str = ""
    subtitles: bool = True
    subtitle_mode: str = "burn"


class NoteRequest(BaseModel):
    content: str


class PlaylistJob:
    def __init__(self, job_id: str, token: str):
        self.job_id = job_id
        self.token = token
        self.pause_event = asyncio.Event()
        self.pause_event.set()  # set = running, cleared = paused
        self.cancel_event = asyncio.Event()


# --- SQLITE DATABASE ---
def get_db():
    return closing(sqlite3.connect(DB_PATH, timeout=15))


def init_db():
    with DB_LOCK, get_db() as conn:
        with conn:
            conn.execute("""
                CREATE TABLE IF NOT EXISTS downloads (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    title TEXT NOT NULL,
                    artist TEXT DEFAULT '',
                    album TEXT DEFAULT '',
                    source TEXT DEFAULT '',
                    count INTEGER DEFAULT 1,
                    last_downloaded TEXT NOT NULL
                )
            """)
            conn.execute("""
                CREATE TABLE IF NOT EXISTS skipped_files (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    title TEXT NOT NULL,
                    artist TEXT DEFAULT '',
                    album TEXT DEFAULT '',
                    source TEXT DEFAULT 'Spotify',
                    reason TEXT DEFAULT '',
                    count INTEGER DEFAULT 1,
                    last_skipped TEXT NOT NULL
                )
            """)
            conn.execute("""
                CREATE TABLE IF NOT EXISTS notes (
                    id INTEGER PRIMARY KEY CHECK (id = 1),
                    content TEXT DEFAULT ''
                )
            """)
            conn.execute("INSERT OR IGNORE INTO notes (id, content) VALUES (1, '')")


init_db()


def log_download(title: str, artist: str = "", album: str = "", source: str = "Spotify"):
    now_str = datetime.now().strftime("%Y-%m-%d %H:%M")
    t_clean = (title or "").strip() or "Untitled"
    a_clean = (artist or "").strip()
    alb_clean = (album or "").strip()
    with DB_LOCK, get_db() as conn:
        with conn:
            cur = conn.cursor()
            cur.execute(
                "SELECT id, count FROM downloads WHERE LOWER(title) = LOWER(?) AND LOWER(artist) = LOWER(?)",
                (t_clean, a_clean),
            )
            row = cur.fetchone()
            if row:
                cur.execute(
                    "UPDATE downloads SET count = ?, last_downloaded = ?, album = COALESCE(NULLIF(?, ''), album), source = ? WHERE id = ?",
                    (row[1] + 1, now_str, alb_clean, source, row[0]),
                )
            else:
                cur.execute(
                    "INSERT INTO downloads (title, artist, album, source, count, last_downloaded) VALUES (?, ?, ?, ?, 1, ?)",
                    (t_clean, a_clean, alb_clean, source, now_str),
                )


def log_skipped(title: str, artist: str = "", album: str = "", source: str = "Spotify", reason: str = "Download failed"):
    now_str = datetime.now().strftime("%Y-%m-%d %H:%M")
    t_clean = (title or "").strip() or "Unknown Track"
    a_clean = (artist or "").strip()
    alb_clean = (album or "").strip()
    r_clean = (reason or "Download failed").strip()[:300]
    with DB_LOCK, get_db() as conn:
        with conn:
            cur = conn.cursor()
            cur.execute(
                "SELECT id, count FROM skipped_files WHERE LOWER(title) = LOWER(?) AND LOWER(artist) = LOWER(?) AND LOWER(source) = LOWER(?)",
                (t_clean, a_clean, source),
            )
            row = cur.fetchone()
            if row:
                cur.execute(
                    "UPDATE skipped_files SET count = ?, reason = ?, last_skipped = ?, album = COALESCE(NULLIF(?, ''), album) WHERE id = ?",
                    (row[1] + 1, r_clean, now_str, alb_clean, row[0]),
                )
            else:
                cur.execute(
                    "INSERT INTO skipped_files (title, artist, album, source, reason, count, last_skipped) VALUES (?, ?, ?, ?, ?, 1, ?)",
                    (t_clean, a_clean, alb_clean, source, r_clean, now_str),
                )


def verify_token(token: str):
    if not token or token not in ACTIVE_TOKENS:
        raise HTTPException(status_code=401, detail="Unauthorized. Please log in again.")


# --- TOOLING, PATHS & SANITIZATION ---
def find_ffmpeg_dir():
    """Locate FFmpeg directory if not already on PATH, or raise a clear error."""
    if shutil.which("ffmpeg") and shutil.which("ffprobe"):
        return None

    # Check common Windows WinGet package install location in case PATH was not refreshed.
    local_app_data = os.environ.get("LOCALAPPDATA", "")
    if local_app_data:
        winget_dir = os.path.join(local_app_data, "Microsoft", "WinGet", "Packages")
        if os.path.isdir(winget_dir):
            for root, _dirs, files in os.walk(winget_dir):
                if "ffmpeg.exe" in files and "ffprobe.exe" in files:
                    return root

    raise RuntimeError("FFmpeg was not found. Install FFmpeg and make sure it is available on PATH.")


def get_js_runtimes():
    runtimes = {}
    if shutil.which("deno"):
        runtimes["deno"] = {}
    if shutil.which("node"):
        runtimes["node"] = {}
    return runtimes


def get_yt_dlp_base_opts():
    ffmpeg_dir = find_ffmpeg_dir()
    opts = {
        "noplaylist": True,
        "quiet": True,
        "no_warnings": True,
    }
    js_runtimes = get_js_runtimes()
    if js_runtimes:
        opts["js_runtimes"] = js_runtimes
    if ffmpeg_dir:
        opts["ffmpeg_location"] = ffmpeg_dir
    return opts


def sanitize_filename(name: str, fallback: str = "Track") -> str:
    cleaned = re.sub(r'[\\/*?:"<>|]', "", name or "")
    cleaned = re.sub(r"[\x00-\x1f]", "", cleaned).strip(" .")
    if not cleaned:
        cleaned = fallback
    if cleaned.upper() in WINDOWS_RESERVED_NAMES:
        cleaned = f"_{cleaned}"
    return cleaned[:150]


def normalize_save_dir(save_dir: str) -> str:
    cleaned = (save_dir or "").strip().strip('"').strip("'").strip()
    if cleaned:
        os.makedirs(cleaned, exist_ok=True)
    return cleaned


def cleanup_expired_ready_files():
    now = time.time()
    expired_ids = [
        jid for jid, info in list(READY_FILES.items())
        if now - info.get("created_at", now) > READY_FILE_TTL_SECONDS
    ]
    for jid in expired_ids:
        info = READY_FILES.pop(jid, None)
        if info and info.get("temp_root"):
            shutil.rmtree(info["temp_root"], ignore_errors=True)


def summarize_error(exc: Exception) -> str:
    msg = str(exc).strip() or exc.__class__.__name__
    msg = re.sub(r"\x1b\[[0-9;]*m", "", msg)
    if "ffmpeg" in msg.lower() or "ffprobe" in msg.lower():
        return "FFmpeg not found or audio conversion failed."
    if len(msg) > 180:
        return msg[:177] + "..."
    return msg


# --- SCRAPERS & METADATA ---
def get_spotify_playlist(playlist_url: str):
    clean_url = playlist_url.split("?")[0]
    embed_url = clean_url.replace("open.spotify.com/playlist/", "open.spotify.com/embed/playlist/")
    res = requests.get(embed_url, headers={"User-Agent": "Mozilla/5.0"}, timeout=15)
    if res.status_code != 200:
        raise HTTPException(status_code=400, detail="Could not load Spotify playlist. Make sure it is Public.")

    soup = BeautifulSoup(res.text, "html.parser")
    playlist_name = "Spotify_Playlist"
    tracks = []

    next_data = soup.find("script", id="__NEXT_DATA__")
    if next_data and next_data.string:
        try:
            data = json.loads(next_data.string)
            entity = data["props"]["pageProps"]["state"]["data"]["entity"]
            playlist_name = entity.get("name") or entity.get("title") or playlist_name
            for idx, item in enumerate(entity.get("trackList", []), start=1):
                title = (item.get("title") or "").replace("\xa0", " ").strip()
                artist = (item.get("subtitle") or "").replace("\xa0", " ").strip()
                if title:
                    tracks.append({"title": title, "artist": artist, "playlist_index": idx})
        except Exception:
            pass

    if not tracks:
        for idx, row in enumerate(soup.select('[data-testid="tracklist-row"]'), start=1):
            spans = [s.get_text(strip=True).replace("\xa0", " ") for s in row.find_all(["a", "span"]) if s.get_text(strip=True)]
            if spans:
                tracks.append({
                    "title": spans[0],
                    "artist": spans[1] if len(spans) >= 2 else "",
                    "playlist_index": idx,
                })

    playlist_name = sanitize_filename(playlist_name, "Spotify_Playlist")
    if not tracks:
        raise HTTPException(status_code=400, detail="No tracks found. Check that the playlist is public.")
    return playlist_name, tracks


def get_spotify_single_track(track_url: str):
    clean_url = track_url.split("?")[0]
    embed_url = clean_url.replace("open.spotify.com/track/", "open.spotify.com/embed/track/")
    res = requests.get(embed_url, headers={"User-Agent": "Mozilla/5.0"}, timeout=15)
    if res.status_code != 200:
        raise HTTPException(status_code=400, detail="Could not load Spotify track link.")

    soup = BeautifulSoup(res.text, "html.parser")
    next_data = soup.find("script", id="__NEXT_DATA__")
    if next_data and next_data.string:
        try:
            data = json.loads(next_data.string)
            entity = data["props"]["pageProps"]["state"]["data"]["entity"]
            title = (entity.get("name") or entity.get("title") or "").replace("\xa0", " ").strip()
            artists = [a.get("name", "").replace("\xa0", " ").strip() for a in entity.get("artists", []) if a.get("name")]
            artist = ", ".join(artists) or (entity.get("subtitle") or "").replace("\xa0", " ").strip()
            if title:
                return {"title": title, "artist": artist}
        except Exception:
            pass

    title_tag = soup.find("title")
    if title_tag:
        raw = title_tag.text.replace(" | Spotify", "").strip()
        parts = raw.split(" - song and lyrics by ")
        return {"title": parts[0].strip(), "artist": parts[1].strip() if len(parts) > 1 else ""}

    raise HTTPException(status_code=400, detail="Could not extract song details.")


def fetch_itunes_metadata(title: str, artist: str):
    query = f"{title} {artist}".strip()
    try:
        res = requests.get(
            "https://itunes.apple.com/search",
            params={"term": query, "entity": "song", "limit": 1},
            timeout=10,
        )
        results = res.json().get("results", [])
        if results:
            item = results[0]
            art_url = item.get("artworkUrl100", "").replace("100x100bb", "600x600bb")
            return {
                "title": item.get("trackName") or title,
                "artist": item.get("artistName") or artist,
                "album": item.get("collectionName") or "",
                "album_artist": item.get("collectionArtistName") or item.get("artistName") or artist,
                "track_num": str(item.get("trackNumber") or ""),
                "track_count": str(item.get("trackCount") or ""),
                "genre": item.get("primaryGenreName") or "",
                "year": (item.get("releaseDate") or "")[:4],
                "art_url": art_url,
            }
    except Exception:
        pass
    return {
        "title": title,
        "artist": artist,
        "album": "",
        "album_artist": artist,
        "track_num": "",
        "track_count": "",
        "genre": "",
        "year": "",
        "art_url": "",
    }


def apply_id3_tags(mp3_path: str, meta: dict, fallback_track_num: int = 1):
    try:
        tags = ID3(mp3_path)
    except ID3NoHeaderError:
        tags = ID3()

    tags.delete()
    tags.add(TIT2(encoding=3, text=meta["title"]))
    if meta["artist"]:
        tags.add(TPE1(encoding=3, text=meta["artist"]))
    if meta["album_artist"]:
        tags.add(TPE2(encoding=3, text=meta["album_artist"]))
    if meta["album"]:
        tags.add(TALB(encoding=3, text=meta["album"]))

    track_str = meta["track_num"] or str(fallback_track_num)
    if meta["track_count"]:
        track_str = f"{track_str}/{meta['track_count']}"
    tags.add(TRCK(encoding=3, text=track_str))

    if meta["genre"]:
        tags.add(TCON(encoding=3, text=meta["genre"]))
    if meta["year"]:
        tags.add(TDRC(encoding=3, text=meta["year"]))

    if meta["art_url"]:
        try:
            img_data = requests.get(meta["art_url"], timeout=10).content
            tags.add(APIC(encoding=3, mime="image/jpeg", type=3, desc="Cover", data=img_data))
        except Exception:
            pass

    tags.save(mp3_path, v2_version=3)


def reserve_output_base(out_dir: str, clean_filename: str, idx: int, name_lock=None, used_names=None) -> str:
    def _pick():
        candidate = clean_filename
        if (used_names is not None and candidate.lower() in used_names) or os.path.exists(
            os.path.join(out_dir, f"{candidate}.mp3")
        ):
            candidate = f"{clean_filename} ({idx})"
            suffix = 2
            while (used_names is not None and candidate.lower() in used_names) or os.path.exists(
                os.path.join(out_dir, f"{candidate}.mp3")
            ):
                candidate = f"{clean_filename} ({idx}_{suffix})"
                suffix += 1
        if used_names is not None:
            used_names.add(candidate.lower())
        return os.path.join(out_dir, candidate)

    if name_lock is not None:
        with name_lock:
            return _pick()
    return _pick()


def download_spotify_mp3(track: dict, idx: int, out_dir: str, name_lock=None, used_names=None):
    search_query = f"{track['title']} {track['artist']}".strip()
    meta = fetch_itunes_metadata(track["title"], track["artist"])
    clean_filename = sanitize_filename(track["title"], f"Track_{idx}")
    final_base = reserve_output_base(out_dir, clean_filename, idx, name_lock=name_lock, used_names=used_names)

    # Escape literal '%' so yt-dlp outtmpl does not misinterpret song titles like "100%".
    safe_outtmpl_base = final_base.replace("%", "%%")
    base_opts = get_yt_dlp_base_opts()
    ydl_opts = {
        **base_opts,
        "format": "bestaudio/best",
        "outtmpl": f"{safe_outtmpl_base}.%(ext)s",
        "postprocessors": [{"key": "FFmpegExtractAudio", "preferredcodec": "mp3", "preferredquality": "192"}],
    }

    mp3_file = f"{final_base}.mp3"
    search_targets = [f"ytsearch1:{search_query} audio", f"ytsearch1:{search_query}"]
    last_error = None

    for target in search_targets:
        try:
            with yt_dlp.YoutubeDL(ydl_opts) as ydl:
                ydl.download([target])
            if os.path.exists(mp3_file):
                break
        except Exception as exc:
            last_error = exc

    if os.path.exists(mp3_file):
        apply_id3_tags(mp3_file, meta, idx)
        log_download(meta["title"], meta["artist"], meta["album"], "Spotify")
        return mp3_file

    if last_error:
        raise last_error
    raise RuntimeError("No matching audio result found on YouTube.")


def pick_subtitle_candidates(info: dict):
    """Return ordered list of (lang, is_auto) candidates preferring English, then any manual subtitle."""
    manual_subs = {k: v for k, v in (info.get("subtitles") or {}).items() if k != "live_chat"}
    auto_subs = info.get("automatic_captions") or {}
    candidates = []
    seen = set()

    def add_candidate(lang, is_auto):
        key = (lang, is_auto)
        if key not in seen:
            seen.add(key)
            candidates.append(key)

    en_order = ("en", "en-US", "en-GB", "en-orig", "en-IN", "en-AU", "en-CA")
    for lang in en_order:
        if lang in manual_subs:
            add_candidate(lang, False)
    for lang in sorted(manual_subs):
        if lang.startswith("en"):
            add_candidate(lang, False)

    for lang in ("en-orig", "en", "en-US", "en-GB"):
        if lang in auto_subs:
            add_candidate(lang, True)
    for lang in sorted(auto_subs):
        if lang.startswith("en") and "-" not in lang:
            add_candidate(lang, True)

    # Fallback: first available manual subtitle if video has no English captions at all.
    for lang in sorted(manual_subs):
        add_candidate(lang, False)

    return candidates


def download_best_subtitle(url: str, info: dict, temp_dir: str, base_opts: dict):
    """Download a single best subtitle file (.srt or .vtt) without re-downloading the video."""
    candidates = pick_subtitle_candidates(info)
    if not candidates:
        return None, "", False, "no subtitles available for this video"

    last_error = ""
    for lang, is_auto in candidates:
        for fmt in ("srt/vtt/best", "vtt/srt/best"):
            sub_opts = {
                **base_opts,
                "skip_download": True,
                "writesubtitles": not is_auto,
                "writeautomaticsub": is_auto,
                "subtitleslangs": [lang],
                "subtitlesformat": fmt,
                "outtmpl": os.path.join(temp_dir, "mv_dl_sub.%(ext)s"),
            }
            try:
                with yt_dlp.YoutubeDL(sub_opts) as ydl:
                    ydl.download([url])
                found = [
                    os.path.join(temp_dir, f)
                    for f in os.listdir(temp_dir)
                    if f.startswith("mv_dl_sub") and f.endswith((".srt", ".vtt", ".ass", ".ssa"))
                ]
                if found:
                    return found[0], lang, is_auto, ""
            except Exception as exc:
                msg = str(exc)
                if "429" in msg:
                    last_error = "YouTube rate-limited subtitle download (HTTP 429)"
                else:
                    last_error = summarize_error(exc)
    return None, "", False, (last_error or "no subtitles available for this video")


def copy_to_custom_folder(source_path: str, save_dir: str, subfolder: str = ""):
    cleaned = normalize_save_dir(save_dir)
    if not cleaned:
        return
    target_dir = os.path.join(cleaned, subfolder) if subfolder else cleaned
    os.makedirs(target_dir, exist_ok=True)
    shutil.copy2(source_path, os.path.join(target_dir, os.path.basename(source_path)))


# --- API ROUTES ---
@app.get("/", response_class=HTMLResponse)
def serve_ui():
    with open(os.path.join(BASE_DIR, "index.html"), "r", encoding="utf-8") as f:
        return HTMLResponse(content=f.read(), headers={"Cache-Control": "no-store"})


@app.post("/api/login")
def login(req: LoginRequest):
    if req.username == VALID_USERNAME and req.password == VALID_PASSWORD:
        token = str(uuid.uuid4())
        ACTIVE_TOKENS.add(token)
        return {"token": token, "username": req.username}
    raise HTTPException(status_code=401, detail="Invalid username or password.")


@app.post("/api/logout")
def logout(x_token: str = Header(default="")):
    ACTIVE_TOKENS.discard(x_token)
    return {"status": "logged_out"}


@app.get("/api/dashboard")
def get_dashboard(response: Response, x_token: str = Header(default="")):
    verify_token(x_token)
    response.headers["Cache-Control"] = "no-store"
    with DB_LOCK, get_db() as conn:
        songs_count = conn.execute(
            "SELECT COUNT(*) FROM downloads WHERE source != 'YouTube MP4'"
        ).fetchone()[0]

        videos_unique = conn.execute(
            "SELECT COUNT(*) FROM downloads WHERE source = 'YouTube MP4'"
        ).fetchone()[0]

        duplicates_count = conn.execute(
            "SELECT COUNT(*) FROM downloads WHERE count > 1"
        ).fetchone()[0]

        skipped_count = conn.execute(
            "SELECT COUNT(*) FROM skipped_files"
        ).fetchone()[0]

        artists_count = conn.execute(
            "SELECT COUNT(DISTINCT LOWER(TRIM(artist))) FROM downloads WHERE TRIM(artist) != '' AND source != 'YouTube MP4'"
        ).fetchone()[0]

        top_artist_row = conn.execute("""
            SELECT TRIM(artist) as a, COUNT(*) as song_cnt
            FROM downloads
            WHERE TRIM(artist) != '' AND source != 'YouTube MP4'
            GROUP BY LOWER(TRIM(artist))
            ORDER BY song_cnt DESC, SUM(count) DESC
            LIMIT 1
        """).fetchone()

        note_row = conn.execute("SELECT content FROM notes WHERE id = 1").fetchone()

    return {
        "songs_downloaded": songs_count,
        "videos_unique": videos_unique,
        "duplicates_count": duplicates_count,
        "skipped_count": skipped_count,
        "artists_count": artists_count,
        "top_artist": top_artist_row[0] if top_artist_row else "None yet",
        "top_artist_songs": top_artist_row[1] if top_artist_row else 0,
        "note": note_row[0] if note_row else "",
    }


@app.post("/api/note")
def save_note(req: NoteRequest, x_token: str = Header(default="")):
    verify_token(x_token)
    with DB_LOCK, get_db() as conn:
        with conn:
            conn.execute(
                "INSERT INTO notes (id, content) VALUES (1, ?) ON CONFLICT(id) DO UPDATE SET content = excluded.content",
                (req.content,),
            )
    return {"status": "saved"}


def query_combined_history(status: str = "all", source: str = "all", q: str = ""):
    status_norm = (status or "all").strip().lower()
    source_norm = (source or "all").strip().lower()
    q_norm = (q or "").strip().lower()

    items = []
    with DB_LOCK, get_db() as conn:
        if status_norm in ("all", "downloaded"):
            rows = conn.execute("""
                SELECT title, artist, album, source, count, last_downloaded
                FROM downloads
            """).fetchall()
            for r in rows:
                items.append({
                    "title": r[0],
                    "artist": r[1],
                    "album": r[2],
                    "source": r[3],
                    "status": "Downloaded",
                    "reason": "",
                    "count": r[4],
                    "last_downloaded": r[5],
                })

        if status_norm in ("all", "skipped"):
            rows = conn.execute("""
                SELECT title, artist, album, source, reason, count, last_skipped
                FROM skipped_files
            """).fetchall()
            for r in rows:
                items.append({
                    "title": r[0],
                    "artist": r[1],
                    "album": r[2],
                    "source": r[3],
                    "status": "Skipped",
                    "reason": r[4],
                    "count": r[5],
                    "last_downloaded": r[6],
                })

    if source_norm and source_norm != "all":
        items = [it for it in items if (it["source"] or "").lower() == source_norm]

    if q_norm:
        items = [
            it for it in items
            if q_norm in (it["title"] or "").lower()
            or q_norm in (it["artist"] or "").lower()
            or q_norm in (it["album"] or "").lower()
            or q_norm in (it["source"] or "").lower()
            or q_norm in (it["reason"] or "").lower()
        ]

    items.sort(key=lambda it: (it["last_downloaded"] or "", it["title"] or ""), reverse=True)
    return items


@app.get("/api/history")
def get_history(
    response: Response,
    status: str = "all",
    source: str = "all",
    q: str = "",
    x_token: str = Header(default=""),
):
    verify_token(x_token)
    response.headers["Cache-Control"] = "no-store"
    return query_combined_history(status=status, source=source, q=q)


@app.get("/api/skipped")
def get_skipped(response: Response, x_token: str = Header(default="")):
    verify_token(x_token)
    response.headers["Cache-Control"] = "no-store"
    return query_combined_history(status="skipped")


@app.get("/api/history/export")
def export_history(token: str, status: str = "all", source: str = "all", q: str = ""):
    verify_token(token)
    rows = query_combined_history(status=status, source=source, q=q)
    output = io.StringIO(newline="")
    writer = csv.writer(output)
    writer.writerow(["Title", "Artist", "Album", "Source", "Status", "Reason", "Count", "Last Updated"])
    for item in rows:
        writer.writerow([
            item["title"],
            item["artist"],
            item["album"],
            item["source"],
            item["status"],
            item["reason"],
            item["count"],
            item["last_downloaded"],
        ])
    return Response(
        content=output.getvalue(),
        media_type="text/csv; charset=utf-8",
        headers={
            "Content-Disposition": 'attachment; filename="download-history.csv"',
            "Cache-Control": "no-store",
        },
    )


@app.post("/api/playlist/{job_id}/pause")
def pause_playlist_job(job_id: str, x_token: str = Header(default="")):
    verify_token(x_token)
    job = PLAYLIST_JOBS.get(job_id)
    if not job or job.token != x_token:
        raise HTTPException(status_code=404, detail="Active playlist job not found.")
    job.pause_event.clear()
    return {"status": "paused", "job_id": job_id}


@app.post("/api/playlist/{job_id}/resume")
def resume_playlist_job(job_id: str, x_token: str = Header(default="")):
    verify_token(x_token)
    job = PLAYLIST_JOBS.get(job_id)
    if not job or job.token != x_token:
        raise HTTPException(status_code=404, detail="Active playlist job not found.")
    job.pause_event.set()
    return {"status": "running", "job_id": job_id}


@app.post("/api/playlist/{job_id}/cancel")
def cancel_playlist_job(job_id: str, x_token: str = Header(default="")):
    verify_token(x_token)
    job = PLAYLIST_JOBS.get(job_id)
    if not job or job.token != x_token:
        return {"status": "not_found", "job_id": job_id}
    job.cancel_event.set()
    job.pause_event.set()
    return {"status": "cancelled", "job_id": job_id}


@app.get("/api/stream-playlist")
async def stream_playlist(request: Request, url: str, token: str, save_dir: str = ""):
    async def event_generator():
        job_id = str(uuid.uuid4())
        job = PlaylistJob(job_id, token)
        temp_dir = None
        registered_ready = False

        try:
            verify_token(token)
            find_ffmpeg_dir()
            cleaned_save_dir = normalize_save_dir(save_dir)
            PLAYLIST_JOBS[job_id] = job
            yield ": connected\n\n"
            yield f"data: {json.dumps({'type': 'session', 'job_id': job_id})}\n\n"

            async def keep_alive(task):
                while not task.done():
                    if await request.is_disconnected():
                        job.cancel_event.set()
                        job.pause_event.set()
                        break
                    done, _ = await asyncio.wait({task}, timeout=15)
                    if not done:
                        yield ": keepalive\n\n"

            playlist_task = asyncio.create_task(asyncio.to_thread(get_spotify_playlist, url))
            async for heartbeat in keep_alive(playlist_task):
                yield heartbeat
            if job.cancel_event.is_set():
                playlist_task.cancel()
                return
            playlist_name, tracks = await playlist_task
        except HTTPException as e:
            yield f"data: {json.dumps({'type': 'error', 'message': e.detail})}\n\n"
            PLAYLIST_JOBS.pop(job_id, None)
            return
        except Exception as e:
            yield f"data: {json.dumps({'type': 'error', 'message': summarize_error(e)})}\n\n"
            PLAYLIST_JOBS.pop(job_id, None)
            return

        try:
            yield f"data: {json.dumps({'type': 'init', 'job_id': job_id, 'playlist_name': playlist_name, 'tracks': tracks})}\n\n"

            temp_dir = tempfile.mkdtemp()
            mp3_dir = os.path.join(temp_dir, playlist_name)
            os.makedirs(mp3_dir, exist_ok=True)

            name_lock = threading.Lock()
            used_names = set()
            event_queue = asyncio.Queue()
            track_queue = asyncio.Queue()
            for idx, track in enumerate(tracks):
                track_queue.put_nowait((idx, track))

            skipped_count = 0
            completed_count = 0

            async def worker():
                nonlocal skipped_count, completed_count
                while not track_queue.empty():
                    if job.cancel_event.is_set() or await request.is_disconnected():
                        job.cancel_event.set()
                        break

                    if not job.pause_event.is_set():
                        await job.pause_event.wait()
                        if job.cancel_event.is_set():
                            break

                    try:
                        idx, track = track_queue.get_nowait()
                    except asyncio.QueueEmpty:
                        break

                    await event_queue.put({"type": "progress", "index": idx, "status": "downloading"})
                    try:
                        mp3_path = await asyncio.to_thread(
                            download_spotify_mp3, track, idx + 1, mp3_dir, name_lock, used_names
                        )
                        if mp3_path:
                            if cleaned_save_dir:
                                await asyncio.to_thread(copy_to_custom_folder, mp3_path, cleaned_save_dir, playlist_name)
                            completed_count += 1
                            await event_queue.put({"type": "progress", "index": idx, "status": "done"})
                        else:
                            reason = "Audio file could not be generated."
                            skipped_count += 1
                            await asyncio.to_thread(
                                log_skipped, track["title"], track.get("artist", ""), "", "Spotify", reason
                            )
                            await event_queue.put({
                                "type": "progress",
                                "index": idx,
                                "status": "skipped",
                                "title": track["title"],
                                "artist": track.get("artist", ""),
                                "reason": reason,
                            })
                    except Exception as exc:
                        reason = summarize_error(exc)
                        skipped_count += 1
                        await asyncio.to_thread(
                            log_skipped, track["title"], track.get("artist", ""), "", "Spotify", reason
                        )
                        await event_queue.put({
                            "type": "progress",
                            "index": idx,
                            "status": "skipped",
                            "title": track["title"],
                            "artist": track.get("artist", ""),
                            "reason": reason,
                        })
                    finally:
                        track_queue.task_done()

            worker_count = min(MAX_PLAYLIST_WORKERS, max(1, len(tracks)))
            workers_task = asyncio.gather(*(worker() for _ in range(worker_count)))
            last_paused_state = False

            while not workers_task.done():
                if await request.is_disconnected():
                    job.cancel_event.set()
                    job.pause_event.set()
                    break

                is_paused = not job.pause_event.is_set()
                if is_paused != last_paused_state:
                    last_paused_state = is_paused
                    yield f"data: {json.dumps({'type': 'paused' if is_paused else 'resumed'})}\n\n"

                try:
                    ev = await asyncio.wait_for(event_queue.get(), timeout=1.0)
                    yield f"data: {json.dumps(ev)}\n\n"
                except asyncio.TimeoutError:
                    yield ": keepalive\n\n"

            await workers_task
            while not event_queue.empty():
                ev = event_queue.get_nowait()
                yield f"data: {json.dumps(ev)}\n\n"

            if job.cancel_event.is_set() or await request.is_disconnected():
                return

            mp3_files = sorted([f for f in os.listdir(mp3_dir) if f.endswith(".mp3")])
            if not mp3_files:
                yield f"data: {json.dumps({'type': 'error', 'message': 'All tracks were skipped. Check your internet connection or FFmpeg setup.'})}\n\n"
                return

            zip_path = os.path.join(temp_dir, f"{playlist_name}.zip")

            def create_zip():
                with zipfile.ZipFile(zip_path, "w", zipfile.ZIP_STORED, allowZip64=True) as zipf:
                    for file in mp3_files:
                        zipf.write(os.path.join(mp3_dir, file), arcname=os.path.join(playlist_name, file))

            zip_task = asyncio.create_task(asyncio.to_thread(create_zip))
            while not zip_task.done():
                if await request.is_disconnected():
                    zip_task.cancel()
                    return
                done, _ = await asyncio.wait({zip_task}, timeout=15)
                if not done:
                    yield ": keepalive\n\n"
            await zip_task

            cleanup_expired_ready_files()
            download_id = str(uuid.uuid4())
            READY_FILES[download_id] = {
                "path": zip_path,
                "filename": f"{playlist_name}.zip",
                "media_type": "application/zip",
                "temp_root": temp_dir,
                "created_at": time.time(),
            }
            registered_ready = True

            yield f"data: {json.dumps({'type': 'complete', 'job_id': download_id, 'filename': f'{playlist_name}.zip', 'count': len(mp3_files), 'skipped_count': skipped_count})}\n\n"
        except Exception as e:
            yield f"data: {json.dumps({'type': 'error', 'message': f'Playlist processing error: {summarize_error(e)}'})}\n\n"
        finally:
            PLAYLIST_JOBS.pop(job_id, None)
            if temp_dir and not registered_ready:
                shutil.rmtree(temp_dir, ignore_errors=True)

    return StreamingResponse(
        event_generator(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


@app.post("/api/download-single")
async def download_single(req: SingleDownloadRequest, x_token: str = Header(default="")):
    verify_token(x_token)
    temp_dir = tempfile.mkdtemp()
    registered_ready = False

    def process_job():
        find_ffmpeg_dir()
        cleaned_save_dir = normalize_save_dir(req.save_dir)
        base_opts = get_yt_dlp_base_opts()

        if req.mode == "spotify_track":
            track = get_spotify_single_track(req.url)
            try:
                file_path = download_spotify_mp3(track, 1, temp_dir)
            except Exception as exc:
                log_skipped(track["title"], track.get("artist", ""), "", "Spotify", summarize_error(exc))
                raise
            if not file_path:
                log_skipped(track["title"], track.get("artist", ""), "", "Spotify", "Failed to download track.")
                raise HTTPException(status_code=400, detail="Failed to download track.")
            copy_to_custom_folder(file_path, cleaned_save_dir)
            return file_path, os.path.basename(file_path), "audio/mpeg", ""

        elif req.mode == "yt_audio":
            ydl_opts = {
                **base_opts,
                "format": "bestaudio/best",
                "outtmpl": os.path.join(temp_dir, "%(title)s.%(ext)s"),
                "postprocessors": [{"key": "FFmpegExtractAudio", "preferredcodec": "mp3", "preferredquality": "192"}],
            }
            try:
                with yt_dlp.YoutubeDL(ydl_opts) as ydl:
                    info = ydl.extract_info(req.url, download=True)
            except Exception as exc:
                log_skipped(req.url, "", "", "YouTube MP3", summarize_error(exc))
                raise
            files = [f for f in os.listdir(temp_dir) if f.endswith(".mp3")]
            if not files:
                log_skipped(req.url, "", "", "YouTube MP3", "YouTube audio download failed.")
                raise HTTPException(status_code=400, detail="YouTube audio download failed.")
            file_path = os.path.join(temp_dir, files[0])
            copy_to_custom_folder(file_path, cleaned_save_dir)
            log_download(info.get("title", files[0]), info.get("uploader", ""), "", "YouTube MP3")
            return file_path, files[0], "audio/mpeg", ""

        elif req.mode == "yt_video":
            video_base_opts = {
                **base_opts,
                "format": "bestvideo[ext=mp4]+bestaudio[ext=m4a]/best[ext=mp4]/best",
                "outtmpl": os.path.join(temp_dir, "%(title)s.%(ext)s"),
                "merge_output_format": "mp4",
            }
            with yt_dlp.YoutubeDL(video_base_opts) as ydl:
                info = ydl.extract_info(req.url, download=True)

            files = [f for f in os.listdir(temp_dir) if f.endswith(".mp4")]
            if not files:
                log_skipped(req.url, "", "", "YouTube MP4", "YouTube video download failed.")
                raise HTTPException(status_code=400, detail="YouTube video download failed.")

            video_filename = files[0]
            file_path = os.path.join(temp_dir, video_filename)
            media_type = "video/mp4"
            subtitle_note = ""
            extra_sub_file = None

            if req.subtitles:
                sub_file, sub_lang, is_auto, sub_err = download_best_subtitle(req.url, info or {}, temp_dir, base_opts)
                if not sub_file:
                    subtitle_note = sub_err
                else:
                    sub_mode = (req.subtitle_mode or "burn").strip().lower()
                    ffmpeg_dir = find_ffmpeg_dir()
                    ffmpeg_exe = os.path.join(ffmpeg_dir, "ffmpeg.exe" if os.name == "nt" else "ffmpeg") if ffmpeg_dir else "ffmpeg"
                    lang_label = f"{sub_lang} auto" if is_auto else sub_lang
                    sub_ext = os.path.splitext(sub_file)[1]
                    matched_sub_name = os.path.splitext(video_filename)[0] + sub_ext

                    if sub_mode == "srt":
                        matched_sub = os.path.join(temp_dir, matched_sub_name)
                        if os.path.abspath(sub_file) != os.path.abspath(matched_sub):
                            os.replace(sub_file, matched_sub)
                        copy_to_custom_folder(file_path, cleaned_save_dir)
                        copy_to_custom_folder(matched_sub, cleaned_save_dir)
                        zip_name = os.path.splitext(video_filename)[0] + ".zip"
                        zip_path = os.path.join(temp_dir, zip_name)
                        with zipfile.ZipFile(zip_path, "w", zipfile.ZIP_STORED, allowZip64=True) as zipf:
                            zipf.write(file_path, arcname=video_filename)
                            zipf.write(matched_sub, arcname=matched_sub_name)
                        log_download((info or {}).get("title", video_filename), (info or {}).get("uploader", ""), "", "YouTube MP4")
                        return zip_path, zip_name, "application/zip", f"with {lang_label} subtitle (.srt) in ZIP", None

                    # Save an isolated copy of the subtitle file so user also gets the .srt alongside the MP4.
                    sub_temp_dir = tempfile.mkdtemp()
                    isolated_sub_path = os.path.join(sub_temp_dir, matched_sub_name)
                    shutil.copy2(sub_file, isolated_sub_path)
                    copy_to_custom_folder(isolated_sub_path, cleaned_save_dir)
                    extra_sub_file = (isolated_sub_path, matched_sub_name, sub_temp_dir)

                    try:
                        # Use a simple relative subtitle filename inside temp_dir to avoid Windows path ':' escaping issues.
                        safe_sub_name = f"mv_sub{sub_ext}"
                        safe_sub_path = os.path.join(temp_dir, safe_sub_name)
                        if os.path.abspath(sub_file) != os.path.abspath(safe_sub_path):
                            os.replace(sub_file, safe_sub_path)

                        safe_video_name = "mv_input.mp4"
                        safe_video_path = os.path.join(temp_dir, safe_video_name)
                        os.replace(file_path, safe_video_path)
                        out_video_name = "mv_output.mp4"
                        out_video_path = os.path.join(temp_dir, out_video_name)

                        if sub_mode == "embed":
                            subprocess.run(
                                [
                                    ffmpeg_exe, "-y", "-i", safe_video_name, "-i", safe_sub_name,
                                    "-c:v", "copy", "-c:a", "copy", "-c:s", "mov_text",
                                    "-disposition:s:0", "default", out_video_name,
                                ],
                                cwd=temp_dir, check=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                            )
                            os.replace(out_video_path, file_path)
                            subtitle_note = f"with embedded {lang_label} subtitles + {sub_ext} file"
                        else:
                            # Burn subtitles directly into video frames so they display in every player.
                            subprocess.run(
                                [
                                    ffmpeg_exe, "-y", "-i", safe_video_name,
                                    "-vf", f"subtitles={safe_sub_name},scale=trunc(iw/2)*2:trunc(ih/2)*2",
                                    "-pix_fmt", "yuv420p",
                                    "-c:v", "libx264", "-preset", "veryfast", "-crf", "22",
                                    "-c:a", "copy", out_video_name,
                                ],
                                cwd=temp_dir, check=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                            )
                            os.replace(out_video_path, file_path)
                            subtitle_note = f"with burned-in {lang_label} subtitles + {sub_ext} file"
                    except Exception as exc:
                        # Restore original MP4 if FFmpeg subtitle processing failed; .srt is still downloadable.
                        if not os.path.exists(file_path) and os.path.exists(os.path.join(temp_dir, "mv_input.mp4")):
                            os.replace(os.path.join(temp_dir, "mv_input.mp4"), file_path)
                        subtitle_note = f"video-only ({summarize_error(exc)}), {sub_ext} file ready separately"

            copy_to_custom_folder(file_path, cleaned_save_dir)
            log_download((info or {}).get("title", video_filename), (info or {}).get("uploader", ""), "", "YouTube MP4")
            return file_path, video_filename, media_type, subtitle_note, extra_sub_file

        raise HTTPException(status_code=400, detail="Invalid mode.")

    try:
        res_tuple = await asyncio.to_thread(process_job)
        if len(res_tuple) == 5:
            file_path, filename, media_type, subtitle_note, extra_sub_file = res_tuple
        else:
            file_path, filename, media_type, subtitle_note = res_tuple
            extra_sub_file = None
    except HTTPException:
        shutil.rmtree(temp_dir, ignore_errors=True)
        raise
    except yt_dlp.utils.DownloadError as exc:
        shutil.rmtree(temp_dir, ignore_errors=True)
        detail = str(exc).strip() or "The media download could not be completed."
        if "ffmpeg" in detail.lower():
            detail = f"{detail} Install FFmpeg and make sure it is available on PATH."
        raise HTTPException(status_code=400, detail=detail) from exc
    except (FileNotFoundError, RuntimeError) as exc:
        shutil.rmtree(temp_dir, ignore_errors=True)
        raise HTTPException(
            status_code=500,
            detail=summarize_error(exc),
        ) from exc
    except requests.exceptions.RequestException as exc:
        shutil.rmtree(temp_dir, ignore_errors=True)
        raise HTTPException(
            status_code=502,
            detail="Could not reach the media or metadata service. Check your internet connection and try again.",
        ) from exc
    except Exception as exc:
        shutil.rmtree(temp_dir, ignore_errors=True)
        raise HTTPException(status_code=500, detail=summarize_error(exc)) from exc

    cleanup_expired_ready_files()
    job_id = str(uuid.uuid4())
    READY_FILES[job_id] = {
        "path": file_path,
        "filename": filename,
        "media_type": media_type,
        "temp_root": temp_dir,
        "created_at": time.time(),
    }
    registered_ready = True

    subtitle_job_id = None
    subtitle_filename = None
    if extra_sub_file:
        sub_path, sub_name, sub_temp_root = extra_sub_file
        subtitle_job_id = str(uuid.uuid4())
        READY_FILES[subtitle_job_id] = {
            "path": sub_path,
            "filename": sub_name,
            "media_type": "text/plain; charset=utf-8",
            "temp_root": sub_temp_root,
            "created_at": time.time(),
        }
        subtitle_filename = sub_name

    return {
        "job_id": job_id,
        "filename": filename,
        "note": subtitle_note,
        "subtitle_job_id": subtitle_job_id,
        "subtitle_filename": subtitle_filename,
    }


@app.get("/api/file/{job_id}")
def get_ready_file(job_id: str, background_tasks: BackgroundTasks):
    info = READY_FILES.get(job_id)
    if not info or not os.path.exists(info["path"]):
        raise HTTPException(status_code=404, detail="File expired or not found.")
    temp_root = info.get("temp_root") or os.path.dirname(info["path"])
    READY_FILES.pop(job_id, None)
    background_tasks.add_task(shutil.rmtree, temp_root, True)
    return FileResponse(path=info["path"], filename=info["filename"], media_type=info["media_type"])
