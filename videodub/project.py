from __future__ import annotations

import hashlib
import json
import os
import threading
import time
import uuid
from datetime import datetime
from pathlib import Path
from typing import Any

from .config import (
    DEFAULT_SEGMENT,
    DEFAULT_STT,
    DEFAULT_WORDS_PER_SEC_BUDGET,
    load_voice_id,
)


def now_iso() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


def _unique_tmp_path(path: Path) -> Path:
    suffix = f".{path.name}.{os.getpid()}.{threading.get_ident()}.{uuid.uuid4().hex[:8]}.tmp"
    return path.with_name(suffix)


def _replace_with_retry(tmp: Path, target: Path, *, max_attempts: int = 4) -> None:
    for attempt in range(max_attempts):
        try:
            os.replace(tmp, target)
            return
        except PermissionError:
            if attempt + 1 >= max_attempts:
                raise
            time.sleep(0.015 * (attempt + 1))


def atomic_write_bytes(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = _unique_tmp_path(path)
    try:
        tmp.write_bytes(data)
        _replace_with_retry(tmp, path)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise


def atomic_write_text(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = _unique_tmp_path(path)
    try:
        tmp.write_text(content, encoding="utf-8")
        _replace_with_retry(tmp, path)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise


def atomic_write_json(path: Path, data: Any) -> None:
    atomic_write_text(
        path,
        json.dumps(data, ensure_ascii=False, indent=2) + "\n",
    )


def load_json(path: Path) -> Any:
    return json.loads(path.read_text(encoding="utf-8"))


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def ensure_project(project_dir: Path, source: Path | None = None) -> dict[str, Any]:
    project_dir = project_dir.resolve()
    for name in ("media", "stt", "reports"):
        (project_dir / name).mkdir(parents=True, exist_ok=True)

    path = project_dir / "project.json"
    if path.exists():
        project = load_json(path)
    else:
        project = {
            "project_id": project_dir.name,
            "created_at": now_iso(),
            "updated_at": now_iso(),
            "status": "created",
            "source": {"mkv": None, "size": None, "mtime": None},
            "config": {
                "voice_id": None,
                "words_per_sec_budget": DEFAULT_WORDS_PER_SEC_BUDGET,
                "keyterms": [],
                "stt": dict(DEFAULT_STT),
                "segment": dict(DEFAULT_SEGMENT),
            },
            "media": {},
            "stt": {},
            "segments": {},
        }

    if not project.get("config", {}).get("voice_id"):
        try:
            project.setdefault("config", {})["voice_id"] = load_voice_id()
        except RuntimeError:
            pass

    if source is not None:
        source = source.resolve()
        if not source.is_file():
            raise FileNotFoundError(f"源视频不存在: {source}")
        stat = source.stat()
        project["source"] = {
            "mkv": str(source),
            "size": stat.st_size,
            "mtime": datetime.fromtimestamp(stat.st_mtime)
            .astimezone()
            .isoformat(timespec="seconds"),
        }
    save_project(project_dir, project)
    return project


def save_project(project_dir: Path, project: dict[str, Any]) -> None:
    project["updated_at"] = now_iso()
    atomic_write_json(project_dir / "project.json", project)


def rel_path(project_dir: Path, path: Path) -> str:
    return path.resolve().relative_to(project_dir.resolve()).as_posix()


def abs_path(project_dir: Path, relative: str) -> Path:
    return (project_dir / relative).resolve()
