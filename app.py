import asyncio
import csv
import io
import json
import os
import re
import shutil
import sqlite3
import tempfile
import uuid
import zipfile
from datetime import datetime
import requests
from bs4 import BeautifulSoup
from fastapi import FastAPI, HTTPException, Header
from fastapi.responses import FileResponse, HTMLResponse, Response, StreamingResponse
from pydantic import BaseModel
import yt_dlp
from mutagen.id3 import ID3, APIC, TIT2, TPE1, TPE2, TALB, TRCK, TCON, TDRC, ID3NoHeaderError

app = FastAPI()

VALID_USERNAME = os.getenv("APP_USERNAME", "hema")
VALID_PASSWORD = os.getenv("APP_PASSWORD", "1234")
DB_PATH = "history.db"

ACTIVE_TOKENS = set()
READY_FILES = {}

class LoginRequest(BaseModel):
    username: str
    password: str

class SingleDownloadRequest(BaseModel):
    url: str
    mode: str
    save_dir: str = ""

class NoteRequest(BaseModel):
    content: str

# --- SQLITE DATABASE ---
def init_db():
    with sqlite3.connect(DB_PATH) as conn:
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
            CREATE TABLE IF NOT EXISTS notes (
                id INTEGER PRIMARY KEY CHECK (id = 1),
                content TEXT DEFAULT ''
            )
        """)
        conn.execute("INSERT OR IGNORE INTO notes (id, content) VALUES (1, '')")

init_db()

def log_download(title: str, artist: str = "", album: str = "", source: str = "Spotify"):
    now_str = datetime.now().strftime("%Y-%m-%d %H:%M")
    t_clean = title.strip()
    a_clean = artist.strip()
    with sqlite3.connect(DB_PATH) as conn:
        cur = conn.cursor()
        cur.execute(
            "SELECT id, count FROM downloads WHERE LOWER(title) = LOWER(?) AND LOWER(artist) = LOWER(?)",
            (t_clean, a_clean),
        )
        row = cur.fetchone()
        if row:
            cur.execute(
                "UPDATE downloads SET count = ?, last_downloaded = ?, album = COALESCE(NULLIF(?, ''), album) WHERE id = ?",
                (row[1] + 1, now_str, album.strip(), row[0]),
            )
        else:
            cur.execute(
                "INSERT INTO downloads (title, artist, album, source, count, last_downloaded) VALUES (?, ?, ?, ?, 1, ?)",
                (t_clean, a_clean, album.strip(), source, now_str),
            )

def verify_token(token: str):
    if not token or token not in ACTIVE_TOKENS:
        raise HTTPException(status_code=401, detail="Unauthorized. Please log in again.")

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
                title = item.get("title", "").strip()
                artist = item.get("subtitle", "").strip()
                if title:
                    tracks.append({"title": title, "artist": artist, "playlist_index": idx})
        except Exception:
            pass

    if not tracks:
        for idx, row in enumerate(soup.select('[data-testid="tracklist-row"]'), start=1):
            spans = [s.get_text(strip=True) for s in row.find_all(["a", "span"]) if s.get_text(strip=True)]
            if spans:
                tracks.append({
                    "title": spans[0],
                    "artist": spans[1] if len(spans) >= 2 else "",
                    "playlist_index": idx
                })

    playlist_name = re.sub(r'[\\/*?:"<>|]', "", playlist_name).strip() or "Spotify_Playlist"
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
            title = (entity.get("name") or entity.get("title") or "").strip()
            artists = [a.get("name", "") for a in entity.get("artists", []) if a.get("name")]
            artist = ", ".join(artists) or entity.get("subtitle", "").strip()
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
    return {"title": title, "artist": artist, "album": "", "album_artist": artist, "track_num": "", "track_count": "", "genre": "", "year": "", "art_url": ""}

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

def download_spotify_mp3(track: dict, idx: int, out_dir: str):
    search_query = f"{track['title']} {track['artist']}".strip()
    meta = fetch_itunes_metadata(track["title"], track["artist"])
    clean_filename = re.sub(r'[\\/*?:"<>|]', "", track["title"]).strip() or f"Track_{idx}"

    final_base = os.path.join(out_dir, clean_filename)
    if os.path.exists(f"{final_base}.mp3"):
        final_base = os.path.join(out_dir, f"{clean_filename} ({idx})")

    ydl_opts = {
        "format": "bestaudio/best",
        "outtmpl": f"{final_base}.%(ext)s",
        "noplaylist": True,
        "quiet": True,
        "no_warnings": True,
        "postprocessors": [{"key": "FFmpegExtractAudio", "preferredcodec": "mp3", "preferredquality": "192"}],
    }

    with yt_dlp.YoutubeDL(ydl_opts) as ydl:
        ydl.download([f"ytsearch1:{search_query} audio"])

    mp3_file = f"{final_base}.mp3"
    if os.path.exists(mp3_file):
        apply_id3_tags(mp3_file, meta, idx)
        log_download(meta["title"], meta["artist"], meta["album"], "Spotify")
        return mp3_file
    return None

def copy_to_custom_folder(source_path: str, save_dir: str, subfolder: str = ""):
    if not save_dir or not save_dir.strip():
        return
    target_dir = os.path.join(save_dir.strip(), subfolder) if subfolder else save_dir.strip()
    os.makedirs(target_dir, exist_ok=True)
    shutil.copy2(source_path, os.path.join(target_dir, os.path.basename(source_path)))

# --- API ROUTES ---
@app.get("/", response_class=HTMLResponse)
def serve_ui():
    with open("index.html", "r", encoding="utf-8") as f:
        return f.read()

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
    with sqlite3.connect(DB_PATH) as conn:
        # Unified Audio Stats: Spotify + YouTube MP3 (everything except YouTube MP4)
        songs_count = conn.execute(
            "SELECT COUNT(*) FROM downloads WHERE source != 'YouTube MP4'"
        ).fetchone()[0]

        videos_unique = conn.execute(
            "SELECT COUNT(*) FROM downloads WHERE source = 'YouTube MP4'"
        ).fetchone()[0]

        duplicates_count = conn.execute(
            "SELECT COUNT(*) FROM downloads WHERE count > 1"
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
        "artists_count": artists_count,
        "top_artist": top_artist_row[0] if top_artist_row else "None yet",
        "top_artist_songs": top_artist_row[1] if top_artist_row else 0,
        "note": note_row[0] if note_row else ""
    }

@app.get("/api/history")
def get_history(response: Response, x_token: str = Header(default="")):
    verify_token(x_token)
    response.headers["Cache-Control"] = "no-store"
    with sqlite3.connect(DB_PATH) as conn:
        rows = conn.execute("""
            SELECT title, artist, album, source, count, last_downloaded
            FROM downloads
            ORDER BY last_downloaded DESC, id DESC
        """).fetchall()
    return [
        {
            "title": row[0],
            "artist": row[1],
            "album": row[2],
            "source": row[3],
            "count": row[4],
            "last_downloaded": row[5],
        }
        for row in rows
    ]

@app.get("/api/history/export")
def export_history(token: str):
    verify_token(token)
    output = io.StringIO(newline="")
    writer = csv.writer(output)
    writer.writerow(["Title", "Artist", "Album", "Source", "Count", "Last Downloaded"])
    with sqlite3.connect(DB_PATH) as conn:
        writer.writerows(conn.execute("""
            SELECT title, artist, album, source, count, last_downloaded
            FROM downloads
            ORDER BY last_downloaded DESC, id DESC
        """))
    return Response(
        content=output.getvalue(),
        media_type="text/csv; charset=utf-8",
        headers={
            "Content-Disposition": 'attachment; filename="download-history.csv"',
            "Cache-Control": "no-store",
        },
    )

@app.get("/api/stream-playlist")
async def stream_playlist(url: str, token: str, save_dir: str = ""):
    async def event_generator():
        try:
            verify_token(token)
            yield ": connected\n\n"

            async def keep_alive(task):
                while not task.done():
                    done, _ = await asyncio.wait({task}, timeout=15)
                    if not done:
                        yield ": keepalive\n\n"

            playlist_task = asyncio.create_task(asyncio.to_thread(get_spotify_playlist, url))
            async for heartbeat in keep_alive(playlist_task):
                yield heartbeat
            playlist_name, tracks = await playlist_task
        except HTTPException as e:
            yield f"data: {json.dumps({'type': 'error', 'message': e.detail})}\n\n"
            return
        except Exception as e:
            yield f"data: {json.dumps({'type': 'error', 'message': str(e)})}\n\n"
            return

        yield f"data: {json.dumps({'type': 'init', 'playlist_name': playlist_name, 'tracks': tracks})}\n\n"

        temp_dir = tempfile.mkdtemp()
        mp3_dir = os.path.join(temp_dir, playlist_name)
        os.makedirs(mp3_dir, exist_ok=True)

        for idx, track in enumerate(tracks):
            yield f"data: {json.dumps({'type': 'progress', 'index': idx, 'status': 'downloading'})}\n\n"
            try:
                download_task = asyncio.create_task(
                    asyncio.to_thread(download_spotify_mp3, track, idx + 1, mp3_dir)
                )
                async for heartbeat in keep_alive(download_task):
                    yield heartbeat
                mp3_path = await download_task
                if mp3_path:
                    copy_task = asyncio.create_task(
                        asyncio.to_thread(copy_to_custom_folder, mp3_path, save_dir, playlist_name)
                    )
                    async for heartbeat in keep_alive(copy_task):
                        yield heartbeat
                    await copy_task
                    status = "done"
                else:
                    status = "failed"
            except Exception:
                status = "failed"

            yield f"data: {json.dumps({'type': 'progress', 'index': idx, 'status': status})}\n\n"

        try:
            zip_path = os.path.join(temp_dir, f"{playlist_name}.zip")
            mp3_files = sorted([f for f in os.listdir(mp3_dir) if f.endswith(".mp3")])

            def create_zip():
                with zipfile.ZipFile(zip_path, "w", zipfile.ZIP_DEFLATED) as zipf:
                    for file in mp3_files:
                        zipf.write(os.path.join(mp3_dir, file), arcname=os.path.join(playlist_name, file))

            zip_task = asyncio.create_task(asyncio.to_thread(create_zip))
            async for heartbeat in keep_alive(zip_task):
                yield heartbeat
            await zip_task

            job_id = str(uuid.uuid4())
            READY_FILES[job_id] = {
                "path": zip_path,
                "filename": f"{playlist_name}.zip",
                "media_type": "application/zip",
            }

            yield f"data: {json.dumps({'type': 'complete', 'job_id': job_id, 'filename': f'{playlist_name}.zip', 'count': len(mp3_files)})}\n\n"
        except Exception as e:
            yield f"data: {json.dumps({'type': 'error', 'message': f'Could not create playlist ZIP: {e}'})}\n\n"

    return StreamingResponse(
        event_generator(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )

@app.post("/api/download-single")
async def download_single(req: SingleDownloadRequest, x_token: str = Header(default="")):
    verify_token(x_token)
    temp_dir = tempfile.mkdtemp()

    def process_job():
        if req.mode == "spotify_track":
            track = get_spotify_single_track(req.url)
            file_path = download_spotify_mp3(track, 1, temp_dir)
            if not file_path:
                raise HTTPException(status_code=400, detail="Failed to download track.")
            copy_to_custom_folder(file_path, req.save_dir)
            return file_path, os.path.basename(file_path), "audio/mpeg"

        elif req.mode == "yt_audio":
            ydl_opts = {
                "format": "bestaudio/best",
                "outtmpl": os.path.join(temp_dir, "%(title)s.%(ext)s"),
                "noplaylist": True,
                "quiet": True,
                "no_warnings": True,
                "postprocessors": [{"key": "FFmpegExtractAudio", "preferredcodec": "mp3", "preferredquality": "192"}],
            }
            with yt_dlp.YoutubeDL(ydl_opts) as ydl:
                info = ydl.extract_info(req.url, download=True)
            files = [f for f in os.listdir(temp_dir) if f.endswith(".mp3")]
            if not files:
                raise HTTPException(status_code=400, detail="YouTube audio download failed.")
            file_path = os.path.join(temp_dir, files[0])
            copy_to_custom_folder(file_path, req.save_dir)
            log_download(info.get("title", files[0]), info.get("uploader", ""), "", "YouTube MP3")
            return file_path, files[0], "audio/mpeg"

        elif req.mode == "yt_video":
            ydl_opts = {
                "format": "bestvideo[ext=mp4]+bestaudio[ext=m4a]/best[ext=mp4]/best",
                "outtmpl": os.path.join(temp_dir, "%(title)s.%(ext)s"),
                "merge_output_format": "mp4",
                "noplaylist": True,
                "quiet": True,
                "no_warnings": True,
            }
            with yt_dlp.YoutubeDL(ydl_opts) as ydl:
                info = ydl.extract_info(req.url, download=True)
            files = [f for f in os.listdir(temp_dir) if f.endswith(".mp4")]
            if not files:
                raise HTTPException(status_code=400, detail="YouTube video download failed.")
            file_path = os.path.join(temp_dir, files[0])
            copy_to_custom_folder(file_path, req.save_dir)
            log_download(info.get("title", files[0]), info.get("uploader", ""), "", "YouTube MP4")
            return file_path, files[0], "video/mp4"

        raise HTTPException(status_code=400, detail="Invalid mode.")

    file_path, filename, media_type = await asyncio.to_thread(process_job)
    job_id = str(uuid.uuid4())
    READY_FILES[job_id] = {"path": file_path, "filename": filename, "media_type": media_type}
    return {"job_id": job_id, "filename": filename}

@app.get("/api/file/{job_id}")
def get_ready_file(job_id: str):
    info = READY_FILES.get(job_id)
    if not info or not os.path.exists(info["path"]):
        raise HTTPException(status_code=404, detail="File expired or not found.")
    return FileResponse(path=info["path"], filename=info["filename"], media_type=info["media_type"])