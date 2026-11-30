from __future__ import annotations

import base64
import io
import re
import time
from pathlib import Path
from typing import Any, Callable

import httpx
import librosa
import numpy as np
import soundfile as sf

from .config import AUDIO_SR, DEFAULT_TTS, load_api_key, load_voice_id
from .project import (
    atomic_write_bytes,
    atomic_write_json,
    ensure_project,
    load_json,
    now_iso,
    rel_path,
)
from .tts_dialogue import (
    DIALOGUE_MODELS,
    RETRY_DELAYS,
    RETRY_STATUS,
    STANDARD_TTS_URL_TMPL,
    DialogueError,
    strip_inline_tags,
    synthesize_dialogue_batch,
)
from .tts_slice import apply_cosine_fade, extract_turn_slice_from_audio

SR = AUDIO_SR


def _safe_id(value: str) -> str:
    return re.sub(r"[^A-Za-z0-9_-]", "_", str(value))


def _reroll_dir(build_dir: Path, clip_id: str) -> Path:
    return build_dir / "08_manual_edit" / "rerolls" / f"clip_{_safe_id(clip_id)}"


def _legacy_seg_reroll_dir(build_dir: Path, clip_id: str) -> Path:
    return build_dir / "08_manual_edit" / "rerolls" / f"seg_{_safe_id(clip_id)}"


def _takes_manifest_path(build_dir: Path, clip_id: str) -> Path:
    return _reroll_dir(build_dir, clip_id) / "takes.json"


def _subclip_original_baseline_path(build_dir: Path, clip_id: str) -> Path:
    return _reroll_dir(build_dir, clip_id) / "original_subclip.json"


def neighbor_context_for_clip(
    edl: dict[str, Any], clip_id: str
) -> tuple[str | None, str | None, dict[str, Any], dict[str, Any] | None, dict[str, Any] | None]:
    """按当前时间轴实际播放顺序（placed_start）获取目标 clip 紧邻的前后存活片段上下文（自动排除已删除片段并适配换位/拆分）。"""
    raw_clips = edl.get("clips") or []
    ordered = sorted(
        raw_clips,
        key=lambda c: (float(c.get("placed_start") or 0.0), str(c.get("clip_id") or "")),
    )
    target = str(clip_id)
    pos = next((i for i, c in enumerate(ordered) if str(c.get("clip_id")) == target), None)
    if pos is None:
        raise DialogueError(f"当前 EDL 中找不到 clip_id={target}")

    cur_clip = ordered[pos]
    prev_clip = next(
        (ordered[i] for i in range(pos - 1, -1, -1) if str(ordered[i].get("en") or "").strip()),
        None,
    )
    next_clip = next(
        (
            ordered[i]
            for i in range(pos + 1, len(ordered))
            if str(ordered[i].get("en") or "").strip()
        ),
        None,
    )
    prev_en = str(prev_clip.get("en") or "").strip() if prev_clip else ""
    next_en = str(next_clip.get("en") or "").strip() if next_clip else ""
    return prev_en or None, next_en or None, cur_clip, prev_clip, next_clip


def _ensure_subclip_original_take(
    build_dir: Path,
    cur_clip: dict[str, Any],
    *,
    allow_write: bool = True,
) -> dict[str, Any] | None:
    """为拆分子句（如 5a / 5b）保留独立的初剪原版切片（供精准对比试听和一键恢复该子句，不波及兄弟子句）。"""
    cid = str(cur_clip["clip_id"])
    baseline_path = _subclip_original_baseline_path(build_dir, cid)
    if baseline_path.is_file():
        saved = load_json(baseline_path)
        wav_rel = str(saved.get("wav_path") or "")
        if wav_rel and (build_dir / wav_rel).is_file():
            return saved

    src_wav_rel = str(cur_clip.get("wav_path") or "")
    src_wav = build_dir / src_wav_rel
    if not src_wav.is_file():
        return None

    s_in = max(0.0, float(cur_clip.get("source_in_sec") or 0.0))
    s_out = float(cur_clip.get("source_out_sec") or cur_clip.get("wav_total_dur") or 0.0)
    sub_dur = round(max(0.0, s_out - s_in), 3)

    # 若尚未写入独立子句原版 WAV 且允许落盘，按 [source_in_sec, source_out_sec] 无损切出独立试听副本
    rebased_words: list[dict[str, Any]] = []
    for idx, w in enumerate(cur_clip.get("words") or []):
        rs = max(0.0, round(float(w["clip_rel_start"]) - s_in, 3))
        re_val = max(rs + 0.04, round(float(w["clip_rel_end"]) - s_in, 3))
        rebased_words.append(
            {
                "idx": idx,
                "word": w["word"],
                "clip_rel_start": rs,
                "clip_rel_end": re_val,
            }
        )
    speech_off = (
        rebased_words[0]["clip_rel_start"]
        if rebased_words
        else round(float(cur_clip.get("speech_offset_sec") or 0.0), 3)
    )

    if allow_write:
        seg_dir = _reroll_dir(build_dir, cid)
        seg_dir.mkdir(parents=True, exist_ok=True)
        out_wav = seg_dir / "original_subclip.wav"
        samples, sr = sf.read(str(src_wav), dtype="float32")
        if samples.ndim > 1:
            samples = samples.mean(axis=1)
        i0 = max(0, min(len(samples), int(round(s_in * sr))))
        i1 = max(i0 + 1, min(len(samples), int(round(s_out * sr))))
        piece = apply_cosine_fade(samples[i0:i1], sr=sr)
        sf.write(str(out_wav), piece, sr, subtype="PCM_16")
        sub_dur = round(len(piece) / float(sr), 3)
        entry = {
            "take_id": "original",
            "label": f"拆分子句原版 (#{cid})",
            "is_original": True,
            "created_at": now_iso(),
            "en": str(cur_clip.get("en") or ""),
            "zh": str(cur_clip.get("zh") or ""),
            "wav_path": rel_path(build_dir, out_wav),
            "source_in_sec": 0.0,
            "source_out_sec": sub_dur,
            "wav_total_dur": sub_dur,
            "speech_offset_sec": speech_off,
            "en_rms_db": cur_clip.get("en_rms_db"),
            "words": rebased_words,
        }
        atomic_write_json(baseline_path, entry)
        return entry

    return {
        "take_id": "original",
        "label": f"拆分子句原版 (#{cid})",
        "is_original": True,
        "created_at": None,
        "en": str(cur_clip.get("en") or ""),
        "zh": str(cur_clip.get("zh") or ""),
        "wav_path": src_wav_rel,
        "source_in_sec": round(s_in, 3),
        "source_out_sec": round(s_out, 3),
        "wav_total_dur": float(cur_clip.get("wav_total_dur") or sub_dur),
        "speech_offset_sec": float(cur_clip.get("speech_offset_sec") or 0.0),
        "en_rms_db": cur_clip.get("en_rms_db"),
        "words": list(cur_clip.get("words") or []),
    }


def list_clip_takes(
    build_dir: Path,
    clip_id: str,
    *,
    edl: dict[str, Any] | None = None,
    initial_edl: dict[str, Any] | None = None,
    allow_write_baseline: bool = False,
) -> list[dict[str, Any]]:
    """列出指定片段（整句或拆分子句）的所有可选配音版本（始终保留原版 original + 全部重抽 Take）。"""
    target = str(clip_id)
    takes: list[dict[str, Any]] = []

    if initial_edl is None:
        init_path = build_dir / "04_timeline_aligned" / "timeline_edl.json"
        if init_path.is_file():
            initial_edl = load_json(init_path)

    cur_clip = (
        next((c for c in (edl.get("clips") or []) if str(c.get("clip_id")) == target), None)
        if isinstance(edl, dict)
        else None
    )
    orig_clip = (
        next(
            (c for c in (initial_edl.get("clips") or []) if str(c.get("clip_id")) == target),
            None,
        )
        if isinstance(initial_edl, dict)
        else None
    )

    if orig_clip is not None and not (cur_clip and cur_clip.get("split_from")):
        takes.append(
            {
                "take_id": "original",
                "label": "初剪原版",
                "is_original": True,
                "created_at": initial_edl.get("created_at") if isinstance(initial_edl, dict) else None,
                "en": str(orig_clip.get("en") or ""),
                "zh": str(orig_clip.get("zh") or ""),
                "wav_path": str(orig_clip.get("wav_path") or ""),
                "source_in_sec": 0.0,
                "source_out_sec": float(orig_clip.get("wav_total_dur") or 0.0),
                "wav_total_dur": float(orig_clip.get("wav_total_dur") or 0.0),
                "speech_offset_sec": float(orig_clip.get("speech_offset_sec") or 0.0),
                "en_rms_db": orig_clip.get("en_rms_db"),
                "words": list(orig_clip.get("words") or []),
            }
        )
    elif cur_clip is not None:
        sub_orig = _ensure_subclip_original_take(
            build_dir, cur_clip, allow_write=allow_write_baseline
        )
        if sub_orig is not None:
            takes.append(sub_orig)

    # 读取 clip_<id> 目录下的 Take，兼容读取旧版 seg_<id> 目录
    seen_ids: set[str] = {t["take_id"] for t in takes}
    for manifest_p in (
        _takes_manifest_path(build_dir, target),
        _legacy_seg_reroll_dir(build_dir, target) / "takes.json",
    ):
        if not manifest_p.is_file():
            continue
        doc = load_json(manifest_p)
        for item in doc.get("takes") or []:
            tid = str(item.get("take_id") or "")
            wav_rel = str(item.get("wav_path") or "")
            if tid and tid not in seen_ids and wav_rel and (build_dir / wav_rel).is_file():
                seen_ids.add(tid)
                takes.append(item)

    return takes


def _synthesize_single_standard_tts(
    client: httpx.Client,
    *,
    api_key: str,
    voice_id: str,
    model_id: str,
    output_format: str,
    en_text: str,
    prev_en: str | None,
    next_en: str | None,
    stability: float,
    seed: int | None,
    speed: float,
) -> tuple[bytes, dict[str, Any]]:
    clean_text = strip_inline_tags(en_text)
    if not clean_text:
        raise DialogueError("待合成的英文台词不能为空")

    url = STANDARD_TTS_URL_TMPL.format(voice_id=voice_id)
    voice_settings: dict[str, Any] = {
        "stability": round(float(stability), 2),
        "similarity_boost": 0.88,
        "speed": round(float(speed), 3),
    }
    if model_id == "eleven_multilingual_v2":
        voice_settings["style"] = 0.0
        voice_settings["use_speaker_boost"] = False

    payload: dict[str, Any] = {
        "text": clean_text,
        "model_id": model_id,
        "voice_settings": voice_settings,
    }
    if prev_en:
        payload["previous_text"] = strip_inline_tags(prev_en)
    if next_en:
        payload["next_text"] = strip_inline_tags(next_en)
    if seed is not None:
        payload["seed"] = int(seed)

    last_err = None
    for attempt in range(len(RETRY_DELAYS) + 1):
        try:
            resp = client.post(
                url,
                params={"output_format": output_format},
                headers={
                    "xi-api-key": api_key,
                    "Content-Type": "application/json",
                },
                json=payload,
            )
        except httpx.RequestError as exc:
            last_err = str(exc)
            if attempt < len(RETRY_DELAYS):
                time.sleep(RETRY_DELAYS[attempt])
                continue
            raise DialogueError(f"单句 TTS 网络请求失败: {exc}") from exc

        if resp.status_code == 200:
            data = resp.json()
            audio_b64 = data.get("audio_base64")
            if not audio_b64:
                raise DialogueError("单句 TTS 响应缺少 audio_base64")
            mp3_bytes = base64.b64decode(audio_b64)
            alignment = data.get("alignment") or data.get("normalized_alignment")
            if not alignment or not alignment.get("characters"):
                raise DialogueError("单句 TTS 响应缺少字符级 alignment")
            y_probe, _ = librosa.load(io.BytesIO(mp3_bytes), sr=SR, mono=True)
            dur = len(y_probe) / float(SR)
            meta = {
                "request_id": resp.headers.get("request-id") or resp.headers.get("x-request-id"),
                "voice_segments": [
                    {
                        "dialogue_input_index": 0,
                        "start_time_seconds": 0.0,
                        "end_time_seconds": round(dur, 4),
                        "character_start_index": 0,
                        "character_end_index": len(alignment["characters"]),
                    }
                ],
                "alignment": alignment,
            }
            return mp3_bytes, meta

        if resp.status_code == 401:
            raise DialogueError("ElevenLabs 鉴权失败：API Key 无效")
        if resp.status_code in RETRY_STATUS and attempt < len(RETRY_DELAYS):
            time.sleep(RETRY_DELAYS[attempt])
            continue
        raise DialogueError(f"单句 TTS HTTP {resp.status_code}: {resp.text[:800]}")

    raise DialogueError(f"单句 TTS 重试失败: {last_err}")


def reroll_clip_audio(
    project_dir: Path,
    build_dir: Path,
    *,
    clip_id: str,
    en_text: str,
    edl: dict[str, Any],
    voice_id: str | None = None,
    model_id: str | None = None,
    stability: float | None = None,
    seed: int | None = None,
    context_mode: str = "sandwich",
    tts_speed: float = 1.05,
    synthesizer: Callable[..., tuple[bytes, dict[str, Any], int]] | None = None,
) -> dict[str, Any]:
    """为单个片段（整句或拆分子句如 5b）独立重抽配音 Take，落盘至 08_manual_edit/rerolls/clip_<id>/。"""
    project_dir = project_dir.resolve()
    build_dir = build_dir.resolve()
    cleaned_en = str(en_text or "").strip()
    if not cleaned_en:
        raise DialogueError("重抽台词不能为空")

    project = ensure_project(project_dir)
    manifest_p = build_dir / "tts_manifest.json"
    manifest = load_json(manifest_p) if manifest_p.is_file() else {}
    tts_cfg = dict(DEFAULT_TTS)
    tts_cfg.update(project.get("config", {}).get("tts") or {})

    resolved_voice_id = (
        voice_id
        or manifest.get("voice_id")
        or project.get("config", {}).get("voice_id")
        or load_voice_id(None)
    )
    resolved_model = str(model_id or manifest.get("model_id") or tts_cfg["model_id"])
    output_format = str(tts_cfg["output_format"])
    resolved_stability = round(
        float(
            np.clip(
                stability
                if stability is not None
                else float(manifest.get("session_stability") or tts_cfg["stability"]),
                0.20,
                0.75,
            )
        ),
        2,
    )

    prev_en, next_en, ref_clip, _prev_c, _next_c = neighbor_context_for_clip(edl, clip_id)
    # 若目标是拆分子句，在任何替换前先固化该子句自己的初剪原版基线 WAV，保证随时可切回该子句原版
    if ref_clip.get("split_from") or str(ref_clip.get("clip_id")) != str(ref_clip.get("seg_id")):
        _ensure_subclip_original_take(build_dir, ref_clip, allow_write=True)

    use_context = context_mode == "sandwich" and bool(prev_en or next_en)

    if synthesizer is not None:
        audio_bytes, meta, target_idx = synthesizer(
            en_text=cleaned_en,
            prev_en=prev_en if use_context else None,
            next_en=next_en if use_context else None,
            voice_id=resolved_voice_id,
            model_id=resolved_model,
            stability=resolved_stability,
            seed=seed,
            output_format=output_format,
        )
    else:
        api_key = load_api_key()
        with httpx.Client(timeout=httpx.Timeout(180.0, connect=30.0)) as client:
            if resolved_model in DIALOGUE_MODELS:
                inputs: list[dict[str, str]] = []
                if use_context and prev_en:
                    inputs.append({"text": prev_en, "voice_id": resolved_voice_id})
                target_idx = len(inputs)
                inputs.append({"text": cleaned_en, "voice_id": resolved_voice_id})
                if use_context and next_en:
                    inputs.append({"text": next_en, "voice_id": resolved_voice_id})

                payload: dict[str, Any] = {
                    "model_id": resolved_model,
                    "settings": {"stability": resolved_stability},
                    "inputs": inputs,
                }
                if seed is not None:
                    payload["seed"] = int(seed)
                audio_bytes, meta = synthesize_dialogue_batch(
                    client,
                    api_key=api_key,
                    output_format=output_format,
                    payload=payload,
                )
            else:
                target_idx = 0
                audio_bytes, meta = _synthesize_single_standard_tts(
                    client,
                    api_key=api_key,
                    voice_id=resolved_voice_id,
                    model_id=resolved_model,
                    output_format=output_format,
                    en_text=cleaned_en,
                    prev_en=prev_en if use_context else None,
                    next_en=next_en if use_context else None,
                    stability=resolved_stability,
                    seed=seed,
                    speed=tts_speed,
                )

    full_audio, sr = librosa.load(io.BytesIO(audio_bytes), sr=SR, mono=True)
    sliced = extract_turn_slice_from_audio(
        full_audio,
        sr,
        meta,
        target_input_index=target_idx,
    )

    clip_dir = _reroll_dir(build_dir, clip_id)
    clip_dir.mkdir(parents=True, exist_ok=True)
    takes_path = _takes_manifest_path(build_dir, clip_id)
    existing_doc = (
        load_json(takes_path)
        if takes_path.is_file()
        else {"clip_id": str(clip_id), "seg_id": str(ref_clip.get("seg_id")), "takes": []}
    )
    existing_takes: list[dict[str, Any]] = list(existing_doc.get("takes") or [])

    next_num = len(existing_takes) + 1
    take_id = f"take_{next_num:02d}"
    while any(t.get("take_id") == take_id for t in existing_takes):
        next_num += 1
        take_id = f"take_{next_num:02d}"

    raw_mp3_path = clip_dir / f"{take_id}_raw.mp3"
    wav_path = clip_dir / f"{take_id}.wav"
    atomic_write_bytes(raw_mp3_path, audio_bytes)
    sf.write(str(wav_path), sliced["samples"], SR, subtype="PCM_16")

    take_entry = {
        "take_id": take_id,
        "label": f"重抽 Take {next_num}",
        "is_original": False,
        "created_at": now_iso(),
        "clip_id": str(clip_id),
        "seg_id": str(ref_clip.get("seg_id")),
        "en": cleaned_en,
        "zh": str(ref_clip.get("zh") or ""),
        "model_id": resolved_model,
        "voice_id": resolved_voice_id,
        "stability": resolved_stability,
        "seed": seed,
        "context_mode": "sandwich" if use_context else "single",
        "request_id": meta.get("request_id"),
        "wav_path": rel_path(build_dir, wav_path),
        "raw_mp3_path": rel_path(build_dir, raw_mp3_path),
        "source_in_sec": 0.0,
        "source_out_sec": sliced["wav_total_dur"],
        "wav_total_dur": sliced["wav_total_dur"],
        "speech_offset_sec": sliced["speech_offset_sec"],
        "en_rms_db": sliced["en_rms_db"],
        "words": sliced["words"],
    }
    existing_takes.append(take_entry)
    atomic_write_json(
        takes_path,
        {
            "clip_id": str(clip_id),
            "seg_id": str(ref_clip.get("seg_id")),
            "updated_at": now_iso(),
            "takes": existing_takes,
        },
    )
    return take_entry


def delete_clip_take(
    build_dir: Path,
    clip_id: str,
    take_id: str,
    *,
    edl: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """删除单段音频的指定重抽记录及其落盘 WAV/MP3 文件（严禁删除原版或当前正在时间轴上使用的版本）。"""
    build_dir = build_dir.resolve()
    target_cid = str(clip_id)
    target_tid = str(take_id or "").strip()
    if not target_tid:
        raise DialogueError("take_id 不能为空")
    if target_tid == "original":
        raise DialogueError("初剪原版切片不能删除")

    cur_clip = (
        next((c for c in (edl.get("clips") or []) if str(c.get("clip_id")) == target_cid), None)
        if isinstance(edl, dict)
        else None
    )
    if cur_clip is not None and str(cur_clip.get("take_id") or "") == target_tid:
        raise DialogueError("该重抽版本当前正在时间轴上使用，请先切换为原版或其他版本后再删除")

    rerolls_root = (build_dir / "08_manual_edit" / "rerolls").resolve()
    removed_entry: dict[str, Any] | None = None
    remaining_count = 0

    for manifest_p in (
        _takes_manifest_path(build_dir, target_cid),
        _legacy_seg_reroll_dir(build_dir, target_cid) / "takes.json",
    ):
        if not manifest_p.is_file():
            continue
        doc = load_json(manifest_p)
        takes_list: list[dict[str, Any]] = list(doc.get("takes") or [])
        match = next((t for t in takes_list if str(t.get("take_id")) == target_tid), None)
        if match is None:
            continue

        if cur_clip is not None and match.get("wav_path") and str(cur_clip.get("wav_path") or "") == str(match.get("wav_path")):
            raise DialogueError("该重抽版本当前正在时间轴上使用，请先切换为原版或其他版本后再删除")

        removed_entry = match
        kept = [t for t in takes_list if str(t.get("take_id")) != target_tid]
        remaining_count = len(kept)
        atomic_write_json(
            manifest_p,
            {
                **doc,
                "updated_at": now_iso(),
                "takes": kept,
            },
        )
        # 安全清理该 Take 对应的 WAV 与原始 MP3 文件（严格限定在 rerolls 目录下）
        for rel_key in ("wav_path", "raw_mp3_path"):
            rel_val = str(match.get(rel_key) or "").strip()
            if not rel_val:
                continue
            cand = (build_dir / rel_val).resolve()
            if rerolls_root in cand.parents and cand.is_file():
                cand.unlink(missing_ok=True)
        break

    if removed_entry is None:
        raise DialogueError(f"找不到片段 #{target_cid} 的重抽记录 {target_tid}")

    return {
        "deleted_take_id": target_tid,
        "clip_id": target_cid,
        "remaining_takes": remaining_count,
    }
