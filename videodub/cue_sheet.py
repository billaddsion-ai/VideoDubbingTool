from __future__ import annotations

import re
from pathlib import Path
from typing import Any

from .config import DEFAULT_TTS
from .project import (
    atomic_write_json,
    ensure_project,
    load_json,
    now_iso,
)

_HEADER_RE = re.compile(
    r"^###\s+Line\s+\d+（id:\s*([^/\s）]+)\s*/\s*stability:\s*([^）]+)）",
    re.MULTILINE,
)
_ACOUSTIC_KEYS = ("rms_db", "rel_db", "cps", "hint")


class CueSheetError(RuntimeError):
    pass


def parse_report_md(md_path: Path) -> list[dict[str, Any]]:
    text = md_path.read_text(encoding="utf-8")
    matches = list(_HEADER_RE.finditer(text))
    if not matches:
        raise CueSheetError(f"无法从 Markdown 解析台词区块: {md_path}")
    items: list[dict[str, Any]] = []
    for idx, match in enumerate(matches):
        seg_id = match.group(1).strip()
        try:
            stability: float | None = float(match.group(2).strip())
        except ValueError:
            stability = None
        start_pos = match.end()
        end_pos = matches[idx + 1].start() if idx + 1 < len(matches) else len(text)
        block = text[start_pos:end_pos]
        en_match = re.search(r"^-\s*英文：(.+)$", block, re.MULTILINE)
        note_match = re.search(r"^-\s*表演备注：(.+)$", block, re.MULTILINE)
        if not en_match:
            raise CueSheetError(f"Markdown id={seg_id} 缺少 '- 英文：' 行")
        items.append(
            {
                "id": seg_id,
                "delivery_note": note_match.group(1).strip() if note_match else "",
                "en": en_match.group(1).strip(),
                "stability": stability,
            }
        )
    return items


def _load_script_items(
    project_dir: Path,
    *,
    run_name: str | None,
    from_md: Path | None,
) -> tuple[str, str, list[dict[str, Any]]]:
    if from_md is not None:
        md_file = from_md.resolve()
        if not md_file.is_file():
            raise CueSheetError(f"找不到 Markdown 台词文件: {md_file}")
        return "from_md", md_file.stem, parse_report_md(md_file)

    if run_name:
        run_output = project_dir / "director" / "runs" / run_name / "output.json"
        if not run_output.is_file():
            raise CueSheetError(f"找不到导演运行产物: {run_output}")
        data = load_json(run_output)
        if not isinstance(data, list):
            raise CueSheetError(f"{run_output} 不是 JSON 数组")
        return "run", run_name, data

    active_md = project_dir / "director" / "script.md"
    active_json = project_dir / "director" / "script.json"
    if active_md.is_file():
        return "script", "script", parse_report_md(active_md)
    if active_json.is_file():
        data = load_json(active_json)
        if isinstance(data, list) and data:
            return "script", "script", data

    raise CueSheetError("请通过 director/script.md、--run 或 --from-md 指定英文台本")


def _normalize_script_item(item: dict[str, Any]) -> dict[str, Any]:
    stability_raw = item.get("stability")
    try:
        stability = round(float(stability_raw), 2) if stability_raw is not None else None
    except (TypeError, ValueError):
        stability = None
    return {
        "id": str(item.get("id", "")).strip(),
        "delivery_note": str(
            item.get("delivery_note") or item.get("note") or ""
        ).strip(),
        "en": str(item.get("en", "")).strip(),
        "stability": stability,
    }


def compile_cue_sheet(
    project_dir: Path,
    *,
    run_name: str | None = None,
    from_md: Path | None = None,
) -> dict[str, Any]:
    project_dir = project_dir.resolve()
    project = ensure_project(project_dir)
    segments_path = project_dir / "segments.json"
    if not segments_path.is_file():
        raise CueSheetError("找不到 segments.json，请先运行 segment")
    segments_doc = load_json(segments_path)
    segments = segments_doc.get("segments") or []
    if not segments:
        raise CueSheetError("segments.json 里没有分句")

    script_source, script_label, raw_items = _load_script_items(
        project_dir, run_name=run_name, from_md=from_md
    )
    items = [_normalize_script_item(item) for item in raw_items]
    expected_ids = [str(segment["id"]) for segment in segments]
    actual_ids = [item["id"] for item in items]

    duplicates = sorted({seg_id for seg_id in actual_ids if actual_ids.count(seg_id) > 1})
    missing = [seg_id for seg_id in expected_ids if seg_id not in set(actual_ids)]
    extra = [seg_id for seg_id in actual_ids if seg_id not in set(expected_ids)]
    if duplicates or missing or extra:
        raise CueSheetError(
            "台本 id 与 segments 不完整对齐："
            f"缺失={missing[:10]}，多余={extra[:10]}，重复={duplicates[:10]}"
        )
    empty_ids = [item["id"] for item in items if not item["en"]]
    if empty_ids:
        raise CueSheetError(f"以下分段的英文台词为空: {empty_ids[:10]}")

    by_id = {item["id"]: item for item in items}
    speech_bounds: list[tuple[float, float]] = []
    for seg in segments:
        s_val = round(float(seg["start"]), 3)
        e_val = round(float(seg["end"]), 3)
        sp_s = round(float(seg.get("speech_start") or s_val), 3)
        sp_e = round(float(seg.get("speech_end") or e_val), 3)
        speech_bounds.append((sp_s, sp_e))

    audio_dur_val = float(segments_doc.get("audio_duration", 0.0))
    cues: list[dict[str, Any]] = []
    for idx, segment in enumerate(segments):
        seg_id = str(segment["id"])
        item = by_id[seg_id]
        start = round(float(segment["start"]), 3)
        end = round(float(segment["end"]), 3)
        speech_start, speech_end = speech_bounds[idx]
        computed_speech_gap = (
            max(0.0, speech_bounds[idx + 1][0] - speech_end)
            if idx + 1 < len(speech_bounds)
            else max(0.0, audio_dur_val - speech_end)
        )
        acoustics = segment.get("acoustics") or {}
        speech_duration = float(
            segment.get("speech_duration")
            or acoustics.get("speech_duration")
            or (speech_end - speech_start)
        )
        compact_acoustics = {
            key: acoustics[key]
            for key in _ACOUSTIC_KEYS
            if acoustics.get(key) is not None
        }
        stability = item["stability"]
        cues.append(
            {
                "id": seg_id,
                "start": start,
                "end": end,
                "duration": round(end - start, 3),
                "speech_start": speech_start,
                "speech_end": speech_end,
                "speech_duration": round(speech_duration, 3),
                "gap_after": round(float(segment.get("gap_after", 0.0)), 3),
                "speech_gap_after": round(
                    float(segment.get("speech_gap_after", computed_speech_gap)),
                    3,
                ),
                "zh": str(segment.get("zh", "")),
                "acoustics": compact_acoustics,
                "delivery_note": item["delivery_note"],
                "en": item["en"],
                "stability": (
                    stability
                    if stability is not None
                    else float(DEFAULT_TTS["stability"])
                ),
            }
        )

    cue_sheet = {
        "created_at": now_iso(),
        "project_id": str(project.get("project_id") or project_dir.name),
        "script_source": script_source,
        "script_label": script_label,
        "audio_duration": round(float(segments_doc.get("audio_duration", 0.0)), 3),
        "cues": cues,
    }
    cue_path = project_dir / "director" / "cue_sheet.json"
    atomic_write_json(cue_path, cue_sheet)
    return cue_sheet


def load_cue_sheet(project_dir: Path) -> dict[str, Any]:
    cue_path = project_dir.resolve() / "director" / "cue_sheet.json"
    if not cue_path.is_file():
        raise CueSheetError(f"找不到 cue_sheet.json: {cue_path}")
    data = load_json(cue_path)
    if not isinstance(data, dict) or not data.get("cues"):
        raise CueSheetError(f"cue_sheet.json 结构异常: {cue_path}")
    return data


def _source_is_newer(path: Path, cue_mtime: float) -> bool:
    return path.is_file() and path.stat().st_mtime > cue_mtime + 1e-6


def ensure_cue_sheet(
    project_dir: Path,
    *,
    run_name: str | None = None,
    from_md: Path | None = None,
) -> dict[str, Any]:
    """显式覆盖或 cue 缺失/过期时重编译，否则只读加载现有 cue。"""
    project_dir = project_dir.resolve()
    cue_path = project_dir / "director" / "cue_sheet.json"
    if run_name or from_md is not None or not cue_path.is_file():
        return compile_cue_sheet(
            project_dir, run_name=run_name, from_md=from_md
        )

    segments_path = project_dir / "segments.json"
    if not segments_path.is_file():
        # 没有 segments 就无法重编译；此时 cue 就是唯一真源。
        return load_cue_sheet(project_dir)

    cue_mtime = cue_path.stat().st_mtime
    sources = (
        segments_path,
        project_dir / "director" / "script.md",
        project_dir / "director" / "script.json",
    )
    if any(_source_is_newer(path, cue_mtime) for path in sources):
        return compile_cue_sheet(
            project_dir, run_name=run_name, from_md=from_md
        )
    return load_cue_sheet(project_dir)