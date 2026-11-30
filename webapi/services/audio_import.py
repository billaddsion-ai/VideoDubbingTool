from __future__ import annotations

import math
import shutil
from pathlib import Path
from typing import Any

import librosa
import numpy as np
import soundfile as sf

from videodub.config import AUDIO_SR
from videodub.cue_sheet import ensure_cue_sheet
from videodub.media import (
    MediaError,
    decode_check,
    probe,
    probe_duration,
    probe_summary,
    resolve_tool,
    run,
)
from videodub.project import (
    atomic_write_json,
    atomic_write_text,
    ensure_project,
    load_json,
    now_iso,
    rel_path,
    save_project,
)
from videodub.tts import build_turns_from_cue
from videodub.tts_edl import build_initial_edl
from videodub.tts_mix import render_edl_deliverables, render_tts_report
from videodub.tts_slice import slice_dialogue_turns


def _media_entry(project_dir: Path, path: Path) -> dict[str, Any]:
    summary = probe_summary(probe(path))
    ok, msg = decode_check(path)
    if not ok:
        raise MediaError(f"{path.name} 解码失败: {msg}")
    return {
        "path": rel_path(project_dir, path),
        "size": path.stat().st_size,
        "duration": summary["duration"],
        "decode_ok": True,
        "decode_message": msg,
        "probe": summary,
    }


def import_source_audio_media(
    project_dir: Path,
    *,
    audio_path: Path,
    sfx_path: Path | None = None,
    video_path: Path | None = None,
) -> dict[str, Any]:
    """直接导入音频文件跳过 MKV 拆轨，生成规范 media/ 产物并登记至 project.json。"""
    project_dir = project_dir.resolve()
    audio_path = audio_path.resolve()
    if not audio_path.is_file():
        raise FileNotFoundError(f"导入音频不存在: {audio_path}")

    project = ensure_project(project_dir)
    media_dir = project_dir / "media"
    media_dir.mkdir(parents=True, exist_ok=True)
    ffmpeg = resolve_tool("ffmpeg")

    track1_zh = media_dir / "track1_zh.wav"
    run(
        [
            ffmpeg,
            "-y",
            "-hide_banner",
            "-nostdin",
            "-i",
            str(audio_path),
            "-ac",
            "1",
            "-ar",
            "16000",
            "-c:a",
            "pcm_s16le",
            str(track1_zh),
        ],
        timeout=300,
    )

    media_info: dict[str, Any] = {
        "track1_zh": _media_entry(project_dir, track1_zh),
    }

    if sfx_path is not None:
        sfx_resolved = sfx_path.resolve()
        if not sfx_resolved.is_file():
            raise FileNotFoundError(f"游戏音效文件不存在: {sfx_resolved}")
        track2_sfx = media_dir / "track2_3_sfx.wav"
        run(
            [
                ffmpeg,
                "-y",
                "-hide_banner",
                "-nostdin",
                "-i",
                str(sfx_resolved),
                "-ac",
                "2",
                "-ar",
                str(AUDIO_SR),
                "-c:a",
                "pcm_s16le",
                str(track2_sfx),
            ],
            timeout=300,
        )
        media_info["track2_3_sfx"] = _media_entry(project_dir, track2_sfx)

    if video_path is not None:
        vid_resolved = video_path.resolve()
        if not vid_resolved.is_file():
            raise FileNotFoundError(f"附带视频文件不存在: {vid_resolved}")
        video_only = media_dir / "video_only.mp4"
        run(
            [
                ffmpeg,
                "-y",
                "-hide_banner",
                "-nostdin",
                "-i",
                str(vid_resolved),
                "-map",
                "0:v:0",
                "-c:v",
                "copy",
                "-an",
                "-movflags",
                "+faststart",
                str(video_only),
            ],
            timeout=600,
        )
        media_info["video_only"] = _media_entry(project_dir, video_only)

    project["source"] = {
        "mkv": str(video_path.resolve()) if video_path else None,
        "imported_audio": str(audio_path),
        "size": audio_path.stat().st_size,
        "mtime": now_iso(),
    }
    project["media"] = {**(project.get("media") or {}), **media_info}
    project["status"] = "extracted"
    save_project(project_dir, project)
    print(
        f"[import-audio] 已导入原声轨: {audio_path.name} "
        f"({media_info['track1_zh']['duration']:.2f}s) -> media/track1_zh.wav"
    )
    return project


def import_dub_audio_build(
    project_dir: Path,
    *,
    audio_path: Path,
    build_name: str,
    alignment_json: Path | None = None,
    sfx_path: Path | None = None,
    video_path: Path | None = None,
    export_mp4: bool = True,
) -> dict[str, Any]:
    """直接导入外部配音音频跳过 TTS（以及可选跳过前置全部步骤），生成规范 Build、EDL 与可导出成品。"""
    project_dir = project_dir.resolve()
    audio_path = audio_path.resolve()
    if not audio_path.is_file():
        raise FileNotFoundError(f"外部配音音频不存在: {audio_path}")

    project = ensure_project(project_dir)
    media_dir = project_dir / "media"
    media_dir.mkdir(parents=True, exist_ok=True)
    ffmpeg = resolve_tool("ffmpeg")

    if sfx_path is not None:
        sfx_resolved = sfx_path.resolve()
        if not sfx_resolved.is_file():
            raise FileNotFoundError(f"游戏音效文件不存在: {sfx_resolved}")
        track2_sfx = media_dir / "track2_3_sfx.wav"
        run(
            [
                ffmpeg,
                "-y",
                "-hide_banner",
                "-nostdin",
                "-i",
                str(sfx_resolved),
                "-ac",
                "2",
                "-ar",
                str(AUDIO_SR),
                "-c:a",
                "pcm_s16le",
                str(track2_sfx),
            ],
            timeout=300,
        )
        project.setdefault("media", {})["track2_3_sfx"] = _media_entry(project_dir, track2_sfx)

    if video_path is not None:
        vid_resolved = video_path.resolve()
        if not vid_resolved.is_file():
            raise FileNotFoundError(f"附带视频文件不存在: {vid_resolved}")
        video_only = media_dir / "video_only.mp4"
        run(
            [
                ffmpeg,
                "-y",
                "-hide_banner",
                "-nostdin",
                "-i",
                str(vid_resolved),
                "-map",
                "0:v:0",
                "-c:v",
                "copy",
                "-an",
                "-movflags",
                "+faststart",
                str(video_only),
            ],
            timeout=600,
        )
        project.setdefault("media", {})["video_only"] = _media_entry(project_dir, video_only)

    save_project(project_dir, project)

    out_dir = project_dir / "output" / build_name
    step1_dir = out_dir / "01_dialogue_input"
    step2_dir = out_dir / "02_dialogue_raw"
    step3_dir = out_dir / "03_turn_slices"
    step4_dir = out_dir / "04_timeline_aligned"
    step5_dir = out_dir / "05_sfx_mix"
    step6_dir = out_dir / "06_final_mux"
    for d in (step1_dir, step2_dir, step3_dir / "raw", step3_dir / "sliced", step4_dir, step5_dir, step6_dir):
        d.mkdir(parents=True, exist_ok=True)

    # 留档原始导入音频
    ext = audio_path.suffix.lower() or ".mp3"
    raw_copy = step2_dir / (f"raw_dialogue{ext}" if ext in {".mp3", ".wav"} else "raw_dialogue.mp3")
    if ext == ".mp3":
        shutil.copyfile(audio_path, raw_copy)
    else:
        raw_mp3 = step2_dir / "raw_dialogue.mp3"
        run(
            [
                ffmpeg,
                "-y",
                "-hide_banner",
                "-nostdin",
                "-i",
                str(audio_path),
                "-c:a",
                "libmp3lame",
                "-b:a",
                "192k",
                str(raw_mp3),
            ],
            timeout=300,
        )
        raw_copy = raw_mp3

    atomic_write_json(
        step1_dir / "dialogue_request.json",
        {
            "created_at": now_iso(),
            "mode": "imported_audio",
            "source_audio": str(audio_path),
            "alignment_json": str(alignment_json) if alignment_json else None,
        },
    )

    media_info = project.get("media") or {}
    audio_dur = probe_duration(probe(audio_path))
    video_dur = float((media_info.get("video_only") or {}).get("duration") or 0.0)
    track1_dur = float((media_info.get("track1_zh") or {}).get("duration") or 0.0)
    timeline_duration = max(audio_dur, video_dur, track1_dur)

    if alignment_json is not None and alignment_json.resolve().is_file():
        align_path = alignment_json.resolve()
        meta = load_json(align_path)
        shutil.copyfile(align_path, step2_dir / "raw_dialogue_response.json")
        cue_sheet = ensure_cue_sheet(project_dir)
        turns = build_turns_from_cue(cue_sheet)
        dialogue = {
            "batches": [
                {
                    "index": 1,
                    "turns": turns,
                    "mp3_path": raw_copy,
                    "meta": meta,
                }
            ]
        }
        slice_run = slice_dialogue_turns(dialogue, out_dir)
        edl = build_initial_edl(
            slice_run["clips"],
            build_dir=rel_path(project_dir, out_dir),
            audio_duration=float(cue_sheet.get("audio_duration") or timeline_duration),
            base_tempo=1.0,
        )
        turn_count = len(turns)
        mode_tag = "imported_audio_aligned"
    else:
        # 无需前置台本/对齐文件，将外部音频直接标准化为单 Clip 声明式 EDL，统一复用同一渲染链路
        y, _ = librosa.load(str(audio_path), sr=AUDIO_SR, mono=True)
        y = y.astype(np.float32, copy=False)
        wav_dur = round(len(y) / float(AUDIO_SR), 3)
        sliced_wav = step3_dir / "sliced" / "turn_01_seg1.wav"
        raw_wav = step3_dir / "raw" / "turn_01_seg1.wav"
        sf.write(str(raw_wav), y, AUDIO_SR, subtype="PCM_16")
        sf.write(str(sliced_wav), y, AUDIO_SR, subtype="PCM_16")
        y_f32 = np.asarray(y, dtype=np.float32).ravel()
        rms = float(np.sqrt(float(np.dot(y_f32, y_f32)) / y_f32.size)) if y_f32.size else 0.0
        rms_db = round(20.0 * math.log10(max(rms, 1e-9)), 2)
        del y, y_f32

        atomic_write_json(
            step3_dir / "slice_ledger.json",
            {
                "created_at": now_iso(),
                "turn_count": 1,
                "median_turn_rms_db": rms_db,
                "slices": [
                    {
                        "turn": 1,
                        "seg_id": "1",
                        "batch_index": 1,
                        "vs_start": 0.0,
                        "vs_end": wav_dur,
                        "first_spoken_sec": 0.0,
                        "last_spoken_sec": wav_dur,
                        "slice_start": 0.0,
                        "slice_end": wav_dur,
                        "pre_speech_lead_sec": 0.0,
                        "tail_keep_sec": 0.0,
                        "rms_db": rms_db,
                        "en_rel_db": 0.0,
                        "raw_wav": rel_path(out_dir, raw_wav),
                        "sliced_wav": rel_path(out_dir, sliced_wav),
                    }
                ],
            },
        )
        seed_clip = {
            "clip_id": "1",
            "seg_id": "1",
            "wav_path": rel_path(out_dir, sliced_wav),
            "wav_total_dur": wav_dur,
            "source_in_sec": 0.0,
            "source_out_sec": wav_dur,
            "speech_offset_sec": 0.0,
            "orig_start": 0.0,
            "orig_end": wav_dur,
            "orig_gap_after": max(0.0, round(timeline_duration - wav_dur, 3)),
            "placed_start": 0.0,
            "tempo": 1.0,
            "gain_db": 0.0,
            "status": "raw_1x",
            "zh": f"[直接导入音频] {audio_path.name}",
            "en": f"[Imported Audio] {audio_path.stem}",
            "zh_cps": 0.0,
            "zh_rel_db": 0.0,
            "en_rms_db": rms_db,
            "en_rel_db": 0.0,
            "words": [
                {
                    "idx": 0,
                    "word": audio_path.stem,
                    "clip_rel_start": 0.0,
                    "clip_rel_end": wav_dur,
                }
            ],
        }
        edl = build_initial_edl(
            [seed_clip],
            build_dir=rel_path(project_dir, out_dir),
            audio_duration=round(timeline_duration, 3),
            base_tempo=1.0,
        )
        turn_count = 1
        mode_tag = "imported_audio_direct"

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
        st = clip.get("status", "raw_1x")
        counts[st] = counts.get(st, 0) + 1

    steps = {
        "step1_request_json": rel_path(project_dir, step1_dir / "dialogue_request.json"),
        "step2_raw_dir": rel_path(project_dir, step2_dir),
        "step3_slices_dir": rel_path(project_dir, step3_dir),
        "step3_slice_ledger": rel_path(project_dir, step3_dir / "slice_ledger.json"),
        "step4_edl": rel_path(project_dir, step4_dir / "timeline_edl.json"),
        "step4_align_ledger": rel_path(project_dir, step4_dir / "align_ledger.json"),
        "step4_voice_raw_gain_wav": rel_path(project_dir, render["voice_raw_gain_wav"]),
        "step4_voice_calibrated_mp3": rel_path(project_dir, render["voice_calibrated_mp3"]),
        "step5_sfx_ducked_wav": (
            rel_path(project_dir, step5_dir / "sfx_ducked_only.wav")
            if (step5_dir / "sfx_ducked_only.wav").is_file()
            else None
        ),
        "step5_mix_wav": rel_path(project_dir, mix["mix_wav"]),
        "step5_mix_mp3": rel_path(project_dir, mix["mix_mp3"]),
        "step6_final_srt": rel_path(project_dir, srt_path),
        "step6_final_mp4": rel_path(project_dir, final_mp4) if final_mp4.is_file() else None,
    }
    manifest = {
        "build": build_name,
        "script": audio_path.stem,
        "mode": mode_tag,
        "voice_id": "imported_external",
        "model_id": "imported_audio",
        "session_stability": 0.0,
        "seed": None,
        "base_tempo": 1.0,
        "global_gain_db": render["global_gain_db"],
        "created_at": now_iso(),
        "turn_count": turn_count,
        "batch_count": 1,
        "api_calls": 0,
        "cache_hits": 0,
        "counts": counts,
        "steps": steps,
    }
    state_path = out_dir / "tts_manifest.json"
    atomic_write_json(state_path, manifest)
    atomic_write_text(out_dir / "tts_report.md", render_tts_report(manifest, edl))

    project["tts_builds"] = project.get("tts_builds") or {}
    project["tts_builds"][build_name] = {
        "created_at": manifest["created_at"],
        "script": manifest["script"],
        "mode": mode_tag,
        "turn_count": turn_count,
        "batch_count": 1,
        "voice_id": "imported_external",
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
    print(f"[import-dub] 外部配音导入完成 -> output/{build_name} (mode={mode_tag})")
    return manifest
