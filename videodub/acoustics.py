from __future__ import annotations

import math
import re
from pathlib import Path
from typing import Any

import librosa
import numpy as np

SR = 16000
_CHAR_RE = re.compile(r"[\u3400-\u4dbf\u4e00-\u9fffA-Za-z0-9０-９]")


def load_audio(path: Path | str, sr: int = SR) -> tuple[np.ndarray, int]:
    y, _ = librosa.load(str(path), sr=sr, mono=True)
    return y, sr


def spoken_char_count(text: str) -> int:
    return len(_CHAR_RE.findall(text or ""))


def compute_acoustics(
    y: np.ndarray,
    sr: int,
    *,
    speech_duration: float,
    spoken_chars: int,
) -> dict[str, float]:
    if y.size:
        y_f32 = np.asarray(y, dtype=np.float32).ravel()
        rms = float(np.sqrt(float(np.dot(y_f32, y_f32)) / y_f32.size))
        rms_db = 20.0 * math.log10(max(rms, 1e-9))
    else:
        rms_db = -90.0

    cps = float(spoken_chars) / max(float(speech_duration), 0.1)

    if y.size < 2048:
        return {
            "rms_db": round(rms_db, 2),
            "cps": round(cps, 2),
            "speech_duration": round(float(speech_duration), 3),
            "pitch_semitone_span": 0.0,
            "pitch_valid_ratio": 0.0,
            "pitch_median": 0.0,
        }

    f0, voiced_flag, _voiced_prob = librosa.pyin(
        y,
        fmin=75,
        fmax=490,
        sr=sr,
        frame_length=2048,
        hop_length=160,
        fill_na=np.nan,
    )
    f0 = np.asarray(f0, dtype=float)
    voiced_flag = np.asarray(voiced_flag, dtype=bool)
    valid = np.isfinite(f0) & voiced_flag & (f0 >= 75) & (f0 <= 490)
    values = f0[valid]
    if values.size >= 5:
        pitch_p10 = float(np.percentile(values, 10))
        pitch_p90 = float(np.percentile(values, 90))
        pitch_median = float(np.median(values))
        if pitch_p10 > 0 and pitch_p90 > pitch_p10:
            semitone_span = 12.0 * math.log2(pitch_p90 / pitch_p10)
        else:
            semitone_span = 0.0
    else:
        pitch_median = 0.0
        semitone_span = 0.0
    pitch_valid_ratio = float(values.size) / max(int(f0.size), 1)

    return {
        "rms_db": round(rms_db, 2),
        "cps": round(cps, 2),
        "speech_duration": round(float(speech_duration), 3),
        "pitch_semitone_span": round(semitone_span, 2),
        "pitch_valid_ratio": round(pitch_valid_ratio, 3),
        "pitch_median": round(pitch_median, 2),
    }


def build_hint(
    rel_db: float,
    cps: float,
    pitch_semitone_span: float,
    pitch_valid_ratio: float,
) -> str:
    if rel_db >= 6.5:
        volume = f"音量爆发({rel_db:+.1f}dB)"
    elif rel_db >= 4.0:
        volume = f"音量洪亮({rel_db:+.1f}dB)"
    elif rel_db >= 1.5:
        volume = f"音量偏高({rel_db:+.1f}dB)"
    elif rel_db <= -4.5:
        volume = f"音量偏低({rel_db:+.1f}dB)"
    elif rel_db <= -1.5:
        volume = f"音量偏轻({rel_db:+.1f}dB)"
    else:
        volume = "音量平稳"

    if cps >= 6.0:
        speed = f"语速极快({cps:.1f}字/秒)"
    elif cps >= 4.5:
        speed = f"语速较快({cps:.1f}字/秒)"
    elif cps <= 2.5:
        speed = f"语速较慢({cps:.1f}字/秒)"
    else:
        speed = f"语速正常({cps:.1f}字/秒)"

    if pitch_valid_ratio < 0.08 or pitch_semitone_span <= 0:
        pitch = "音高数据不足"
    elif pitch_semitone_span >= 8:
        pitch = f"音高起伏大({pitch_semitone_span:.1f}半音)"
    elif pitch_semitone_span >= 4:
        pitch = f"音高起伏明显({pitch_semitone_span:.1f}半音)"
    elif pitch_semitone_span >= 2:
        pitch = f"音高略有起伏({pitch_semitone_span:.1f}半音)"
    else:
        pitch = f"音高平稳({pitch_semitone_span:.1f}半音)"

    return " | ".join((volume, speed, pitch))


def annotate_segments(
    segments: list[dict[str, Any]],
    y: np.ndarray,
    sr: int,
) -> None:
    """按 speech_duration 计算每段 acoustics，并原地写入 segment；不负责落盘。"""
    duration = len(y) / sr
    raw: list[tuple[dict[str, Any], dict[str, float]]] = []
    for segment in segments:
        start = max(0.0, float(segment["start"]))
        end = min(duration, float(segment["end"]))
        if end <= start:
            end = min(duration, start + 0.01)
        start_sample = max(0, int(round(start * sr)))
        end_sample = min(len(y), int(round(end * sr)))
        chunk = y[start_sample:end_sample]
        if chunk.size == 0:
            chunk = np.zeros(1, dtype=np.float32)
        speech_duration = float(
            segment.get("speech_duration")
            or segment.get("duration")
            or 0.0
        )
        chars = spoken_char_count(str(segment.get("zh", "")))
        acoustics = compute_acoustics(
            chunk,
            sr,
            speech_duration=speech_duration,
            spoken_chars=chars,
        )
        raw.append((segment, acoustics))

    median_rms = float(np.median([item[1]["rms_db"] for item in raw])) if raw else -90.0
    for segment, acoustics in raw:
        rel_db = round(acoustics["rms_db"] - median_rms, 2)
        acoustics["rel_db"] = rel_db
        acoustics["hint"] = build_hint(
            rel_db,
            acoustics["cps"],
            acoustics["pitch_semitone_span"],
            acoustics["pitch_valid_ratio"],
        )
        segment["acoustics"] = acoustics
