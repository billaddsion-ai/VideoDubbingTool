from __future__ import annotations

import copy
import json
from pathlib import Path
from typing import Any

from fastapi import APIRouter, HTTPException

from videodub.config import DEFAULT_TTS, redact_secrets
from videodub.cue_sheet import CueSheetError, compile_cue_sheet, parse_report_md
from videodub.project import atomic_write_json, atomic_write_text, load_json, rel_path
from videodub.tts_dialogue import DialogueError
from videodub.tts_edl import (
    TEMPO_MAX,
    TEMPO_MIN,
    VIDEO_SPEED_MAX,
    VIDEO_SPEED_MIN,
    EdlError,
    compute_min_safe_tempo,
    edl_close_video_gap,
    edl_delete_clips,
    edl_delete_video_clip,
    edl_inspect_clip,
    edl_move_clip,
    edl_move_clips_batch,
    edl_move_video_clip,
    edl_reorder_video_clip,
    edl_replace_clip_audio,
    edl_reset_audio_params,
    edl_reset_segment,
    edl_reset_video_track,
    edl_set_gain,
    edl_set_tempo,
    edl_set_video_speed,
    edl_split_at_time,
    edl_split_clip,
    edl_split_video_at_time,
    edl_timeline_duration,
    edl_trim_clip,
    edl_trim_video_clip,
    edl_undo,
    find_edl_overlaps,
    find_video_overlaps,
    get_video_clips,
    has_custom_video_edits,
    video_clip_placed_dur,
    video_clip_placed_end,
    video_clip_source_dur,
)
from videodub.tts_mix import render_edl_deliverables
from videodub.tts_reroll import (
    delete_clip_take,
    list_clip_takes,
    neighbor_context_for_clip,
    reroll_clip_audio,
)

from ..schemas.api import (
    ApplyTakeRequest,
    EdlOpRequest,
    RenderManualRequest,
    RerollClipRequest,
    ScriptLinePayload,
)
from ..services.jobs import job_manager
from ..services.protection import (
    PathValidationError,
    ProtectionError,
    ensure_writable_project,
    is_protected_project,
    project_write_lock,
    resolve_project_dir,
    validate_identifier,
)
from .script import _load_llm_input, _render_script_markdown

router = APIRouter(
    prefix="/api/projects/{project_id}/builds/{build_name}",
    tags=["edl"],
)


def _resolve_edl_path(build_dir: Path, variant: str) -> tuple[str, Path]:
    """严格遵循红线：初剪(04)与AI精剪(07)只读基线，手动精修独立存 08_manual_edit/。"""
    manual_p = build_dir / "08_manual_edit" / "timeline_edl.json"
    agent_p = build_dir / "07_agent_review" / "timeline_edl_refined.json"
    stage1_p = build_dir / "07_agent_review" / "stage1_edl_synced.json"
    initial_p = build_dir / "04_timeline_aligned" / "timeline_edl.json"

    if variant == "manual" and manual_p.is_file():
        return "manual", manual_p
    if variant == "agent":
        if agent_p.is_file():
            return "agent", agent_p
        if stage1_p.is_file():
            return "agent", stage1_p
    if variant == "manual":
        # 尚未保存手动版时，优先继承 AI 精剪版作为初始起点，否则继承初剪版
        if agent_p.is_file():
            return "agent", agent_p
        if initial_p.is_file():
            return "initial", initial_p
    if initial_p.is_file():
        return "initial", initial_p
    raise FileNotFoundError("该 build 缺少 timeline_edl.json")


def _resolve_source_duration(project_dir: Path | None, edl: dict[str, Any]) -> float:
    if project_dir is not None:
        proj_p = project_dir / "project.json"
        if proj_p.is_file():
            try:
                proj = load_json(proj_p)
                media = proj.get("media") or {}
                vid = media.get("video_only") or {}
                if vid.get("duration"):
                    return float(vid["duration"])
                sfx = media.get("track2_3_sfx") or {}
                if sfx.get("duration"):
                    return float(sfx["duration"])
            except Exception:
                pass
    return float(edl.get("audio_duration") or 0.0)


def _resolve_global_gain_db(build_dir: Path | None) -> float:
    if build_dir is None:
        return 0.0
    for candidate in (
        build_dir / "08_manual_edit" / "align_ledger.json",
        build_dir / "07_agent_review" / "refined" / "align_ledger.json",
        build_dir / "04_timeline_aligned" / "align_ledger.json",
        build_dir / "tts_manifest.json",
    ):
        if candidate.is_file():
            try:
                doc = load_json(candidate)
                if doc.get("global_gain_db") is not None:
                    return float(doc["global_gain_db"])
            except Exception:
                continue
    return 0.0


def _enrich_edl(
    edl: dict[str, Any],
    *,
    project_dir: Path | None = None,
    build_dir: Path | None = None,
) -> dict[str, Any]:
    clips_view: list[dict[str, Any]] = []
    for idx, clip in enumerate(edl.get("clips") or []):
        cid = str(clip["clip_id"])
        insp = edl_inspect_clip(edl, cid, index=idx)
        stream_rel: str | None = None
        if project_dir is not None and build_dir is not None and clip.get("wav_path"):
            wav_abs = build_dir / str(clip["wav_path"])
            if wav_abs.is_file():
                stream_rel = rel_path(project_dir, wav_abs)
        clips_view.append(
            {
                **clip,
                "placed_end_sec": insp["placed_end_sec"],
                "gap_prev_sec": insp["gap_prev_sec"],
                "gap_next_sec": insp["gap_next_sec"],
                "min_safe_tempo": compute_min_safe_tempo(
                    edl, cid, preserve_anchor=True, index=idx
                ),
                "words_screen": insp["words"],
                "stream_rel_path": stream_rel,
            }
        )

    src_dur = _resolve_source_duration(project_dir, edl)
    raw_vclips = sorted(
        get_video_clips(edl, source_duration=src_dur),
        key=lambda v: (float(v["placed_start"]), str(v["vclip_id"])),
    )
    video_clips_view: list[dict[str, Any]] = []
    for i, vc in enumerate(raw_vclips):
        p_start = float(vc["placed_start"])
        p_dur = video_clip_placed_dur(vc)
        p_end = video_clip_placed_end(vc)
        prev_end = video_clip_placed_end(raw_vclips[i - 1]) if i > 0 else 0.0
        next_start = float(raw_vclips[i + 1]["placed_start"]) if i + 1 < len(raw_vclips) else None
        video_clips_view.append(
            {
                **vc,
                "source_dur_sec": round(video_clip_source_dur(vc), 3),
                "placed_dur_sec": round(p_dur, 3),
                "placed_end_sec": round(p_end, 3),
                "gap_prev_sec": round(p_start - prev_end, 3),
                "gap_next_sec": round(next_start - p_end, 3) if next_start is not None else None,
            }
        )

    raw_history = edl.get("edit_history") or []
    can_undo = any(
        h.get("op") != "build_initial" and h.get("before") is not None
        for h in raw_history
    )
    slim_history = [
        {k: v for k, v in h.items() if k not in ("before", "after")}
        for h in raw_history
    ]
    return {
        **edl,
        "edit_history": slim_history,
        "tempo_bounds": [TEMPO_MIN, TEMPO_MAX],
        "video_speed_bounds": [VIDEO_SPEED_MIN, VIDEO_SPEED_MAX],
        "overlaps": find_edl_overlaps(edl),
        "video_overlaps": find_video_overlaps(edl),
        "has_video_edits": has_custom_video_edits(edl, source_duration=src_dur),
        "timeline_duration": edl_timeline_duration(edl, source_duration=src_dur),
        "global_gain_db": _resolve_global_gain_db(build_dir),
        "can_undo": can_undo,
        "clips_view": clips_view,
        "video_clips_view": video_clips_view,
    }


def _sync_line_to_script(
    project_dir: Path,
    seg_id: str,
    new_en: str,
    stability: float | None = None,
) -> bool:
    """若工程存在 director/script.md，则同步更新指定句的英文台词并重编 cue_sheet.json。"""
    script_md = project_dir / "director" / "script.md"
    if not script_md.is_file():
        return False
    try:
        parsed = parse_report_md(script_md)
    except CueSheetError:
        return False

    updated = False
    payloads: list[ScriptLinePayload] = []
    for item in parsed:
        lid = str(item.get("id", ""))
        en_val = str(item.get("en", ""))
        stab_val = item.get("stability")
        if lid == str(seg_id):
            if en_val.strip() != new_en.strip():
                en_val = new_en.strip()
                updated = True
            if stability is not None and stab_val != stability:
                stab_val = stability
                updated = True
        payloads.append(
            ScriptLinePayload(
                id=lid,
                delivery_note=str(item.get("delivery_note") or item.get("note") or ""),
                en=en_val,
                stability=stab_val,
            )
        )
    if not updated:
        return False

    llm_input = _load_llm_input(project_dir)
    md_text = _render_script_markdown(project_dir.name, payloads, llm_input)
    atomic_write_text(script_md, md_text)
    try:
        compile_cue_sheet(project_dir)
    except CueSheetError:
        pass
    return True


def _summarize_stage_messages(path: Path) -> list[dict[str, Any]]:
    if not path.is_file():
        return []
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return []
    if not isinstance(raw, list):
        return []
    out: list[dict[str, Any]] = []
    for idx, msg in enumerate(raw):
        if not isinstance(msg, dict):
            continue
        kind = str(msg.get("kind") or "message")
        bits: list[str] = []
        for p in msg.get("parts") or []:
            if not isinstance(p, dict):
                continue
            pk = p.get("part_kind")
            if pk == "tool-call":
                bits.append(f"调用 {p.get('tool_name')}({str(p.get('args', ''))[:100]})")
            elif pk == "tool-return":
                bits.append(f"返回 {p.get('tool_name')}")
            elif isinstance(p.get("content"), str) and p["content"].strip():
                bits.append(p["content"].strip()[:200])
        out.append(
            {
                "turn": idx + 1,
                "role": "assistant" if kind == "response" else "user",
                "summary": " | ".join(bits)[:360] or f"({kind})",
            }
        )
    return out


@router.get("/edl")
def get_edl(
    project_id: str,
    build_name: str,
    variant: str = "manual",
) -> dict[str, Any]:
    try:
        project_dir = resolve_project_dir(project_id, must_exist=True)
        safe_build = validate_identifier(build_name, "build_name")
        build_dir = project_dir / "output" / safe_build
        if not build_dir.is_dir():
            raise HTTPException(status_code=404, detail=f"找不到 build: {safe_build}")
        actual_variant, edl_path = _resolve_edl_path(build_dir, variant)
    except FileNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except PathValidationError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    edl = load_json(edl_path)
    return {
        "requested_variant": variant,
        "resolved_variant": actual_variant,
        "available_variants": {
            "initial": (build_dir / "04_timeline_aligned" / "timeline_edl.json").is_file(),
            "agent": (build_dir / "07_agent_review" / "timeline_edl_refined.json").is_file(),
            "manual": (build_dir / "08_manual_edit" / "timeline_edl.json").is_file(),
        },
        "edl": _enrich_edl(edl, project_dir=project_dir, build_dir=build_dir),
    }


@router.get("/review")
def get_review_bundle(project_id: str, build_name: str) -> dict[str, Any]:
    try:
        project_dir = resolve_project_dir(project_id, must_exist=True)
        safe_build = validate_identifier(build_name, "build_name")
    except FileNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except PathValidationError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    build_dir = project_dir / "output" / safe_build
    review_dir = build_dir / "07_agent_review"
    qa_path = review_dir / "qa_report.json"
    unnatural_path = review_dir / "unnatural_segments.json"
    tts_report_path = build_dir / "tts_report.md"
    slice_ledger_path = build_dir / "03_turn_slices" / "slice_ledger.json"

    return {
        "has_review": qa_path.is_file(),
        "qa_report": load_json(qa_path) if qa_path.is_file() else None,
        "unnatural": load_json(unnatural_path) if unnatural_path.is_file() else None,
        "tts_report_md": (
            tts_report_path.read_text(encoding="utf-8") if tts_report_path.is_file() else None
        ),
        "slice_ledger": load_json(slice_ledger_path) if slice_ledger_path.is_file() else None,
        "stage1_history": _summarize_stage_messages(review_dir / "stage1_messages.bytes.json"),
        "stage2_history": _summarize_stage_messages(review_dir / "stage2_messages.bytes.json"),
    }


@router.post("/edl/op")
def apply_edl_op(
    project_id: str,
    build_name: str,
    req: EdlOpRequest,
) -> dict[str, Any]:
    """执行确定性 EDL 原子操作并独立落盘至 08_manual_edit/timeline_edl.json（绝不覆写初剪与 Agent 产物）。"""
    try:
        project_dir = ensure_writable_project(project_id)
        safe_build = validate_identifier(build_name, "build_name")
        build_dir = project_dir / "output" / safe_build
        if not build_dir.is_dir():
            raise HTTPException(status_code=404, detail=f"找不到 build: {safe_build}")
    except ProtectionError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    except FileNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except PathValidationError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    with project_write_lock(project_id):
        try:
            _actual, src_path = _resolve_edl_path(build_dir, req.source_variant)
        except FileNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        return _apply_edl_op_locked(project_dir, build_dir, src_path, req)


def _apply_edl_op_locked(
    project_dir: Path,
    build_dir: Path,
    src_path: Path,
    req: EdlOpRequest,
) -> dict[str, Any]:
    edl = copy.deepcopy(load_json(src_path))
    initial_path = build_dir / "04_timeline_aligned" / "timeline_edl.json"
    initial_edl = load_json(initial_path) if initial_path.is_file() else edl
    src_dur = _resolve_source_duration(project_dir, edl)

    try:
        op_result: Any
        if req.op == "move":
            if req.clip_id is None or req.new_placed_start is None:
                raise EdlError("move 需要 clip_id 与 new_placed_start")
            op_result = edl_move_clip(
                edl,
                req.clip_id,
                req.new_placed_start,
                anchor_word_idx=req.anchor_word_idx,
                reason=req.reason,
            )
        elif req.op == "batch_move_clips":
            if not req.clip_ids or req.delta_sec is None:
                raise EdlError("batch_move_clips 需要 clip_ids 与 delta_sec")
            op_result = edl_move_clips_batch(
                edl,
                req.clip_ids,
                req.delta_sec,
                reason=req.reason,
            )
        elif req.op == "delete_clips":
            target_ids = list(req.clip_ids or [])
            if req.clip_id and req.clip_id not in target_ids:
                target_ids.append(req.clip_id)
            if not target_ids:
                raise EdlError("delete_clips 需要 clip_id 或 clip_ids")
            op_result = edl_delete_clips(
                edl,
                target_ids,
                reason=req.reason,
            )
        elif req.op == "split":
            if req.clip_id is None or req.split_before_word_idx is None:
                raise EdlError("split 需要 clip_id 与 split_before_word_idx")
            left_id, right_id = edl_split_clip(
                edl,
                req.clip_id,
                req.split_before_word_idx,
                wav_root=build_dir,
                reason=req.reason,
            )
            last_params = ((edl.get("edit_history") or [{}])[-1].get("params") or {})
            op_result = {
                "left_clip_id": left_id,
                "right_clip_id": right_id,
                "trimmed_left_sec": float(last_params.get("trimmed_left_sec") or 0.0),
                "trimmed_right_sec": float(last_params.get("trimmed_right_sec") or 0.0),
            }
        elif req.op == "split_at_time":
            if req.clip_id is None or req.screen_sec is None:
                raise EdlError("split_at_time 需要 clip_id 与 screen_sec")
            left_id, right_id = edl_split_at_time(
                edl,
                req.clip_id,
                req.screen_sec,
                wav_root=build_dir,
                reason=req.reason,
            )
            last_params = ((edl.get("edit_history") or [{}])[-1].get("params") or {})
            op_result = {
                "left_clip_id": left_id,
                "right_clip_id": right_id,
                "trimmed_left_sec": float(last_params.get("trimmed_left_sec") or 0.0),
                "trimmed_right_sec": float(last_params.get("trimmed_right_sec") or 0.0),
            }
        elif req.op == "undo":
            op_result = edl_undo(edl)
        elif req.op == "trim":
            if req.clip_id is None:
                raise EdlError("trim 需要 clip_id")
            op_result = edl_trim_clip(
                edl,
                req.clip_id,
                req.new_source_in,
                req.new_source_out,
                reason=req.reason,
            )
        elif req.op == "set_tempo":
            if req.clip_id is None or req.tempo is None:
                raise EdlError("set_tempo 需要 clip_id 与 tempo")
            op_result = edl_set_tempo(
                edl,
                req.clip_id,
                req.tempo,
                preserve_anchor=req.preserve_anchor,
                prevent_overlap=req.prevent_overlap,
                reason=req.reason,
            )
        elif req.op == "set_gain":
            if req.clip_id is None or req.gain_db is None:
                raise EdlError("set_gain 需要 clip_id 与 gain_db")
            op_result = edl_set_gain(
                edl,
                req.clip_id,
                req.gain_db,
                reason=req.reason,
            )
        elif req.op == "reset_audio_params":
            if req.clip_id is None:
                raise EdlError("reset_audio_params 需要 clip_id")
            op_result = edl_reset_audio_params(edl, req.clip_id, reason=req.reason)
        elif req.op == "reset_segment":
            target_seg = req.seg_id or req.clip_id
            if target_seg is None:
                raise EdlError("reset_segment 需要 seg_id")
            restored = edl_reset_segment(edl, initial_edl, target_seg, reason=req.reason)
            op_result = {"restored_clip_ids": [c["clip_id"] for c in restored]}
        elif req.op == "video_split":
            if req.screen_sec is None:
                raise EdlError("video_split 需要 screen_sec")
            left_vid, right_vid = edl_split_video_at_time(
                edl,
                req.screen_sec,
                vclip_id=req.vclip_id,
                source_duration=src_dur,
                reason=req.reason,
            )
            op_result = {"left_vclip_id": left_vid, "right_vclip_id": right_vid}
        elif req.op == "video_move":
            if req.vclip_id is None or req.new_placed_start is None:
                raise EdlError("video_move 需要 vclip_id 与 new_placed_start")
            op_result = edl_move_video_clip(
                edl,
                req.vclip_id,
                req.new_placed_start,
                prevent_overlap=req.prevent_overlap,
                source_duration=src_dur,
                reason=req.reason,
            )
        elif req.op == "video_delete":
            if req.vclip_id is None:
                raise EdlError("video_delete 需要 vclip_id")
            op_result = edl_delete_video_clip(
                edl,
                req.vclip_id,
                ripple=req.ripple,
                link_audio=req.link_audio,
                source_duration=src_dur,
                reason=req.reason,
            )
        elif req.op == "video_set_speed":
            if req.vclip_id is None or req.speed is None:
                raise EdlError("video_set_speed 需要 vclip_id 与 speed")
            op_result = edl_set_video_speed(
                edl,
                req.vclip_id,
                req.speed,
                ripple=req.ripple,
                link_audio=req.link_audio,
                prevent_overlap=req.prevent_overlap,
                source_duration=src_dur,
                reason=req.reason,
            )
        elif req.op == "video_trim":
            if req.vclip_id is None:
                raise EdlError("video_trim 需要 vclip_id")
            op_result = edl_trim_video_clip(
                edl,
                req.vclip_id,
                req.new_source_in,
                req.new_source_out,
                ripple=req.ripple,
                link_audio=req.link_audio,
                prevent_overlap=req.prevent_overlap,
                source_duration=src_dur,
                reason=req.reason,
            )
        elif req.op == "video_close_gap":
            if req.vclip_id is None:
                raise EdlError("video_close_gap 需要 vclip_id")
            op_result = edl_close_video_gap(
                edl,
                req.vclip_id,
                ripple=req.ripple,
                link_audio=req.link_audio,
                source_duration=src_dur,
                reason=req.reason,
            )
        elif req.op == "video_reorder":
            if req.vclip_id is None or req.target_index is None:
                raise EdlError("video_reorder 需要 vclip_id 与 target_index")
            op_result = edl_reorder_video_clip(
                edl,
                req.vclip_id,
                req.target_index,
                link_audio=req.link_audio,
                source_duration=src_dur,
                reason=req.reason,
            )
        elif req.op == "video_reset":
            restored_v = edl_reset_video_track(
                edl,
                source_duration=src_dur,
                reason=req.reason,
            )
            op_result = {"video_clips": restored_v}
        else:
            raise EdlError(f"不支持的操作: {req.op}")
    except EdlError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    # 标记最新一条编辑记录来源为 user（撤销操作不改写前一条记录的 actor）
    if req.op != "undo":
        history = edl.get("edit_history") or []
        if history:
            history[-1]["actor"] = "user"

    manual_dir = build_dir / "08_manual_edit"
    manual_edl_path = manual_dir / "timeline_edl.json"
    atomic_write_json(manual_edl_path, edl)
    return {
        "saved_variant": "manual",
        "op_result": op_result,
        "edl": _enrich_edl(edl, project_dir=project_dir, build_dir=build_dir),
    }


def _render_manual_audio_preview(
    project_dir: Path,
    build_dir: Path,
    edl: dict[str, Any],
) -> dict[str, Any]:
    """调用统一渲染链路快速刷新 08_manual_edit 的音频与字幕（不重封 MP4，约 1.5~2s），供左侧监视器实时播放。"""
    manual_dir = build_dir / "08_manual_edit"
    delivered = render_edl_deliverables(
        project_dir,
        edl,
        build_dir=build_dir,
        voice_dir=manual_dir,
        mix_dir=manual_dir / "mix",
        srt_path=manual_dir / "final.srt",
        final_mp4=manual_dir / "final.mp4",
        export_mp4=False,
    )
    return {
        "manual_voice_mp3": rel_path(project_dir, delivered["render"]["voice_calibrated_mp3"]),
        "manual_mix_mp3": rel_path(project_dir, delivered["mix"]["mix_mp3"]),
        "manual_srt": rel_path(project_dir, delivered["srt_path"]),
    }


def _decorate_takes(
    takes: list[dict[str, Any]], project_dir: Path, build_dir: Path
) -> list[dict[str, Any]]:
    decorated: list[dict[str, Any]] = []
    for item in takes:
        wav_rel = str(item.get("wav_path") or "")
        stream_rel = (
            rel_path(project_dir, build_dir / wav_rel)
            if wav_rel and (build_dir / wav_rel).is_file()
            else None
        )
        decorated.append({**item, "stream_rel_path": stream_rel})
    return decorated


def _join_seg_en_with_override(
    edl: dict[str, Any],
    seg_id: str,
    *,
    override_clip_id: str | None = None,
    override_en: str | None = None,
) -> str:
    """将同一 seg_id 下的所有子句（如 5a + 5b）按顺序拼回完整句子，避免重抽子句时冲掉兄弟子句台词。"""
    parts: list[str] = []
    for c in edl.get("clips") or []:
        if str(c.get("seg_id")) != str(seg_id):
            continue
        if override_clip_id is not None and str(c.get("clip_id")) == str(override_clip_id):
            txt = str(override_en or "").strip()
        else:
            txt = str(c.get("en") or "").strip()
        if txt:
            parts.append(txt)
    return " ".join(parts)


@router.get("/clips/{clip_id}/takes")
def get_clip_takes(
    project_id: str,
    build_name: str,
    clip_id: str,
    variant: str = "manual",
) -> dict[str, Any]:
    """获取指定片段（整句或拆分后的子句如 5b）的原版及全部重抽 Take。"""
    try:
        project_dir = resolve_project_dir(project_id, must_exist=True)
        safe_build = validate_identifier(build_name, "build_name")
        build_dir = project_dir / "output" / safe_build
        if not build_dir.is_dir():
            raise HTTPException(status_code=404, detail=f"找不到 build: {safe_build}")
        _actual, edl_path = _resolve_edl_path(build_dir, variant)
    except FileNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except PathValidationError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    edl = load_json(edl_path)
    init_path = build_dir / "04_timeline_aligned" / "timeline_edl.json"
    initial_edl = load_json(init_path) if init_path.is_file() else edl
    manifest_p = build_dir / "tts_manifest.json"
    manifest = load_json(manifest_p) if manifest_p.is_file() else {}

    try:
        prev_en, next_en, cur_clip, prev_clip, next_clip = neighbor_context_for_clip(
            edl, clip_id
        )
    except DialogueError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc

    seg_id = str(cur_clip.get("seg_id"))
    same_seg_clips = [
        c for c in (edl.get("clips") or []) if str(c.get("seg_id")) == seg_id
    ]
    is_subclip = len(same_seg_clips) > 1 or bool(cur_clip.get("split_from")) or str(clip_id) != seg_id
    sibling_clip_ids = [
        str(c.get("clip_id")) for c in same_seg_clips if str(c.get("clip_id")) != str(clip_id)
    ]

    cur_en = str(cur_clip.get("en") or "").strip()
    cue_path = project_dir / "director" / "cue_sheet.json"
    script_en_with_tags = cur_en
    line_stability: float | None = None
    if cue_path.is_file():
        cue_doc = load_json(cue_path)
        for cue in cue_doc.get("cues") or []:
            if str(cue.get("id")) == seg_id:
                if not is_subclip:
                    script_en_with_tags = str(cue.get("en") or cur_en)
                if cue.get("stability") is not None:
                    line_stability = float(cue["stability"])
                break

    takes = _decorate_takes(
        list_clip_takes(
            build_dir,
            clip_id,
            edl=edl,
            initial_edl=initial_edl,
            allow_write_baseline=not is_protected_project(project_id),
        ),
        project_dir,
        build_dir,
    )
    current_wav = str(cur_clip.get("wav_path") or "")
    current_take_id = str(cur_clip.get("take_id") or "")
    if not current_take_id:
        matched = next(
            (t["take_id"] for t in takes if t.get("wav_path") == current_wav),
            "original",
        )
        current_take_id = matched

    insp = edl_inspect_clip(edl, str(clip_id))
    slot_start = float(cur_clip.get("placed_start") or 0.0)
    slot_end = float(insp["placed_end_sec"])
    slot_dur = round(max(0.0, slot_end - slot_start), 2)

    return {
        "clip_id": str(clip_id),
        "seg_id": seg_id,
        "is_subclip": is_subclip,
        "sibling_clip_ids": sibling_clip_ids,
        "zh": str(cur_clip.get("zh") or ""),
        "slot_start": round(slot_start, 3),
        "slot_end": round(slot_end, 3),
        "slot_dur": slot_dur,
        "orig_start": float(cur_clip.get("orig_start") or 0.0),
        "orig_end": float(cur_clip.get("orig_end") or 0.0),
        "orig_dur": round(
            max(
                0.0,
                float(cur_clip.get("orig_end") or 0.0)
                - float(cur_clip.get("orig_start") or 0.0),
            ),
            2,
        ),
        "current_en": (
            script_en_with_tags
            if (not is_subclip and current_take_id == "original")
            else cur_en
        ),
        "prev_clip_id": str(prev_clip.get("clip_id")) if prev_clip else None,
        "prev_en": prev_en,
        "next_clip_id": str(next_clip.get("clip_id")) if next_clip else None,
        "next_en": next_en,
        "current_take_id": current_take_id,
        "default_model_id": str(manifest.get("model_id") or DEFAULT_TTS["model_id"]),
        "default_voice_id": manifest.get("voice_id"),
        "default_stability": line_stability
        if line_stability is not None
        else float(manifest.get("session_stability") or DEFAULT_TTS["stability"]),
        "takes": takes,
    }


@router.post("/clips/{clip_id}/reroll")
def reroll_single_clip(
    project_id: str,
    build_name: str,
    clip_id: str,
    req: RerollClipRequest,
) -> dict[str, Any]:
    """单独重抽某一片段（整句或拆分子句如 5b）的配音，绝不影响同句其他子句。"""
    try:
        project_dir = ensure_writable_project(project_id)
        safe_build = validate_identifier(build_name, "build_name")
        build_dir = project_dir / "output" / safe_build
        if not build_dir.is_dir():
            raise HTTPException(status_code=404, detail=f"找不到 build: {safe_build}")
    except ProtectionError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    except FileNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except PathValidationError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    with project_write_lock(project_id):
        try:
            _actual, src_path = _resolve_edl_path(build_dir, req.source_variant)
        except FileNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

        edl = copy.deepcopy(load_json(src_path))
        init_path = build_dir / "04_timeline_aligned" / "timeline_edl.json"
        initial_edl = load_json(init_path) if init_path.is_file() else edl

        try:
            take = reroll_clip_audio(
                project_dir,
                build_dir,
                clip_id=clip_id,
                en_text=req.en,
                edl=edl,
                voice_id=req.voice_id,
                model_id=req.model_id,
                stability=req.stability,
                seed=req.seed,
                context_mode=req.context_mode,
            )
        except (DialogueError, Exception) as exc:
            raise HTTPException(
                status_code=400, detail=f"单句重抽失败: {redact_secrets(str(exc))}"
            ) from exc

        seg_id = str(take.get("seg_id") or clip_id)
        applied = False
        preview_files: dict[str, Any] | None = None
        if req.auto_apply:
            edl_replace_clip_audio(
                edl,
                clip_id=clip_id,
                wav_path=take["wav_path"],
                wav_total_dur=take["wav_total_dur"],
                speech_offset_sec=take["speech_offset_sec"],
                words=take["words"],
                en=take["en"],
                source_in_sec=float(take.get("source_in_sec") or 0.0),
                source_out_sec=float(take.get("source_out_sec") or take["wav_total_dur"]),
                en_rms_db=take.get("en_rms_db"),
                take_id=take["take_id"],
                reason=f"reroll {take['take_id']} ({take['context_mode']})",
                actor="user",
            )
            atomic_write_json(build_dir / "08_manual_edit" / "timeline_edl.json", edl)
            preview_files = _render_manual_audio_preview(project_dir, build_dir, edl)
            applied = True

        full_seg_en = _join_seg_en_with_override(
            edl, seg_id, override_clip_id=clip_id, override_en=req.en
        )
        script_synced = (
            _sync_line_to_script(project_dir, seg_id, full_seg_en, req.stability)
            if req.sync_script
            else False
        )
        takes = _decorate_takes(
            list_clip_takes(
                build_dir,
                clip_id,
                edl=edl,
                initial_edl=initial_edl,
                allow_write_baseline=True,
            ),
            project_dir,
            build_dir,
        )
        decorated_new = next((t for t in takes if t["take_id"] == take["take_id"]), take)
        return {
            "take": decorated_new,
            "takes": takes,
            "applied": applied,
            "audio_synced": preview_files is not None,
            "preview_files": preview_files,
            "script_synced": script_synced,
            "edl": _enrich_edl(edl, project_dir=project_dir, build_dir=build_dir),
        }


@router.post("/clips/{clip_id}/apply-take")
def apply_clip_take(
    project_id: str,
    build_name: str,
    clip_id: str,
    req: ApplyTakeRequest,
) -> dict[str, Any]:
    """仅将指定 Take 替换到该 clip_id（整句或拆分子句），保持兄弟子句完整不动，并即时同步左侧监视器音频。"""
    try:
        project_dir = ensure_writable_project(project_id)
        safe_build = validate_identifier(build_name, "build_name")
        build_dir = project_dir / "output" / safe_build
        if not build_dir.is_dir():
            raise HTTPException(status_code=404, detail=f"找不到 build: {safe_build}")
    except ProtectionError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    except FileNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except PathValidationError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    with project_write_lock(project_id):
        try:
            _actual, src_path = _resolve_edl_path(build_dir, req.source_variant)
        except FileNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

        edl = copy.deepcopy(load_json(src_path))
        init_path = build_dir / "04_timeline_aligned" / "timeline_edl.json"
        initial_edl = load_json(init_path) if init_path.is_file() else edl
        takes = list_clip_takes(
            build_dir,
            clip_id,
            edl=edl,
            initial_edl=initial_edl,
            allow_write_baseline=True,
        )
        chosen = next((t for t in takes if t.get("take_id") == req.take_id), None)
        if chosen is None:
            raise HTTPException(status_code=404, detail=f"找不到片段 #{clip_id} 的版本 {req.take_id}")

        try:
            replaced = edl_replace_clip_audio(
                edl,
                clip_id=clip_id,
                wav_path=str(chosen["wav_path"]),
                wav_total_dur=float(chosen["wav_total_dur"]),
                speech_offset_sec=float(chosen["speech_offset_sec"]),
                words=list(chosen.get("words") or []),
                en=str(chosen.get("en") or ""),
                source_in_sec=float(chosen.get("source_in_sec") or 0.0),
                source_out_sec=float(
                    chosen.get("source_out_sec") or chosen["wav_total_dur"]
                ),
                en_rms_db=chosen.get("en_rms_db"),
                take_id=str(chosen["take_id"]),
                preserve_anchor_screen=req.preserve_anchor_screen,
                reason=f"apply take {chosen['take_id']} to clip {clip_id}",
                actor="user",
            )
        except EdlError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

        atomic_write_json(build_dir / "08_manual_edit" / "timeline_edl.json", edl)
        preview_files = _render_manual_audio_preview(project_dir, build_dir, edl)
        seg_id = str(replaced.get("seg_id") or clip_id)
        full_seg_en = _join_seg_en_with_override(edl, seg_id)
        script_synced = (
            _sync_line_to_script(
                project_dir,
                seg_id,
                full_seg_en,
                chosen.get("stability"),
            )
            if req.sync_script and not chosen.get("is_original")
            else False
        )

        return {
            "saved_variant": "manual",
            "applied_take": chosen,
            "audio_synced": True,
            "preview_files": preview_files,
            "script_synced": script_synced,
            "edl": _enrich_edl(edl, project_dir=project_dir, build_dir=build_dir),
        }


@router.delete("/clips/{clip_id}/takes/{take_id}")
def delete_single_clip_take(
    project_id: str,
    build_name: str,
    clip_id: str,
    take_id: str,
    source_variant: str = "manual",
) -> dict[str, Any]:
    """删除指定片段的某条重抽记录并清理其落盘音频文件（原版及当前在轨版本受保护不可删除）。"""
    try:
        project_dir = ensure_writable_project(project_id)
        safe_build = validate_identifier(build_name, "build_name")
        safe_take_id = validate_identifier(take_id, "take_id")
        build_dir = project_dir / "output" / safe_build
        if not build_dir.is_dir():
            raise HTTPException(status_code=404, detail=f"找不到 build: {safe_build}")
    except ProtectionError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    except FileNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except PathValidationError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    with project_write_lock(project_id):
        try:
            _actual, src_path = _resolve_edl_path(build_dir, source_variant)
        except FileNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

        edl = load_json(src_path)
        init_path = build_dir / "04_timeline_aligned" / "timeline_edl.json"
        initial_edl = load_json(init_path) if init_path.is_file() else edl

        try:
            deleted = delete_clip_take(build_dir, clip_id, safe_take_id, edl=edl)
        except DialogueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

        takes = _decorate_takes(
            list_clip_takes(
                build_dir,
                clip_id,
                edl=edl,
                initial_edl=initial_edl,
                allow_write_baseline=False,
            ),
            project_dir,
            build_dir,
        )
        return {
            **deleted,
            "takes": takes,
        }


@router.post("/edl/sync-audio")
def sync_manual_preview_audio(
    project_id: str,
    build_name: str,
    req: RenderManualRequest,
) -> dict[str, Any]:
    """仅刷新 08_manual_edit 的混音音频与 SRT（不封装 MP4），供前端编辑后 1~2 秒即时同步左侧播放器。"""
    try:
        project_dir = ensure_writable_project(project_id)
        safe_build = validate_identifier(build_name, "build_name")
        build_dir = project_dir / "output" / safe_build
    except ProtectionError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    except FileNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except PathValidationError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    with project_write_lock(project_id):
        try:
            _actual, src_path = _resolve_edl_path(build_dir, req.source_variant)
        except FileNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        edl = load_json(src_path)
        try:
            preview_files = _render_manual_audio_preview(project_dir, build_dir, edl)
        except Exception as exc:
            raise HTTPException(status_code=400, detail=f"同步试听音频失败: {exc}") from exc

    return {"audio_synced": True, "preview_files": preview_files}


@router.post("/edl/render")
def render_manual_deliverables(
    project_id: str,
    build_name: str,
    req: RenderManualRequest,
) -> dict[str, Any]:
    """统一调用 tts_mix.render_edl_deliverables 将当前 EDL 渲染至独立目录 08_manual_edit/。"""
    try:
        project_dir = ensure_writable_project(project_id)
        safe_build = validate_identifier(build_name, "build_name")
        build_dir = project_dir / "output" / safe_build
        _actual, _check_src_path = _resolve_edl_path(build_dir, req.source_variant)
    except ProtectionError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    except FileNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except PathValidationError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    def _task(set_stage, _log):
        set_stage("使用统一渲染链路生成精修版音频、字幕与视频", 0.3)
        with project_write_lock(project_id):
            _act, src_path = _resolve_edl_path(build_dir, req.source_variant)
            edl = load_json(src_path)
            manual_dir = build_dir / "08_manual_edit"
            delivered = render_edl_deliverables(
                project_dir,
                edl,
                build_dir=build_dir,
                voice_dir=manual_dir,
                mix_dir=manual_dir / "mix",
                srt_path=manual_dir / "final.srt",
                final_mp4=manual_dir / "final.mp4",
                export_mp4=req.export_mp4,
            )
        return {
            "voice_mp3": rel_path(project_dir, delivered["render"]["voice_calibrated_mp3"]),
            "mix_mp3": rel_path(project_dir, delivered["mix"]["mix_mp3"]),
            "sfx_mp3": (
                rel_path(project_dir, delivered["sfx_only_mp3"])
                if delivered.get("sfx_only_mp3") is not None
                else None
            ),
            "srt": rel_path(project_dir, delivered["srt_path"]),
            "final_mp4": (
                rel_path(project_dir, delivered["final_mp4"])
                if delivered["final_mp4"] is not None
                else None
            ),
        }

    return job_manager.submit(
        kind="render_manual",
        project_id=project_id,
        label=f"渲染剪辑版成品 ({safe_build})",
        fn=_task,
    )
