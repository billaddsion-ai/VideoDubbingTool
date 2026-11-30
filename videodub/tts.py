from __future__ import annotations

from pathlib import Path
from typing import Any

import numpy as np

from .config import DEFAULT_TTS, load_voice_id
from .cue_sheet import ensure_cue_sheet
from .project import (
    atomic_write_json,
    atomic_write_text,
    ensure_project,
    now_iso,
    rel_path,
    save_project,
)
from .tts_dialogue import list_english_young_male_voices, synthesize_dialogue
from .tts_edl import build_initial_edl
from .tts_mix import (
    render_edl_deliverables,
    render_tts_report,
)
from .tts_slice import slice_dialogue_turns

__all__ = [
    "run_tts_pipeline",
    "build_turns_from_cue",
    "list_english_young_male_voices",
]


def build_turns_from_cue(cue_sheet: dict[str, Any]) -> list[dict[str, Any]]:
    """把自包含 cue 摊平成 TTS 请求和对轨所需的 turn 列表。

    时间口径统一用 speech_*：首实词锚点用 speech_start，句后可用空间用
    speech_gap_after，外框 start/end/gap_after 只作画面/调试参考。
    """
    turns: list[dict[str, Any]] = []
    for idx, cue in enumerate(cue_sheet.get("cues") or []):
        acoustics = cue.get("acoustics") or {}
        speech_start = float(cue.get("speech_start", cue["start"]))
        speech_end = float(cue.get("speech_end", cue["end"]))
        speech_duration = float(
            cue.get("speech_duration", speech_end - speech_start)
        )
        stability = cue.get("stability")
        turns.append(
            {
                "turn_index": idx,
                "id": str(cue["id"]),
                "start": speech_start,
                "end": speech_end,
                "duration": speech_duration,
                "gap_after": float(
                    cue.get("speech_gap_after", cue.get("gap_after", 0.0))
                ),
                "zh": str(cue.get("zh") or ""),
                "zh_cps": round(float(acoustics.get("cps", 0.0)), 2),
                "zh_rms_db": acoustics.get("rms_db"),
                "zh_rel_db": acoustics.get("rel_db"),
                "note": str(cue.get("delivery_note") or ""),
                "en": str(cue["en"]).strip(),
                "line_stability": (
                    float(stability)
                    if stability is not None
                    else float(DEFAULT_TTS["stability"])
                ),
            }
        )
    return turns


def run_tts_pipeline(
    project_dir: Path,
    *,
    run_name: str | None = None,
    from_md: Path | None = None,
    voice_id: str | None = None,
    model_id_override: str | None = None,
    build_name: str | None = None,
    seed: int | None = None,
    stability_override: float | None = None,
    similarity_boost: float = 0.88,
    style: float = 0.0,
    tts_speed: float = 1.05,
    base_tempo: float = 1.0,
    export_mp4: bool = True,
    force: bool = False,
    agent_edit: bool = False,
) -> dict[str, Any]:
    """薄编排：cue -> dialogue -> slice -> EDL -> render -> mix -> srt/mp4。"""
    project_dir = project_dir.resolve()
    project = ensure_project(project_dir)
    cue_sheet = ensure_cue_sheet(project_dir, run_name=run_name, from_md=from_md)
    turns = build_turns_from_cue(cue_sheet)
    if not turns:
        raise RuntimeError("cue_sheet.json 没有 cues")
    script_label = str(cue_sheet.get("script_label") or "script")
    audio_duration = float(cue_sheet.get("audio_duration") or 0.0)

    resolved_voice_id = load_voice_id(
        voice_id or project.get("config", {}).get("voice_id")
    )
    tts_cfg = dict(DEFAULT_TTS)
    tts_cfg.update(project.get("config", {}).get("tts") or {})
    model_id = str(model_id_override or tts_cfg["model_id"])
    output_format = str(tts_cfg["output_format"])
    max_dialogue_chars = int(tts_cfg.get("max_dialogue_chars", 2600))
    media_info = project.get("media") or {}
    if not audio_duration:
        audio_duration = float(
            (media_info.get("video_only") or {}).get("duration")
            or (media_info.get("track1_zh") or {}).get("duration")
            or 0.0
        )

    if stability_override is not None:
        session_stability = round(
            float(np.clip(stability_override, 0.20, 0.75)), 2
        )
    else:
        median_stab = float(np.median([turn["line_stability"] for turn in turns]))
        session_stability = round(float(np.clip(median_stab, 0.30, 0.55)), 2)

    tag = build_name or f"{script_label}_{resolved_voice_id[:6]}"
    out_dir = project_dir / "output" / tag
    step4_dir = out_dir / "04_timeline_aligned"
    step5_dir = out_dir / "05_sfx_mix"
    step6_dir = out_dir / "06_final_mux"
    for directory in (out_dir, step4_dir, step5_dir, step6_dir):
        directory.mkdir(parents=True, exist_ok=True)

    print(
        f"[tts] script={script_label} | build={tag} | turns={len(turns)} | "
        f"model={model_id} | stability={session_stability:.2f} | "
        f"voice_id={resolved_voice_id}"
    )

    dialogue = synthesize_dialogue(
        project_dir,
        out_dir,
        turns,
        voice_id=resolved_voice_id,
        session_stability=session_stability,
        model_id=model_id,
        output_format=output_format,
        max_dialogue_chars=max_dialogue_chars,
        seed=seed,
        force=force,
        similarity_boost=similarity_boost,
        style=style,
        speed=tts_speed,
    )
    slice_run = slice_dialogue_turns(dialogue, out_dir)
    edl = build_initial_edl(
        slice_run["clips"],
        build_dir=rel_path(project_dir, out_dir),
        audio_duration=audio_duration,
        base_tempo=base_tempo,
    )
    srt_path = step6_dir / "final.srt"
    final_mp4 = step6_dir / "final.mp4"
    delivered = render_edl_deliverables(
        project_dir,
        edl,
        build_dir=out_dir,
        voice_dir=step4_dir,
        mix_dir=step5_dir,
        srt_path=srt_path,
        final_mp4=final_mp4,
        export_mp4=export_mp4,
    )
    render = delivered["render"]
    mix = delivered["mix"]

    counts = {"raw_1x": 0, "nudged_1x": 0, "stretched": 0, "overflow": 0}
    for clip in edl["clips"]:
        counts[clip.get("status", "raw_1x")] = (
            counts.get(clip.get("status", "raw_1x"), 0) + 1
        )

    steps = {
        "step1_request_json": rel_path(
            project_dir, out_dir / "01_dialogue_input" / "dialogue_request.json"
        ),
        "step2_raw_dir": rel_path(project_dir, out_dir / "02_dialogue_raw"),
        "step3_slices_dir": rel_path(project_dir, out_dir / "03_turn_slices"),
        "step3_slice_ledger": rel_path(
            project_dir, out_dir / "03_turn_slices" / "slice_ledger.json"
        ),
        "step4_edl": rel_path(project_dir, step4_dir / "timeline_edl.json"),
        "step4_align_ledger": rel_path(
            project_dir, step4_dir / "align_ledger.json"
        ),
        "step4_voice_raw_gain_wav": rel_path(
            project_dir, render["voice_raw_gain_wav"]
        ),
        "step4_voice_calibrated_mp3": rel_path(
            project_dir, render["voice_calibrated_mp3"]
        ),
        "step5_sfx_ducked_wav": (
            rel_path(project_dir, step5_dir / "sfx_ducked_only.wav")
            if (step5_dir / "sfx_ducked_only.wav").is_file()
            else None
        ),
        "step5_mix_wav": rel_path(project_dir, mix["mix_wav"]),
        "step5_mix_mp3": rel_path(project_dir, mix["mix_mp3"]),
        "step6_final_srt": rel_path(project_dir, srt_path),
        "step6_final_mp4": (
            rel_path(project_dir, final_mp4) if final_mp4.is_file() else None
        ),
    }
    manifest = {
        "build": tag,
        "script": script_label,
        "mode": "text_to_dialogue_edl",
        "voice_id": resolved_voice_id,
        "model_id": model_id,
        "session_stability": session_stability,
        "seed": seed,
        "base_tempo": base_tempo,
        "global_gain_db": render["global_gain_db"],
        "created_at": now_iso(),
        "turn_count": len(turns),
        "batch_count": dialogue["batch_count"],
        "api_calls": dialogue["api_calls"],
        "cache_hits": dialogue["cache_hits"],
        "counts": counts,
        "steps": steps,
    }
    state_path = out_dir / "tts_manifest.json"
    atomic_write_json(state_path, manifest)
    report_path = out_dir / "tts_report.md"
    atomic_write_text(report_path, render_tts_report(manifest, edl))
    project["tts_builds"] = project.get("tts_builds") or {}
    project["tts_builds"][tag] = {
        "created_at": manifest["created_at"],
        "script": script_label,
        "mode": manifest["mode"],
        "turn_count": len(turns),
        "batch_count": dialogue["batch_count"],
        "voice_id": resolved_voice_id,
        "counts": counts,
        "manifest": rel_path(project_dir, state_path),
        "timeline_edl": steps["step4_edl"],
        "slice_ledger": steps["step3_slice_ledger"],
        "mix_ledger": rel_path(project_dir, step5_dir / "mix_ledger.json"),
        "final_mp4": steps["step6_final_mp4"],
        "final_srt": steps["step6_final_srt"],
    }
    project["status"] = "tts_synthesized"
    save_project(project_dir, project)

    if agent_edit:
        from .editor_agent import run_editor_agent

        review = run_editor_agent(
            project_dir,
            build_name=tag,
            dry_run=False,
            force=force,
        )
        manifest["agent_review"] = review
        atomic_write_json(state_path, manifest)
        project["tts_builds"][tag]["agent_review"] = review
        save_project(project_dir, project)

    print(f"[tts] 诊断报告: {report_path}")
    return manifest