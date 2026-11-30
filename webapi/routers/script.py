from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from fastapi import APIRouter, HTTPException

from videodub.cue_sheet import CueSheetError, compile_cue_sheet, parse_report_md
from videodub.director_examples import (
    DirectorExampleError,
    submit_project_as_example,
    upsert_example,
)
from videodub.director_schema import (
    DirectorLine,
    count_english_words,
    soft_warnings,
)
from videodub.project import atomic_write_text, load_json
from videodub.text import extract_emotion_tags

from ..schemas.api import SaveScriptRequest, ScriptLinePayload, SubmitExampleRequest
from ..services.protection import (
    PathValidationError,
    ProtectionError,
    ensure_writable_project,
    project_write_lock,
    resolve_project_dir,
    validate_identifier,
)

router = APIRouter(prefix="/api/projects/{project_id}/script", tags=["script"])


def _load_llm_input(project_dir: Path) -> dict[str, Any]:
    path = project_dir / "director" / "llm_input.json"
    if path.is_file():
        return load_json(path)
    seg_path = project_dir / "segments.json"
    if seg_path.is_file():
        seg_doc = load_json(seg_path)
        return {
            "project_id": project_dir.name,
            "audio_duration": seg_doc.get("audio_duration", 0.0),
            "segments": [
                {
                    "id": seg["id"],
                    "start": seg["start"],
                    "end": seg["end"],
                    "dur": round(float(seg["end"]) - float(seg["start"]), 3),
                    "gap_after": seg.get("gap_after", 0.0),
                    "max_words": max(2, round(float(seg.get("speech_duration", 2.0)) * 2.8)),
                    "zh": seg.get("zh", ""),
                    "events": [],
                    "acoustic_hint": (seg.get("acoustics") or {}).get("hint", ""),
                }
                for seg in (seg_doc.get("segments") or [])
            ],
        }
    return {"project_id": project_dir.name, "audio_duration": 0.0, "segments": []}


def _render_script_markdown(
    project_id: str,
    lines: list[ScriptLinePayload],
    llm_input: dict[str, Any],
) -> str:
    by_id = {str(s["id"]): s for s in (llm_input.get("segments") or [])}
    out = [f"# Director Script: {project_id}", "", "## 台词", ""]
    for idx, line in enumerate(lines, start=1):
        ref = by_id.get(str(line.id))
        stab = f"{line.stability:.2f}" if line.stability is not None else "0.42"
        out.append(f"### Line {idx}（id: {line.id} / stability: {stab}）")
        if ref:
            out.append(
                f"- 原声时段：{ref.get('start', '?')}s → {ref.get('end', '?')}s"
                f"（dur {ref.get('dur', '?')}s / gap {ref.get('gap_after', '?')}s）"
            )
            out.append(f"- 中文参考：{ref.get('zh', '')}")
        out.append(f"- 表演备注：{line.delivery_note.strip()}")
        out.append(f"- 英文：{line.en.strip()}")
        words = count_english_words(line.en)
        if ref:
            out.append(f"- 词数：{words} / max {ref.get('max_words', '?')}（{line.id}）")
        else:
            out.append(f"- 词数：{words}")
        out.append("")
    return "\n".join(out)


def _summarize_history_json(history_path: Path) -> list[dict[str, Any]]:
    """提取编剧 run 的历史消息摘要（供前端审校页展示）。"""
    if not history_path.is_file():
        return []
    try:
        raw = json.loads(history_path.read_text(encoding="utf-8"))
    except Exception:
        return []
    if not isinstance(raw, list):
        return []
    out: list[dict[str, Any]] = []
    for idx, msg in enumerate(raw):
        if not isinstance(msg, dict):
            continue
        kind = str(msg.get("kind") or "message")
        parts = msg.get("parts") or []
        text_bits: list[str] = []
        for p in parts:
            if not isinstance(p, dict):
                continue
            content = p.get("content")
            if isinstance(content, str) and content.strip():
                text_bits.append(content.strip()[:260])
            elif isinstance(content, list):
                text_bits.append(f"[多模态载荷: {len(content)} 项]")
            elif p.get("part_kind") == "tool-call":
                text_bits.append(f"[工具调用: {p.get('tool_name')}]")
        out.append(
            {
                "turn": idx + 1,
                "role": "assistant" if kind == "response" else "user",
                "summary": " | ".join(text_bits)[:400] or f"({kind})",
            }
        )
    return out


@router.get("")
def get_script(project_id: str, run_name: str | None = None) -> dict[str, Any]:
    try:
        project_dir = resolve_project_dir(project_id, must_exist=True)
    except FileNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except PathValidationError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    llm_input = _load_llm_input(project_dir)
    source = "empty"
    lines: list[dict[str, Any]] = []
    history_summary: list[dict[str, Any]] = []

    if run_name:
        safe_run = validate_identifier(run_name, "run_name")
        run_dir = project_dir / "director" / "runs" / safe_run
        output_json = run_dir / "output.json"
        if not output_json.is_file():
            raise HTTPException(status_code=404, detail=f"找不到 run 输出: {safe_run}")
        lines = load_json(output_json)
        source = f"run:{safe_run}"
        history_summary = _summarize_history_json(run_dir / "history.json")
    else:
        script_md = project_dir / "director" / "script.md"
        cue_path = project_dir / "director" / "cue_sheet.json"
        if script_md.is_file():
            try:
                lines = parse_report_md(script_md)
                source = "script.md"
            except CueSheetError:
                lines = []
        if not lines and cue_path.is_file():
            cue = load_json(cue_path)
            lines = [
                {
                    "id": str(c["id"]),
                    "delivery_note": c.get("delivery_note", ""),
                    "en": c.get("en", ""),
                    "stability": c.get("stability"),
                }
                for c in (cue.get("cues") or [])
            ]
            source = "cue_sheet.json"

    director_lines = [
        DirectorLine(
            id=str(item.get("id", "")),
            delivery_note=str(item.get("delivery_note") or item.get("note") or ""),
            en=str(item.get("en", "")),
            stability=item.get("stability"),
        )
        for item in lines
    ]
    warnings = soft_warnings(director_lines, llm_input) if director_lines else []

    cue_sheet_path = project_dir / "director" / "cue_sheet.json"
    cue_sheet = load_json(cue_sheet_path) if cue_sheet_path.is_file() else None

    return {
        "source": source,
        "llm_input": llm_input,
        "lines": [dl.model_dump() for dl in director_lines],
        "warnings": warnings,
        "cue_sheet_compiled": cue_sheet is not None,
        "cue_sheet_created_at": cue_sheet.get("created_at") if isinstance(cue_sheet, dict) else None,
        "agent_history": history_summary,
    }


@router.post("/save")
def save_and_compile_script(project_id: str, req: SaveScriptRequest) -> dict[str, Any]:
    try:
        project_dir = ensure_writable_project(project_id)
    except ProtectionError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    except PathValidationError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    if not project_dir.is_dir():
        raise HTTPException(status_code=404, detail=f"工程不存在: {project_id}")

    with project_write_lock(project_id):
        llm_input = _load_llm_input(project_dir)
        md_content = _render_script_markdown(project_id, req.lines, llm_input)
        script_md = project_dir / "director" / "script.md"
        atomic_write_text(script_md, md_content)

        cue_sheet = None
        if req.compile_cue:
            try:
                cue_sheet = compile_cue_sheet(project_dir)
            except CueSheetError as exc:
                raise HTTPException(status_code=400, detail=str(exc)) from exc

    dlines = [
        DirectorLine(
            id=line.id,
            delivery_note=line.delivery_note,
            en=line.en,
            stability=line.stability,
        )
        for line in req.lines
    ]
    return {
        "saved": True,
        "compiled": cue_sheet is not None,
        "cue_count": len(cue_sheet["cues"]) if cue_sheet else 0,
        "warnings": soft_warnings(dlines, llm_input),
    }


@router.post("/adopt-run/{run_name}")
def adopt_director_run(project_id: str, run_name: str) -> dict[str, Any]:
    try:
        project_dir = ensure_writable_project(project_id)
        safe_run = validate_identifier(run_name, "run_name")
    except ProtectionError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    except PathValidationError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    with project_write_lock(project_id):
        report_md = project_dir / "director" / "runs" / safe_run / "report.md"
        if not report_md.is_file():
            raise HTTPException(status_code=404, detail=f"找不到 run 报告: {safe_run}")
        script_md = project_dir / "director" / "script.md"
        atomic_write_text(script_md, report_md.read_text(encoding="utf-8"))
        try:
            cue = compile_cue_sheet(project_dir)
        except CueSheetError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
    return {"adopted": safe_run, "cue_count": len(cue["cues"])}


@router.post("/submit-example")
def submit_script_as_example(
    project_id: str,
    req: SubmitExampleRequest | None = None,
) -> dict[str, Any]:
    """按 project_id 将当前工程台本新建或更新到文案范例库（不修改工程目录，仅写入 prompts/director_examples/）。"""
    try:
        project_dir = resolve_project_dir(project_id, must_exist=True)
    except FileNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except PathValidationError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    payload = req or SubmitExampleRequest()
    try:
        if payload.lines is not None:
            llm_input = _load_llm_input(project_dir)
            zh_by_id = {
                str(seg["id"]): str(seg.get("zh") or "").strip()
                for seg in (llm_input.get("segments") or [])
            }
            cue_path = project_dir / "director" / "cue_sheet.json"
            if cue_path.is_file():
                cue_doc = load_json(cue_path)
                for cue in cue_doc.get("cues") or []:
                    cid = str(cue["id"])
                    if not zh_by_id.get(cid):
                        zh_by_id[cid] = str(cue.get("zh") or "").strip()
            raw_segments = [
                {
                    "id": str(line.id).strip(),
                    "zh": zh_by_id.get(str(line.id).strip(), ""),
                    "en": str(line.en).strip(),
                    "emotion_tags": extract_emotion_tags(line.en),
                    "delivery_note": str(line.delivery_note).strip(),
                    "stability": line.stability,
                }
                for line in payload.lines
                if str(line.en).strip()
            ]
            if not raw_segments:
                raise DirectorExampleError("当前台本没有非空英文台词，无法提交为范例")
            note = payload.source_note.strip() or f"来自工程 {project_dir.name} 的网页端提交台本"
            return upsert_example(
                project_dir.name,
                raw_segments,
                project_id=project_dir.name,
                title=payload.title,
                source_note=note,
                auto_tag=payload.auto_tag,
            )
        return submit_project_as_example(
            project_dir,
            title=payload.title,
            source_note=payload.source_note,
            auto_tag=payload.auto_tag,
        )
    except DirectorExampleError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
