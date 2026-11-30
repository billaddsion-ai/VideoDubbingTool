from __future__ import annotations

from collections import Counter
from pathlib import Path

from .config import DEFAULT_SEGMENT
from .media import format_size
from .project import abs_path, atomic_write_text, ensure_project, load_json
from .text import normalize_for_compare

EPS = 1e-3


def report_project(project_dir: Path, *, write: bool = True) -> tuple[str, bool]:
    project_dir = project_dir.resolve()
    project = ensure_project(project_dir)
    lines: list[str] = []
    ok = True

    lines.append("=== 1. 拆轨产物 ===")
    media = project.get("media") or {}
    if not media:
        lines.append("FAIL: project.json 中没有 media 信息")
        ok = False
    for key in ("video_only", "track1_zh", "track2_3_sfx"):
        info = media.get(key)
        if not info:
            lines.append(f"FAIL: 缺少 {key}")
            ok = False
            continue
        path = abs_path(project_dir, info["path"])
        exists = path.is_file()
        probe = info.get("probe") or {}
        streams = probe.get("streams") or []
        video_count = sum(1 for s in streams if s.get("codec_type") == "video")
        audio_count = sum(1 for s in streams if s.get("codec_type") == "audio")
        stream = next(
            (s for s in streams if s.get("codec_type") in ("video", "audio")), {}
        )
        detail = f"{stream.get('codec_name')}"
        if stream.get("codec_type") == "video":
            detail += f" {stream.get('width')}x{stream.get('height')}"
        else:
            detail += f" {stream.get('sample_rate')}Hz {stream.get('channels')}ch"
        lines.append(
            f"{path.name}: {info.get('duration', 0):.3f}s | "
            f"{video_count} video / {audio_count} audio | {detail} | "
            f"{format_size(info.get('size'))} | "
            f"exists={'OK' if exists else 'FAIL'} | "
            f"decode={'OK' if info.get('decode_ok') else 'FAIL'}"
        )
        if not exists or not info.get("decode_ok"):
            ok = False

    stt_info = project.get("stt") or {}
    tokens_path_value = stt_info.get("tokens_path")
    segments_path = project_dir / "segments.json"
    if not tokens_path_value or not abs_path(project_dir, tokens_path_value).is_file():
        lines.append("FAIL: 缺少 stt/stt_tokens.json")
        ok = False
        tokens_doc = None
    else:
        tokens_doc = load_json(abs_path(project_dir, tokens_path_value))
    if not segments_path.is_file():
        lines.append("FAIL: 缺少 segments.json")
        ok = False
        segments_doc = None
    else:
        segments_doc = load_json(segments_path)

    if tokens_doc is None or segments_doc is None:
        return "\n".join(lines), False

    tokens = tokens_doc.get("tokens") or []
    segments = segments_doc.get("segments") or []
    token_by_i = {int(token["i"]): token for token in tokens}
    speech = [token for token in tokens if token.get("type") == "word"]
    events = [token for token in tokens if token.get("type") == "audio_event"]
    speech_ids = {int(token["i"]) for token in speech}
    event_ids = {int(token["i"]) for token in events}

    word_counts: Counter[int] = Counter()
    text_mismatches: list[int] = []
    for segment in segments:
        raw_start, raw_end = segment["word_range"]
        for index in range(int(raw_start), int(raw_end) + 1):
            token = token_by_i.get(index)
            if token and token.get("type") == "word":
                word_counts[index] += 1
        expected = "".join(
            token_by_i[index]["text"]
            for index in range(int(raw_start), int(raw_end) + 1)
            if index in token_by_i and token_by_i[index].get("type") != "audio_event"
        ).strip()
        if normalize_for_compare(expected) != normalize_for_compare(segment.get("zh", "")):
            text_mismatches.append(int(segment["id"]))

    covered_word_set = set(word_counts)
    missing_words = sorted(speech_ids - covered_word_set)
    duplicate_words = sorted(idx for idx, count in word_counts.items() if count > 1)

    event_counts = Counter(
        int(event["i"]) for segment in segments for event in segment.get("audio_events", [])
    )
    covered_event_set = set(event_counts)
    missing_events = sorted(event_ids - covered_event_set)
    duplicate_events = sorted(idx for idx, count in event_counts.items() if count > 1)

    raw_text = "".join(
        token["text"] for token in tokens if token.get("type") != "audio_event"
    )
    segment_text = "".join(segment.get("zh", "") for segment in segments)
    text_ok = normalize_for_compare(raw_text) == normalize_for_compare(segment_text)

    segment_overlaps = sum(
        1
        for previous, current in zip(segments, segments[1:])
        if current["start"] < previous["end"] - EPS
    )
    order_ok = segment_overlaps == 0

    token_regressions = 0
    token_overlaps = 0
    for previous, current in zip(speech, speech[1:]):
        if current["start"] < previous["start"] - EPS:
            token_regressions += 1
        if current["start"] < previous["end"] - EPS:
            token_overlaps += 1

    timing_errors: list[str] = []
    for index, segment in enumerate(segments):
        if abs(segment["duration"] - (segment["end"] - segment["start"])) > 0.002:
            timing_errors.append(f"#{segment['id']} duration")
        if index + 1 < len(segments):
            expected_gap = segments[index + 1]["start"] - segment["end"]
        else:
            expected_gap = segments_doc.get("audio_duration", 0) - segment["end"]
        if abs(segment["gap_after"] - max(0.0, expected_gap)) > 0.002:
            timing_errors.append(f"#{segment['id']} gap_after")

    outside_events = sum(
        1
        for segment in segments
        for event in segment.get("audio_events", [])
        if event.get("outside_window")
    )

    lines.append("")
    lines.append("=== 2. 覆盖率校验 ===")
    lines.append(
        f"word tokens: {len(covered_word_set)}/{len(speech_ids)} | "
        f"missing={len(missing_words)} | duplicate={len(duplicate_words)}"
    )
    lines.append(
        f"audio events: {len(covered_event_set)}/{len(event_ids)} | "
        f"missing={len(missing_events)} | duplicate={len(duplicate_events)}"
    )
    lines.append(
        f"text: {'PASS' if text_ok and not text_mismatches else 'FAIL'} | "
        f"segment mismatches={len(text_mismatches)}"
    )
    lines.append(
        f"segment order: {'PASS' if order_ok else 'FAIL'} | overlaps={segment_overlaps}"
    )
    lines.append(
        f"token timing: {'PASS' if token_regressions == 0 and token_overlaps == 0 else 'WARN'} | "
        f"start regressions={token_regressions} | overlaps={token_overlaps}"
    )
    lines.append(
        f"duration/gap: {'PASS' if not timing_errors else 'FAIL'} | "
        f"errors={len(timing_errors)}"
    )
    lines.append(f"events outside window: {outside_events}")
    if missing_words or duplicate_words or missing_events or duplicate_events:
        ok = False
    if not text_ok or text_mismatches or not order_ok or timing_errors:
        ok = False

    stats = segments_doc.get("stats") or {}
    seg_cfg = segments_doc.get("config") or DEFAULT_SEGMENT
    lo = f"{float(seg_cfg.get('min_duration', DEFAULT_SEGMENT['min_duration'])):g}"
    hi = f"{float(seg_cfg.get('max_duration', DEFAULT_SEGMENT['max_duration'])):g}"
    lines.append("")
    lines.append("=== 3. 分句时长 ===")
    lines.append(
        f"{stats.get('count', len(segments))} 句 | "
        f"{lo}-{hi}s {stats.get('in_range', 0)} "
        f"({stats.get('in_range_pct', 0) * 100:.1f}%) | "
        f"<{lo}s {stats.get('under_min', 0)} | >{hi}s {stats.get('over_max', 0)} | "
        f"最短 {stats.get('min_duration', 0):.2f}s | "
        f"最长 {stats.get('max_duration', 0):.2f}s | "
        f"平均 {stats.get('mean_duration', 0):.2f}s"
    )
    lines.append(
        f"lead_in={stats.get('lead_in', 0):.2f}s | "
        f"tail_gap={stats.get('tail_gap', 0):.2f}s | "
        f"mean_gap={stats.get('gap_mean', 0):.2f}s"
    )

    lines.append("")
    lines.append("=== 4. 完整分句 ===")
    for segment in segments:
        events_text = (
            ", ".join(
                event.get("label") or event.get("text", "")
                for event in segment.get("audio_events", [])
            )
            or "-"
        )
        lines.append(
            f"[#{segment['id']}] "
            f"{segment['start']:.3f}-{segment['end']:.3f} "
            f"({segment['duration']:.2f}s / gap {segment['gap_after']:.2f}s) | "
            f"events: {events_text} | {segment.get('zh', '')}"
        )

    report = "\n".join(lines)
    if write:
        report_path = project_dir / "reports" / "segments_report.txt"
        atomic_write_text(report_path, report + "\n")
    return report, ok
