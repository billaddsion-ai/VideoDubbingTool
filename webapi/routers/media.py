from __future__ import annotations

import mimetypes
from pathlib import Path
from typing import Any

from fastapi import APIRouter, File, HTTPException, Request, UploadFile
from fastapi.responses import FileResponse, StreamingResponse

from videodub.project import rel_path

from ..services.protection import (
    PathValidationError,
    ProtectionError,
    ensure_writable_project,
    resolve_project_dir,
    safe_resolve_under,
)

router = APIRouter(prefix="/api/projects/{project_id}/media", tags=["media"])

_CHUNK_SIZE = 1024 * 1024  # 1 MiB


def _guess_media_type(path: Path) -> str:
    ext = path.suffix.lower()
    if ext == ".mp4":
        return "video/mp4"
    if ext == ".mp3":
        return "audio/mpeg"
    if ext == ".wav":
        return "audio/wav"
    if ext == ".srt":
        return "text/plain; charset=utf-8"
    if ext in {".md", ".txt", ".json"}:
        return "text/plain; charset=utf-8"
    guessed, _ = mimetypes.guess_type(str(path))
    return guessed or "application/octet-stream"


@router.get("/stream/{rel_file:path}")
def stream_project_file(project_id: str, rel_file: str, request: Request):
    """支持 HTTP 206 Partial Content Range 的音视频流端点，保证播放器秒拖进度条。"""
    try:
        project_dir = resolve_project_dir(project_id, must_exist=True)
        target = safe_resolve_under(project_dir, rel_file)
    except FileNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except PathValidationError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    if not target.is_file():
        raise HTTPException(status_code=404, detail=f"媒体文件不存在: {rel_file}")

    file_size = target.stat().st_size
    media_type = _guess_media_type(target)
    range_header = request.headers.get("range")

    if not range_header or not range_header.startswith("bytes="):
        return FileResponse(
            path=target,
            media_type=media_type,
            headers={"Accept-Ranges": "bytes"},
        )

    range_spec = range_header[6:].split(",")[0].strip()
    start_str, _, end_str = range_spec.partition("-")
    try:
        if start_str == "":
            length = int(end_str)
            start = max(0, file_size - length)
            end = file_size - 1
        else:
            start = int(start_str)
            end = int(end_str) if end_str else file_size - 1
    except ValueError as exc:
        raise HTTPException(status_code=416, detail="非法 Range 请求头") from exc

    if start < 0 or start >= file_size or end < start:
        raise HTTPException(
            status_code=416,
            detail="Range 超出文件范围",
            headers={"Content-Range": f"bytes */{file_size}"},
        )
    end = min(end, file_size - 1)
    content_length = end - start + 1

    def _iter_range():
        with target.open("rb") as handle:
            handle.seek(start)
            remaining = content_length
            while remaining > 0:
                chunk = handle.read(min(_CHUNK_SIZE, remaining))
                if not chunk:
                    break
                remaining -= len(chunk)
                yield chunk

    return StreamingResponse(
        _iter_range(),
        status_code=206,
        media_type=media_type,
        headers={
            "Content-Range": f"bytes {start}-{end}/{file_size}",
            "Accept-Ranges": "bytes",
            "Content-Length": str(content_length),
        },
    )


@router.get("/download/{rel_file:path}")
def download_project_file(project_id: str, rel_file: str) -> FileResponse:
    try:
        project_dir = resolve_project_dir(project_id, must_exist=True)
        target = safe_resolve_under(project_dir, rel_file)
    except FileNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except PathValidationError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    if not target.is_file():
        raise HTTPException(status_code=404, detail=f"文件不存在: {rel_file}")
    return FileResponse(
        path=target,
        media_type=_guess_media_type(target),
        filename=target.name,
    )


@router.post("/upload")
async def upload_project_file(
    project_id: str,
    file: UploadFile = File(...),
) -> dict[str, Any]:
    """支持网页拖放上传音频/视频/JSON 到工程 uploads/ 目录并返回绝对路径。"""
    try:
        project_dir = ensure_writable_project(project_id)
    except ProtectionError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    except PathValidationError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    uploads_dir = project_dir / "uploads"
    uploads_dir.mkdir(parents=True, exist_ok=True)
    safe_name = Path(file.filename or "upload.bin").name
    lower_name = safe_name.lower()
    if (
        not safe_name
        or safe_name in {".", ".."}
        or safe_name.startswith(".")
        or lower_name == ".env"
        or lower_name.startswith(".env.")
        or lower_name.endswith(".bytes.json")
    ):
        raise HTTPException(status_code=400, detail="非法上传文件名")
    target = uploads_dir / safe_name

    tmp = target.with_name(target.name + ".tmp")
    size = 0
    with tmp.open("wb") as handle:
        while True:
            chunk = await file.read(_CHUNK_SIZE)
            if not chunk:
                break
            handle.write(chunk)
            size += len(chunk)
    tmp.replace(target)
    return {
        "filename": safe_name,
        "path": str(target.resolve()),
        "rel_path": rel_path(project_dir, target),
        "size": size,
    }
