from __future__ import annotations

import copy
import math
import tempfile
from pathlib import Path
from typing import Any

import numpy as np
import soundfile as sf

from .config import AUDIO_SR, DEFAULT_EDL
from .media import encode_wav_to_mp3, resolve_tool, run
from .project import atomic_write_json, now_iso
from .tts_slice import (
    apply_cosine_fade,
    find_valley_zero_crossing,
    trim_split_boundary_silence,
)

SR = AUDIO_SR
PEAK_TARGET = 0.871  # -1.2 dBFS，只做整轨缩放，保留句间原始音量动态
TEMPO_MIN = float(DEFAULT_EDL["tempo_min"])
TEMPO_MAX = float(DEFAULT_EDL["tempo_max"])
VIDEO_SPEED_MIN = float(DEFAULT_EDL["video_speed_min"])
VIDEO_SPEED_MAX = float(DEFAULT_EDL["video_speed_max"])
SPLIT_SILENCE_RMS_DB = float(DEFAULT_EDL["split_silence_rms_db"])
SPLIT_SILENCE_PEAK_DB = float(DEFAULT_EDL["split_silence_peak_db"])
SPLIT_SILENCE_GUARD_SEC = float(DEFAULT_EDL["split_silence_guard_sec"])
MAX_EDIT_HISTORY = int(DEFAULT_EDL.get("max_edit_history", 40))
MIN_CLIP_SEC = 0.12
MIN_VIDEO_CLIP_SEC = 0.10
INITIAL_MIN_GAP_SEC = 0.03
EDGE_FADE_SEC = 0.012


class EdlError(RuntimeError):
    pass


def clip_duration(clip: dict[str, Any]) -> float:
    return max(0.0, float(clip["source_out_sec"]) - float(clip["source_in_sec"]))


def clip_placed_end(clip: dict[str, Any]) -> float:
    return float(clip["placed_start"]) + clip_duration(clip) / float(clip["tempo"])


def clip_screen_time(clip: dict[str, Any], source_time: float) -> float:
    """把切片 WAV 内的时间换算到成片屏幕时间。"""
    return float(clip["placed_start"]) + (
        float(source_time) - float(clip["source_in_sec"])
    ) / float(clip["tempo"])


_clip_duration = clip_duration
_placed_end = clip_placed_end
_screen_time = clip_screen_time


def _find_clip(edl: dict[str, Any], clip_id: str) -> tuple[int, dict[str, Any]]:
    for index, clip in enumerate(edl.get("clips") or []):
        if str(clip.get("clip_id")) == str(clip_id):
            return index, clip
    raise EdlError(f"找不到 clip_id={clip_id}")


def _unique_split_ids(edl: dict[str, Any], clip_id: str) -> tuple[str, str]:
    existing = {str(c.get("clip_id")) for c in (edl.get("clips") or [])}
    left_id, right_id = f"{clip_id}a", f"{clip_id}b"
    suffix = 1
    while left_id in existing or right_id in existing:
        suffix += 1
        left_id = f"{clip_id}a{suffix}"
        right_id = f"{clip_id}b{suffix}"
    return left_id, right_id


def _record(
    edl: dict[str, Any],
    op: str,
    clip_id: str,
    params: dict[str, Any],
    before: Any,
    after: Any,
    reason: str = "",
    actor: str = "editor_agent",
) -> None:
    """所有写操作统一记账并自动淘汰过早的历史快照，防止长时间剪辑导致 EDL 膨胀和内存暴涨。"""
    history = edl.setdefault("edit_history", [])
    prev_max_seq = max((int(h.get("seq") or 0) for h in history), default=0)
    next_seq = max(prev_max_seq, int(edl.get("history_seq") or 0)) + 1
    edl["history_seq"] = next_seq
    history.append(
        {
            "seq": next_seq,
            "timestamp": now_iso(),
            "actor": actor,
            "op": op,
            "clip_id": str(clip_id),
            "params": params,
            "before": before,
            "after": after,
            "reason": reason,
        }
    )
    if len(history) > MAX_EDIT_HISTORY:
        # 保留 build_initial 基线记录（如有），其余只保留最新 MAX_EDIT_HISTORY 条可撤销快照
        init_entries = [h for h in history if h.get("op") == "build_initial"][:1]
        undo_entries = [h for h in history if h.get("op") != "build_initial"]
        keep_limit = max(1, MAX_EDIT_HISTORY - len(init_entries))
        edl["edit_history"] = init_entries + undo_entries[-keep_limit:]


def _snapshot(clip: Any) -> Any:
    return copy.deepcopy(clip)


def find_edl_overlaps(
    edl: dict[str, Any],
    *,
    min_gap_tol: float = -0.005,
) -> list[dict[str, Any]]:
    """检查当前 EDL 中是否存在片段时间轴重叠或越界。"""
    clips = edl.get("clips") or []
    issues: list[dict[str, Any]] = []
    ordered = sorted(clips, key=lambda c: (float(c["placed_start"]), str(c["clip_id"])))
    for clip in ordered:
        p_start = float(clip["placed_start"])
        if p_start < -1e-6:
            issues.append(
                {
                    "type": "negative_start",
                    "clip_id": str(clip["clip_id"]),
                    "placed_start": round(p_start, 3),
                }
            )
    for prev_clip, curr_clip in zip(ordered, ordered[1:]):
        prev_end = _placed_end(prev_clip)
        curr_start = float(curr_clip["placed_start"])
        gap = curr_start - prev_end
        if gap < min_gap_tol:
            issues.append(
                {
                    "type": "overlap",
                    "left_clip_id": str(prev_clip["clip_id"]),
                    "right_clip_id": str(curr_clip["clip_id"]),
                    "left_end_sec": round(prev_end, 3),
                    "right_start_sec": round(curr_start, 3),
                    "overlap_sec": round(-gap, 3),
                }
            )
    return issues


def build_initial_edl(
    clips: list[dict[str, Any]],
    *,
    build_dir: str,
    audio_duration: float,
    base_tempo: float = 1.0,
) -> dict[str, Any]:
    """把 tts_slice 的 clip 种子排成初始 EDL（默认纯 1.0x 原速，零自动变速挤压）。

    核心规则：
    1. 默认保持 `tempo = base_tempo`（1.0x），绝不为了塞槽位自动加速；
    2. 理想落点 `placed_start = orig_start - speech_offset / tempo`，让首实词对准原片开口；
    3. 若与上一句发生重叠（`ideal < prev_end + 0.03s`），优先微裁前置纯空白气口，仍不够则顺延至 `prev_end + 0.03s`，只保相邻 `gap >= 0` 不叠音，关键帧对齐交给后续视觉 Agent。
    """
    base_tempo = max(TEMPO_MIN, min(TEMPO_MAX, float(base_tempo)))
    edl_clips: list[dict[str, Any]] = []
    cursor_end = 0.0
    for index, seed in enumerate(clips):
        clip = copy.deepcopy(seed)
        source_out = float(clip["wav_total_dur"])
        source_in = 0.0
        speech_offset = float(clip["speech_offset_sec"])
        tempo = base_tempo
        orig_start = float(clip["orig_start"])
        orig_end = float(clip["orig_end"])

        min_start = 0.0 if index == 0 else cursor_end + INITIAL_MIN_GAP_SEC
        ideal = orig_start - speech_offset / tempo
        if ideal < min_start:
            max_trim = max(0.0, speech_offset - 0.04)
            needed = (min_start - ideal) * tempo
            source_in = min(max_trim, needed)
            speech_offset = max(0.0, speech_offset - source_in)
            ideal = orig_start - speech_offset / tempo

        placed_start = max(ideal, min_start)
        unshifted_ideal = max(0.0, orig_start - speech_offset / tempo)
        if abs(tempo - 1.0) > 1e-4:
            status = "stretched"
        elif source_in > 1e-4 or (placed_start - unshifted_ideal) > 0.05:
            status = "nudged_1x"
        else:
            status = "raw_1x"

        clip.update(
            {
                "source_in_sec": round(source_in, 3),
                "source_out_sec": round(source_out, 3),
                "speech_offset_sec": round(speech_offset, 3),
                "orig_start": round(orig_start, 3),
                "orig_end": round(orig_end, 3),
                "placed_start": round(placed_start, 3),
                "stage1_placed_start": round(placed_start, 3),
                "anchor_word_idx": 0,
                "tempo": round(tempo, 4),
                "gain_db": 0.0,
                "status": status,
            }
        )
        cursor_end = _placed_end(clip)
        edl_clips.append(clip)

    edl = {
        "version": 2,
        "created_at": now_iso(),
        "build_dir": build_dir,
        "audio_duration": round(float(audio_duration), 3),
        "base_tempo": base_tempo,
        "clips": edl_clips,
        "edit_history": [],
    }
    _record(
        edl,
        "build_initial",
        "-",
        {
            "base_tempo": base_tempo,
            "audio_duration": round(float(audio_duration), 3),
            "clip_count": len(edl_clips),
        },
        None,
        None,
        reason="initial timeline from tts_slice",
        actor="system",
    )
    return edl


def edl_inspect_clip(
    edl: dict[str, Any],
    clip_id: str,
    *,
    index: int | None = None,
) -> dict[str, Any]:
    """查看片段当前落点、每个词的屏幕时间和前后间距。"""
    clips = edl["clips"]
    if index is not None and 0 <= index < len(clips) and str(clips[index].get("clip_id")) == str(clip_id):
        clip = clips[index]
    else:
        index, clip = _find_clip(edl, clip_id)
    placed_start = float(clip["placed_start"])
    placed_end = _placed_end(clip)
    words_raw = clip.get("words") or []
    words: list[dict[str, Any]] = []
    for idx, word in enumerate(words_raw):
        gap_before = (
            round(
                float(word["clip_rel_start"]) - float(words_raw[idx - 1]["clip_rel_end"]),
                3,
            )
            if idx > 0
            else None
        )
        words.append(
            {
                **word,
                "gap_before_source_sec": gap_before,
                "screen_start": round(_screen_time(clip, word["clip_rel_start"]), 3),
                "screen_end": round(_screen_time(clip, word["clip_rel_end"]), 3),
            }
        )
    gap_prev = (
        placed_start - _placed_end(clips[index - 1]) if index > 0 else None
    )
    gap_next = (
        float(clips[index + 1]["placed_start"]) - placed_end
        if index + 1 < len(clips)
        else None
    )
    return {
        "index": index,
        "clip": clip,
        "placed_end_sec": round(placed_end, 3),
        "gap_prev_sec": round(gap_prev, 3) if gap_prev is not None else None,
        "gap_next_sec": round(gap_next, 3) if gap_next is not None else None,
        "words": words,
    }


def edl_split_clip(
    edl: dict[str, Any],
    clip_id: str,
    split_before_word_idx: int,
    *,
    wav_root: Path | None = None,
    reason: str = "",
) -> tuple[str, str]:
    """在目标词与前一词之间的静音能量谷底 + 过零点处将片段无损拆成 a/b 两段，并自动抹除切口处的极低静音。"""
    index, clip = _find_clip(edl, clip_id)
    words = clip.get("words") or []
    if not (1 <= split_before_word_idx < len(words)):
        raise EdlError(
            f"split_before_word_idx 必须在 1..{len(words) - 1} 之间"
        )
    left_word = words[split_before_word_idx - 1]
    right_word = words[split_before_word_idx]
    w_left_end = float(left_word["clip_rel_end"])
    w_right_start = float(right_word["clip_rel_start"])
    src_in = float(clip["source_in_sec"])
    src_out = float(clip["source_out_sec"])
    cut_sec = round((w_left_end + w_right_start) / 2.0, 3)

    samples: np.ndarray | None = None
    sr = SR
    if wav_root is not None:
        wav_file = wav_root / str(clip.get("wav_path") or "")
        if wav_file.is_file():
            samples, sr = sf.read(str(wav_file), dtype="float32")
            if samples.ndim > 1:
                samples = samples.mean(axis=1)
            if w_right_start - w_left_end >= 0.02:
                cut_sec = round(
                    find_valley_zero_crossing(samples, sr, w_left_end, w_right_start),
                    3,
                )
    if not (src_in + MIN_CLIP_SEC <= cut_sec <= src_out - MIN_CLIP_SEC):
        raise EdlError(f"切点 {cut_sec} 会让任一段短于 {MIN_CLIP_SEC}s")

    left_out_sec = cut_sec
    right_in_sec = cut_sec
    if samples is not None:
        left_min_out = max(src_in + MIN_CLIP_SEC, w_left_end)
        right_max_in = min(src_out - MIN_CLIP_SEC, w_right_start)
        left_out_sec, right_in_sec = trim_split_boundary_silence(
            samples,
            sr,
            left_min_out,
            cut_sec,
            right_max_in,
            rms_floor_db=SPLIT_SILENCE_RMS_DB,
            peak_floor_db=SPLIT_SILENCE_PEAK_DB,
            guard_sec=SPLIT_SILENCE_GUARD_SEC,
            clip_rms_db=clip.get("en_rms_db"),
        )

    trimmed_left = round(max(0.0, cut_sec - left_out_sec), 3)
    trimmed_right = round(max(0.0, right_in_sec - cut_sec), 3)

    left_id, right_id = _unique_split_ids(edl, str(clip_id))
    before = _snapshot(clip)
    left = copy.deepcopy(clip)
    right = copy.deepcopy(clip)
    left["clip_id"] = left_id
    right["clip_id"] = right_id
    left["source_out_sec"] = left_out_sec
    right["source_in_sec"] = right_in_sec
    left["words"] = copy.deepcopy(words[:split_before_word_idx])
    right_words = copy.deepcopy(words[split_before_word_idx:])
    for idx, word in enumerate(right_words):
        word["idx"] = idx
    right["words"] = right_words
    right["speech_offset_sec"] = round(
        max(0.0, float(right_word["clip_rel_start"]) - right_in_sec), 3
    )
    # 保持右段实词的原始屏幕时间不变，仅把抹除的极低静音变成可收紧的空白间距
    right["placed_start"] = round(_screen_time(left, right_in_sec), 3)
    left["en"] = " ".join(str(w["word"]) for w in left["words"])
    right["en"] = " ".join(str(w["word"]) for w in right["words"])
    left["status"] = "split"
    right["status"] = "split"
    left["anchor_word_idx"] = 0
    right["anchor_word_idx"] = 0
    left["stage1_placed_start"] = left["placed_start"]
    right["stage1_placed_start"] = right["placed_start"]
    left["split_from"] = str(clip_id)
    right["split_from"] = str(clip_id)
    edl["clips"][index : index + 1] = [left, right]
    _record(
        edl,
        "split_clip",
        clip_id,
        {
            "split_before_word_idx": split_before_word_idx,
            "cut_sec": cut_sec,
            "left_out_sec": left_out_sec,
            "right_in_sec": right_in_sec,
            "trimmed_left_sec": trimmed_left,
            "trimmed_right_sec": trimmed_right,
        },
        before,
        {"left": left["clip_id"], "right": right["clip_id"]},
        reason=reason,
    )
    return left["clip_id"], right["clip_id"]


def edl_split_at_time(
    edl: dict[str, Any],
    clip_id: str,
    screen_sec: float,
    *,
    wav_root: Path | None = None,
    reason: str = "",
) -> tuple[str, str]:
    """在预览线所在屏幕时间处拆分片段：有词对齐时自动吸附最近词界无损切刀；无词对齐时在静音波谷处直接裁切并清除切口极低静音。"""
    index, clip = _find_clip(edl, clip_id)
    placed_start = float(clip["placed_start"])
    placed_end = _placed_end(clip)
    target_t = float(screen_sec)
    if not (placed_start + 0.02 < target_t < placed_end - 0.02):
        raise EdlError(
            f"预览线 ({target_t:.2f}s) 不在片段 #{clip_id} ({placed_start:.2f}–{placed_end:.2f}s) 内部，请先移动预览线"
        )

    tempo = float(clip["tempo"])
    src_in = float(clip["source_in_sec"])
    src_out = float(clip["source_out_sec"])
    src_sec = src_in + (target_t - placed_start) * tempo

    words = clip.get("words") or []
    if len(words) >= 2:
        best_idx = min(
            range(1, len(words)),
            key=lambda i: abs(
                0.5 * (float(words[i - 1]["clip_rel_end"]) + float(words[i]["clip_rel_start"]))
                - src_sec
            ),
        )
        return edl_split_clip(
            edl,
            clip_id,
            best_idx,
            wav_root=wav_root,
            reason=reason or f"split at playhead {target_t:.2f}s",
        )

    cut_sec = round(src_sec, 3)
    samples: np.ndarray | None = None
    sr = SR
    if wav_root is not None:
        wav_file = wav_root / str(clip.get("wav_path") or "")
        if wav_file.is_file():
            samples, sr = sf.read(str(wav_file), dtype="float32")
            if samples.ndim > 1:
                samples = samples.mean(axis=1)
            lo = max(src_in + MIN_CLIP_SEC, src_sec - 0.08)
            hi = min(src_out - MIN_CLIP_SEC, src_sec + 0.08)
            if hi > lo:
                cut_sec = round(find_valley_zero_crossing(samples, sr, lo, hi), 3)

    if not (src_in + MIN_CLIP_SEC <= cut_sec <= src_out - MIN_CLIP_SEC):
        raise EdlError(f"切点 {cut_sec:.2f}s 会让任一段短于 {MIN_CLIP_SEC}s")

    left_out_sec = cut_sec
    right_in_sec = cut_sec
    if samples is not None:
        left_out_sec, right_in_sec = trim_split_boundary_silence(
            samples,
            sr,
            src_in + MIN_CLIP_SEC,
            cut_sec,
            src_out - MIN_CLIP_SEC,
            rms_floor_db=SPLIT_SILENCE_RMS_DB,
            peak_floor_db=SPLIT_SILENCE_PEAK_DB,
            guard_sec=SPLIT_SILENCE_GUARD_SEC,
            clip_rms_db=clip.get("en_rms_db"),
        )

    trimmed_left = round(max(0.0, cut_sec - left_out_sec), 3)
    trimmed_right = round(max(0.0, right_in_sec - cut_sec), 3)

    left_id, right_id = _unique_split_ids(edl, str(clip_id))
    before = _snapshot(clip)
    left = copy.deepcopy(clip)
    right = copy.deepcopy(clip)
    left["clip_id"] = left_id
    right["clip_id"] = right_id
    left["source_out_sec"] = left_out_sec
    right["source_in_sec"] = right_in_sec
    right["speech_offset_sec"] = 0.0
    right["placed_start"] = round(_screen_time(left, right_in_sec), 3)
    left["status"] = "split"
    right["status"] = "split"
    left["stage1_placed_start"] = left["placed_start"]
    right["stage1_placed_start"] = right["placed_start"]
    left["split_from"] = str(clip_id)
    right["split_from"] = str(clip_id)
    edl["clips"][index : index + 1] = [left, right]
    _record(
        edl,
        "split_clip",
        clip_id,
        {
            "screen_sec": round(target_t, 3),
            "cut_sec": cut_sec,
            "left_out_sec": left_out_sec,
            "right_in_sec": right_in_sec,
            "trimmed_left_sec": trimmed_left,
            "trimmed_right_sec": trimmed_right,
        },
        before,
        {"left": left["clip_id"], "right": right["clip_id"]},
        reason=reason or f"split at playhead {target_t:.2f}s",
    )
    return left["clip_id"], right["clip_id"]


def edl_move_clip(
    edl: dict[str, Any],
    clip_id: str,
    new_placed_start: float,
    *,
    anchor_word_idx: int | None = None,
    reason: str = "",
) -> dict[str, Any]:
    """平移片段落点（可选记录对准了第几个关键实词 anchor_word_idx），返回与前后片段的实际间距和重叠警告。"""
    index, clip = _find_clip(edl, clip_id)
    words = clip.get("words") or []
    resolved_anchor = int(clip.get("anchor_word_idx") or 0)
    if anchor_word_idx is not None:
        if words and not (0 <= int(anchor_word_idx) < len(words)):
            raise EdlError(
                f"anchor_word_idx 必须在 0..{len(words) - 1} 之间（收到 {anchor_word_idx}）"
            )
        resolved_anchor = max(0, int(anchor_word_idx))

    before = _snapshot(clip)
    clip["placed_start"] = round(max(0.0, float(new_placed_start)), 3)
    clip["stage1_placed_start"] = clip["placed_start"]
    clip["anchor_word_idx"] = resolved_anchor
    clips = edl["clips"]
    placed_end = _placed_end(clip)
    gap_prev = (
        float(clip["placed_start"]) - _placed_end(clips[index - 1])
        if index > 0
        else None
    )
    gap_next = (
        float(clips[index + 1]["placed_start"]) - placed_end
        if index + 1 < len(clips)
        else None
    )
    first_word = words[0] if words else None
    first_word_screen = (
        round(_screen_time(clip, float(first_word["clip_rel_start"])), 3)
        if first_word
        else None
    )
    anchor_word = (
        words[resolved_anchor] if words and resolved_anchor < len(words) else first_word
    )
    anchor_word_screen = (
        round(_screen_time(clip, float(anchor_word["clip_rel_start"])), 3)
        if anchor_word
        else None
    )
    _record(
        edl,
        "move_clip",
        clip_id,
        {
            "new_placed_start": clip["placed_start"],
            "anchor_word_idx": resolved_anchor,
        },
        before,
        _snapshot(clip),
        reason=reason,
    )
    return {
        "clip": clip,
        "placed_end_sec": round(placed_end, 3),
        "first_word_screen_sec": first_word_screen,
        "anchor_word_idx": resolved_anchor,
        "anchor_word_screen_sec": anchor_word_screen,
        "gap_prev_sec": round(gap_prev, 3) if gap_prev is not None else None,
        "gap_next_sec": round(gap_next, 3) if gap_next is not None else None,
        "overlap_warning": (gap_prev is not None and gap_prev < -0.005)
        or (gap_next is not None and gap_next < -0.005),
    }


def edl_trim_clip(
    edl: dict[str, Any],
    clip_id: str,
    new_source_in: float | None = None,
    new_source_out: float | None = None,
    *,
    reason: str = "",
) -> dict[str, Any]:
    """微调入出点；禁止裁进首个/最后一个实词，避免吞字。"""
    _, clip = _find_clip(edl, clip_id)
    before = _snapshot(clip)
    old_in = float(clip["source_in_sec"])
    old_out = float(clip["source_out_sec"])
    source_in = old_in if new_source_in is None else float(new_source_in)
    source_out = old_out if new_source_out is None else float(new_source_out)
    if not (0.0 <= source_in < source_out <= float(clip["wav_total_dur"]) + 1e-6):
        raise EdlError("trim 必须满足 0 <= in < out <= wav_total_dur")
    source_out = min(source_out, float(clip["wav_total_dur"]))
    if source_out - source_in < MIN_CLIP_SEC:
        raise EdlError(f"trim 后长度必须 >= {MIN_CLIP_SEC}s")

    words = clip.get("words") or []
    if words:
        first_start = float(words[0]["clip_rel_start"])
        last_end = float(words[-1]["clip_rel_end"])
        if source_in > first_start + 1e-6:
            raise EdlError(
                f"trim 会裁进首个实词（first_word={first_start:.3f}s, 请求 source_in={source_in:.3f}s）"
            )
        if source_out < last_end - 1e-6:
            raise EdlError(
                f"trim 会裁进最后一个实词（last_word={last_end:.3f}s, 请求 source_out={source_out:.3f}s）"
            )

    clip["source_in_sec"] = round(source_in, 3)
    clip["source_out_sec"] = round(source_out, 3)
    clip["speech_offset_sec"] = round(
        max(0.0, float(clip["speech_offset_sec"]) + (old_in - source_in)), 3
    )
    _record(
        edl,
        "trim_clip",
        clip_id,
        {"new_source_in": clip["source_in_sec"], "new_source_out": clip["source_out_sec"]},
        before,
        _snapshot(clip),
        reason=reason,
    )
    return clip


def _anchor_source_offset(clip: dict[str, Any]) -> float:
    """返回锚点实词起点相对于 source_in_sec 的秒数偏移。"""
    words = clip.get("words") or []
    if not words:
        return 0.0
    idx = min(max(0, int(clip.get("anchor_word_idx") or 0)), len(words) - 1)
    return max(0.0, float(words[idx]["clip_rel_start"]) - float(clip["source_in_sec"]))


def compute_min_safe_tempo(
    edl: dict[str, Any],
    clip_id: str,
    *,
    preserve_anchor: bool = True,
    index: int | None = None,
) -> float:
    """计算在保持关键实词锚点不漂移的前提下，不会撞上前后邻居的最低允许倍速（区间 0.90~1.10）。"""
    clips = edl["clips"]
    if index is not None and 0 <= index < len(clips) and str(clips[index].get("clip_id")) == str(clip_id):
        clip = clips[index]
    else:
        index, clip = _find_clip(edl, clip_id)
    dur = _clip_duration(clip)
    if dur <= 1e-6:
        return TEMPO_MIN
    cur_tempo = max(0.1, float(clip["tempo"]))
    anchor_off = _anchor_source_offset(clip) if preserve_anchor else 0.0
    anchor_screen = float(clip["placed_start"]) + anchor_off / cur_tempo
    tail_off = max(0.0, dur - anchor_off)

    min_tempo = TEMPO_MIN
    if anchor_off > 1e-6:
        prev_limit = _placed_end(clips[index - 1]) if index > 0 else 0.0
        room_left = anchor_screen - prev_limit
        if room_left <= 1e-6:
            return round(min(TEMPO_MAX, max(min_tempo, cur_tempo)), 4)
        min_tempo = max(min_tempo, anchor_off / room_left)
    if tail_off > 1e-6 and index + 1 < len(clips):
        next_start = float(clips[index + 1]["placed_start"])
        room_right = next_start - anchor_screen
        if room_right <= 1e-6:
            return round(min(TEMPO_MAX, max(min_tempo, cur_tempo)), 4)
        min_tempo = max(min_tempo, tail_off / room_right)
    # 向上留 0.002 余量抵消浮点舍入
    return round(min(TEMPO_MAX, max(TEMPO_MIN, min_tempo + 0.002 if min_tempo > TEMPO_MIN else TEMPO_MIN)), 4)


def edl_set_tempo(
    edl: dict[str, Any],
    clip_id: str,
    tempo: float,
    *,
    preserve_anchor: bool = False,
    prevent_overlap: bool = False,
    reason: str = "",
) -> dict[str, Any]:
    """设置片段倍速，硬锁 0.90~1.10；可选锁定关键实词屏幕锚点并拦截越界重叠。"""
    index, clip = _find_clip(edl, clip_id)
    value = float(tempo)
    if not math.isfinite(value) or not (TEMPO_MIN <= value <= TEMPO_MAX):
        raise EdlError(f"tempo 必须在 {TEMPO_MIN:.2f}~{TEMPO_MAX:.2f} 之间（收到 {tempo}）")

    before = _snapshot(clip)
    cur_tempo = max(0.1, float(clip["tempo"]))
    new_start = float(clip["placed_start"])
    if preserve_anchor:
        anchor_off = _anchor_source_offset(clip)
        anchor_screen = float(clip["placed_start"]) + anchor_off / cur_tempo
        new_start = round(max(0.0, anchor_screen - anchor_off / value), 3)

    clip["placed_start"] = new_start
    clip["tempo"] = round(value, 4)
    clip["status"] = "raw_1x" if abs(value - 1.0) <= 0.005 else "stretched"

    if prevent_overlap:
        clips = edl["clips"]
        placed_end = _placed_end(clip)
        gap_prev = (
            float(clip["placed_start"]) - _placed_end(clips[index - 1])
            if index > 0
            else 0.0
        )
        gap_next = (
            float(clips[index + 1]["placed_start"]) - placed_end
            if index + 1 < len(clips)
            else 0.0
        )
        if gap_prev < -0.005 or gap_next < -0.005:
            edl["clips"][index] = before
            min_safe = compute_min_safe_tempo(
                edl, clip_id, preserve_anchor=preserve_anchor
            )
            raise EdlError(
                f"设置 tempo={value:.2f}x 会导致与相邻片段重叠（gap_prev={gap_prev:.3f}s, gap_next={gap_next:.3f}s）；"
                f"当前片段不发生重叠的最低安全倍速为 min_safe_tempo={min_safe:.2f}x"
            )

    _record(
        edl,
        "set_tempo",
        clip_id,
        {
            "tempo": clip["tempo"],
            "placed_start": clip["placed_start"],
            "preserve_anchor": preserve_anchor,
        },
        before,
        _snapshot(clip),
        reason=reason,
    )
    return clip


def edl_reset_audio_params(
    edl: dict[str, Any],
    clip_id: str,
    *,
    reason: str = "",
) -> dict[str, Any]:
    """将单片段的语速与音量重置回阶段一对轨后的基准状态（tempo=base_tempo, gain_db=0.0）。"""
    _, clip = _find_clip(edl, clip_id)
    before = _snapshot(clip)
    base_tempo = round(float(edl.get("base_tempo") or 1.0), 4)
    if "stage1_placed_start" in clip:
        clip["placed_start"] = round(float(clip["stage1_placed_start"]), 3)
    clip["tempo"] = base_tempo
    clip["gain_db"] = 0.0
    clip["status"] = "raw_1x" if abs(base_tempo - 1.0) <= 0.005 else "stretched"
    _record(
        edl,
        "reset_audio_params",
        clip_id,
        {"tempo": base_tempo, "gain_db": 0.0},
        before,
        _snapshot(clip),
        reason=reason,
    )
    return clip


def edl_set_gain(
    edl: dict[str, Any],
    clip_id: str,
    gain_db: float,
    *,
    reason: str = "",
) -> dict[str, Any]:
    """单片段独立音量补偿，硬锁 -12~+12 dB。"""
    _, clip = _find_clip(edl, clip_id)
    value = float(gain_db)
    if not math.isfinite(value) or not (-12.0 <= value <= 12.0):
        raise EdlError("gain_db 必须在 -12~+12")
    before = _snapshot(clip)
    clip["gain_db"] = round(value, 2)
    _record(
        edl,
        "set_gain",
        clip_id,
        {"gain_db": clip["gain_db"]},
        before,
        _snapshot(clip),
        reason=reason,
    )
    return clip


def edl_reset_segment(
    edl: dict[str, Any],
    initial_edl: dict[str, Any],
    seg_id: str,
    *,
    reason: str = "",
) -> list[dict[str, Any]]:
    """将指定 seg_id 下的所有当前片段回滚到初剪快照（用于撤销不理想的拆分/微调）。"""
    target_seg = str(seg_id)
    orig_clips = [
        copy.deepcopy(c)
        for c in (initial_edl.get("clips") or [])
        if str(c.get("seg_id")) == target_seg
    ]
    if not orig_clips:
        raise EdlError(f"初剪 EDL 中找不到 seg_id={target_seg}")

    cur_clips = edl.get("clips") or []
    indices = [
        i for i, c in enumerate(cur_clips) if str(c.get("seg_id")) == target_seg
    ]
    if not indices:
        raise EdlError(f"当前 EDL 中找不到 seg_id={target_seg}")

    before = [copy.deepcopy(cur_clips[i]) for i in indices]
    first_idx = indices[0]
    rebuilt: list[dict[str, Any]] = []
    inserted = False
    for idx, c in enumerate(cur_clips):
        if idx in set(indices):
            if not inserted:
                rebuilt.extend(orig_clips)
                inserted = True
        else:
            rebuilt.append(c)
    if not inserted:
        rebuilt[first_idx:first_idx] = orig_clips
    edl["clips"] = rebuilt
    _record(
        edl,
        "reset_segment",
        target_seg,
        {"seg_id": target_seg},
        before,
        [copy.deepcopy(c) for c in orig_clips],
        reason=reason,
    )
    return orig_clips


def edl_replace_clip_audio(
    edl: dict[str, Any],
    *,
    clip_id: str | None = None,
    seg_id: str | None = None,
    wav_path: str,
    wav_total_dur: float,
    speech_offset_sec: float,
    words: list[dict[str, Any]],
    en: str,
    source_in_sec: float = 0.0,
    source_out_sec: float | None = None,
    en_rms_db: float | None = None,
    take_id: str | None = None,
    preserve_anchor_screen: bool = True,
    reason: str = "",
    actor: str = "user",
) -> dict[str, Any]:
    """用单句/拆分子句重抽（或原版基线）的 WAV 无损替换目标片段。

    当传入 `clip_id` 时，仅替换该精确片段（例如拆分后的 `5b`），同句其他子句（如 `5a`）保持完全不动。
    """
    cur_clips = edl.get("clips") or []
    eff_source_in = round(max(0.0, float(source_in_sec)), 3)
    eff_source_out = round(
        float(wav_total_dur) if source_out_sec is None else float(source_out_sec), 3
    )

    if clip_id is not None:
        target_cid = str(clip_id)
        idx, old_clip = _find_clip(edl, target_cid)
        before: Any = _snapshot(old_clip)

        old_words = old_clip.get("words") or []
        if preserve_anchor_screen and old_words:
            anchor_screen = _screen_time(old_clip, float(old_words[0]["clip_rel_start"]))
        elif preserve_anchor_screen:
            anchor_screen = float(old_clip["placed_start"]) + float(
                old_clip.get("speech_offset_sec") or 0.0
            ) / max(0.1, float(old_clip.get("tempo") or 1.0))
        else:
            anchor_screen = float(old_clip.get("placed_start") or 0.0)

        new_placed = max(0.0, anchor_screen - float(speech_offset_sec))
        if idx > 0:
            prev_end = _placed_end(cur_clips[idx - 1])
            if new_placed < prev_end + 0.02:
                new_placed = prev_end + 0.02

        new_clip = copy.deepcopy(old_clip)
        new_clip.update(
            {
                "clip_id": target_cid,
                "wav_path": wav_path,
                "wav_total_dur": round(float(wav_total_dur), 3),
                "source_in_sec": eff_source_in,
                "source_out_sec": eff_source_out,
                "speech_offset_sec": round(float(speech_offset_sec), 3),
                "placed_start": round(new_placed, 3),
                "stage1_placed_start": round(new_placed, 3),
                "anchor_word_idx": 0,
                "tempo": 1.0,
                "gain_db": round(float(old_clip.get("gain_db") or 0.0), 2),
                "status": "split"
                if (take_id == "original" and old_clip.get("split_from"))
                else ("raw_1x" if take_id == "original" else "rerolled"),
                "en": str(en).strip(),
                "words": copy.deepcopy(words),
                "take_id": take_id or "reroll",
            }
        )
        if en_rms_db is not None:
            new_clip["en_rms_db"] = round(float(en_rms_db), 2)

        edl["clips"][idx] = new_clip
        _record(
            edl,
            "replace_clip_audio",
            target_cid,
            {
                "clip_id": target_cid,
                "seg_id": str(new_clip.get("seg_id")),
                "take_id": take_id,
                "wav_path": wav_path,
                "wav_total_dur": new_clip["wav_total_dur"],
                "placed_start": new_clip["placed_start"],
            },
            before,
            _snapshot(new_clip),
            reason=reason or f"apply take {take_id or 'reroll'}",
            actor=actor,
        )
        return new_clip

    if seg_id is None:
        raise EdlError("edl_replace_clip_audio 需要提供 clip_id 或 seg_id")

    target_seg = str(seg_id)
    indices = [
        i for i, c in enumerate(cur_clips) if str(c.get("seg_id")) == target_seg
    ]
    if not indices:
        raise EdlError(f"当前 EDL 中找不到 seg_id={target_seg}")

    first_idx = indices[0]
    first_old = cur_clips[first_idx]
    before_list = [copy.deepcopy(cur_clips[i]) for i in indices]

    old_words = first_old.get("words") or []
    if preserve_anchor_screen and old_words:
        anchor_screen = _screen_time(first_old, float(old_words[0]["clip_rel_start"]))
    elif preserve_anchor_screen:
        anchor_screen = float(first_old["placed_start"]) + float(
            first_old.get("speech_offset_sec") or 0.0
        ) / max(0.1, float(first_old.get("tempo") or 1.0))
    else:
        anchor_screen = float(first_old.get("orig_start") or 0.0)

    new_placed = max(0.0, anchor_screen - float(speech_offset_sec))
    if first_idx > 0:
        prev_end = _placed_end(cur_clips[first_idx - 1])
        if new_placed < prev_end + 0.02:
            new_placed = prev_end + 0.02

    new_clip = copy.deepcopy(first_old)
    new_clip.pop("split_from", None)
    new_clip.update(
        {
            "clip_id": target_seg,
            "seg_id": target_seg,
            "wav_path": wav_path,
            "wav_total_dur": round(float(wav_total_dur), 3),
            "source_in_sec": eff_source_in,
            "source_out_sec": eff_source_out,
            "speech_offset_sec": round(float(speech_offset_sec), 3),
            "placed_start": round(new_placed, 3),
            "stage1_placed_start": round(new_placed, 3),
            "anchor_word_idx": 0,
            "tempo": 1.0,
            "gain_db": round(float(first_old.get("gain_db") or 0.0), 2),
            "status": "raw_1x" if take_id == "original" else "rerolled",
            "en": str(en).strip(),
            "words": copy.deepcopy(words),
            "take_id": take_id or "reroll",
        }
    )
    if en_rms_db is not None:
        new_clip["en_rms_db"] = round(float(en_rms_db), 2)

    rebuilt: list[dict[str, Any]] = []
    inserted = False
    idx_set = set(indices)
    for idx, c in enumerate(cur_clips):
        if idx in idx_set:
            if not inserted:
                rebuilt.append(new_clip)
                inserted = True
        else:
            rebuilt.append(c)
    edl["clips"] = rebuilt

    _record(
        edl,
        "replace_clip_audio",
        target_seg,
        {
            "seg_id": target_seg,
            "take_id": take_id,
            "wav_path": wav_path,
            "wav_total_dur": new_clip["wav_total_dur"],
            "placed_start": new_clip["placed_start"],
        },
        before_list,
        [copy.deepcopy(new_clip)],
        reason=reason or f"apply take {take_id or 'reroll'}",
        actor=actor,
    )
    return new_clip


def video_clip_source_dur(vclip: dict[str, Any]) -> float:
    return max(0.0, float(vclip["source_out_sec"]) - float(vclip["source_in_sec"]))


def video_clip_placed_dur(vclip: dict[str, Any]) -> float:
    speed = max(VIDEO_SPEED_MIN, float(vclip.get("speed") or 1.0))
    return video_clip_source_dur(vclip) / speed


def video_clip_placed_end(vclip: dict[str, Any]) -> float:
    return float(vclip["placed_start"]) + video_clip_placed_dur(vclip)


def _default_video_clips(edl: dict[str, Any], source_duration: float | None = None) -> list[dict[str, Any]]:
    dur = float(source_duration if source_duration is not None else (edl.get("audio_duration") or 0.0))
    dur = max(0.0, round(dur, 3))
    if dur <= 0.0:
        return []
    return [
        {
            "vclip_id": "v1",
            "source_in_sec": 0.0,
            "source_out_sec": dur,
            "placed_start": 0.0,
            "speed": 1.0,
        }
    ]


def get_video_clips(
    edl: dict[str, Any],
    *,
    source_duration: float | None = None,
) -> list[dict[str, Any]]:
    """只读返回当前视频轨（与绑定游戏音效/BGM 共用时间映射）；旧版 EDL 无 video_clips 时默认返回整段原速片段。"""
    raw = edl.get("video_clips")
    if raw is None:
        return _default_video_clips(edl, source_duration=source_duration)
    return [copy.deepcopy(v) for v in raw]


def ensure_video_clips(
    edl: dict[str, Any],
    *,
    source_duration: float | None = None,
) -> list[dict[str, Any]]:
    """若 EDL 尚未初始化 video_clips，按原始时长初始化为单段 1.0x 原速视频片段。"""
    if edl.get("video_clips") is None:
        edl["video_clips"] = _default_video_clips(edl, source_duration=source_duration)
    return edl["video_clips"]


def has_custom_video_edits(
    edl: dict[str, Any],
    *,
    source_duration: float | None = None,
) -> bool:
    """判断视频轨是否存在用户剪辑（截断/移动/删除/变速/裁切），用于决定导出时走无损直拷还是重编拼接。"""
    raw = edl.get("video_clips")
    if raw is None:
        return False
    if len(raw) != 1:
        return True
    v0 = raw[0]
    ref_dur = float(source_duration if source_duration is not None else (edl.get("audio_duration") or 0.0))
    if abs(float(v0.get("placed_start", 0.0))) > 0.01:
        return True
    if abs(float(v0.get("source_in_sec", 0.0))) > 0.01:
        return True
    if abs(float(v0.get("speed", 1.0)) - 1.0) > 0.005:
        return True
    if ref_dur > 0.0 and abs(float(v0.get("source_out_sec", ref_dur)) - ref_dur) > 0.02:
        return True
    return False


def edl_timeline_duration(
    edl: dict[str, Any],
    *,
    source_duration: float | None = None,
) -> float:
    """计算成片有效时间轴总时长（同时覆盖配音轨与视频/音效轨）。"""
    max_audio = max(
        (clip_placed_end(c) for c in (edl.get("clips") or [])),
        default=0.0,
    )
    if has_custom_video_edits(edl, source_duration=source_duration):
        vclips = edl.get("video_clips") or []
        max_video = max((video_clip_placed_end(v) for v in vclips), default=0.0)
        return round(max(0.5, max_video, max_audio + (0.1 if max_audio > 0 else 0.0)), 3)
    base_dur = float(source_duration if source_duration is not None else (edl.get("audio_duration") or 0.0))
    return round(max(0.5, base_dur, max_audio + (0.1 if max_audio > 0 else 0.0)), 3)


def find_video_overlaps(
    edl: dict[str, Any],
    *,
    min_gap_tol: float = -0.005,
) -> list[dict[str, Any]]:
    vclips = edl.get("video_clips")
    if not vclips:
        return []
    ordered = sorted(vclips, key=lambda v: (float(v["placed_start"]), str(v["vclip_id"])))
    issues: list[dict[str, Any]] = []
    for vc in ordered:
        ps = float(vc["placed_start"])
        if ps < -1e-6:
            issues.append(
                {
                    "type": "negative_start",
                    "vclip_id": str(vc["vclip_id"]),
                    "placed_start": round(ps, 3),
                }
            )
    for left, right in zip(ordered, ordered[1:]):
        left_end = video_clip_placed_end(left)
        right_start = float(right["placed_start"])
        gap = right_start - left_end
        if gap < min_gap_tol:
            issues.append(
                {
                    "type": "overlap",
                    "left_vclip_id": str(left["vclip_id"]),
                    "right_vclip_id": str(right["vclip_id"]),
                    "left_end_sec": round(left_end, 3),
                    "right_start_sec": round(right_start, 3),
                    "overlap_sec": round(-gap, 3),
                }
            )
    return issues


def _find_video_clip(edl: dict[str, Any], vclip_id: str) -> tuple[int, dict[str, Any]]:
    for idx, vc in enumerate(edl.get("video_clips") or []):
        if str(vc.get("vclip_id")) == str(vclip_id):
            return idx, vc
    raise EdlError(f"找不到视频片段 vclip_id={vclip_id}")


def _unique_video_split_ids(edl: dict[str, Any], vclip_id: str) -> tuple[str, str]:
    existing = {str(v.get("vclip_id")) for v in (edl.get("video_clips") or [])}
    left_id, right_id = f"{vclip_id}a", f"{vclip_id}b"
    suffix = 1
    while left_id in existing or right_id in existing:
        suffix += 1
        left_id = f"{vclip_id}a{suffix}"
        right_id = f"{vclip_id}b{suffix}"
    return left_id, right_id


def _video_before_snapshot(edl: dict[str, Any], *, include_clips: bool = False) -> dict[str, Any]:
    raw = edl.get("video_clips")
    snap: dict[str, Any] = {"video_clips": copy.deepcopy(raw) if raw is not None else None}
    if include_clips:
        snap["clips"] = copy.deepcopy(edl.get("clips") or [])
    return snap


def _ripple_audio_after_shift(
    edl: dict[str, Any],
    pivot_sec: float,
    delta_sec: float,
    *,
    tol: float = 0.02,
) -> int:
    """将时间轴上起点 >= pivot_sec - tol 的配音片段统一平移 delta_sec（保持 >= 0）。"""
    if abs(delta_sec) < 1e-4:
        return 0
    moved = 0
    for clip in edl.get("clips") or []:
        ps = float(clip["placed_start"])
        if ps >= pivot_sec - tol:
            new_ps = round(max(0.0, ps + delta_sec), 3)
            clip["placed_start"] = new_ps
            clip["stage1_placed_start"] = new_ps
            moved += 1
    return moved


def _ripple_audio_after_delete(
    edl: dict[str, Any],
    removed_start: float,
    removed_end: float,
    prev_end: float,
    shift: float,
) -> int:
    """视频删段波纹前移时同步联动配音轨：
    - 落在被删区间之后的配音整体前移 shift 秒，与后续画面严丝合缝；
    - 落在被删区间内部的配音保留不删，安全停靠在切口 prev_end 处避免丢失。
    """
    if shift <= 0.001:
        return 0
    moved = 0
    for clip in edl.get("clips") or []:
        ps = float(clip["placed_start"])
        if ps >= removed_end - 0.02:
            new_ps = round(max(0.0, ps - shift), 3)
            clip["placed_start"] = new_ps
            clip["stage1_placed_start"] = new_ps
            moved += 1
        elif ps >= removed_start - 0.02:
            parked = round(max(0.0, min(ps, prev_end)), 3)
            if abs(parked - ps) > 1e-4:
                clip["placed_start"] = parked
                clip["stage1_placed_start"] = parked
                moved += 1
    return moved


def edl_move_clips_batch(
    edl: dict[str, Any],
    clip_ids: list[str],
    delta_sec: float,
    *,
    reason: str = "",
) -> dict[str, Any]:
    """批量整体平移多个选中的配音片段（例如多选或“选中右侧全部配音”一起拖动），支持单步撤销。"""
    id_set = {str(cid) for cid in clip_ids if str(cid).strip()}
    if not id_set:
        raise EdlError("批量平移需要至少 1 个 clip_id")
    clips = edl.get("clips") or []
    targets = [c for c in clips if str(c.get("clip_id")) in id_set]
    if not targets:
        raise EdlError("未找到任何匹配的配音片段")

    min_start = min(float(c["placed_start"]) for c in targets)
    eff_delta = round(max(float(delta_sec), -min_start), 3)
    if abs(eff_delta) < 1e-4:
        return {"moved_count": 0, "delta_sec": 0.0}

    before = {"clips": copy.deepcopy(clips)}
    for clip in targets:
        new_ps = round(max(0.0, float(clip["placed_start"]) + eff_delta), 3)
        clip["placed_start"] = new_ps
        clip["stage1_placed_start"] = new_ps

    clips.sort(key=lambda c: (float(c["placed_start"]), str(c["clip_id"])))
    _record(
        edl,
        "batch_move_clips",
        ",".join(sorted(id_set)[:4]) + ("..." if len(id_set) > 4 else ""),
        {"clip_ids": sorted(id_set), "delta_sec": eff_delta},
        before,
        {"moved_count": len(targets), "delta_sec": eff_delta},
        reason=reason or f"batch move {len(targets)} clips by {eff_delta:+.3f}s",
    )
    return {"moved_count": len(targets), "delta_sec": eff_delta}


def edl_delete_clips(
    edl: dict[str, Any],
    clip_ids: list[str],
    *,
    reason: str = "",
) -> dict[str, Any]:
    """删除一条或多条配音片段（支持整句与拆分子句），支持单步撤销，并让后续重抽自动按最新邻接上下文衔接。"""
    id_set = {str(cid) for cid in clip_ids if str(cid).strip()}
    if not id_set:
        raise EdlError("删除配音需要至少 1 个 clip_id")
    clips = edl.get("clips") or []
    removed = [c for c in clips if str(c.get("clip_id")) in id_set]
    if not removed:
        raise EdlError(f"找不到要删除的配音片段: {', '.join(sorted(id_set))}")

    before = {"clips": copy.deepcopy(clips)}
    remaining = [c for c in clips if str(c.get("clip_id")) not in id_set]
    remaining.sort(key=lambda c: (float(c["placed_start"]), str(c["clip_id"])))
    edl["clips"] = remaining

    removed_ids = [str(c.get("clip_id")) for c in removed]
    _record(
        edl,
        "delete_clips",
        ",".join(removed_ids[:4]) + ("..." if len(removed_ids) > 4 else ""),
        {"clip_ids": removed_ids},
        before,
        {"deleted_clip_ids": removed_ids, "remaining_count": len(remaining)},
        reason=reason or f"delete clips {', '.join(removed_ids)}",
    )
    return {
        "deleted_clip_ids": removed_ids,
        "deleted_count": len(removed_ids),
        "remaining_count": len(remaining),
    }


def edl_split_video_at_time(
    edl: dict[str, Any],
    screen_sec: float,
    *,
    vclip_id: str | None = None,
    source_duration: float | None = None,
    reason: str = "",
) -> tuple[str, str]:
    """在预览线所在时间点截断视频片段（自动同步截断绑定的游戏音效/BGM 轨）。"""
    before = _video_before_snapshot(edl)
    vclips = ensure_video_clips(edl, source_duration=source_duration)
    target_t = float(screen_sec)

    if vclip_id is not None:
        index, vc = _find_video_clip(edl, vclip_id)
    else:
        hit = next(
            (
                (i, v)
                for i, v in enumerate(vclips)
                if float(v["placed_start"]) + 0.02 < target_t < video_clip_placed_end(v) - 0.02
            ),
            None,
        )
        if hit is None:
            raise EdlError(f"预览线 ({target_t:.2f}s) 不在任何视频片段内部，请先移动预览线")
        index, vc = hit

    p_start = float(vc["placed_start"])
    p_end = video_clip_placed_end(vc)
    if not (p_start + 0.02 < target_t < p_end - 0.02):
        raise EdlError(
            f"预览线 ({target_t:.2f}s) 不在视频片段 #{vc['vclip_id']} ({p_start:.2f}–{p_end:.2f}s) 内部"
        )

    speed = max(VIDEO_SPEED_MIN, float(vc.get("speed") or 1.0))
    src_in = float(vc["source_in_sec"])
    src_out = float(vc["source_out_sec"])
    cut_src = round(src_in + (target_t - p_start) * speed, 3)

    left_dur = (cut_src - src_in) / speed
    right_dur = (src_out - cut_src) / speed
    if left_dur < MIN_VIDEO_CLIP_SEC or right_dur < MIN_VIDEO_CLIP_SEC:
        raise EdlError(f"切点会让任一视频段短于 {MIN_VIDEO_CLIP_SEC:.2f}s")

    orig_id = str(vc["vclip_id"])
    left_id, right_id = _unique_video_split_ids(edl, orig_id)
    left = copy.deepcopy(vc)
    right = copy.deepcopy(vc)
    left["vclip_id"] = left_id
    right["vclip_id"] = right_id
    left["source_out_sec"] = cut_src
    right["source_in_sec"] = cut_src
    right["placed_start"] = round(video_clip_placed_end(left), 3)

    vclips[index : index + 1] = [left, right]
    _record(
        edl,
        "video_split",
        orig_id,
        {"screen_sec": round(target_t, 3), "cut_source_sec": cut_src},
        before,
        {"left_vclip_id": left_id, "right_vclip_id": right_id},
        reason=reason or f"split video at {target_t:.2f}s",
    )
    return left_id, right_id


def edl_move_video_clip(
    edl: dict[str, Any],
    vclip_id: str,
    new_placed_start: float,
    *,
    prevent_overlap: bool = True,
    source_duration: float | None = None,
    reason: str = "",
) -> dict[str, Any]:
    """移动视频片段落点（绑定游戏音效/BGM 自动跟随移动）。"""
    before = _video_before_snapshot(edl)
    vclips = ensure_video_clips(edl, source_duration=source_duration)
    idx, vc = _find_video_clip(edl, vclip_id)

    target_start = round(max(0.0, float(new_placed_start)), 3)
    dur = video_clip_placed_dur(vc)
    target_end = target_start + dur

    if prevent_overlap:
        for i, other in enumerate(vclips):
            if i == idx:
                continue
            o_start = float(other["placed_start"])
            o_end = video_clip_placed_end(other)
            if target_start < o_end - 0.005 and target_end > o_start + 0.005:
                raise EdlError(
                    f"移动视频 #{vclip_id} 到 {target_start:.2f}s 会与视频 #{other['vclip_id']} ({o_start:.2f}–{o_end:.2f}s) 重叠"
                )

    vc["placed_start"] = target_start
    vclips.sort(key=lambda v: (float(v["placed_start"]), str(v["vclip_id"])))
    _record(
        edl,
        "video_move",
        vclip_id,
        {"new_placed_start": target_start},
        before,
        {"placed_start": target_start},
        reason=reason or f"move video #{vclip_id} to {target_start:.2f}s",
    )
    return copy.deepcopy(vc)


def edl_delete_video_clip(
    edl: dict[str, Any],
    vclip_id: str,
    *,
    ripple: bool = False,
    link_audio: bool = False,
    source_duration: float | None = None,
    reason: str = "",
) -> dict[str, Any]:
    """删除视频片段（自动同步删除绑定游戏音效）；ripple=True 时自动前移后续视频，link_audio=True 时自动联动前移后续配音。"""
    before = _video_before_snapshot(edl, include_clips=bool(ripple and link_audio))
    vclips = ensure_video_clips(edl, source_duration=source_duration)
    if len(vclips) <= 1:
        raise EdlError("至少需要保留 1 个视频片段，无法删除最后一段")
    idx, vc = _find_video_clip(edl, vclip_id)
    removed_start = float(vc["placed_start"])
    removed_end = video_clip_placed_end(vc)
    removed_dur = video_clip_placed_dur(vc)
    del vclips[idx]

    shift = 0.0
    linked_audio_moved = 0
    if ripple and idx < len(vclips):
        prev_end = video_clip_placed_end(vclips[idx - 1]) if idx > 0 else 0.0
        shift = float(vclips[idx]["placed_start"]) - prev_end
        if shift > 0.001:
            for j in range(idx, len(vclips)):
                vclips[j]["placed_start"] = round(
                    max(0.0, float(vclips[j]["placed_start"]) - shift), 3
                )
            if link_audio:
                linked_audio_moved = _ripple_audio_after_delete(
                    edl, removed_start, removed_end, prev_end, shift
                )

    _record(
        edl,
        "video_delete",
        vclip_id,
        {
            "ripple": ripple,
            "link_audio": link_audio,
            "removed_dur": round(removed_dur, 3),
            "shift_sec": round(shift, 3),
            "linked_audio_moved": linked_audio_moved,
        },
        before,
        {"deleted_vclip_id": str(vclip_id), "ripple": ripple, "link_audio": link_audio},
        reason=reason or f"delete video #{vclip_id} (ripple={ripple}, link_audio={link_audio})",
    )
    return {
        "deleted_vclip_id": str(vclip_id),
        "removed_start": round(removed_start, 3),
        "removed_end": round(removed_end, 3),
        "shift_sec": round(shift, 3),
        "linked_audio_moved": linked_audio_moved,
        "ripple": ripple,
        "link_audio": link_audio,
    }


def edl_set_video_speed(
    edl: dict[str, Any],
    vclip_id: str,
    speed: float,
    *,
    ripple: bool = False,
    link_audio: bool = False,
    prevent_overlap: bool = True,
    source_duration: float | None = None,
    reason: str = "",
) -> dict[str, Any]:
    """调整视频片段倍速（0.25x–4.00x），绑定游戏音效自动同倍率无变调变速；可选联动顺移后续视频与配音。"""
    value = float(speed)
    if not math.isfinite(value) or not (VIDEO_SPEED_MIN <= value <= VIDEO_SPEED_MAX):
        raise EdlError(
            f"视频倍速必须在 {VIDEO_SPEED_MIN:.2f}x–{VIDEO_SPEED_MAX:.2f}x 之间（收到 {speed}）"
        )

    before = _video_before_snapshot(edl, include_clips=bool(ripple and link_audio))
    vclips = ensure_video_clips(edl, source_duration=source_duration)
    idx, vc = _find_video_clip(edl, vclip_id)

    vc_start = float(vc["placed_start"])
    old_end = video_clip_placed_end(vc)
    old_speed = max(VIDEO_SPEED_MIN, float(vc.get("speed") or 1.0))
    new_dur = video_clip_source_dur(vc) / value
    if new_dur < MIN_VIDEO_CLIP_SEC:
        raise EdlError(f"变速后视频片段长度短于 {MIN_VIDEO_CLIP_SEC:.2f}s")
    new_end = vc_start + new_dur
    delta = new_end - old_end

    if ripple and idx + 1 < len(vclips):
        for j in range(idx + 1, len(vclips)):
            vclips[j]["placed_start"] = round(
                max(0.0, float(vclips[j]["placed_start"]) + delta), 3
            )
    elif prevent_overlap and idx + 1 < len(vclips):
        next_start = float(vclips[idx + 1]["placed_start"])
        if new_end > next_start + 0.005:
            avail = max(0.01, next_start - vc_start)
            min_safe_speed = min(VIDEO_SPEED_MAX, video_clip_source_dur(vc) / avail)
            raise EdlError(
                f"设置 {value:.2f}x 会与下一段视频 #{vclips[idx + 1]['vclip_id']} 重叠；"
                f"请开启「磁性联动 / 保持后续紧贴」或将倍速设为 >= {min_safe_speed:.2f}x"
            )

    vc["speed"] = round(value, 3)

    linked_audio_moved = 0
    if ripple and link_audio and abs(delta) > 0.001:
        ratio = old_speed / value
        for clip in edl.get("clips") or []:
            ps = float(clip["placed_start"])
            if ps >= old_end - 0.02:
                new_ps = round(max(0.0, ps + delta), 3)
                clip["placed_start"] = new_ps
                clip["stage1_placed_start"] = new_ps
                linked_audio_moved += 1
            elif ps >= vc_start - 0.02:
                rel = max(0.0, ps - vc_start)
                new_ps = round(max(0.0, vc_start + rel * ratio), 3)
                if abs(new_ps - ps) > 1e-4:
                    clip["placed_start"] = new_ps
                    clip["stage1_placed_start"] = new_ps
                    linked_audio_moved += 1

    _record(
        edl,
        "video_set_speed",
        vclip_id,
        {
            "speed": vc["speed"],
            "ripple": ripple,
            "link_audio": link_audio,
            "delta_sec": round(delta, 3),
            "linked_audio_moved": linked_audio_moved,
        },
        before,
        {"speed": vc["speed"], "placed_end_sec": round(video_clip_placed_end(vc), 3)},
        reason=reason or f"set video #{vclip_id} speed to {vc['speed']:.2f}x",
    )
    return {
        **copy.deepcopy(vc),
        "linked_audio_moved": linked_audio_moved,
    }


def edl_trim_video_clip(
    edl: dict[str, Any],
    vclip_id: str,
    new_source_in: float | None = None,
    new_source_out: float | None = None,
    *,
    ripple: bool = False,
    link_audio: bool = False,
    prevent_overlap: bool = True,
    source_duration: float | None = None,
    reason: str = "",
) -> dict[str, Any]:
    """微裁视频片段源入出点（同步裁剪绑定游戏音效）；ripple=True 时自动磁吸收口并可选联动配音轨。"""
    before = _video_before_snapshot(edl, include_clips=bool(ripple and link_audio))
    vclips = ensure_video_clips(edl, source_duration=source_duration)
    idx, vc = _find_video_clip(edl, vclip_id)

    max_dur = float(source_duration if source_duration is not None else (edl.get("audio_duration") or 0.0))
    old_in = float(vc["source_in_sec"])
    old_out = float(vc["source_out_sec"])
    old_start = float(vc["placed_start"])
    old_end = video_clip_placed_end(vc)
    speed = max(VIDEO_SPEED_MIN, float(vc.get("speed") or 1.0))

    src_in = old_in if new_source_in is None else float(new_source_in)
    src_out = old_out if new_source_out is None else float(new_source_out)
    upper = max(max_dur, old_out)
    if not (0.0 <= src_in < src_out <= upper + 1e-3):
        raise EdlError(f"视频裁切必须满足 0 <= in < out <= {upper:.2f}s")
    src_out = min(src_out, upper)
    new_dur = (src_out - src_in) / speed
    if new_dur < MIN_VIDEO_CLIP_SEC:
        raise EdlError(f"裁切后视频时长必须 >= {MIN_VIDEO_CLIP_SEC:.2f}s")

    linked_audio_moved = 0
    if ripple:
        # 磁性波纹裁切：左边缘被裁掉时，片段起点紧贴原位（如 0.00s），后续视频与配音整体同步前移
        new_placed_start = old_start
        new_placed_end = new_placed_start + new_dur
        delta = new_placed_end - old_end
        head_cut_sec = (src_in - old_in) / speed
        for j in range(idx + 1, len(vclips)):
            vclips[j]["placed_start"] = round(
                max(0.0, float(vclips[j]["placed_start"]) + delta), 3
            )
        if link_audio:
            if abs(head_cut_sec) > 0.002 and abs(src_out - old_out) <= 0.002:
                # 仅裁左边缘：该段及后续全部配音同步左移 head_cut_sec
                linked_audio_moved = _ripple_audio_after_shift(
                    edl, old_start, -head_cut_sec
                )
            elif abs(delta) > 0.002:
                linked_audio_moved = _ripple_audio_after_shift(edl, old_end, delta)
    else:
        # 非波纹自由裁切：裁左边缘时右移 placed_start 保持画尾不动
        new_placed_start = round(max(0.0, old_start + (src_in - old_in) / speed), 3)
        new_placed_end = new_placed_start + new_dur
        if prevent_overlap:
            if idx > 0 and new_placed_start < video_clip_placed_end(vclips[idx - 1]) - 0.005:
                raise EdlError("向左扩展入点会与上一段视频重叠")
            if idx + 1 < len(vclips) and new_placed_end > float(vclips[idx + 1]["placed_start"]) + 0.005:
                raise EdlError("向右扩展出点会与下一段视频重叠")

    vc["source_in_sec"] = round(src_in, 3)
    vc["source_out_sec"] = round(src_out, 3)
    vc["placed_start"] = new_placed_start
    _record(
        edl,
        "video_trim",
        vclip_id,
        {
            "new_source_in": vc["source_in_sec"],
            "new_source_out": vc["source_out_sec"],
            "placed_start": new_placed_start,
            "ripple": ripple,
            "link_audio": link_audio,
            "linked_audio_moved": linked_audio_moved,
        },
        before,
        copy.deepcopy(vc),
        reason=reason or f"trim video #{vclip_id}",
    )
    return {
        **copy.deepcopy(vc),
        "linked_audio_moved": linked_audio_moved,
    }


def edl_close_video_gap(
    edl: dict[str, Any],
    vclip_id: str,
    *,
    ripple: bool = True,
    link_audio: bool = False,
    source_duration: float | None = None,
    reason: str = "",
) -> dict[str, Any]:
    """消除目标视频片段之前的空隙（吸附紧贴上一段结尾或 0.0s），可选顺带前移后续视频与配音。"""
    before = _video_before_snapshot(edl, include_clips=bool(ripple and link_audio))
    vclips = ensure_video_clips(edl, source_duration=source_duration)
    idx, vc = _find_video_clip(edl, vclip_id)
    prev_end = video_clip_placed_end(vclips[idx - 1]) if idx > 0 else 0.0
    old_vc_start = float(vc["placed_start"])
    gap = old_vc_start - prev_end
    if gap <= 0.002:
        return {"vclip_id": str(vclip_id), "closed_sec": 0.0, "linked_audio_moved": 0}

    end_idx = len(vclips) if ripple else idx + 1
    for j in range(idx, end_idx):
        vclips[j]["placed_start"] = round(
            max(0.0, float(vclips[j]["placed_start"]) - gap), 3
        )
    linked_audio_moved = 0
    if ripple and link_audio:
        linked_audio_moved = _ripple_audio_after_shift(edl, old_vc_start, -gap)

    _record(
        edl,
        "video_close_gap",
        vclip_id,
        {
            "closed_sec": round(gap, 3),
            "ripple": ripple,
            "link_audio": link_audio,
            "linked_audio_moved": linked_audio_moved,
        },
        before,
        {"placed_start": vclips[idx]["placed_start"]},
        reason=reason or f"close gap before video #{vclip_id}",
    )
    return {
        "vclip_id": str(vclip_id),
        "closed_sec": round(gap, 3),
        "linked_audio_moved": linked_audio_moved,
    }


def edl_reorder_video_clip(
    edl: dict[str, Any],
    vclip_id: str,
    target_index: int,
    *,
    link_audio: bool = True,
    source_duration: float | None = None,
    reason: str = "",
) -> dict[str, Any]:
    """磁性重排视频片段顺序（切开换位置），无缝吸附紧贴 0.00s，并可选把落在各视频段上的配音同步带走。"""
    before = _video_before_snapshot(edl, include_clips=link_audio)
    vclips = ensure_video_clips(edl, source_duration=source_duration)
    vclips.sort(key=lambda v: (float(v["placed_start"]), str(v["vclip_id"])))
    old_idx, vc = _find_video_clip(edl, vclip_id)
    clamped_idx = max(0, min(len(vclips) - 1, int(target_index)))
    if clamped_idx == old_idx:
        return {"vclip_id": str(vclip_id), "old_index": old_idx, "new_index": clamped_idx, "linked_audio_moved": 0}

    # 先记录每条配音相对归属视频片段的局部偏移
    audio_anchors: list[tuple[dict[str, Any], str, float]] = []
    if link_audio:
        for clip in edl.get("clips") or []:
            c_start = float(clip["placed_start"])
            c_mid = 0.5 * (c_start + clip_placed_end(clip))
            owner = None
            for v in vclips:
                if float(v["placed_start"]) - 0.02 <= c_mid <= video_clip_placed_end(v) + 0.02:
                    owner = v
                    break
            if owner is None and vclips:
                owner = min(
                    vclips,
                    key=lambda v: min(
                        abs(c_mid - float(v["placed_start"])),
                        abs(c_mid - video_clip_placed_end(v)),
                    ),
                )
            if owner is not None:
                audio_anchors.append((clip, str(owner["vclip_id"]), c_start - float(owner["placed_start"])))

    moving = vclips.pop(old_idx)
    vclips.insert(clamped_idx, moving)

    cursor = 0.0
    new_starts: dict[str, float] = {}
    for v in vclips:
        v["placed_start"] = round(cursor, 3)
        new_starts[str(v["vclip_id"])] = float(v["placed_start"])
        cursor += video_clip_placed_dur(v)

    linked_audio_moved = 0
    if link_audio and audio_anchors:
        for clip, owner_id, rel_off in audio_anchors:
            if owner_id in new_starts:
                new_ps = round(max(0.0, new_starts[owner_id] + rel_off), 3)
                if abs(new_ps - float(clip["placed_start"])) > 1e-4:
                    clip["placed_start"] = new_ps
                    clip["stage1_placed_start"] = new_ps
                    linked_audio_moved += 1
        (edl.get("clips") or []).sort(
            key=lambda c: (float(c["placed_start"]), str(c["clip_id"]))
        )

    _record(
        edl,
        "video_reorder",
        vclip_id,
        {
            "old_index": old_idx,
            "target_index": clamped_idx,
            "link_audio": link_audio,
            "linked_audio_moved": linked_audio_moved,
        },
        before,
        {"order": [str(v["vclip_id"]) for v in vclips]},
        reason=reason or f"reorder video #{vclip_id} ({old_idx} -> {clamped_idx})",
    )
    return {
        "vclip_id": str(vclip_id),
        "old_index": old_idx,
        "new_index": clamped_idx,
        "order": [str(v["vclip_id"]) for v in vclips],
        "linked_audio_moved": linked_audio_moved,
    }


def edl_reset_video_track(
    edl: dict[str, Any],
    *,
    source_duration: float | None = None,
    reason: str = "",
) -> list[dict[str, Any]]:
    """将视频与绑定音效轨重置为未剪辑的整段 1.0x 原片状态。"""
    before = _video_before_snapshot(edl)
    reset_clips = _default_video_clips(edl, source_duration=source_duration)
    edl["video_clips"] = reset_clips
    _record(
        edl,
        "video_reset",
        "video",
        {},
        before,
        {"video_clips": copy.deepcopy(reset_clips)},
        reason=reason or "reset video track to original",
    )
    return copy.deepcopy(reset_clips)


def edl_undo(edl: dict[str, Any]) -> dict[str, Any]:
    """撤销最近一条可回退的 EDL 编辑操作（利用 edit_history 中的 before 快照确定性还原，同时覆盖音频、视频及联动操作）。"""
    history = edl.get("edit_history") or []
    target_hist_idx: int | None = None
    for idx in range(len(history) - 1, -1, -1):
        entry = history[idx]
        if entry.get("op") != "build_initial" and entry.get("before") is not None:
            target_hist_idx = idx
            break
    if target_hist_idx is None:
        raise EdlError("没有可撤销的编辑操作")

    entry = history.pop(target_hist_idx)
    op = str(entry.get("op") or "")
    clip_id = str(entry.get("clip_id") or "")
    before = copy.deepcopy(entry["before"])
    after = entry.get("after")
    clips = edl.get("clips") or []

    if op in {"batch_move_clips", "delete_clips"} and isinstance(before, dict) and "clips" in before:
        edl["clips"] = before["clips"]
        return {
            "undone_op": op,
            "clip_id": clip_id,
            "remaining_history": len(history),
        }

    if op.startswith("video_") and isinstance(before, dict) and "video_clips" in before:
        prev_vclips = before["video_clips"]
        if prev_vclips is None:
            edl.pop("video_clips", None)
        else:
            edl["video_clips"] = prev_vclips
        if "clips" in before and isinstance(before["clips"], list):
            edl["clips"] = before["clips"]
        return {
            "undone_op": op,
            "clip_id": clip_id,
            "remaining_history": len(history),
        }

    if op == "split_clip" and isinstance(after, dict):
        left_id = str(after.get("left") or "")
        right_id = str(after.get("right") or "")
        indices = [
            i for i, c in enumerate(clips) if str(c.get("clip_id")) in {left_id, right_id}
        ]
        if not indices:
            raise EdlError(f"无法撤销拆分操作：找不到 {left_id}/{right_id}")
        rebuilt: list[dict[str, Any]] = []
        inserted = False
        idx_set = set(indices)
        for i, c in enumerate(clips):
            if i in idx_set:
                if not inserted:
                    rebuilt.append(before)
                    inserted = True
            else:
                rebuilt.append(c)
        edl["clips"] = rebuilt
    elif op in {"reset_segment", "replace_clip_audio"} and isinstance(before, list):
        after_ids = (
            {str(c.get("clip_id")) for c in after if isinstance(c, dict)}
            if isinstance(after, list)
            else set()
        )
        indices = [
            i
            for i, c in enumerate(clips)
            if str(c.get("seg_id")) == clip_id or str(c.get("clip_id")) in after_ids
        ]
        if not indices:
            raise EdlError(f"无法撤销 {op}：找不到 seg_id={clip_id}")
        rebuilt = []
        inserted = False
        idx_set = set(indices)
        for i, c in enumerate(clips):
            if i in idx_set:
                if not inserted:
                    rebuilt.extend(before)
                    inserted = True
            else:
                rebuilt.append(c)
        edl["clips"] = rebuilt
    elif isinstance(before, dict):
        idx, _ = _find_clip(edl, clip_id)
        edl["clips"][idx] = before
    else:
        raise EdlError(f"历史记录 {op} 缺少可恢复快照")

    return {
        "undone_op": op,
        "clip_id": clip_id,
        "remaining_history": len(history),
    }


def build_atempo_filter(factor: float) -> str:
    """构造任意倍速（支持 0.25x~4.00x 级联）的 FFmpeg atempo 无变调变速滤镜链。"""
    parts: list[str] = []
    remaining = float(factor)
    while remaining > 2.0:
        parts.append("atempo=2.0")
        remaining /= 2.0
    while remaining < 0.5:
        parts.append("atempo=0.5")
        remaining /= 0.5
    parts.append(f"atempo={remaining:.5f}")
    return ",".join(parts)


_atempo_filter = build_atempo_filter


def _run_atempo_file(source: Path, target: Path, tempo: float) -> np.ndarray:
    ffmpeg = resolve_tool("ffmpeg")
    run(
        [
            ffmpeg,
            "-y",
            "-hide_banner",
            "-nostdin",
            "-i",
            str(source),
            "-filter:a",
            _atempo_filter(tempo),
            "-ar",
            str(SR),
            "-ac",
            "1",
            "-c:a",
            "pcm_s16le",
            str(target),
        ],
        timeout=120,
    )
    stretched, _ = sf.read(str(target), dtype="float32")
    if stretched.ndim > 1:
        stretched = stretched.mean(axis=1)
    return stretched.astype(np.float32, copy=False)


def _stretch_samples(
    samples: np.ndarray,
    tempo: float,
    stretch_dir: Path | None,
    name: str,
) -> np.ndarray:
    """用 FFmpeg atempo 做无变调变速；若提供 stretch_dir 则保留变速后 WAV（清理临时输入）。"""
    if abs(tempo - 1.0) <= 0.005:
        return samples

    if stretch_dir is not None:
        stretch_dir.mkdir(parents=True, exist_ok=True)
        source = stretch_dir / f"_{name}_tmp_in.wav"
        target = stretch_dir / f"{name}_{tempo:.2f}x.wav"
        try:
            sf.write(str(source), samples, SR, subtype="PCM_16")
            return _run_atempo_file(source, target, tempo)
        finally:
            source.unlink(missing_ok=True)

    with tempfile.TemporaryDirectory() as tmp:
        tmp_path = Path(tmp)
        source = tmp_path / "in.wav"
        target = tmp_path / "out.wav"
        sf.write(str(source), samples, SR, subtype="PCM_16")
        return _run_atempo_file(source, target, tempo)


def assemble_edl_timeline(
    edl: dict[str, Any],
    project_dir: Path,
    *,
    build_dir: Path | None = None,
    stretch_dir: Path | None = None,
) -> dict[str, Any]:
    """将 EDL 合成为内存中的 48kHz 原始与峰值校准波形（供正式落盘与快速局部预览共用）。"""
    project_dir = project_dir.resolve()
    build_path = build_dir or (project_dir / str(edl["build_dir"]))
    if stretch_dir is not None and stretch_dir.is_dir():
        for old_wav in stretch_dir.glob("*.wav"):
            old_wav.unlink()

    audio_duration = float(edl.get("audio_duration") or 0.0)
    total_samples = int(round((audio_duration + 4.0) * SR))
    timeline = np.zeros(max(1, total_samples), dtype=np.float32)
    ledger: list[dict[str, Any]] = []

    for clip in edl.get("clips") or []:
        wav_path = build_path / str(clip["wav_path"])
        if not wav_path.is_file():
            raise EdlError(f"切片不存在: {wav_path}")
        samples, sr = sf.read(str(wav_path), dtype="float32")
        if sr != SR:
            raise EdlError(f"{wav_path.name} 采样率 {sr} != {SR}")
        if samples.ndim > 1:
            samples = samples.mean(axis=1)
        start = max(0, int(round(float(clip["source_in_sec"]) * SR)))
        end = min(len(samples), int(round(float(clip["source_out_sec"]) * SR)))
        piece = samples[start:end].astype(np.float32, copy=True)
        piece = _stretch_samples(
            piece,
            float(clip["tempo"]),
            stretch_dir,
            str(clip["clip_id"]),
        )
        gain = 10.0 ** (float(clip["gain_db"]) / 20.0)
        piece = apply_cosine_fade(piece * gain, sr=SR, fade_sec=EDGE_FADE_SEC)
        placed_start = max(0.0, float(clip["placed_start"]))
        offset = int(round(placed_start * SR))
        if offset + len(piece) > len(timeline):
            timeline = np.pad(timeline, (0, offset + len(piece) - len(timeline)))
        timeline[offset : offset + len(piece)] += piece

        placed_end = placed_start + len(piece) / SR
        first_word = (clip.get("words") or [None])[0]
        ledger.append(
            {
                "clip_id": clip["clip_id"],
                "seg_id": clip.get("seg_id"),
                "orig_start": clip.get("orig_start"),
                "orig_end": clip.get("orig_end"),
                "placed_start": round(placed_start, 3),
                "placed_end": round(placed_end, 3),
                "source_in_sec": clip.get("source_in_sec"),
                "source_out_sec": clip.get("source_out_sec"),
                "speech_offset_sec": clip.get("speech_offset_sec"),
                "tempo": clip.get("tempo"),
                "gain_db": clip.get("gain_db"),
                "status": clip.get("status"),
                "first_word_screen_sec": (
                    round(_screen_time(clip, float(first_word["clip_rel_start"])), 3)
                    if first_word
                    else None
                ),
            }
        )

    max_placed_end = max((item["placed_end"] for item in ledger), default=0.0)
    eff_duration = (
        edl_timeline_duration(edl)
        if has_custom_video_edits(edl)
        else max(audio_duration, (max_placed_end + 0.1) if ledger else 0.0)
    )
    target_samples = max(
        1,
        int(round(eff_duration * SR)),
        int(round((max_placed_end + 0.1) * SR)) if ledger else 0,
    )
    if target_samples > len(timeline):
        timeline = np.pad(timeline, (0, target_samples - len(timeline)))
    else:
        timeline = timeline[:target_samples]
    raw_peak = float(np.max(np.abs(timeline))) if timeline.size else 0.0
    gain_scalar = (PEAK_TARGET / raw_peak) if raw_peak > 1e-4 else 1.0
    global_gain_db = round(20.0 * math.log10(max(gain_scalar, 1e-9)), 2)
    calibrated = np.empty_like(timeline, dtype=np.float32)
    np.multiply(timeline, np.float32(gain_scalar), out=calibrated)
    np.clip(calibrated, -0.99, 0.99, out=calibrated)

    for index, item in enumerate(ledger):
        item["gap_prev_sec"] = (
            round(item["placed_start"] - ledger[index - 1]["placed_end"], 3)
            if index > 0
            else None
        )
        item["gap_next_sec"] = (
            round(ledger[index + 1]["placed_start"] - item["placed_end"], 3)
            if index + 1 < len(ledger)
            else None
        )

    return {
        "timeline_raw": timeline,
        "timeline_calibrated": calibrated,
        "ledger": ledger,
        "raw_peak": raw_peak,
        "gain_scalar": gain_scalar,
        "global_gain_db": global_gain_db,
        "audio_duration": round(audio_duration, 3),
    }


def render_edl_audio(
    edl: dict[str, Any],
    project_dir: Path,
    out_stage_dir: Path,
    *,
    build_dir: Path | None = None,
) -> dict[str, Any]:
    """唯一的 EDL 落盘渲染器：初剪与 Agent 精剪重渲染均走此处。"""
    out_stage_dir.mkdir(parents=True, exist_ok=True)
    stretch_dir = out_stage_dir / "stretched_turns"
    assembled = assemble_edl_timeline(
        edl,
        project_dir,
        build_dir=build_dir,
        stretch_dir=stretch_dir,
    )
    timeline = assembled["timeline_raw"]
    calibrated = assembled["timeline_calibrated"]
    ledger = assembled["ledger"]
    raw_peak = assembled["raw_peak"]
    gain_scalar = assembled["gain_scalar"]
    global_gain_db = assembled["global_gain_db"]
    audio_duration = assembled["audio_duration"]

    raw_wav = out_stage_dir / "voice_timeline_raw_gain.wav"
    cal_wav = out_stage_dir / "voice_timeline_calibrated.wav"
    cal_mp3 = out_stage_dir / "voice_timeline_calibrated.mp3"
    sf.write(str(raw_wav), timeline, SR, subtype="PCM_16")
    sf.write(str(cal_wav), calibrated, SR, subtype="PCM_16")
    encode_wav_to_mp3(cal_wav, cal_mp3, bitrate="192k", timeout=180)

    edl_path = out_stage_dir / "timeline_edl.json"
    aligned_path = out_stage_dir / "align_ledger.json"
    atomic_write_json(edl_path, edl)
    compact_history = [
        {
            "timestamp": h.get("timestamp"),
            "actor": h.get("actor"),
            "op": h.get("op"),
            "clip_id": h.get("clip_id"),
            "reason": h.get("reason"),
        }
        for h in (edl.get("edit_history") or [])
    ]
    atomic_write_json(
        aligned_path,
        {
            "created_at": now_iso(),
            "audio_duration": audio_duration,
            "raw_timeline_peak": round(raw_peak, 4),
            "global_gain_scalar": round(gain_scalar, 4),
            "global_gain_db": global_gain_db,
            "clips": ledger,
            "edit_history": compact_history,
        },
    )
    return {
        "edl_path": edl_path,
        "align_ledger_path": aligned_path,
        "voice_raw_gain_wav": raw_wav,
        "voice_calibrated_wav": cal_wav,
        "voice_calibrated_mp3": cal_mp3,
        "global_gain_db": global_gain_db,
        "audio_duration": audio_duration,
        "clip_count": len(ledger),
    }
