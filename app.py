import asyncio
import json
import os
import re
import tempfile
import uuid
import zipfile
import requests
from bs4 import BeautifulSoup
from fastapi import FastAPI, HTTPException
from fastapi.responses import FileResponse, HTMLResponse, StreamingResponse
from pydantic import BaseModel
import yt_dlp
from mutagen.id3 import ID3, APIC, TIT2, TPE1, TPE2, TALB, TRCK, TCON, TDRC, ID3NoHeaderError

app = FastAPI()

# Temporary store for generated ZIP files ready for download
READY_ZIPS = {}

class PlaylistRequest(BaseModel):
    url: str

def get_spotify_tracks(playlist_url: str):
    clean_url = playlist_url.split("?")[0]
    embed_url = clean_url.replace("open.spotify.com/playlist/", "open.spotify.com/embed/playlist/")

    headers = {"User-Agent": "Mozilla/5.0"}
    res = requests.get(embed_url, headers=headers, timeout=15)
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
        except Exception as e:
            print(f"JSON parse fallback triggered: {e}")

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

def apply_id3_tags(mp3_path: str, meta: dict, fallback_track_num: int):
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

def download_single_track(track: dict, idx: int, mp3_dir: str):
    search_query = f"{track['title']} {track['artist']}".strip()
    meta = fetch_itunes_metadata(track["title"], track["artist"])
    clean_filename = re.sub(r'[\\/*?:"<>|]', "", track["title"]).strip() or f"Track_{idx}"

    final_base = os.path.join(mp3_dir, clean_filename)
    if os.path.exists(f"{final_base}.mp3"):
        final_base = os.path.join(mp3_dir, f"{clean_filename} ({idx})")

    ydl_opts = {
        "format": "bestaudio/best",
        "outtmpl": f"{final_base}.%(ext)s",
        "noplaylist": True,
        "quiet": True,
        "no_warnings": True,
        "postprocessors": [
            {
                "key": "FFmpegExtractAudio",
                "preferredcodec": "mp3",
                "preferredquality": "192",
            }
        ],
    }

    with yt_dlp.YoutubeDL(ydl_opts) as ydl:
        ydl.download([f"ytsearch1:{search_query} audio"])

    mp3_file = f"{final_base}.mp3"
    if os.path.exists(mp3_file):
        apply_id3_tags(mp3_file, meta, idx)
        return True
    return False

@app.get("/", response_class=HTMLResponse)
def serve_ui():
    with open("index.html", "r", encoding="utf-8") as f:
        return f.read()

@app.get("/stream-download")
async def stream_download(url: str):
    async def event_generator():
        try:
            playlist_name, tracks = await asyncio.to_thread(get_spotify_tracks, url)
        except HTTPException as e:
            yield f"data: {json.dumps({'type': 'error', 'message': e.detail})}\n\n"
            return
        except Exception as e:
            yield f"data: {json.dumps({'type': 'error', 'message': str(e)})}\n\n"
            return

        # Send initial playlist name & full song list to the UI
        yield f"data: {json.dumps({'type': 'init', 'playlist_name': playlist_name, 'tracks': tracks})}\n\n"

        temp_dir = tempfile.mkdtemp()
        # Create subfolder named after the playlist so extracting the ZIP creates that folder
        mp3_dir = os.path.join(temp_dir, playlist_name)
        os.makedirs(mp3_dir, exist_ok=True)

        for idx, track in enumerate(tracks):
            yield f"data: {json.dumps({'type': 'progress', 'index': idx, 'status': 'downloading'})}\n\n"
            try:
                success = await asyncio.to_thread(download_single_track, track, idx + 1, mp3_dir)
                status = "done" if success else "failed"
            except Exception as e:
                print(f"Error downloading {track['title']}: {e}")
                status = "failed"

            yield f"data: {json.dumps({'type': 'progress', 'index': idx, 'status': status})}\n\n"

        zip_path = os.path.join(temp_dir, f"{playlist_name}.zip")
        mp3_files = sorted([f for f in os.listdir(mp3_dir) if f.endswith(".mp3")])
        with zipfile.ZipFile(zip_path, "w", zipfile.ZIP_DEFLATED) as zipf:
            for file in mp3_files:
                # Put files inside a folder named after the playlist inside the ZIP
                zipf.write(os.path.join(mp3_dir, file), arcname=os.path.join(playlist_name, file))

        job_id = str(uuid.uuid4())
        READY_ZIPS[job_id] = {"path": zip_path, "filename": f"{playlist_name}.zip"}

        yield f"data: {json.dumps({'type': 'complete', 'job_id': job_id, 'filename': f'{playlist_name}.zip', 'count': len(mp3_files)})}\n\n"

    return StreamingResponse(event_generator(), media_type="text/event-stream")

@app.get("/get-zip/{job_id}")
def get_zip(job_id: str):
    info = READY_ZIPS.get(job_id)
    if not info or not os.path.exists(info["path"]):
        raise HTTPException(status_code=404, detail="ZIP file expired or not found.")
    return FileResponse(
        path=info["path"],
        filename=info["filename"],
        media_type="application/zip",
    )