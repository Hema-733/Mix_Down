import json
import os
import re
import tempfile
import zipfile
import requests
from bs4 import BeautifulSoup
from fastapi import FastAPI, HTTPException
from fastapi.responses import FileResponse, HTMLResponse
from pydantic import BaseModel
import yt_dlp

app = FastAPI()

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

    # Primary method: parse Spotify's structured __NEXT_DATA__ JSON
    next_data = soup.find("script", id="__NEXT_DATA__")
    if next_data and next_data.string:
        try:
            data = json.loads(next_data.string)
            entity = data["props"]["pageProps"]["state"]["data"]["entity"]
            playlist_name = entity.get("name") or entity.get("title") or playlist_name
            for item in entity.get("trackList", []):
                title = item.get("title", "").strip()
                artist = item.get("subtitle", "").strip()
                if title:
                    tracks.append(f"{title} - {artist}" if artist else title)
        except Exception as e:
            print(f"JSON parse fallback triggered: {e}")

    # Fallback method if __NEXT_DATA__ layout changes
    if not tracks:
        for row in soup.select('[data-testid="tracklist-row"]'):
            spans = [s.get_text(strip=True) for s in row.find_all(["a", "span"]) if s.get_text(strip=True)]
            if len(spans) >= 2:
                tracks.append(f"{spans[0]} - {spans[1]}")
            elif spans:
                tracks.append(spans[0])

    playlist_name = re.sub(r'[\\/*?:"<>|]', "", playlist_name).strip() or "Spotify_Playlist"
    # Keep exact order while removing true duplicates
    tracks = list(dict.fromkeys(tracks))

    if not tracks:
        raise HTTPException(status_code=400, detail="No tracks found. Check that the playlist is public.")

    print(f"\nFound {len(tracks)} tracks in '{playlist_name}': {tracks}")
    return playlist_name, tracks

@app.get("/", response_class=HTMLResponse)
def serve_ui():
    with open("index.html", "r", encoding="utf-8") as f:
        return f.read()

@app.post("/download-zip")
def download_playlist_zip(req: PlaylistRequest):
    playlist_name, tracks = get_spotify_tracks(req.url)
    temp_dir = tempfile.mkdtemp()
    mp3_dir = os.path.join(temp_dir, "songs")
    os.makedirs(mp3_dir, exist_ok=True)

    for idx, query in enumerate(tracks, start=1):
        print(f"[{idx}/{len(tracks)}] Downloading: {query}")
        ydl_opts = {
            "format": "bestaudio/best",
            "outtmpl": os.path.join(mp3_dir, f"{idx:02d} - %(title)s.%(ext)s"),
            "noplaylist": True,
            "quiet": True,
            "no_warnings": True,
            "writethumbnail": True,
            "postprocessors": [
                {
                    "key": "FFmpegExtractAudio",
                    "preferredcodec": "mp3",
                    "preferredquality": "192",
                },
                {"key": "EmbedThumbnail"},
                {"key": "FFmpegMetadata"},
            ],
        }
        try:
            with yt_dlp.YoutubeDL(ydl_opts) as ydl:
                ydl.download([f"ytsearch1:{query} audio"])
        except Exception as e:
            print(f"Skipped '{query}': {e}")

    zip_path = os.path.join(temp_dir, f"{playlist_name}.zip")
    mp3_files = sorted([f for f in os.listdir(mp3_dir) if f.endswith(".mp3")])
    with zipfile.ZipFile(zip_path, "w", zipfile.ZIP_DEFLATED) as zipf:
        for file in mp3_files:
            zipf.write(os.path.join(mp3_dir, file), arcname=file)

    print(f"Finished! Packed {len(mp3_files)}/{len(tracks)} MP3s into {playlist_name}.zip\n")
    return FileResponse(
        path=zip_path,
        filename=f"{playlist_name}.zip",
        media_type="application/zip",
    )