from __future__ import annotations

from pathlib import Path
from typing import Any

from fastapi import APIRouter, HTTPException

from videodub.audit import report_project
from videodub.config import DEFAULT_WORDS_PER_SEC_BUDGET
from videodub.director import build_llm_input
from videodub.project import (
    atomic_write_json,
    ensure_project,
    now_iso,
    save_project,
    sha256_file,
)
from videodub.segment import (
    SegmentEditError,
    edit_project_segments,
    get_segments_with_tokens,
)

from ..schemas.api import SegmentEditRequest
from ..services.protection import (
    PathValidationError,
    ProtectionError,
    ensure_writable_project,
    project_write_lock,
    resolve_project_dir,
)

router = APIRouter(prefix="/api/projects/{project_id}/segments", tags=["segments"])


def _sync_director_llm_input_if_exists(
    project_dir: Path, segments_doc: dict[str, Any]
) -> bool:
    """若已完成导演 prep（存在 llm_input.json），同步更新 llm_input.json 与元信息。"""
    llm_input_path = project_dir / "director" / "llm_input.json"
    if not llm_input_path.is_file():
        return False
    project = ensure_project(project_dir)
    budget = float(
        project.get("config", {}).get(
            "words_per_sec_budget", DEFAULT_WORDS_PER_SEC_BUDGET
        )
    )
    segments = segments_doc.get("segments") or []
    audio_duration = float(segments_doc.get("audio_duration") or 0.0)
    llm_input = build_llm_input(project_dir, segments, budget, audio_duration)
    atomic_write_json(llm_input_path, llm_input)

    prep = project.setdefault("director", {}).setdefault("prep", {})
    prep["segment_count"] = len(segments)
    prep["segments_sha256"] = sha256_file(project_dir / "segments.json")
    prep["updated_at"] = now_iso()
    save_project(project_dir, project)
    return True


@router.get("")
def get_segments_detail(project_id: str) -> dict[str, Any]:
    try:
        project_dir = resolve_project_dir(project_id, must_exist=True)
        return get_segments_with_tokens(project_dir)
    except FileNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except SegmentEditError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except PathValidationError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.post("/edit")
def edit_segments(project_id: str, req: SegmentEditRequest) -> dict[str, Any]:
    try:
        project_dir = ensure_writable_project(project_id)
    except ProtectionError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    except PathValidationError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    if not project_dir.is_dir():
        raise HTTPException(status_code=404, detail=f"工程不存在: {project_id}")

    with project_write_lock(project_id):
        try:
            updated_doc = edit_project_segments(
                project_dir,
                op=req.op,
                seg_id=req.seg_id,
                split_speech_idx=req.split_speech_idx,
                split_char_idx=req.split_char_idx,
                zh=req.zh,
                start=req.start,
                end=req.end,
            )
        except SegmentEditError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

        report_text, audit_ok = report_project(project_dir)
        prep_synced = _sync_director_llm_input_if_exists(project_dir, updated_doc)
        enriched = get_segments_with_tokens(project_dir)

    return {
        "ok": True,
        "audit_ok": audit_ok,
        "prep_synced": prep_synced,
        "segments_report": report_text,
        "segments_data": enriched,
    }
