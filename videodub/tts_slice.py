from __future__ import annotations

import math
import re
from pathlib import Path
from typing import Any

import librosa
import numpy as np
import soundfile as sf

from .config import AUDIO_SR
from .project import atomic_write_json, now_iso, rel_path

SR = AUDIO_SR
DEFAULT_NOISE_FLOOR_DB = -55.0
PRE_SPEECH_GUARD_SEC = 0.06
POST_SPEECH_GUARD_SEC = 0.09
EDGE_FADE_SEC = 0.012
VALLEY_SEARCH_RADIUS_SEC = 0.35
MIN_SLICE_SEC = 0.12


class SliceError(RuntimeError):
    pass


def apply_cosine_fade(samples: np.ndarray, sr: int = SR, fade_sec: float = EDGE_FADE_SEC) -> np.ndarray:
    """对切片首尾施加平滑的半余弦（Raised-Cosine）包络，消除硬切咔哒声。"""
    if samples.size <= 2:
        return samples
    fade_len = min(int(round(fade_sec * sr)), samples.size // 4)
    if fade_len <= 1:
        return samples
    out = samples.astype(np.float32, copy=True)
    t = np.linspace(0.0, math.pi, fade_len, dtype=np.float32)
    ramp_in = 0.5 * (1.0 - np.cos(t))
    ramp_out = ramp_in[::-1]
    out[:fade_len] *= ramp_in
    out[-fade_len:] *= ramp_out
    return out


def find_valley_zero_crossing(
    samples: np.ndarray,
    sr: int,
    win_start_sec: float,
    win_end_sec: float,
    *,
    window_ms: float = 16.0,
) -> float:
    """在 [win_start_sec, win_end_sec] 区间内搜索局部 RMS 能量最低谷底并吸附到最近过零点。"""
    total_sec = len(samples) / max(1, sr)
    s0 = max(0, min(len(samples), int(round(win_start_sec * sr))))
    s1 = max(s0, min(len(samples), int(round(win_end_sec * sr))))
    if s1 - s0 <= 8:
        return round(max(0.0, min(total_sec, (win_start_sec + win_end_sec) * 0.5)), 4)

    seg = samples[s0:s1]
    win = max(4, min(int(round(window_ms * 0.001 * sr)), max(4, (s1 - s0) // 2)))
    if len(seg) <= win:
        center_rel = len(seg) // 2
    else:
        cs = np.concatenate([[0.0], np.cumsum(np.square(seg, dtype=np.float64))])
        mean_sq = (cs[win:] - cs[:-win]) / float(win)
        min_msq = float(np.min(mean_sq))
        # 将低于 -65 dBFS 或在最低谷 +3dB 以内的平坦静音段视为等效谷底，取其中位数居中下刀
        quiet_floor = max(10.0 ** (-65.0 / 10.0), min_msq * 2.0 + 1e-12)
        quiet_indices = np.flatnonzero(mean_sq <= quiet_floor)
        best_win_start = (
            int(quiet_indices[len(quiet_indices) // 2])
            if quiet_indices.size
            else int(np.argmin(mean_sq))
        )
        center_rel = best_win_start + win // 2

    # 在 ±3ms 邻域内吸附到过零点或最小瞬时幅值点
    zc_radius = max(2, int(round(0.003 * sr)))
    z0 = max(0, center_rel - zc_radius)
    z1 = min(len(seg) - 1, center_rel + zc_radius)
    sub = seg[z0 : z1 + 1]
    if len(sub) >= 2:
        crossings = np.flatnonzero(sub[:-1] * sub[1:] <= 0.0)
        if crossings.size:
            nearest = int(crossings[np.argmin(np.abs((z0 + crossings) - center_rel))])
            snap_rel = z0 + nearest
        else:
            snap_rel = z0 + int(np.argmin(np.abs(sub)))
    else:
        snap_rel = center_rel

    return round((s0 + snap_rel) / float(sr), 4)


def trim_split_boundary_silence(
    samples: np.ndarray,
    sr: int,
    left_min_out: float,
    cut_sec: float,
    right_max_in: float,
    *,
    rms_floor_db: float = -56.0,
    peak_floor_db: float = -52.0,
    guard_sec: float = 0.025,
    min_trim_sec: float = 0.015,
    clip_rms_db: float | None = None,
) -> tuple[float, float]:
    """拆分音频后自动检查左段末尾与右段开头，仅抹除“极低音量”死静音并保留安全保护余量与过零点。

    采用极严格的绝对双门限（10ms 窗口 RMS <= -56 dBFS 且峰值 <= -52 dBFS）才判定为极低静音，
    确保不会误伤气口、轻声辅音（s/f/t/k）或自然尾音衰减。
    """
    n = len(samples)
    if n == 0 or sr <= 0:
        return round(cut_sec, 3), round(cut_sec, 3)

    eff_rms_db = float(rms_floor_db)
    eff_peak_db = float(peak_floor_db)
    if clip_rms_db is not None and math.isfinite(float(clip_rms_db)) and float(clip_rms_db) < -30.0:
        eff_rms_db = min(eff_rms_db, float(clip_rms_db) - 26.0)
        eff_peak_db = min(eff_peak_db, float(clip_rms_db) - 22.0)

    rms_thr_sq = 10.0 ** (eff_rms_db / 10.0)
    peak_thr = 10.0 ** (eff_peak_db / 20.0)
    win = max(8, int(round(0.010 * sr)))
    hop = max(4, int(round(0.002 * sr)))

    def _active_bounds_in_slice(seg: np.ndarray) -> tuple[int, int] | None:
        m = len(seg)
        if m == 0:
            return None
        if m <= win:
            msq = float(np.mean(np.square(seg, dtype=np.float64)))
            pk = float(np.max(np.abs(seg)))
            return (0, m) if (msq > rms_thr_sq or pk > peak_thr) else None

        first_active: int | None = None
        last_active: int | None = None
        for pos in range(0, m - win + 1, hop):
            frame = seg[pos : pos + win]
            pk = float(np.max(np.abs(frame)))
            if pk > peak_thr:
                if first_active is None:
                    first_active = pos
                last_active = pos + win
                continue
            msq = float(np.mean(np.square(frame, dtype=np.float64)))
            if msq > rms_thr_sq:
                if first_active is None:
                    first_active = pos
                last_active = pos + win
        # 检查最后可能未对齐 hop 的尾帧
        tail_pos = m - win
        if tail_pos > 0 and tail_pos % hop != 0:
            frame = seg[tail_pos:m]
            pk = float(np.max(np.abs(frame)))
            msq = float(np.mean(np.square(frame, dtype=np.float64)))
            if pk > peak_thr or msq > rms_thr_sq:
                if first_active is None:
                    first_active = tail_pos
                last_active = m
        if first_active is None or last_active is None:
            return None
        return first_active, last_active

    new_left_out = float(cut_sec)
    if cut_sec - left_min_out >= min_trim_sec:
        s_lo = max(0, min(n, int(round(left_min_out * sr))))
        s_cut = max(s_lo, min(n, int(round(cut_sec * sr))))
        bounds = _active_bounds_in_slice(samples[s_lo:s_cut])
        if bounds is None:
            cand_out = min(cut_sec, left_min_out + guard_sec)
        else:
            active_end_sec = (s_lo + bounds[1]) / float(sr)
            cand_out = min(cut_sec, active_end_sec + guard_sec)
        cand_out = max(left_min_out, cand_out)
        if cut_sec - cand_out >= min_trim_sec:
            snapped = find_valley_zero_crossing(
                samples,
                sr,
                max(left_min_out, cand_out - 0.006),
                min(cut_sec, cand_out + 0.006),
                window_ms=6.0,
            )
            new_left_out = max(left_min_out, min(cut_sec, snapped))

    new_right_in = float(cut_sec)
    if right_max_in - cut_sec >= min_trim_sec:
        s_cut = max(0, min(n, int(round(cut_sec * sr))))
        s_hi = max(s_cut, min(n, int(round(right_max_in * sr))))
        bounds = _active_bounds_in_slice(samples[s_cut:s_hi])
        if bounds is None:
            cand_in = max(cut_sec, right_max_in - guard_sec)
        else:
            active_start_sec = (s_cut + bounds[0]) / float(sr)
            cand_in = max(cut_sec, active_start_sec - guard_sec)
        cand_in = min(right_max_in, cand_in)
        if cand_in - cut_sec >= min_trim_sec:
            snapped = find_valley_zero_crossing(
                samples,
                sr,
                max(cut_sec, cand_in - 0.006),
                min(right_max_in, cand_in + 0.006),
                window_ms=6.0,
            )
            new_right_in = min(right_max_in, max(cut_sec, snapped))

    return round(new_left_out, 3), round(new_right_in, 3)


def _split_alignment_words(
    alignment: dict[str, Any],
    char_start: int,
    char_end: int,
) -> dict[str, Any]:
    """从字符级 alignment 中剥离 [标签] 和空白，聚成词。

    标签本身不发音，但会占据字符区间；跳过它们后，标点会贴回前一个词，
    避免出现孤立的前导标点。返回的 start/end 是整段对话音频内的绝对秒数。
    """
    chars = alignment.get("characters") or []
    starts = alignment.get("character_start_times_seconds") or []
    ends = alignment.get("character_end_times_seconds") or []
    n = min(len(chars), len(starts), len(ends))
    if n == 0 or char_start >= n:
        raise SliceError("alignment 为空或字符区间越界")

    words: list[dict[str, Any]] = []
    current: list[str] = []
    current_start: float | None = None
    current_end: float | None = None
    alnum_start: float | None = None
    alnum_end: float | None = None
    pending_prefix = ""
    in_bracket = False

    def flush() -> None:
        nonlocal current, current_start, current_end, alnum_start, alnum_end, pending_prefix
        token = "".join(current).strip()
        if token and current_start is not None and current_end is not None:
            if all(not ch.isalnum() for ch in token):
                if words:
                    # 标点字符本身不发声，ElevenLabs 常将句间停顿甚至下句起音塞入句末标点时长；
                    # 仅合并标点文本，绝不用标点 end 膨胀末实词的真实发音结束点！
                    words[-1]["word"] += token
                else:
                    pending_prefix += token
            else:
                words.append(
                    {
                        "word": pending_prefix + token,
                        "start": alnum_start if alnum_start is not None else current_start,
                        "end": alnum_end if alnum_end is not None else current_end,
                    }
                )
                pending_prefix = ""
        current = []
        current_start = None
        current_end = None
        alnum_start = None
        alnum_end = None

    for index in range(max(0, char_start), min(char_end, n)):
        char = str(chars[index])
        if char == "[":
            flush()
            in_bracket = True
            continue
        if char == "]":
            in_bracket = False
            continue
        if in_bracket:
            continue
        if char.isspace():
            flush()
            continue
        if current_start is None:
            current_start = float(starts[index])
        current_end = float(ends[index])
        if char.isalnum():
            if alnum_start is None:
                alnum_start = float(starts[index])
            alnum_end = float(ends[index])
        current.append(char)
    flush()

    if not words:
        raise SliceError("字符区间内没有可发音的词")
    return {
        "first_spoken_sec": float(words[0]["start"]),
        "last_spoken_sec": float(words[-1]["end"]),
        "words": words,
    }


def _active_rms_db(samples: np.ndarray, threshold: float) -> float:
    if samples.size == 0:
        return -90.0
    active = samples[np.abs(samples) > threshold]
    if active.size == 0:
        active = samples
    rms = float(np.sqrt(np.mean(np.square(active, dtype=np.float64))))
    return round(20.0 * math.log10(max(rms, 1e-9)), 2)


def _safe_id(value: str) -> str:
    return re.sub(r"[^A-Za-z0-9_-]", "_", value)


def _compute_safe_cut_between(
    full_audio: np.ndarray,
    sr: int,
    left_item: dict[str, Any],
    right_item: dict[str, Any],
) -> float:
    """在相邻两句真实发音边界之间的静音谷底 + 过零点定出无串音安全分界线。"""
    full_dur = len(full_audio) / float(sr)
    l_sp = float(left_item["parsed"]["last_spoken_sec"])
    r_sp = float(right_item["parsed"]["first_spoken_sec"])
    vs_mid = 0.5 * (float(left_item["vs_end"]) + float(right_item["vs_start"]))
    win_lo = max(l_sp + 0.005, vs_mid - VALLEY_SEARCH_RADIUS_SEC)
    win_hi = min(r_sp - 0.005, vs_mid + VALLEY_SEARCH_RADIUS_SEC)
    if win_hi <= win_lo:
        win_lo = min(l_sp, r_sp)
        win_hi = max(l_sp, r_sp)
    cut_pt = find_valley_zero_crossing(full_audio, sr, win_lo, win_hi)
    probe_i = int(round(cut_pt * sr))
    probe_seg = full_audio[
        max(0, probe_i - int(0.01 * sr)) : min(len(full_audio), probe_i + int(0.01 * sr))
    ]
    if probe_seg.size and float(np.sqrt(np.mean(np.square(probe_seg)))) > 10.0 ** (-50.0 / 20.0):
        wide_lo = max(0.0, min(l_sp, vs_mid) - 0.08)
        wide_hi = min(full_dur, max(r_sp, vs_mid) + 0.24)
        cut_pt = find_valley_zero_crossing(full_audio, sr, wide_lo, wide_hi)
    return cut_pt


def _slice_bounded_turn(
    full_audio: np.ndarray,
    sr: int,
    parsed: dict[str, Any],
    bound_start: float,
    bound_end: float,
    *,
    threshold: float,
    label: str = "turn",
) -> dict[str, Any]:
    """基于绝对底噪门限 + 过零点 + 余弦淡入淡出切出单句波形与词级时间戳（全项目唯一切片内核）。"""
    first_spoken = float(parsed["first_spoken_sec"])
    last_spoken = float(parsed["last_spoken_sec"])

    s0 = max(0, int(round(bound_start * sr)))
    s1 = min(len(full_audio), max(s0 + 1, int(round(bound_end * sr))))
    raw_samples = full_audio[s0:s1].astype(np.float32, copy=True)
    if raw_samples.size == 0:
        raise SliceError(f"{label} 的安全切分区间为空")

    non_silent = np.flatnonzero(np.abs(raw_samples) > threshold)
    abs_non_silent_start = (
        (s0 + int(non_silent[0])) / sr if non_silent.size else bound_start
    )
    abs_non_silent_end = (
        (s0 + int(non_silent[-1]) + 1) / sr if non_silent.size else bound_end
    )

    target_start = max(
        bound_start,
        min(abs_non_silent_start - 0.02, first_spoken - PRE_SPEECH_GUARD_SEC),
    )
    target_end = min(
        bound_end,
        max(last_spoken + POST_SPEECH_GUARD_SEC, abs_non_silent_end + 0.03),
    )
    slice_start = find_valley_zero_crossing(
        full_audio,
        sr,
        max(bound_start, target_start - 0.015),
        min(first_spoken, target_start + 0.015),
        window_ms=8.0,
    )
    slice_end = find_valley_zero_crossing(
        full_audio,
        sr,
        max(last_spoken, target_end - 0.015),
        min(bound_end, target_end + 0.015),
        window_ms=8.0,
    )
    if slice_end - slice_start < MIN_SLICE_SEC:
        slice_start = bound_start
        slice_end = bound_end
    if slice_end - slice_start < MIN_SLICE_SEC:
        raise SliceError(f"{label} 切片过短：{slice_start:.3f} -> {slice_end:.3f}")

    start_sample = max(0, int(round(slice_start * sr)))
    end_sample = min(len(full_audio), int(round(slice_end * sr)))
    sliced = apply_cosine_fade(
        full_audio[start_sample:end_sample], sr=sr, fade_sec=EDGE_FADE_SEC
    )

    words: list[dict[str, Any]] = []
    for idx, word in enumerate(parsed["words"]):
        clip_rel_start = max(0.0, float(word["start"]) - slice_start)
        clip_rel_end = max(clip_rel_start + 0.04, float(word["end"]) - slice_start)
        words.append(
            {
                "idx": idx,
                "word": word["word"],
                "clip_rel_start": round(clip_rel_start, 3),
                "clip_rel_end": round(clip_rel_end, 3),
            }
        )

    return {
        "samples": sliced,
        "raw_samples": raw_samples,
        "slice_start": slice_start,
        "slice_end": slice_end,
        "first_spoken": first_spoken,
        "last_spoken": last_spoken,
        "wav_total_dur": round(len(sliced) / float(sr), 3),
        "speech_offset_sec": round(max(0.0, first_spoken - slice_start), 3),
        "en_rms_db": _active_rms_db(sliced, threshold),
        "words": words,
    }


def extract_turn_slice_from_audio(
    full_audio: np.ndarray,
    sr: int,
    meta: dict[str, Any],
    *,
    target_input_index: int,
    noise_floor_db: float = DEFAULT_NOISE_FLOOR_DB,
) -> dict[str, Any]:
    """从单句或三句夹心音频及 alignment 中无损切出指定 turn。"""
    alignment = meta.get("alignment") or meta.get("normalized_alignment")
    if not alignment:
        raise SliceError("TTS 响应缺少 alignment，无法按字符切片")

    by_input: dict[int, list[dict[str, Any]]] = {}
    for segment in meta.get("voice_segments") or []:
        by_input.setdefault(int(segment["dialogue_input_index"]), []).append(segment)

    ordered_keys = sorted(by_input.keys())
    if target_input_index not in by_input:
        raise SliceError(
            f"TTS 响应缺少 dialogue_input_index={target_input_index} 的 voice_segments"
        )

    parsed_by_idx: dict[int, dict[str, Any]] = {}
    for k in ordered_keys:
        group = by_input[k]
        parsed_by_idx[k] = {
            "vs_start": min(float(item["start_time_seconds"]) for item in group),
            "vs_end": max(float(item["end_time_seconds"]) for item in group),
            "parsed": _split_alignment_words(
                alignment,
                min(int(item["character_start_index"]) for item in group),
                max(int(item["character_end_index"]) for item in group),
            ),
        }

    full_dur = len(full_audio) / float(sr)
    pos = ordered_keys.index(target_input_index)
    cur_item = parsed_by_idx[target_input_index]
    bound_start = (
        _compute_safe_cut_between(full_audio, sr, parsed_by_idx[ordered_keys[pos - 1]], cur_item)
        if pos > 0
        else max(0.0, float(cur_item["vs_start"]) - 0.08)
    )
    bound_end = (
        _compute_safe_cut_between(full_audio, sr, cur_item, parsed_by_idx[ordered_keys[pos + 1]])
        if pos + 1 < len(ordered_keys)
        else min(full_dur, float(cur_item["vs_end"]) + 0.08)
    )
    threshold = 10.0 ** (noise_floor_db / 20.0)
    return _slice_bounded_turn(
        full_audio,
        sr,
        cur_item["parsed"],
        bound_start,
        bound_end,
        threshold=threshold,
        label=f"input[{target_input_index}]",
    )


def slice_dialogue_turns(
    dialogue: dict[str, Any],
    out_dir: Path,
    *,
    noise_floor_db: float = DEFAULT_NOISE_FLOOR_DB,
) -> dict[str, Any]:
    """按 voice_segments 和字符 alignment 无损切片，产出 EDL 的 clip 种子。

    这里不使用 librosa.effects.trim 的相对峰值门限。切片只依据：
    - 官方 voice_segments 的对话区间；
    - 首个/末尾实词字符时间；
    - 绝对底噪门限找到的非静音首尾；
    因此句首气口、句尾笑声/叹气不会被相对峰值误杀。
    """
    step3_dir = out_dir / "03_turn_slices"
    raw_dir = step3_dir / "raw"
    sliced_dir = step3_dir / "sliced"
    raw_dir.mkdir(parents=True, exist_ok=True)
    sliced_dir.mkdir(parents=True, exist_ok=True)
    threshold = 10.0 ** (noise_floor_db / 20.0)

    clips: list[dict[str, Any]] = []
    ledger: list[dict[str, Any]] = []

    for batch in dialogue["batches"]:
        full_audio, sr = librosa.load(str(batch["mp3_path"]), sr=SR, mono=True)
        meta = batch["meta"]
        alignment = meta.get("alignment") or meta.get("normalized_alignment")
        if not alignment:
            raise SliceError("TTS 响应缺少 alignment，无法按字符切片")

        by_input: dict[int, list[dict[str, Any]]] = {}
        for segment in meta.get("voice_segments") or []:
            by_input.setdefault(int(segment["dialogue_input_index"]), []).append(
                segment
            )

        parsed_turns: list[dict[str, Any]] = []
        for local_index, turn in enumerate(batch["turns"]):
            group = by_input.get(local_index)
            if not group:
                raise SliceError(
                    f"Batch #{batch['index']} 缺少 dialogue_input_index="
                    f"{local_index} (seg_id={turn['id']}) 的 voice_segments"
                )
            vs_start = min(float(item["start_time_seconds"]) for item in group)
            vs_end = max(float(item["end_time_seconds"]) for item in group)
            char_start = min(int(item["character_start_index"]) for item in group)
            char_end = max(int(item["character_end_index"]) for item in group)
            parsed = _split_alignment_words(alignment, char_start, char_end)
            parsed_turns.append(
                {
                    "turn": turn,
                    "vs_start": vs_start,
                    "vs_end": vs_end,
                    "parsed": parsed,
                }
            )

        # 先在相邻两句真实发音边界之间的静音谷底 + 过零点定出无串音安全分界线，避免死信粗粒度 vs_end 切进辅音或尾音
        full_dur = len(full_audio) / float(sr)
        safe_bounds: list[tuple[float, float]] = []
        prev_cut = max(0.0, parsed_turns[0]["vs_start"] - 0.08) if parsed_turns else 0.0
        for idx, item in enumerate(parsed_turns):
            if idx + 1 < len(parsed_turns):
                cut_pt = _compute_safe_cut_between(
                    full_audio, sr, item, parsed_turns[idx + 1]
                )
            else:
                cut_pt = min(full_dur, float(item["vs_end"]) + 0.08)
            safe_bounds.append((prev_cut, cut_pt))
            prev_cut = cut_pt

        for item, (bound_start, bound_end) in zip(parsed_turns, safe_bounds):
            turn = item["turn"]
            vs_start = item["vs_start"]
            vs_end = item["vs_end"]
            cut_res = _slice_bounded_turn(
                full_audio,
                sr,
                item["parsed"],
                bound_start,
                bound_end,
                threshold=threshold,
                label=f"seg_id={turn['id']}",
            )
            raw_samples = cut_res["raw_samples"]
            sliced = cut_res["samples"]
            slice_start = cut_res["slice_start"]
            slice_end = cut_res["slice_end"]
            first_spoken = cut_res["first_spoken"]
            last_spoken = cut_res["last_spoken"]
            words = cut_res["words"]
            wav_total_dur = cut_res["wav_total_dur"]
            speech_offset = cut_res["speech_offset_sec"]
            rms_db = cut_res["en_rms_db"]

            turn_no = int(turn["turn_index"]) + 1
            safe_seg = _safe_id(str(turn["id"]))
            raw_wav = raw_dir / f"turn_{turn_no:02d}_seg{safe_seg}.wav"
            sliced_wav = sliced_dir / f"turn_{turn_no:02d}_seg{safe_seg}.wav"
            sf.write(str(raw_wav), raw_samples, sr, subtype="PCM_16")
            sf.write(str(sliced_wav), sliced, sr, subtype="PCM_16")

            peak = float(np.max(np.abs(sliced))) if sliced.size else 0.0
            clip = {
                "clip_id": str(turn["id"]),
                "seg_id": str(turn["id"]),
                "wav_path": rel_path(out_dir, sliced_wav),
                "wav_total_dur": wav_total_dur,
                "source_in_sec": 0.0,
                "source_out_sec": wav_total_dur,
                "speech_offset_sec": speech_offset,
                "orig_start": round(float(turn["start"]), 3),
                "orig_end": round(float(turn["end"]), 3),
                "orig_gap_after": round(float(turn["gap_after"]), 3),
                "placed_start": 0.0,
                "tempo": 1.0,
                "gain_db": 0.0,
                "status": "raw_1x",
                "zh": turn["zh"],
                "en": turn["en"],
                "zh_cps": turn["zh_cps"],
                "zh_rel_db": turn["zh_rel_db"],
                "en_rms_db": rms_db,
                "en_rel_db": 0.0,
                "words": words,
            }
            clips.append(clip)
            ledger.append(
                {
                    "turn": turn_no,
                    "seg_id": str(turn["id"]),
                    "batch_index": batch["index"],
                    "vs_start": round(vs_start, 3),
                    "vs_end": round(vs_end, 3),
                    "first_spoken_sec": round(first_spoken, 3),
                    "last_spoken_sec": round(last_spoken, 3),
                    "slice_start": round(slice_start, 3),
                    "slice_end": round(slice_end, 3),
                    "pre_speech_lead_sec": speech_offset,
                    "tail_keep_sec": round(slice_end - last_spoken, 3),
                    "rms_db": rms_db,
                    "raw_peak_db": round(
                        20.0 * math.log10(max(peak, 1e-9)), 2
                    ),
                    "en_rel_db": 0.0,
                    "raw_wav": rel_path(out_dir, raw_wav),
                    "sliced_wav": rel_path(out_dir, sliced_wav),
                }
            )

    median_rms = (
        float(np.median([clip["en_rms_db"] for clip in clips]))
        if clips
        else -90.0
    )
    for clip, item in zip(clips, ledger):
        rel_db = round(float(clip["en_rms_db"]) - median_rms, 2)
        clip["en_rel_db"] = rel_db
        item["en_rel_db"] = rel_db

    atomic_write_json(
        step3_dir / "slice_ledger.json",
        {
            "created_at": now_iso(),
            "turn_count": len(clips),
            "median_turn_rms_db": round(median_rms, 2),
            "slices": ledger,
        },
    )
    return {
        "clips": clips,
        "ledger_path": rel_path(out_dir, step3_dir / "slice_ledger.json"),
        "median_turn_rms_db": round(median_rms, 2),
    }