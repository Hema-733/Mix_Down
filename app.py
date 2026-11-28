import os
import shutil
import tempfile
import zipfile

from fastapi import FastAPI, File, HTTPException, UploadFile
from fastapi.responses import FileResponse, HTMLResponse
from starlette.background import BackgroundTask

app = FastAPI()

AUDIO_EXTENSIONS = {
    ".aac",
    ".aif",
    ".aiff",
    ".alac",
    ".ape",
    ".flac",
    ".m4a",
    ".mp3",
    ".ogg",
    ".opus",
    ".wav",
    ".wma",
}


@app.get("/", response_class=HTMLResponse)
def serve_ui():
    with open("index.html", "r", encoding="utf-8") as file:
        return file.read()


@app.post("/download-zip")
def download_audio_zip(files: list[UploadFile] = File(...)):
    if not files:
        raise HTTPException(status_code=400, detail="Select at least one audio file.")

    archive_names = []
    used_names = set()
    for uploaded_file in files:
        filename = (uploaded_file.filename or "").replace("\\", "/").rsplit("/", 1)[-1].strip()
        extension = os.path.splitext(filename)[1].lower()
        if not filename or "\x00" in filename or extension not in AUDIO_EXTENSIONS:
            raise HTTPException(
                status_code=400,
                detail=f"Unsupported audio file: {uploaded_file.filename or 'unnamed file'}",
            )

        stem, suffix = os.path.splitext(filename)
        archive_name = filename
        duplicate_number = 2
        while archive_name.casefold() in used_names:
            archive_name = f"{stem} ({duplicate_number}){suffix}"
            duplicate_number += 1
        used_names.add(archive_name.casefold())
        archive_names.append(archive_name)

    with tempfile.NamedTemporaryFile(suffix=".zip", delete=False) as archive_file:
        archive_path = archive_file.name

    with zipfile.ZipFile(archive_path, "w", zipfile.ZIP_DEFLATED) as archive:
        for uploaded_file, archive_name in zip(files, archive_names):
            with archive.open(archive_name, "w") as archive_entry:
                shutil.copyfileobj(uploaded_file.file, archive_entry)

    return FileResponse(
        path=archive_path,
        filename="audio_files.zip",
        media_type="application/zip",
        background=BackgroundTask(os.remove, archive_path),
    )
