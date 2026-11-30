from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any

import numpy as np
import soundfile as sf

from .acoustics import (
    SR,
    annotate_segments,
    build_hint,
    compute_acoustics,
    load_audio,
    spoken_char_count,
)
from .config import DEFAULT_SEGMENT
from .project import (
    abs_path,
    atomic_write_json,
    ensure_project,
    load_json,
    now_iso,
    rel_path,
    save_project,
)
from .text import (
    LEAD_GLUE_PUNCT,
    is_punct_only,
    normalize_for_compare,
    punct_class,
)

EPS = 1e-6
NEG_INF = float("-inf")
TIGHT_GAP_SEC = 0.25

DISALLOW_AFTER = set(
    "的地得把被给让对向从在和跟与或及是个一这那就才也还都又很更最不没"
    "要会能可该应想必敢肯为以由将使着过据根第每各两几半多"
)
DISALLOW_BEFORE = set("的地得了着过吗呢吧啊呀哦嘛据根第每各两几半个一")
PENALIZE_BEFORE = (
    "就",
    "才",
    "也",
    "还",
    "都",
    "又",
    "但",
    "而",
    "所以",
    "因为",
    "如果",
    "然后",
    "而且",
    "就是",
)


@dataclass
class Token:
    i: int
    text: str
    start: float
    end: float
    type: str
    source_segment: int | None = None
    label: str | None = None


@dataclass
class SegConfig:
    silence: float = DEFAULT_SEGMENT["silence"]
    soft_silence: float = DEFAULT_SEGMENT["soft_silence"]
    min_duration: float = DEFAULT_SEGMENT["min_duration"]
    max_duration: float = DEFAULT_SEGMENT["max_duration"]
    target_duration: float = DEFAULT_SEGMENT["target_duration"]
    hard_weight: float = 3.25
    soft_weight: float = 0.4
    gap_weight: float = 3.0
    segment_penalty: float = 3.2
    short_weight: float = 5.0
    long_weight: float = 9.0
    target_weight: float = 0.16
    source_boundary_bonus: float = 0.8
    binding_penalty: float = 2.5


@dataclass
class Span:
    i0: int
    i1: int


class SegmentEditError(ValueError):
    """手动编辑分句时的确定性校验异常。"""


def _parse_tokens_doc(
    tokens_doc: dict[str, Any],
) -> tuple[list[Token], list[Token], list[Token], int]:
    all_tokens = [
        Token(
            i=int(item["i"]),
            text=str(item["text"]),
            start=float(item["start"]),
            end=float(item["end"]),
            type=str(item["type"]),
            source_segment=item.get("source_segment"),
            label=item.get("label"),
        )
        for item in tokens_doc.get("tokens") or []
    ]
    all_tokens.sort(key=lambda token: token.i)
    speech = [token for token in all_tokens if token.type == "word"]
    events = [token for token in all_tokens if token.type == "audio_event"]
    speech.sort(key=lambda token: (token.start, token.end, token.i))
    raw_overlaps = sum(
        1
        for previous, current in zip(speech, speech[1:])
        if current.start < previous.end - EPS
    )
    return all_tokens, speech, events, raw_overlaps


def _compute_segment_stats(
    segments: list[dict[str, Any]],
    cfg: SegConfig,
    *,
    event_count: int,
    events_outside: int,
    raw_token_overlaps: int,
    speech_token_count: int,
) -> dict[str, Any]:
    durations = [float(segment["duration"]) for segment in segments]
    gaps = [float(segment["gap_after"]) for segment in segments[:-1]]
    in_range = sum(
        1
        for value in durations
        if cfg.min_duration - EPS <= value <= cfg.max_duration + EPS
    )
    return {
        "count": len(segments),
        "in_range": in_range,
        "in_range_pct": (in_range / len(segments)) if segments else 0.0,
        "under_min": sum(1 for value in durations if value < cfg.min_duration - EPS),
        "over_max": sum(1 for value in durations if value > cfg.max_duration + EPS),
        "min_duration": min(durations) if durations else 0.0,
        "max_duration": max(durations) if durations else 0.0,
        "mean_duration": (sum(durations) / len(durations)) if durations else 0.0,
        "lead_in": float(segments[0]["start"]) if segments else 0.0,
        "tail_gap": float(segments[-1]["gap_after"]) if segments else 0.0,
        "gap_mean": (sum(gaps) / len(gaps)) if gaps else 0.0,
        "event_count": event_count,
        "events_outside_window": events_outside,
        "raw_token_overlaps": raw_token_overlaps,
        "speech_token_count": speech_token_count,
    }


def segment_project(
    project_dir: Path,
    *,
    overrides: dict[str, float | None] | None = None,
) -> dict[str, Any]:
    project_dir = project_dir.resolve()
    project = ensure_project(project_dir)
    stt_info = project.get("stt") or {}
    tokens_path_value = stt_info.get("tokens_path") or "stt/stt_tokens.json"
    tokens_path = abs_path(project_dir, tokens_path_value)
    if not tokens_path.is_file():
        raise RuntimeError("找不到 stt/stt_tokens.json，请先运行 stt")
    tokens_doc = load_json(tokens_path)

    config_values = dict(DEFAULT_SEGMENT)
    config_values.update(project.get("config", {}).get("segment", {}))
    for key, value in (overrides or {}).items():
        if value is not None:
            config_values[key] = value
    cfg = SegConfig(**config_values)

    audio_duration = float(
        tokens_doc.get("audio_duration")
        or project.get("media", {}).get("track1_zh", {}).get("duration")
        or 0.0
    )
    result, boundary_ledger = build_segments(tokens_doc, cfg, audio_duration)
    segments = result.get("segments") or []

    media = project.get("media", {}).get("track1_zh") or {}
    if media:
        audio_path = abs_path(project_dir, media["path"])
        if audio_path.is_file():
            try:
                y, sr = load_audio(audio_path)
                annotate_segments(segments, y, sr)
                print(f"[segment] acoustics 已计算 {len(segments)} 段并随 segments.json 一次落盘")
            except Exception as exc:
                print(f"[segment] 警告: acoustics 计算失败，保留空 acoustics: {exc}")

    segments_path = project_dir / "segments.json"
    atomic_write_json(segments_path, result)
    ledger_path = project_dir / "reports" / "segment_ledger.json"
    atomic_write_json(
        ledger_path,
        {
            "created_at": now_iso(),
            "audio_duration": round(float(audio_duration), 3),
            "segment_count": len(segments),
            "boundaries": boundary_ledger,
        },
    )

    stats = result["stats"]
    project["status"] = "segmented"
    project["config"]["segment"] = dict(result["config"])
    project["segments"] = {
        "path": rel_path(project_dir, segments_path),
        "ledger_path": rel_path(project_dir, ledger_path),
        "count": stats["count"],
        "in_range_pct": stats["in_range_pct"],
        "min_duration": stats["min_duration"],
        "max_duration": stats["max_duration"],
        "mean_duration": stats["mean_duration"],
        "event_count": stats["event_count"],
        "created_at": now_iso(),
    }
    save_project(project_dir, project)

    lo = f"{cfg.min_duration:g}"
    hi = f"{cfg.max_duration:g}"
    print(
        f"[segment] {stats['count']} 句 | {lo}-{hi}s {stats['in_range']} "
        f"({stats['in_range_pct'] * 100:.1f}%) | <{lo}s {stats['under_min']} | "
        f">{hi}s {stats['over_max']} | 最短 {stats['min_duration']:.2f}s | "
        f"最长 {stats['max_duration']:.2f}s | 平均 {stats['mean_duration']:.2f}s"
    )
    return result


def build_segments(
    tokens_doc: dict[str, Any],
    cfg: SegConfig,
    audio_duration: float,
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    all_tokens, speech, events, raw_overlaps = _parse_tokens_doc(tokens_doc)
    if not speech:
        raise RuntimeError("没有可用的 word token，无法分句")

    spans = choose_spans(speech, cfg)
    boundary_ledger = build_boundary_ledger(speech, spans, cfg)
    segments = build_segment_records(spans, speech, all_tokens)
    segments, events_outside = assign_events(segments, events, audio_duration)
    fill_gaps(segments, audio_duration)

    stats = _compute_segment_stats(
        segments,
        cfg,
        event_count=len(events),
        events_outside=events_outside,
        raw_token_overlaps=raw_overlaps,
        speech_token_count=len(speech),
    )

    return {
        "created_at": now_iso(),
        "audio_duration": audio_duration,
        "config": {
            "silence": cfg.silence,
            "soft_silence": cfg.soft_silence,
            "min_duration": cfg.min_duration,
            "max_duration": cfg.max_duration,
            "target_duration": cfg.target_duration,
        },
        "stats": stats,
        "segments": segments,
    }, boundary_ledger


def choose_spans(speech: list[Token], cfg: SegConfig) -> list[Span]:
    n = len(speech)
    if n <= 1:
        return [Span(0, n)] if n == 1 else []

    boundary_scores = [0.0] * (n + 1)
    for i in range(1, n):
        boundary_scores[i] = boundary_score(speech, i, cfg)

    dp = [1e18] * (n + 1)
    previous = [-1] * (n + 1)
    dp[0] = 0.0
    for end in range(1, n + 1):
        for start in range(0, end):
            if start > 0 and boundary_scores[start] == NEG_INF:
                continue
            cost = span_cost(speech, start, end, cfg)
            if cost == NEG_INF:
                continue
            cut_bonus = boundary_scores[start] if start > 0 else 0.0
            candidate = dp[start] + cost - cut_bonus
            if candidate < dp[end] - 1e-12:
                dp[end] = candidate
                previous[end] = start
    if previous[n] == -1:
        return [Span(0, n)]

    spans: list[Span] = []
    end = n
    while end > 0:
        start = previous[end]
        if start < 0:
            return [Span(0, n)]
        spans.append(Span(start, end))
        end = start
    spans.reverse()
    return spans


def span_cost(speech: list[Token], start: int, end: int, cfg: SegConfig) -> float:
    duration = speech[end - 1].end - speech[start].start
    if duration <= 0:
        return NEG_INF
    cost = cfg.segment_penalty
    if duration < cfg.min_duration:
        cost += (cfg.min_duration - duration) * cfg.short_weight
    elif duration > cfg.max_duration:
        cost += (duration - cfg.max_duration) * cfg.long_weight
    else:
        cost += abs(duration - cfg.target_duration) * cfg.target_weight
    if all(is_punct_only(token.text) for token in speech[start:end]):
        cost += 5.0
    return cost


def boundary_score(speech: list[Token], index: int, cfg: SegConfig) -> float:
    if index <= 0 or index >= len(speech):
        return 0.0
    previous = speech[index - 1]
    current = speech[index]
    if is_punct_only(current.text):
        return NEG_INF

    prev_text = previous.text.strip()
    curr_text = current.text.strip()
    if prev_text and curr_text:
        if prev_text[-1] in DISALLOW_AFTER or curr_text[0] in DISALLOW_BEFORE:
            return NEG_INF
    if _is_short_tail_before_hard(speech, index):
        return NEG_INF

    gap = max(0.0, current.start - previous.end)
    punctuation = punct_class(previous.text)

    if gap < TIGHT_GAP_SEC:
        if punctuation == "hard":
            score = -4.5
        elif punctuation == "soft":
            score = -9.0
        else:
            score = -14.0
    else:
        if punctuation == "hard":
            score = cfg.hard_weight
        elif punctuation == "soft":
            if gap >= cfg.silence and not _is_short_tail_before_hard(
                speech, index, span=6, max_sec=2.0
            ):
                score = max(cfg.soft_weight, cfg.hard_weight * 0.85)
            else:
                score = cfg.soft_weight
        else:
            score = -2.2

        span_denom = max(cfg.silence - cfg.soft_silence, 0.05)
        if gap >= cfg.silence:
            score += cfg.gap_weight + min(gap - cfg.silence, 2.0) * 1.8
        elif gap >= cfg.soft_silence:
            score += ((gap - cfg.soft_silence) / span_denom) * cfg.gap_weight
        else:
            score -= 1.0

    if (
        gap >= TIGHT_GAP_SEC
        and previous.source_segment is not None
        and current.source_segment is not None
        and previous.source_segment != current.source_segment
    ):
        score += cfg.source_boundary_bonus

    if curr_text.startswith(PENALIZE_BEFORE):
        score -= cfg.binding_penalty

    if (
        index >= 2
        and punctuation == "hard"
        and len(curr_text) == 1
        and speech[index - 2].text.strip() == curr_text
    ):
        score -= 2.0

    return score


def _is_short_tail_before_hard(
    speech: list[Token],
    index: int,
    *,
    span: int = 3,
    max_sec: float = 1.2,
) -> bool:
    """1~2 字短尾巴后紧接强标点则视为孤词句尾。

    默认 (span=3, max_sec=1.2) 用于普通句界禁切；软停顿加分时用
    (span=6, max_sec=2.0) 做更宽的扩展保护，避免把“来写，| 吉，赫。”拆开。
    """
    if punct_class(speech[index - 1].text) == "hard":
        return False
    chars = 0
    for pos in range(index, min(len(speech), index + span)):
        txt = speech[pos].text.strip()
        chars += sum(1 for ch in txt if ch not in LEAD_GLUE_PUNCT)
        if chars > 2:
            return False
        if punct_class(txt) == "hard":
            return (speech[pos].end - speech[index].start) <= max_sec
    return False


def build_boundary_ledger(
    speech: list[Token],
    spans: list[Span],
    cfg: SegConfig,
) -> list[dict[str, Any]]:
    cut_positions = {span.i0 for span in spans if span.i0 > 0}
    boundaries: list[dict[str, Any]] = []
    for index in range(1, len(speech)):
        gap = max(0.0, speech[index].start - speech[index - 1].end)
        selected = index in cut_positions
        if not selected and gap < 0.35:
            continue
        score = boundary_score(speech, index, cfg)
        if score == NEG_INF:
            score_value: float | None = None
            reason = "forbidden"
        elif selected:
            score_value = round(score, 3)
            reason = "selected"
        else:
            score_value = round(score, 3)
            reason = "dp_merged"
        boundaries.append(
            {
                "left_token": speech[index - 1].text,
                "right_token": speech[index].text,
                "time_boundary": round(speech[index].start, 3),
                "gap_sec": round(gap, 3),
                "punct_class": punct_class(speech[index - 1].text),
                "boundary_score": score_value,
                "decision": "cut" if selected else "merged",
                "reason": reason,
            }
        )
    return boundaries


def build_segment_records(
    spans: list[Span],
    speech: list[Token],
    all_tokens: list[Token],
) -> list[dict[str, Any]]:
    records: list[dict[str, Any]] = []
    for index, span in enumerate(spans):
        raw_start = speech[span.i0].i
        raw_end = speech[span.i1 - 1].i
        text = "".join(
            token.text
            for token in all_tokens
            if raw_start <= token.i <= raw_end and token.type != "audio_event"
        ).strip()
        start = speech[span.i0].start
        end = speech[span.i1 - 1].end
        records.append(
            {
                "id": index + 1,
                "start": start,
                "end": end,
                "duration": end - start,
                "speech_start": round(start, 3),
                "speech_end": round(end, 3),
                "speech_duration": round(end - start, 3),
                "gap_after": 0.0,
                "zh": text,
                "audio_events": [],
                "word_range": [raw_start, raw_end],
                "word_count": span.i1 - span.i0,
                "char_count": len(normalize_for_compare(text)),
            }
        )
    return records


def assign_events(
    segments: list[dict[str, Any]],
    events: list[Token],
    audio_duration: float,
) -> tuple[list[dict[str, Any]], int]:
    if not events:
        return segments, 0

    assigned: list[list[Token]] = [[] for _ in segments]
    for event in events:
        best_index = 0
        best_key: tuple[float, float] | None = None
        middle = (event.start + event.end) / 2.0
        for index, segment in enumerate(segments):
            overlap = max(
                0.0,
                min(event.end, segment["end"]) - max(event.start, segment["start"]),
            )
            if segment["start"] - EPS <= middle <= segment["end"] + EPS:
                overlap = max(overlap, EPS)
            distance = max(
                0.0,
                segment["start"] - event.end,
                event.start - segment["end"],
            )
            key = (overlap, -distance)
            if best_key is None or key > best_key:
                best_key = key
                best_index = index
        assigned[best_index].append(event)

    original_starts = [segment["start"] for segment in segments]
    original_ends = [segment["end"] for segment in segments]
    for index, segment in enumerate(segments):
        segment_events = assigned[index]
        if not segment_events:
            continue
        desired_start = min([segment["start"]] + [event.start for event in segment_events])
        desired_end = max([segment["end"]] + [event.end for event in segment_events])
        lower = original_ends[index - 1] if index > 0 else 0.0
        upper = (
            original_starts[index + 1]
            if index + 1 < len(segments)
            else max(audio_duration, desired_end)
        )
        segment["start"] = min(original_starts[index], max(desired_start, lower))
        segment["end"] = max(original_ends[index], min(desired_end, upper))

    for index in range(len(segments) - 1):
        if segments[index]["end"] > segments[index + 1]["start"] + EPS:
            boundary = (segments[index]["end"] + segments[index + 1]["start"]) / 2.0
            segments[index]["end"] = boundary
            segments[index + 1]["start"] = boundary

    outside_count = 0
    for index, segment in enumerate(segments):
        serialized: list[dict[str, Any]] = []
        for event in assigned[index]:
            outside = not (
                segment["start"] - EPS <= event.start
                and event.end <= segment["end"] + EPS
            )
            if outside:
                outside_count += 1
            serialized.append(
                {
                    "i": event.i,
                    "text": event.text,
                    "label": event.label or event.text,
                    "start": event.start,
                    "end": event.end,
                    "outside_window": outside,
                }
            )
        serialized.sort(key=lambda item: (item["start"], item["end"], item["i"]))
        segment["audio_events"] = serialized
        segment["duration"] = segment["end"] - segment["start"]

    return segments, outside_count


def fill_gaps(segments: list[dict[str, Any]], audio_duration: float) -> None:
    for index, segment in enumerate(segments[:-1]):
        next_segment = segments[index + 1]
        segment["gap_after"] = max(0.0, next_segment["start"] - segment["end"])
        segment["speech_gap_after"] = max(
            0.0,
            float(next_segment.get("speech_start", next_segment["start"]))
            - float(segment.get("speech_end", segment["end"])),
        )
    if segments:
        last = segments[-1]
        last["gap_after"] = max(0.0, audio_duration - last["end"])
        last["speech_gap_after"] = max(
            0.0,
            audio_duration - float(last.get("speech_end", last["end"])),
        )


def _load_project_tokens(
    project_dir: Path, project: dict[str, Any]
) -> dict[str, Any] | None:
    stt_info = project.get("stt") or {}
    tokens_path_value = stt_info.get("tokens_path") or "stt/stt_tokens.json"
    tokens_path = abs_path(project_dir, tokens_path_value)
    if not tokens_path.is_file():
        return None
    return load_json(tokens_path)


def _segment_speech_span(
    segment: dict[str, Any], speech: list[Token]
) -> Span | None:
    word_range = segment.get("word_range")
    if not word_range or len(word_range) != 2 or not speech:
        return None
    raw_start, raw_end = int(word_range[0]), int(word_range[1])
    indices = [
        idx for idx, token in enumerate(speech) if raw_start <= token.i <= raw_end
    ]
    if not indices:
        return None
    return Span(indices[0], indices[-1] + 1)


def _annotate_segments_incremental(
    segments: list[dict[str, Any]],
    audio_path: Path,
    previous_cache: dict[tuple[float, float, float, str], dict[str, Any]],
) -> None:
    if not segments or not audio_path.is_file():
        return

    raw: list[tuple[dict[str, Any], dict[str, Any]]] = []
    missing_indices: list[int] = []
    for idx, segment in enumerate(segments):
        key = (
            round(float(segment["start"]), 3),
            round(float(segment["end"]), 3),
            round(float(segment.get("speech_duration") or segment["duration"]), 3),
            str(segment.get("zh", "")),
        )
        cached = previous_cache.get(key)
        if cached and all(
            field in cached
            for field in (
                "rms_db",
                "cps",
                "pitch_semitone_span",
                "pitch_valid_ratio",
                "pitch_median",
            )
        ):
            raw.append((segment, dict(cached)))
        else:
            raw.append((segment, {}))
            missing_indices.append(idx)

    if missing_indices:
        partial_ok = False
        total_frames = 0
        try:
            info = sf.info(str(audio_path))
            if info.frames > 0 and info.samplerate == SR:
                partial_ok = True
                total_frames = int(info.frames)
        except Exception:
            partial_ok = False

        if partial_ok:
            sr = SR
            audio_dur = total_frames / float(sr)
            for idx in missing_indices:
                segment = segments[idx]
                seg_start = max(0.0, float(segment["start"]))
                seg_end = min(audio_dur, float(segment["end"]))
                if seg_end <= seg_start:
                    seg_end = min(audio_dur, seg_start + 0.01)
                s0 = max(0, min(total_frames, int(round(seg_start * sr))))
                s1 = max(s0, min(total_frames, int(round(seg_end * sr))))
                if s1 > s0:
                    chunk, _ = sf.read(
                        str(audio_path),
                        start=s0,
                        stop=s1,
                        dtype="float32",
                        always_2d=False,
                    )
                    if chunk.ndim > 1:
                        chunk = chunk.mean(axis=1, dtype=np.float32)
                else:
                    chunk = np.zeros(1, dtype=np.float32)
                if chunk.size == 0:
                    chunk = np.zeros(1, dtype=np.float32)
                speech_dur = float(
                    segment.get("speech_duration") or segment.get("duration") or 0.0
                )
                acoustics = compute_acoustics(
                    chunk,
                    sr,
                    speech_duration=speech_dur,
                    spoken_chars=spoken_char_count(str(segment.get("zh", ""))),
                )
                raw[idx] = (segment, acoustics)
        else:
            y, sr = load_audio(audio_path)
            audio_dur = len(y) / sr
            for idx in missing_indices:
                segment = segments[idx]
                seg_start = max(0.0, float(segment["start"]))
                seg_end = min(audio_dur, float(segment["end"]))
                if seg_end <= seg_start:
                    seg_end = min(audio_dur, seg_start + 0.01)
                s0 = max(0, int(round(seg_start * sr)))
                s1 = min(len(y), int(round(seg_end * sr)))
                chunk = y[s0:s1]
                if chunk.size == 0:
                    chunk = np.zeros(1, dtype=np.float32)
                speech_dur = float(
                    segment.get("speech_duration") or segment.get("duration") or 0.0
                )
                acoustics = compute_acoustics(
                    chunk,
                    sr,
                    speech_duration=speech_dur,
                    spoken_chars=spoken_char_count(str(segment.get("zh", ""))),
                )
                raw[idx] = (segment, acoustics)

    median_rms = (
        float(np.median([float(item[1]["rms_db"]) for item in raw])) if raw else -90.0
    )
    for segment, acoustics in raw:
        rel_db = round(float(acoustics["rms_db"]) - median_rms, 2)
        acoustics["rel_db"] = rel_db
        acoustics["hint"] = build_hint(
            rel_db,
            float(acoustics["cps"]),
            float(acoustics["pitch_semitone_span"]),
            float(acoustics["pitch_valid_ratio"]),
        )
        segment["acoustics"] = acoustics


def get_segments_with_tokens(project_dir: Path) -> dict[str, Any]:
    """返回 segments.json 视图，并在存在 stt_tokens.json 时附带每句的逐词 token 边界。"""
    project_dir = project_dir.resolve()
    segments_path = project_dir / "segments.json"
    if not segments_path.is_file():
        raise SegmentEditError("找不到 segments.json，请先完成语音转写与分句")

    project = ensure_project(project_dir)
    segments_doc = load_json(segments_path)
    segments = list(segments_doc.get("segments") or [])
    tokens_doc = _load_project_tokens(project_dir, project)
    speech: list[Token] = []
    if tokens_doc:
        _, speech, _, _ = _parse_tokens_doc(tokens_doc)

    enriched: list[dict[str, Any]] = []
    for seg in segments:
        item = dict(seg)
        span = _segment_speech_span(seg, speech) if speech else None
        tok_list: list[dict[str, Any]] = []
        if span is not None:
            for s_idx in range(span.i0, span.i1):
                tok = speech[s_idx]
                gap_before = (
                    round(max(0.0, tok.start - speech[s_idx - 1].end), 3)
                    if s_idx > span.i0
                    else 0.0
                )
                tok_list.append(
                    {
                        "speech_idx": s_idx,
                        "i": tok.i,
                        "text": tok.text,
                        "start": round(tok.start, 3),
                        "end": round(tok.end, 3),
                        "gap_before": gap_before,
                    }
                )
        item["tokens"] = tok_list
        enriched.append(item)

    return {
        "audio_duration": float(segments_doc.get("audio_duration") or 0.0),
        "config": segments_doc.get("config") or dict(DEFAULT_SEGMENT),
        "stats": segments_doc.get("stats") or {},
        "has_tokens": bool(speech),
        "segments": enriched,
    }


def edit_project_segments(
    project_dir: Path,
    *,
    op: str,
    seg_id: int,
    split_speech_idx: int | None = None,
    split_char_idx: int | None = None,
    zh: str | None = None,
    start: float | None = None,
    end: float | None = None,
) -> dict[str, Any]:
    """对 segments.json 执行确定性人工分句调整（拆句 / 合并 / 词界微挪 / 文案与时间修改 / 删除）。"""
    project_dir = project_dir.resolve()
    segments_path = project_dir / "segments.json"
    if not segments_path.is_file():
        raise SegmentEditError("找不到 segments.json，无法编辑分句")

    project = ensure_project(project_dir)
    segments_doc = load_json(segments_path)
    segments: list[dict[str, Any]] = [
        dict(seg) for seg in (segments_doc.get("segments") or [])
    ]
    if not segments:
        raise SegmentEditError("segments.json 中没有可编辑的分句")

    idx = next(
        (i for i, seg in enumerate(segments) if int(seg.get("id", -1)) == int(seg_id)),
        None,
    )
    if idx is None:
        raise SegmentEditError(f"找不到分句 #{seg_id}")

    prev_cache: dict[tuple[float, float, float, str], dict[str, Any]] = {}
    for seg in segments:
        if isinstance(seg.get("acoustics"), dict):
            key = (
                round(float(seg["start"]), 3),
                round(float(seg["end"]), 3),
                round(float(seg.get("speech_duration") or seg["duration"]), 3),
                str(seg.get("zh", "")),
            )
            prev_cache[key] = dict(seg["acoustics"])

    tokens_doc = _load_project_tokens(project_dir, project)
    all_tokens: list[Token] = []
    speech: list[Token] = []
    events: list[Token] = []
    raw_overlaps = 0
    if tokens_doc:
        all_tokens, speech, events, raw_overlaps = _parse_tokens_doc(tokens_doc)

    audio_duration = float(
        segments_doc.get("audio_duration")
        or (tokens_doc or {}).get("audio_duration")
        or project.get("media", {}).get("track1_zh", {}).get("duration")
        or max((float(seg["end"]) for seg in segments), default=0.0)
    )
    cfg_raw = dict(DEFAULT_SEGMENT)
    cfg_raw.update(segments_doc.get("config") or {})
    cfg = SegConfig(
        silence=float(cfg_raw.get("silence", DEFAULT_SEGMENT["silence"])),
        soft_silence=float(
            cfg_raw.get("soft_silence", DEFAULT_SEGMENT["soft_silence"])
        ),
        min_duration=float(
            cfg_raw.get("min_duration", DEFAULT_SEGMENT["min_duration"])
        ),
        max_duration=float(
            cfg_raw.get("max_duration", DEFAULT_SEGMENT["max_duration"])
        ),
        target_duration=float(
            cfg_raw.get("target_duration", DEFAULT_SEGMENT["target_duration"])
        ),
    )

    if op == "split":
        cur = segments[idx]
        span = _segment_speech_span(cur, speech) if speech else None
        if span is not None and split_speech_idx is not None:
            if not (span.i0 < split_speech_idx < span.i1):
                raise SegmentEditError(
                    f"拆分词索引 {split_speech_idx} 超出分句 #{seg_id} 有效范围 ({span.i0 + 1}..{span.i1 - 1})"
                )
            left_rec, right_rec = build_segment_records(
                [Span(span.i0, split_speech_idx), Span(split_speech_idx, span.i1)],
                speech,
                all_tokens,
            )
            segments[idx : idx + 1] = [left_rec, right_rec]
        else:
            text_val = str(cur.get("zh", ""))
            if split_char_idx is None or not (0 < split_char_idx < len(text_val)):
                raise SegmentEditError("请指定有效的拆分位置（词界或字符位置）")
            left_zh = text_val[:split_char_idx].strip()
            right_zh = text_val[split_char_idx:].strip()
            if not left_zh or not right_zh:
                raise SegmentEditError("拆分后前后两句均不能为空")
            s0 = float(cur["start"])
            e1 = float(cur["end"])
            ratio = split_char_idx / max(len(text_val), 1)
            mid = round(s0 + (e1 - s0) * ratio, 3)
            if mid <= s0 + 0.02 or mid >= e1 - 0.02:
                mid = round((s0 + e1) / 2.0, 3)
            left_rec = {
                "id": 0,
                "start": s0,
                "end": mid,
                "duration": mid - s0,
                "speech_start": round(s0, 3),
                "speech_end": round(mid, 3),
                "speech_duration": round(mid - s0, 3),
                "gap_after": 0.0,
                "zh": left_zh,
                "audio_events": [],
                "word_range": cur.get("word_range") or [0, 0],
                "word_count": max(1, int(cur.get("word_count", 2)) // 2),
                "char_count": len(normalize_for_compare(left_zh)),
                "manual_edited": True,
                "manual_time_pinned": True,
            }
            right_rec = {
                "id": 0,
                "start": mid,
                "end": e1,
                "duration": e1 - mid,
                "speech_start": round(mid, 3),
                "speech_end": round(e1, 3),
                "speech_duration": round(e1 - mid, 3),
                "gap_after": 0.0,
                "zh": right_zh,
                "audio_events": [],
                "word_range": cur.get("word_range") or [0, 0],
                "word_count": max(1, int(cur.get("word_count", 2)) - left_rec["word_count"]),
                "char_count": len(normalize_for_compare(right_zh)),
                "manual_edited": True,
                "manual_time_pinned": True,
            }
            segments[idx : idx + 1] = [left_rec, right_rec]

    elif op == "merge_next":
        if idx + 1 >= len(segments):
            raise SegmentEditError("最后一句没有下一句可合并")
        a = segments[idx]
        b = segments[idx + 1]
        span_a = _segment_speech_span(a, speech) if speech else None
        span_b = _segment_speech_span(b, speech) if speech else None
        if (
            span_a is not None
            and span_b is not None
            and span_a.i1 == span_b.i0
            and not a.get("manual_edited")
            and not b.get("manual_edited")
        ):
            merged = build_segment_records(
                [Span(span_a.i0, span_b.i1)], speech, all_tokens
            )[0]
        else:
            merged_zh = f"{str(a.get('zh', '')).rstrip()}{str(b.get('zh', '')).lstrip()}"
            m_start = min(float(a["start"]), float(b["start"]))
            m_end = max(float(a["end"]), float(b["end"]))
            m_sp_start = min(
                float(a.get("speech_start", m_start)),
                float(b.get("speech_start", m_start)),
            )
            m_sp_end = max(
                float(a.get("speech_end", m_end)),
                float(b.get("speech_end", m_end)),
            )
            wr_a = a.get("word_range")
            wr_b = b.get("word_range")
            word_range = (
                [min(int(wr_a[0]), int(wr_b[0])), max(int(wr_a[1]), int(wr_b[1]))]
                if wr_a and wr_b
                else (wr_a or wr_b or [0, 0])
            )
            merged = {
                "id": 0,
                "start": m_start,
                "end": m_end,
                "duration": m_end - m_start,
                "speech_start": round(m_sp_start, 3),
                "speech_end": round(m_sp_end, 3),
                "speech_duration": round(m_sp_end - m_sp_start, 3),
                "gap_after": 0.0,
                "zh": merged_zh,
                "audio_events": [],
                "word_range": word_range,
                "word_count": int(a.get("word_count", 0)) + int(b.get("word_count", 0)),
                "char_count": len(normalize_for_compare(merged_zh)),
                "manual_edited": bool(a.get("manual_edited") or b.get("manual_edited")),
                "manual_time_pinned": bool(
                    a.get("manual_time_pinned") or b.get("manual_time_pinned")
                ),
            }
        segments[idx : idx + 2] = [merged]

    elif op == "shift_first_to_prev":
        if idx <= 0:
            raise SegmentEditError("第一句没有上一句可移入")
        if not speech:
            raise SegmentEditError("当前工程缺少词级时间戳，无法按词微调边界")
        span_prev = _segment_speech_span(segments[idx - 1], speech)
        span_cur = _segment_speech_span(segments[idx], speech)
        if span_prev is None or span_cur is None or span_prev.i1 != span_cur.i0:
            raise SegmentEditError("相邻分句词范围不连续，请改用合并或直接修改起止时间")
        if span_cur.i1 - span_cur.i0 <= 1:
            merged = build_segment_records(
                [Span(span_prev.i0, span_cur.i1)], speech, all_tokens
            )[0]
            segments[idx - 1 : idx + 1] = [merged]
        else:
            prev_rec, cur_rec = build_segment_records(
                [Span(span_prev.i0, span_prev.i1 + 1), Span(span_cur.i0 + 1, span_cur.i1)],
                speech,
                all_tokens,
            )
            segments[idx - 1 : idx + 1] = [prev_rec, cur_rec]

    elif op == "shift_last_to_next":
        if idx + 1 >= len(segments):
            raise SegmentEditError("最后一句没有下一句可移入")
        if not speech:
            raise SegmentEditError("当前工程缺少词级时间戳，无法按词微调边界")
        span_cur = _segment_speech_span(segments[idx], speech)
        span_next = _segment_speech_span(segments[idx + 1], speech)
        if span_cur is None or span_next is None or span_cur.i1 != span_next.i0:
            raise SegmentEditError("相邻分句词范围不连续，请改用合并或直接修改起止时间")
        if span_cur.i1 - span_cur.i0 <= 1:
            merged = build_segment_records(
                [Span(span_cur.i0, span_next.i1)], speech, all_tokens
            )[0]
            segments[idx : idx + 2] = [merged]
        else:
            cur_rec, next_rec = build_segment_records(
                [Span(span_cur.i0, span_cur.i1 - 1), Span(span_next.i0 - 1, span_next.i1)],
                speech,
                all_tokens,
            )
            segments[idx : idx + 2] = [cur_rec, next_rec]

    elif op == "update":
        cur = dict(segments[idx])
        new_start = float(cur["start"]) if start is None else round(float(start), 3)
        new_end = float(cur["end"]) if end is None else round(float(end), 3)
        if new_start < 0:
            raise SegmentEditError("起始时间不能小于 0")
        if audio_duration > 0 and new_end > audio_duration + 0.05:
            new_end = round(audio_duration, 3)
        if new_end - new_start < 0.05:
            raise SegmentEditError("单句时长不能短于 0.05 秒")
        if idx > 0 and new_start < float(segments[idx - 1]["end"]) - EPS:
            raise SegmentEditError(
                f"起始时间 {new_start:.3f}s 与上一句结尾 {float(segments[idx - 1]['end']):.3f}s 重叠"
            )
        if idx + 1 < len(segments) and new_end > float(segments[idx + 1]["start"]) + EPS:
            raise SegmentEditError(
                f"结束时间 {new_end:.3f}s 与下一句起点 {float(segments[idx + 1]['start']):.3f}s 重叠"
            )

        time_changed = (
            abs(new_start - float(cur["start"])) > EPS
            or abs(new_end - float(cur["end"])) > EPS
        )
        if time_changed:
            cur["start"] = new_start
            cur["end"] = new_end
            cur["duration"] = round(new_end - new_start, 3)
            cur["speech_start"] = new_start
            cur["speech_end"] = new_end
            cur["speech_duration"] = round(new_end - new_start, 3)
            cur["manual_time_pinned"] = True

        if zh is not None:
            cleaned_zh = zh.strip()
            if not cleaned_zh:
                raise SegmentEditError("分句文本不能为空")
            cur["zh"] = cleaned_zh
            cur["char_count"] = len(normalize_for_compare(cleaned_zh))

        cur["manual_edited"] = True
        segments[idx] = cur

    elif op == "delete":
        if len(segments) <= 1:
            raise SegmentEditError("至少需要保留 1 句分句，不能删除最后一句")
        segments.pop(idx)

    else:
        raise SegmentEditError(f"不支持的分句编辑操作: {op}")

    # 统一重编号并重算音频事件、停顿与声学特征
    for new_idx, seg in enumerate(segments, start=1):
        seg["id"] = new_idx
        if not seg.get("manual_time_pinned"):
            sp_s = float(seg.get("speech_start", seg["start"]))
            sp_e = float(seg.get("speech_end", seg["end"]))
            seg["start"] = sp_s
            seg["end"] = sp_e
            seg["duration"] = round(sp_e - sp_s, 3)

    events_outside = 0
    if events:
        pinned_windows = {
            int(seg["id"]): (float(seg["start"]), float(seg["end"]))
            for seg in segments
            if seg.get("manual_time_pinned")
        }
        segments, events_outside = assign_events(segments, events, audio_duration)
        for seg in segments:
            if int(seg["id"]) in pinned_windows:
                p_start, p_end = pinned_windows[int(seg["id"])]
                seg["start"] = p_start
                seg["end"] = p_end
                seg["duration"] = round(p_end - p_start, 3)
    else:
        for seg in segments:
            seg["duration"] = round(float(seg["end"]) - float(seg["start"]), 3)

    fill_gaps(segments, audio_duration)

    media = project.get("media", {}).get("track1_zh") or {}
    if media:
        audio_path = abs_path(project_dir, media["path"])
        if audio_path.is_file():
            try:
                _annotate_segments_incremental(segments, audio_path, prev_cache)
            except Exception as exc:
                print(f"[segment:edit] 警告: 增量声学重算失败: {exc}")

    stats = _compute_segment_stats(
        segments,
        cfg,
        event_count=len(events),
        events_outside=events_outside,
        raw_token_overlaps=raw_overlaps,
        speech_token_count=len(speech),
    )

    result = {
        "created_at": now_iso(),
        "audio_duration": audio_duration,
        "config": {
            "silence": cfg.silence,
            "soft_silence": cfg.soft_silence,
            "min_duration": cfg.min_duration,
            "max_duration": cfg.max_duration,
            "target_duration": cfg.target_duration,
        },
        "manual_edited": True,
        "stats": stats,
        "segments": segments,
    }

    atomic_write_json(segments_path, result)

    if speech:
        valid_spans = [
            sp for sp in (_segment_speech_span(seg, speech) for seg in segments) if sp is not None
        ]
        boundary_ledger = build_boundary_ledger(speech, valid_spans, cfg)
        ledger_path = project_dir / "reports" / "segment_ledger.json"
        atomic_write_json(
            ledger_path,
            {
                "created_at": now_iso(),
                "audio_duration": round(float(audio_duration), 3),
                "segment_count": len(segments),
                "manual_edited": True,
                "boundaries": boundary_ledger,
            },
        )

    project["status"] = "segmented"
    project["segments"] = {
        "path": rel_path(project_dir, segments_path),
        "ledger_path": "reports/segment_ledger.json",
        "count": stats["count"],
        "in_range_pct": stats["in_range_pct"],
        "min_duration": stats["min_duration"],
        "max_duration": stats["max_duration"],
        "mean_duration": stats["mean_duration"],
        "event_count": stats["event_count"],
        "manual_edited": True,
        "created_at": now_iso(),
    }
    save_project(project_dir, project)
    return result
