from __future__ import annotations

import json
import os
import shutil
import subprocess
from functools import lru_cache
from pathlib import Path
from typing import Any


class MediaError(RuntimeError):
    pass


@lru_cache(maxsize=None)
def resolve_tool(name: str) -> str:
    found = shutil.which(name)
    if found:
        return found
    candidates: list[Path] = []
    local_app_data = os.environ.get("LOCALAPPDATA")
    if local_app_data:
        candidates.append(
            Path(local_app_data) / "Microsoft" / "WinGet" / "Links" / f"{name}.exe"
        )
    candidates.extend(
        [
            Path(r"C:\ffmpeg\bin") / f"{name}.exe",
            Path(r"C:\Program Files\ffmpeg\bin") / f"{name}.exe",
        ]
    )
    for candidate in candidates:
        if candidate.is_file():
            return str(candidate)
    raise MediaError(
        f"找不到 {name}。请把 FFmpeg 的 bin 目录加入 PATH，或安装到常见目录。"
    )


def run(
    cmd: list[str],
    *,
    log_path: Path | None = None,
    timeout: int = 900,
) -> subprocess.CompletedProcess[str]:
    proc = subprocess.run(
        cmd,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
    )
    if log_path is not None:
        log_path.parent.mkdir(parents=True, exist_ok=True)
        log_path.write_text(
            " ".join(cmd) + "\n\n" + (proc.stdout or "") + "\n" + (proc.stderr or ""),
            encoding="utf-8",
        )
    if proc.returncode != 0:
        detail = ((proc.stderr or "") + "\n" + (proc.stdout or ""))[-4000:]
        raise MediaError(
            f"命令失败 (exit {proc.returncode}): {' '.join(cmd[:6])} ...\n{detail.strip()}"
        )
    return proc


def probe(path: Path) -> dict[str, Any]:
    proc = run(
        [
            resolve_tool("ffprobe"),
            "-v",
            "error",
            "-show_format",
            "-show_streams",
            "-of",
            "json",
            str(path),
        ],
        timeout=120,
    )
    return json.loads(proc.stdout)


def probe_duration(data: dict[str, Any]) -> float:
    fmt = data.get("format") or {}
    fmt_dur = _to_float(fmt.get("duration"))
    if fmt_dur is not None:
        return fmt_dur
    durations = [
        dur
        for stream in (data.get("streams") or [])
        if (dur := _to_float(stream.get("duration"))) is not None
    ]
    return max(durations) if durations else 0.0


def stream_summary(stream: dict[str, Any]) -> dict[str, Any]:
    tags = stream.get("tags") or {}
    return {
        "index": stream.get("index"),
        "codec_type": stream.get("codec_type"),
        "codec_name": stream.get("codec_name"),
        "duration": _to_float(stream.get("duration")),
        "sample_rate": _to_int(stream.get("sample_rate")),
        "channels": _to_int(stream.get("channels")),
        "channel_layout": stream.get("channel_layout"),
        "width": _to_int(stream.get("width")),
        "height": _to_int(stream.get("height")),
        "avg_frame_rate": stream.get("avg_frame_rate"),
        "language": tags.get("language"),
        "title": tags.get("title"),
    }


def probe_summary(data: dict[str, Any]) -> dict[str, Any]:
    fmt = data.get("format") or {}
    return {
        "format_name": fmt.get("format_name"),
        "duration": probe_duration(data),
        "size": _to_int(fmt.get("size")),
        "bit_rate": _to_int(fmt.get("bit_rate")),
        "streams": [stream_summary(s) for s in data.get("streams") or []],
    }


def decode_check(path: Path, *, timeout: int = 900) -> tuple[bool, str]:
    proc = subprocess.run(
        [
            resolve_tool("ffmpeg"),
            "-v",
            "error",
            "-nostdin",
            "-i",
            str(path),
            "-f",
            "null",
            "-",
        ],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
    )
    message = (proc.stderr or "").strip()
    return proc.returncode == 0, message


def encode_wav_to_mp3(
    wav_path: Path,
    mp3_path: Path,
    *,
    bitrate: str = "192k",
    timeout: int = 180,
) -> Path:
    """统一将 WAV 编码为 MP3（全项目唯一 MP3 编码入口）。"""
    ffmpeg = resolve_tool("ffmpeg")
    mp3_path.parent.mkdir(parents=True, exist_ok=True)
    run(
        [
            ffmpeg,
            "-y",
            "-hide_banner",
            "-nostdin",
            "-i",
            str(wav_path),
            "-c:a",
            "libmp3lame",
            "-b:a",
            bitrate,
            str(mp3_path),
        ],
        timeout=timeout,
    )
    return mp3_path


def format_size(size: int | None) -> str:
    if not size:
        return "0 B"
    value = float(size)
    for unit in ("B", "KB", "MB", "GB"):
        if value < 1024 or unit == "GB":
            return f"{value:.1f} {unit}"
        value /= 1024
    return f"{value:.1f} GB"


def _to_float(value: Any) -> float | None:
    try:
        return float(value) if value is not None else None
    except (TypeError, ValueError):
        return None


def _to_int(value: Any) -> int | None:
    try:
        return int(value) if value is not None else None
    except (TypeError, ValueError):
        return None
