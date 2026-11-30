from __future__ import annotations

from pathlib import Path
from typing import Any

from fastapi import APIRouter, HTTPException

from videodub.extract import ensure_separated_sfx_bgm
from videodub.media import probe, probe_summary
from videodub.project import ensure_project, load_json, rel_path
from videodub.tts_edl import has_custom_video_edits

from ..schemas.api import CloneProjectRequest, CreateProjectRequest, ProbePathRequest
from ..services.protection import (
    PROJECTS_ROOT,
    PathValidationError,
    ProtectionError,
    clone_project_workspace,
    ensure_writable_project,
    is_protected_project,
    project_write_lock,
    resolve_project_dir,
    validate_external_media_path,
)

router = APIRouter(prefix="/api/projects", tags=["projects"])


def _safe_load_json(path: Path) -> Any | None:
    if not path.is_file():
        return None
    try:
        return load_json(path)
    except Exception:
        return None


def _discover_builds(project_dir: Path, project_doc: dict[str, Any]) -> list[dict[str, Any]]:
    output_dir = project_dir / "output"
    registered = project_doc.get("tts_builds") or {}
    names: list[str] = []
    if output_dir.is_dir():
        for child in sorted(output_dir.iterdir()):
            if child.is_dir():
                names.append(child.name)
    for reg_name in registered:
        if reg_name not in names and (output_dir / reg_name).is_dir():
            names.append(reg_name)

    builds: list[dict[str, Any]] = []
    for name in names:
        bdir = output_dir / name
        manifest = _safe_load_json(bdir / "tts_manifest.json") or {}
        qa = _safe_load_json(bdir / "07_agent_review" / "qa_report.json")
        unnatural = _safe_load_json(bdir / "07_agent_review" / "unnatural_segments.json")
        manual_edl = bdir / "08_manual_edit" / "timeline_edl.json"
        agent_refined_mp4 = bdir / "07_agent_review" / "refined" / "final.mp4"
        agent_refined_mix = bdir / "07_agent_review" / "refined" / "mix" / "mix_voice_and_sfx.mp3"
        manual_mp4 = bdir / "08_manual_edit" / "final.mp4"
        manual_mix = bdir / "08_manual_edit" / "mix" / "mix_voice_and_sfx.mp3"
        init_edl = bdir / "04_timeline_aligned" / "timeline_edl.json"
        init_voice_mp3 = bdir / "04_timeline_aligned" / "voice_timeline_calibrated.mp3"
        init_voice_wav = bdir / "04_timeline_aligned" / "voice_timeline_calibrated.wav"
        init_mix_mp3 = bdir / "05_sfx_mix" / "mix_voice_and_sfx.mp3"
        init_mix_wav = bdir / "05_sfx_mix" / "mix_voice_and_sfx.wav"
        init_srt = bdir / "06_final_mux" / "final.srt"
        init_mp4 = bdir / "06_final_mux" / "final.mp4"
        raw_mp3 = bdir / "02_dialogue_raw" / "raw_dialogue.mp3"
        init_sfx_mp3 = bdir / "05_sfx_mix" / "sfx_only.mp3"
        agent_sfx_mp3 = bdir / "07_agent_review" / "refined" / "mix" / "sfx_only.mp3"
        manual_sfx_mp3 = bdir / "08_manual_edit" / "mix" / "sfx_only.mp3"
        track2_sfx_wav = project_dir / "media" / "track2_sfx.wav"
        legacy_sfx_wav = project_dir / "media" / "track2_3_sfx.wav"

        def _rel_if(p: Path) -> str | None:
            return rel_path(project_dir, p) if p.is_file() else None

        has_agent_refined = (bdir / "07_agent_review" / "timeline_edl_refined.json").is_file()
        has_manual_edl = manual_edl.is_file()
        has_edited = has_manual_edl or has_agent_refined
        edited_source = "manual" if has_manual_edl else ("agent" if has_agent_refined else None)

        initial_sfx_rel = (
            _rel_if(init_sfx_mp3)
            or _rel_if(track2_sfx_wav)
            or _rel_if(legacy_sfx_wav)
        )
        agent_voice_rel = _rel_if(
            bdir / "07_agent_review" / "refined" / "voice_timeline_calibrated.mp3"
        )
        agent_srt_rel = _rel_if(bdir / "07_agent_review" / "refined" / "final.srt")
        agent_mp4_rel = _rel_if(agent_refined_mp4)
        manual_voice_rel = _rel_if(
            bdir / "08_manual_edit" / "voice_timeline_calibrated.mp3"
        )
        manual_srt_rel = _rel_if(bdir / "08_manual_edit" / "final.srt")
        manual_mp4_rel = _rel_if(manual_mp4)

        edited_voice_rel = manual_voice_rel or agent_voice_rel
        edited_srt_rel = manual_srt_rel or agent_srt_rel
        edited_mp4_rel = manual_mp4_rel or agent_mp4_rel
        edited_sfx_rel = _rel_if(manual_sfx_mp3) or _rel_if(agent_sfx_mp3)
        if edited_sfx_rel is None and (edited_voice_rel or edited_mp4_rel):
            # 若剪辑版此前已渲染但未改视频轨，直接回退纯游戏音效（不含 BGM）
            edited_edl_doc = (
                _safe_load_json(manual_edl)
                if has_manual_edl
                else _safe_load_json(bdir / "07_agent_review" / "timeline_edl_refined.json")
            )
            has_vid_edits = bool(
                isinstance(edited_edl_doc, dict)
                and has_custom_video_edits(edited_edl_doc)
            )
            if not has_vid_edits:
                edited_sfx_rel = _rel_if(track2_sfx_wav) or _rel_if(init_sfx_mp3) or _rel_if(legacy_sfx_wav)

        builds.append(
            {
                "name": name,
                "created_at": manifest.get("created_at") or (registered.get(name) or {}).get("created_at"),
                "script": manifest.get("script") or (registered.get(name) or {}).get("script"),
                "mode": manifest.get("mode") or (registered.get(name) or {}).get("mode"),
                "model_id": manifest.get("model_id"),
                "voice_id": manifest.get("voice_id"),
                "turn_count": manifest.get("turn_count"),
                "counts": manifest.get("counts") or {},
                "global_gain_db": manifest.get("global_gain_db"),
                "has_initial_edl": init_edl.is_file(),
                "has_agent_review": qa is not None,
                "has_agent_refined": has_agent_refined,
                "has_manual_edl": has_manual_edl,
                "has_edited": has_edited,
                "edited_source": edited_source,
                "agent_edit_count": qa.get("edit_count", 0) if isinstance(qa, dict) else 0,
                "unnatural_count": (
                    unnatural.get("count", 0) if isinstance(unnatural, dict) else 0
                ),
                "files": {
                    "raw_dialogue_mp3": _rel_if(raw_mp3),
                    "initial_voice_mp3": _rel_if(init_voice_mp3),
                    "initial_voice_wav": _rel_if(init_voice_wav),
                    "initial_mix_mp3": _rel_if(init_mix_mp3),
                    "initial_mix_wav": _rel_if(init_mix_wav),
                    "initial_sfx_path": initial_sfx_rel,
                    "initial_srt": _rel_if(init_srt),
                    "initial_mp4": _rel_if(init_mp4),
                    "tts_report_md": _rel_if(bdir / "tts_report.md"),
                    "agent_voice_mp3": agent_voice_rel,
                    "agent_mix_mp3": _rel_if(agent_refined_mix),
                    "agent_sfx_mp3": _rel_if(agent_sfx_mp3),
                    "agent_srt": agent_srt_rel,
                    "agent_mp4": agent_mp4_rel,
                    "qa_report_md": _rel_if(bdir / "07_agent_review" / "qa_report.md"),
                    "unnatural_md": _rel_if(bdir / "07_agent_review" / "unnatural_segments.md"),
                    "manual_voice_mp3": manual_voice_rel,
                    "manual_mix_mp3": _rel_if(manual_mix),
                    "manual_sfx_mp3": _rel_if(manual_sfx_mp3),
                    "manual_srt": manual_srt_rel,
                    "manual_mp4": manual_mp4_rel,
                    "edited_voice_mp3": edited_voice_rel,
                    "edited_srt": edited_srt_rel,
                    "edited_sfx_path": edited_sfx_rel,
                    "edited_mp4": edited_mp4_rel,
                },
            }
        )
    return builds


def _discover_runs(project_dir: Path) -> list[dict[str, Any]]:
    runs_dir = project_dir / "director" / "runs"
    if not runs_dir.is_dir():
        return []
    items: list[dict[str, Any]] = []
    for child in sorted(runs_dir.iterdir()):
        if not child.is_dir():
            continue
        meta = _safe_load_json(child / "meta.json") or {}
        items.append(
            {
                "name": child.name,
                "created_at": meta.get("created_at"),
                "model": meta.get("model"),
                "elapsed_sec": meta.get("elapsed_sec"),
                "output_lines": meta.get("output_lines"),
                "warning_count": len(meta.get("warnings") or []),
                "has_output": (child / "output.json").is_file(),
                "has_report": (child / "report.md").is_file(),
                "has_history": (child / "history.json").is_file(),
            }
        )
    return items


def _summarize_project(project_dir: Path) -> dict[str, Any]:
    pid = project_dir.name
    doc = _safe_load_json(project_dir / "project.json") or {"project_id": pid}
    media = doc.get("media") or {}
    video_info = media.get("video_only") or {}
    video_streams = (video_info.get("probe") or {}).get("streams") or []
    v_stream = next((s for s in video_streams if s.get("codec_type") == "video"), {})
    duration = float(
        video_info.get("duration")
        or (media.get("track1_zh") or {}).get("duration")
        or 0.0
    )
    builds = _discover_builds(project_dir, doc)
    has_media = (project_dir / "media" / "track1_zh.wav").is_file() or (
        project_dir / "media" / "video_only.mp4"
    ).is_file()
    has_segments = (project_dir / "segments.json").is_file()
    has_cue = (project_dir / "director" / "cue_sheet.json").is_file()
    has_script = (project_dir / "director" / "script.md").is_file()

    return {
        "project_id": pid,
        "protected": is_protected_project(pid),
        "cloned_from": doc.get("cloned_from"),
        "status": doc.get("status", "created"),
        "created_at": doc.get("created_at"),
        "updated_at": doc.get("updated_at"),
        "duration": round(duration, 2),
        "width": v_stream.get("width"),
        "height": v_stream.get("height"),
        "has_video": (project_dir / "media" / "video_only.mp4").is_file(),
        "has_sfx": (project_dir / "media" / "track2_sfx.wav").is_file()
        or (project_dir / "media" / "track2_3_sfx.wav").is_file(),
        "has_bgm": (project_dir / "media" / "track3_bgm.wav").is_file(),
        "has_media": has_media,
        "has_segments": has_segments,
        "has_script": has_script,
        "has_cue_sheet": has_cue,
        "segment_count": (doc.get("segments") or {}).get("count"),
        "build_count": len(builds),
        "latest_build": builds[-1]["name"] if builds else None,
        "has_agent_review": any(b["has_agent_review"] for b in builds),
    }


@router.get("")
def list_projects() -> dict[str, Any]:
    PROJECTS_ROOT.mkdir(parents=True, exist_ok=True)
    items: list[dict[str, Any]] = []
    for child in sorted(PROJECTS_ROOT.iterdir()):
        if not child.is_dir() or child.name.startswith("_tmp_"):
            continue
        items.append(_summarize_project(child))
    items.sort(key=lambda x: str(x.get("updated_at") or x.get("created_at") or ""), reverse=True)
    return {"projects": items}


@router.post("")
def create_project(req: CreateProjectRequest) -> dict[str, Any]:
    try:
        project_dir = ensure_writable_project(req.project_id)
        if project_dir.exists():
            raise HTTPException(status_code=409, detail=f"工程已存在: {req.project_id}")
        source_path = (
            validate_external_media_path(req.source_mkv, "source_mkv")
            if req.source_mkv
            else None
        )
        with project_write_lock(req.project_id):
            ensure_project(project_dir, source=source_path)
        return _summarize_project(project_dir)
    except ProtectionError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    except (PathValidationError, FileNotFoundError) as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.post("/{project_id}/clone")
def clone_project(project_id: str, req: CloneProjectRequest) -> dict[str, Any]:
    try:
        with project_write_lock(req.new_project_id):
            res = clone_project_workspace(project_id, req.new_project_id)
        new_dir = resolve_project_dir(req.new_project_id, must_exist=True)
        return {**res, "summary": _summarize_project(new_dir)}
    except ProtectionError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    except FileNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except FileExistsError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except PathValidationError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.post("/probe-path")
def probe_local_media(req: ProbePathRequest) -> dict[str, Any]:
    try:
        target = validate_external_media_path(req.path, "path")
    except ProtectionError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    except PathValidationError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    if not target.is_file():
        raise HTTPException(status_code=404, detail=f"文件不存在: {target}")
    try:
        summary = probe_summary(probe(target))
        return {"path": str(target), "name": target.name, "probe": summary}
    except Exception as exc:
        raise HTTPException(status_code=400, detail=f"媒体探测失败: {exc}") from exc


@router.get("/{project_id}")
def get_project_detail(project_id: str) -> dict[str, Any]:
    try:
        project_dir = resolve_project_dir(project_id, must_exist=True)
    except FileNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except PathValidationError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    # 对非只读旧工程按需自动补拆独立音轨 2（游戏音效）与音轨 3（BGM），约 1s 完成且不动既有资产
    if (
        not is_protected_project(project_id)
        and not (project_dir / "media" / "track2_sfx.wav").is_file()
        and (project_dir / "project.json").is_file()
    ):
        with project_write_lock(project_id):
            if not (project_dir / "media" / "track2_sfx.wav").is_file():
                try:
                    ensure_separated_sfx_bgm(project_dir)
                except Exception:
                    pass

    doc = _safe_load_json(project_dir / "project.json") or {"project_id": project_id}
    segments_doc = _safe_load_json(project_dir / "segments.json")
    stt_ledger = _safe_load_json(project_dir / "stt" / "stt_ledger.json")
    segment_ledger = _safe_load_json(project_dir / "reports" / "segment_ledger.json")
    cue_sheet = _safe_load_json(project_dir / "director" / "cue_sheet.json")
    report_txt_path = project_dir / "reports" / "segments_report.txt"
    segments_report = (
        report_txt_path.read_text(encoding="utf-8") if report_txt_path.is_file() else None
    )

    media_files: dict[str, str | None] = {}
    for key, rel in (
        ("video_only", "media/video_only.mp4"),
        ("track1_zh", "media/track1_zh.wav"),
        ("track2_3_sfx", "media/track2_3_sfx.wav"),
        ("track2_sfx", "media/track2_sfx.wav"),
        ("track3_bgm", "media/track3_bgm.wav"),
        ("input_audio_mp3", "director/input_audio.mp3"),
        ("input_video_mp4", "director/input_video.mp4"),
    ):
        media_files[key] = rel if (project_dir / rel).is_file() else None

    return {
        "summary": _summarize_project(project_dir),
        "project": doc,
        "media_files": media_files,
        "segments_doc": segments_doc,
        "stt_ledger": stt_ledger,
        "segment_ledger": segment_ledger,
        "segments_report": segments_report,
        "director_runs": _discover_runs(project_dir),
        "cue_sheet": cue_sheet,
        "builds": _discover_builds(project_dir, doc),
    }
