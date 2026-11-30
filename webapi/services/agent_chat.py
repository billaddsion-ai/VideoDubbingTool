from __future__ import annotations

import copy
import json
import time
import uuid
from pathlib import Path
from typing import Any

from pydantic import BaseModel, ConfigDict, Field
from pydantic_ai import Agent, ModelRetry, RunContext
from pydantic_ai.exceptions import ModelHTTPError
from pydantic_ai.messages import ModelMessagesTypeAdapter, ModelRequest, ToolReturn, ToolReturnPart
from pydantic_ai.models.google import GoogleModel, GoogleModelSettings
from pydantic_ai.providers.google import GoogleProvider

from videodub.config import DIRECTOR_EXAMPLES_DIR, PROMPTS_DIR, load_gemini_settings
from videodub.cue_sheet import CueSheetError, compile_cue_sheet, parse_report_md
from videodub.director_examples import (
    fetch_examples_for_agent,
    render_examples_index_for_prompt,
)
from videodub.director_schema import (
    DirectorLine,
    count_english_words,
    find_forbidden_profanity,
    soft_warnings,
)
from videodub.editor_agent import (
    MAX_ZOOM_CALLS,
    EditorDeps,
    _compact_clip_view,
    build_stage1_visual_ledger,
)
from videodub.gemini_files import (
    apply_https_proxy,
    is_transient_network_error,
    make_uploaded_part,
    upload_or_reuse_gemini_file,
    usage_to_dict,
)
from videodub.project import (
    atomic_write_bytes,
    atomic_write_json,
    atomic_write_text,
    load_json,
    now_iso,
)
from videodub.tts_edl import (
    TEMPO_MAX,
    TEMPO_MIN,
    EdlError,
    compute_min_safe_tempo,
    edl_move_clip,
    edl_reset_audio_params,
    edl_reset_segment,
    edl_set_gain,
    edl_set_tempo,
    edl_split_clip,
    edl_trim_clip,
    find_edl_overlaps,
)


class AgentChatError(RuntimeError):
    pass


# ==================== 文案导演 Agent 多轮对话模型 ====================


class ScriptLinePatch(BaseModel):
    model_config = ConfigDict(extra="ignore")

    id: str = Field(description="需要修改的分段 id（必须与现有台本 id 严格匹配）")
    en: str | None = Field(
        default=None,
        description="修改后的英文配音台词（保持中文正向方括号情绪标签，不改则留 null）",
    )
    delivery_note: str | None = Field(
        default=None,
        description="修改后的 10 字以内表演备注（不改则留 null）",
    )
    stability: float | None = Field(
        default=None,
        description="修改后的 stability 建议值 0.30~0.60（不改则留 null）",
    )


class DirectorChatReply(BaseModel):
    reply: str = Field(description="给用户的清晰中文回复，说明改动思路或回答咨询问题")
    updates: list[ScriptLinePatch] = Field(
        default_factory=list,
        description="仅列出本次需要落盘修改的句段补丁；若用户只是讨论或咨询则为空列表",
    )


# ==================== 剪辑 Agent 多轮对话模型 ====================


class EditorChatReply(BaseModel):
    reply: str = Field(
        description="给用户的清晰中文回复，汇总本次核查发现与实际执行的 EDL 工具微调"
    )
    edited_clip_ids: list[str] = Field(
        default_factory=list,
        description="本轮被修改过的 clip_id 列表",
    )
    suggest_preview_range: list[float] | None = Field(
        default=None,
        description="可选：建议用户在前端右下角局部试听的 [start_sec, end_sec] 区间（长度 2~10 秒）",
    )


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


def _load_current_script_lines(project_dir: Path) -> list[DirectorLine]:
    script_md = project_dir / "director" / "script.md"
    cue_path = project_dir / "director" / "cue_sheet.json"
    raw_items: list[dict[str, Any]] = []
    if script_md.is_file():
        try:
            raw_items = parse_report_md(script_md)
        except CueSheetError:
            raw_items = []
    if not raw_items and cue_path.is_file():
        cue = load_json(cue_path)
        raw_items = [
            {
                "id": str(c["id"]),
                "delivery_note": c.get("delivery_note", ""),
                "en": c.get("en", ""),
                "stability": c.get("stability"),
            }
            for c in (cue.get("cues") or [])
        ]
    return [
        DirectorLine(
            id=str(item.get("id", "")),
            delivery_note=str(item.get("delivery_note") or item.get("note") or ""),
            en=str(item.get("en", "")),
            stability=item.get("stability"),
        )
        for item in raw_items
    ]


def _render_script_md(
    project_id: str,
    lines: list[DirectorLine],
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


_MAX_PERSISTED_AGENT_MESSAGES = 24


def _prune_pydantic_history_json(raw_json_bytes: bytes, *, max_messages: int = _MAX_PERSISTED_AGENT_MESSAGES) -> bytes:
    """裁剪过长的 pydantic-ai 对话历史（只从非 tool-return 的用户请求边界切分），防止多轮会话 Token 与磁盘缓存无限膨胀。"""
    try:
        msgs = ModelMessagesTypeAdapter.validate_json(raw_json_bytes)
    except Exception:
        return raw_json_bytes
    if len(msgs) <= max_messages:
        return raw_json_bytes
    # 从靠后的安全用户轮次（非 tool-return 的 ModelRequest）开始保留最近 max_messages 条
    start_floor = max(0, len(msgs) - max_messages)
    cut_idx: int | None = None
    for idx in range(start_floor, len(msgs)):
        m = msgs[idx]
        if isinstance(m, ModelRequest) and not any(
            isinstance(p, ToolReturnPart) for p in (getattr(m, "parts", None) or [])
        ):
            cut_idx = idx
            break
    if cut_idx is None:
        for idx in range(start_floor - 1, 0, -1):
            m = msgs[idx]
            if isinstance(m, ModelRequest) and not any(
                isinstance(p, ToolReturnPart) for p in (getattr(m, "parts", None) or [])
            ):
                cut_idx = idx
                break
    if cut_idx is None or cut_idx == 0:
        return raw_json_bytes
    pruned = msgs[cut_idx:]
    return ModelMessagesTypeAdapter.dump_json(pruned)


def _run_with_retry(
    agent: Agent[Any, Any],
    prompt: Any,
    *,
    message_history: Any,
    deps: Any = None,
    model_settings: GoogleModelSettings | None = None,
    is_live: bool = False,
    tag: str = "chat",
) -> Any:
    max_attempts = 4 if is_live else 1
    for attempt in range(1, max_attempts + 1):
        try:
            kwargs: dict[str, Any] = {
                "message_history": message_history,
                "timeout": 300,
            }
            if deps is not None:
                kwargs["deps"] = deps
            if model_settings is not None:
                kwargs["model_settings"] = model_settings
            return agent.run_sync(prompt, **kwargs)
        except ModelHTTPError as exc:
            if exc.status_code in (429, 500, 502, 503, 504) and attempt < max_attempts:
                time.sleep(min(30, 6 * attempt))
                continue
            raise
        except Exception as exc:
            if is_live and is_transient_network_error(exc) and attempt < max_attempts:
                time.sleep(min(30, 5 * attempt))
                continue
            raise
    raise AgentChatError(f"{tag} 请求重试耗尽")


# ==================== 文案导演多轮对话服务 ====================


def _director_chat_paths(project_dir: Path) -> tuple[Path, Path]:
    chat_dir = project_dir / "director" / "chat_sessions"
    return chat_dir / "director_chat.json", chat_dir / "director_messages.bytes.json"


def load_director_chat_session(project_dir: Path) -> dict[str, Any]:
    chat_json, _ = _director_chat_paths(project_dir)
    if chat_json.is_file():
        doc = load_json(chat_json)
        if isinstance(doc, dict):
            return doc
    return {"created_at": None, "updated_at": None, "messages": []}


def reset_director_chat_session(project_dir: Path) -> dict[str, Any]:
    chat_json, msg_bytes = _director_chat_paths(project_dir)
    for p in (chat_json, msg_bytes):
        if p.is_file():
            p.unlink()
    return {"reset": True, "messages": []}


def run_director_chat_turn(
    project_dir: Path,
    *,
    user_message: str,
    active_line_id: str | None = None,
    apply_changes: bool = True,
    model: Any | None = None,
    examples_dir: Path = DIRECTOR_EXAMPLES_DIR,
) -> dict[str, Any]:
    """执行一轮文案导演 Agent 多轮对话，支持局部句段打补丁并自动编译 cue_sheet.json。"""
    text = (user_message or "").strip()
    if not text:
        raise AgentChatError("请输入对话内容")

    project_dir = project_dir.resolve()
    llm_input = _load_llm_input(project_dir)
    lines = _load_current_script_lines(project_dir)
    if not lines:
        raise AgentChatError("当前工程尚未生成台本（请先生成或填写 script.md）")

    valid_ids = {line.id for line in lines}
    guide_path = PROMPTS_DIR / "director_guide.md"
    base_guide = guide_path.read_text(encoding="utf-8") if guide_path.is_file() else ""
    examples_index_block = render_examples_index_for_prompt(examples_dir)
    instructions = (
        base_guide.rstrip()
        + "\n\n---\n\n"
        + examples_index_block
        + "\n\n---\n## 多轮台本协作精修指令\n"
        "你正在与创作者进行多轮台本打磨对话：\n"
        "1. 若用户提出修改某几句台词/情绪标签/表演备注/stability，仅在 `updates` 中输出需要修改的句段补丁，未提及的句子不要输出；\n"
        "2. 若用户只是询问建议、讨论风格或排查标签问题，可将 `updates` 留空，在 `reply` 中给出清晰建议；\n"
        "3. 若需要参考同类节奏/措辞，可先查看上方范例库标签表，再按需调用 `fetch_director_examples(example_ids=[...])` 调取范例；\n"
        "4. 严格遵守中文正向方括号情绪标签规范（禁用英文标签、禁用否定词、禁用耳语禁区、严禁脏话）。\n"
    )

    is_live = model is None
    model_settings: GoogleModelSettings | None = None
    model_name = "injected_model"
    if is_live:
        settings = load_gemini_settings()
        if not settings.get("api_key"):
            raise AgentChatError("GEMINI_API_KEY 未设置，无法启动文案 Agent 对话")
        apply_https_proxy(settings.get("https_proxy"))
        model_name = str(settings.get("model") or "gemini-4-carbon")
        provider = GoogleProvider(api_key=str(settings["api_key"]))
        model_use: Any = GoogleModel(model_name, provider=provider)
        model_settings = GoogleModelSettings(
            service_tier="default",
            thinking=str(settings.get("thinking_level") or "medium"),
        )
    else:
        model_use = model

    agent: Agent[None, DirectorChatReply] = Agent(
        model_use,
        output_type=DirectorChatReply,
        instructions=instructions,
        model_settings=model_settings,
        retries=2,
    )

    fetched_example_ids: list[str] = []

    @agent.tool_plain
    def fetch_director_examples(example_ids: list[str]) -> str:
        """按范例库标签表中的 example_id 列表按需获取完整范例（含分段、中文对比、英文文案与情绪标签）。"""
        payload, found = fetch_examples_for_agent(
            example_ids, examples_dir=examples_dir
        )
        for fid in found:
            if fid not in fetched_example_ids:
                fetched_example_ids.append(fid)
        return payload

    @agent.output_validator
    def _validate_patches(_ctx: Any, output: DirectorChatReply) -> DirectorChatReply:
        for patch in output.updates:
            if str(patch.id).strip() not in valid_ids:
                raise ModelRetry(
                    f"补丁 id={patch.id!r} 不在现有台本范围内（可用 id: {sorted(valid_ids)[:20]}），请修正。"
                )
            if patch.en is not None:
                bad = find_forbidden_profanity(patch.en)
                if bad:
                    raise ModelRetry(
                        f"seg_{patch.id} 命中禁用脏话 {bad}，请替换为允许表达后重试。"
                    )
        return output

    chat_json_path, msg_bytes_path = _director_chat_paths(project_dir)
    message_history: list[Any] | None = None
    if msg_bytes_path.is_file():
        try:
            message_history = ModelMessagesTypeAdapter.validate_json(
                msg_bytes_path.read_bytes()
            )
        except Exception:
            message_history = None

    script_snapshot = [
        {
            "id": line.id,
            "zh": next(
                (
                    s.get("zh", "")
                    for s in (llm_input.get("segments") or [])
                    if str(s["id"]) == line.id
                ),
                "",
            ),
            "max_words": next(
                (
                    s.get("max_words")
                    for s in (llm_input.get("segments") or [])
                    if str(s["id"]) == line.id
                ),
                None,
            ),
            "note": line.delivery_note,
            "en": line.en,
            "stability": line.stability,
        }
        for line in lines
    ]

    focus_hint = f"\n（用户当前聚焦的句段是 seg #{active_line_id}）" if active_line_id else ""
    parts: list[Any] = []
    if not message_history:
        audio_mp3 = project_dir / "director" / "input_audio.mp3"
        if is_live and audio_mp3.is_file():
            audio_uri = upload_or_reuse_gemini_file(
                audio_mp3,
                api_key=str(settings["api_key"]),
                mime_type="audio/mpeg",
                cache_path=project_dir / ".gemini_files_cache.json",
                https_proxy=str(settings.get("https_proxy") or "") or None,
                verbose=False,
            )
            parts.append("附：中文原声干音供参考语气与轻重缓急：")
            parts.append(make_uploaded_part(audio_uri, media_type="audio/mpeg"))
        parts.append(
            "以下是当前完整台本与中文参考 JSON：\n"
            + json.dumps(script_snapshot, ensure_ascii=False, indent=2)
        )
    else:
        # 后续轮次同步当前最新台本（防止用户在界面手动改词后上下文过期）
        parts.append(
            "【最新台本状态同步】\n"
            + json.dumps(script_snapshot, ensure_ascii=False)
        )
    parts.append(f"用户指令：{text}{focus_hint}")

    res = _run_with_retry(
        agent,
        parts,
        message_history=message_history,
        model_settings=model_settings,
        is_live=is_live,
        tag="director_chat",
    )
    out: DirectorChatReply = res.output
    usage = usage_to_dict(res)

    applied_patches: list[dict[str, Any]] = []
    cue_compiled = False
    if apply_changes and out.updates:
        by_id = {line.id: line for line in lines}
        for patch in out.updates:
            pid = str(patch.id).strip()
            target = by_id.get(pid)
            if target is None:
                continue
            before = target.model_dump()
            if patch.en is not None and patch.en.strip():
                target.en = patch.en.strip()
            if patch.delivery_note is not None:
                target.delivery_note = patch.delivery_note.strip()
            if patch.stability is not None:
                target.stability = round(max(0.25, min(0.65, float(patch.stability))), 2)
            applied_patches.append(
                {"id": pid, "before": before, "after": target.model_dump()}
            )
        if applied_patches:
            md_content = _render_script_md(project_dir.name, lines, llm_input)
            atomic_write_text(project_dir / "director" / "script.md", md_content)
            if (project_dir / "segments.json").is_file():
                try:
                    compile_cue_sheet(project_dir)
                    cue_compiled = True
                except CueSheetError:
                    cue_compiled = False

    warnings = soft_warnings(lines, llm_input)
    session = load_director_chat_session(project_dir)
    ts = now_iso()
    user_entry = {
        "id": uuid.uuid4().hex[:10],
        "role": "user",
        "content": text,
        "active_target": active_line_id,
        "timestamp": ts,
    }
    assistant_entry = {
        "id": uuid.uuid4().hex[:10],
        "role": "assistant",
        "content": out.reply,
        "timestamp": now_iso(),
        "model": model_name,
        "patches": applied_patches,
        "fetched_examples": fetched_example_ids,
        "cue_compiled": cue_compiled,
        "usage": usage,
    }
    messages = list(session.get("messages") or [])
    messages.extend([user_entry, assistant_entry])
    new_session = {
        "created_at": session.get("created_at") or ts,
        "updated_at": assistant_entry["timestamp"],
        "messages": messages[-80:],
    }
    atomic_write_json(chat_json_path, new_session)
    atomic_write_bytes(msg_bytes_path, _prune_pydantic_history_json(res.all_messages_json()))

    return {
        "message": assistant_entry,
        "messages": new_session["messages"],
        "applied_patches": applied_patches,
        "fetched_examples": fetched_example_ids,
        "lines": [line.model_dump() for line in lines],
        "warnings": warnings,
        "cue_compiled": cue_compiled,
    }


# ==================== 剪辑 Agent 多轮对话服务（严格独立上下文） ====================


def _editor_chat_paths(build_dir: Path) -> tuple[Path, Path]:
    manual_dir = build_dir / "08_manual_edit"
    return manual_dir / "editor_chat.json", manual_dir / "editor_messages.bytes.json"


def load_editor_chat_session(build_dir: Path) -> dict[str, Any]:
    chat_json, _ = _editor_chat_paths(build_dir)
    if chat_json.is_file():
        doc = load_json(chat_json)
        if isinstance(doc, dict):
            return doc
    return {"created_at": None, "updated_at": None, "messages": []}


def reset_editor_chat_session(build_dir: Path) -> dict[str, Any]:
    chat_json, msg_bytes = _editor_chat_paths(build_dir)
    for p in (chat_json, msg_bytes):
        if p.is_file():
            p.unlink()
    return {"reset": True, "messages": []}


def _create_interactive_editor_agent(
    model: Any,
    *,
    model_settings: GoogleModelSettings | None = None,
) -> Agent[EditorDeps, EditorChatReply]:
    """创建支持多轮指令的剪辑 Agent（复用 tts_edl 确定性纯函数，绝不续接编剧上下文）。"""
    instructions = (
        "你是 VideoDubbingTool 的多轮互动配音剪辑师。\n"
        "用户会在可视化 EDL 轨道上边预览边向你发出具体剪辑指令（移动片段、按词拆分、微裁静音、微调语速 0.90~1.10x、调单句音量 -12~+12dB、重置片段或检查对齐/重叠）。\n"
        "核心铁律：\n"
        "1. 每次修改必须直接调用挂载的 EDL 确定性工具，不要只在文字里口头答应；\n"
        "2. 严禁留下任何相邻负间距重叠（必须满足 gap >= 0）；\n"
        "3. 语速严格在 [0.90, 1.10] 内，调速时默认锁锚防撞；音量在 [-12, +12 dB] 内；\n"
        "4. 若用户只说「这句 / 当前片段」，请依据消息中提供的『当前激活片段 clip_id』与『预览线秒数』操作；\n"
        "5. 回复时简明列出实际执行的参数变化，并在修改了片段时通过 suggest_preview_range 给出适合局部试听的 [start, end] 秒区间（2~10 秒）。"
    )
    agent: Agent[EditorDeps, EditorChatReply] = Agent(
        model,
        deps_type=EditorDeps,
        output_type=EditorChatReply,
        instructions=instructions,
        model_settings=model_settings,
        retries=3,
    )

    @agent.output_validator
    def _validate_no_overlap(
        ctx: RunContext[EditorDeps], output: EditorChatReply
    ) -> EditorChatReply:
        overlaps = find_edl_overlaps(ctx.deps.edl)
        if overlaps:
            raise ModelRetry(
                "当前 EDL 存在负间距重叠片段（违反 gap >= 0），请先调用 move_clip / trim_clip / reset_segment 消除重叠："
                + json.dumps(overlaps, ensure_ascii=False)
            )
        return output

    @agent.tool
    def inspect_clip(ctx: RunContext[EditorDeps], clip_id: str) -> dict[str, Any]:
        """查询单个片段的逐词屏幕时间、前后间距、当前倍速/音量与最低安全倍速。"""
        try:
            view = _compact_clip_view(ctx.deps.edl, clip_id)
            view["min_safe_tempo"] = compute_min_safe_tempo(
                ctx.deps.edl, clip_id, preserve_anchor=True
            )
            return view
        except EdlError as exc:
            return {"error": str(exc)}

    @agent.tool
    def move_clip(
        ctx: RunContext[EditorDeps],
        clip_id: str,
        new_placed_start: float,
        reason: str,
        anchor_word_idx: int = 0,
    ) -> dict[str, Any]:
        """平移片段起点秒数。"""
        try:
            return edl_move_clip(
                ctx.deps.edl,
                clip_id,
                new_placed_start,
                anchor_word_idx=anchor_word_idx,
                reason=reason,
            )
        except EdlError as exc:
            return {"error": str(exc)}

    @agent.tool
    def split_clip_at_word(
        ctx: RunContext[EditorDeps],
        clip_id: str,
        split_before_word_idx: int,
        reason: str,
    ) -> dict[str, Any]:
        """在指定词索引前按能量波谷过零点将片段无损拆成两段。"""
        try:
            left, right = edl_split_clip(
                ctx.deps.edl,
                clip_id,
                split_before_word_idx,
                wav_root=ctx.deps.build_dir,
                reason=reason,
            )
            return {
                "left": _compact_clip_view(ctx.deps.edl, left),
                "right": _compact_clip_view(ctx.deps.edl, right),
            }
        except EdlError as exc:
            return {"error": str(exc)}

    @agent.tool
    def trim_clip(
        ctx: RunContext[EditorDeps],
        clip_id: str,
        new_source_in: float | None,
        new_source_out: float | None,
        reason: str,
    ) -> dict[str, Any]:
        """微裁片段纯静音头尾（底层锁死绝不裁进首尾实词）。"""
        try:
            edl_trim_clip(
                ctx.deps.edl, clip_id, new_source_in, new_source_out, reason=reason
            )
            return _compact_clip_view(ctx.deps.edl, clip_id)
        except EdlError as exc:
            return {"error": str(exc)}

    @agent.tool
    def set_clip_tempo(
        ctx: RunContext[EditorDeps],
        clip_id: str,
        tempo: float,
        reason: str,
    ) -> dict[str, Any]:
        """调整单句语速（硬锁 0.90~1.10，自动锁锚防撞）。"""
        try:
            edl_set_tempo(
                ctx.deps.edl,
                clip_id,
                tempo,
                preserve_anchor=True,
                prevent_overlap=True,
                reason=reason,
            )
            return _compact_clip_view(ctx.deps.edl, clip_id)
        except EdlError as exc:
            return {"error": str(exc)}

    @agent.tool
    def set_clip_gain(
        ctx: RunContext[EditorDeps],
        clip_id: str,
        gain_db: float,
        reason: str,
    ) -> dict[str, Any]:
        """调整单句增益（硬锁 -12~+12 dB）。"""
        try:
            clip = edl_set_gain(ctx.deps.edl, clip_id, gain_db, reason=reason)
            return {
                "clip_id": str(clip["clip_id"]),
                "gain_db": clip["gain_db"],
                "tempo": clip["tempo"],
            }
        except EdlError as exc:
            return {"error": str(exc)}

    @agent.tool
    def reset_audio_params(
        ctx: RunContext[EditorDeps],
        clip_id: str,
        reason: str,
    ) -> dict[str, Any]:
        """重置片段语速和增益回基准状态。"""
        try:
            edl_reset_audio_params(ctx.deps.edl, clip_id, reason=reason)
            return _compact_clip_view(ctx.deps.edl, clip_id)
        except EdlError as exc:
            return {"error": str(exc)}

    @agent.tool
    def reset_segment(
        ctx: RunContext[EditorDeps],
        seg_id: str,
        reason: str,
    ) -> dict[str, Any]:
        """将指定 seg_id 下的所有片段回滚到初剪状态。"""
        try:
            assert ctx.deps.initial_edl is not None
            restored = edl_reset_segment(
                ctx.deps.edl, ctx.deps.initial_edl, seg_id, reason=reason
            )
            return {"restored_clip_ids": [str(c["clip_id"]) for c in restored]}
        except EdlError as exc:
            return {"error": str(exc)}

    @agent.tool
    def zoom_video_10fps(
        ctx: RunContext[EditorDeps],
        start_sec: float,
        end_sec: float,
    ) -> ToolReturn:
        """若本 build 已生成 10fps 时间码无声视频，按 10fps 展开局部 [start_sec, end_sec] 窗口看关键帧。"""
        s = round(max(0.0, float(start_sec)), 2)
        max_end = ctx.deps.audio_duration if ctx.deps.audio_duration > 0 else s + 10.0
        e = round(min(max_end, float(end_sec)), 2)
        if e - s < 0.8 or e - s > 12.0:
            return ToolReturn(return_value="窗口长度须在 0.8~12.0 秒之间。")
        if not ctx.deps.video_file_uri:
            return ToolReturn(
                return_value="当前会话未挂载 10fps 时间码视频，请直接依据词表坐标和用户描述完成 EDL 调整。"
            )
        if ctx.deps.zoom_count >= MAX_ZOOM_CALLS:
            return ToolReturn(return_value="本轮已达局部展开上限。")
        ctx.deps.zoom_count += 1
        part = make_uploaded_part(
            ctx.deps.video_file_uri,
            media_type="video/mp4",
            vendor_metadata={
                "start_offset": f"{s:.2f}s",
                "end_offset": f"{e:.2f}s",
                "fps": 10,
            },
        )
        return ToolReturn(
            return_value=f"已展开 10fps 窗口 {s:.2f}s ~ {e:.2f}s。",
            content=[f"10fps 局部画面 ({s:.2f}s ~ {e:.2f}s)：", part],
        )

    return agent


def run_editor_chat_turn(
    project_dir: Path,
    *,
    build_name: str,
    user_message: str,
    base_edl_path: Path,
    active_clip_id: str | None = None,
    playhead_sec: float | None = None,
    model: Any | None = None,
) -> dict[str, Any]:
    """执行一轮剪辑 Agent 多轮对话，严格隔离上下文并将修改落盘至 08_manual_edit/timeline_edl.json。"""
    text = (user_message or "").strip()
    if not text:
        raise AgentChatError("请输入剪辑指令")

    project_dir = project_dir.resolve()
    build_dir = project_dir / "output" / build_name
    review_dir = build_dir / "07_agent_review"
    manual_dir = build_dir / "08_manual_edit"

    current_edl = copy.deepcopy(load_json(base_edl_path))
    initial_path = build_dir / "04_timeline_aligned" / "timeline_edl.json"
    initial_edl = load_json(initial_path) if initial_path.is_file() else copy.deepcopy(current_edl)

    is_live = model is None
    model_settings: GoogleModelSettings | None = None
    model_name = "injected_model"
    video_file_uri: str | None = None

    if is_live:
        settings = load_gemini_settings()
        if not settings.get("api_key"):
            raise AgentChatError("GEMINI_API_KEY 未设置，无法启动剪辑 Agent 对话")
        apply_https_proxy(settings.get("https_proxy"))
        model_name = str(settings.get("editor_model") or "gemini-4-neon")
        provider = GoogleProvider(api_key=str(settings["api_key"]))
        model_use: Any = GoogleModel(model_name, provider=provider)
        model_settings = GoogleModelSettings(
            service_tier=str(settings.get("editor_service_tier") or "default"),
            thinking=str(settings.get("editor_thinking_level") or "medium"),
        )
        visual_mp4 = review_dir / "visual_timecode_10fps.mp4"
        if visual_mp4.is_file():
            try:
                video_file_uri = upload_or_reuse_gemini_file(
                    visual_mp4,
                    api_key=str(settings["api_key"]),
                    mime_type="video/mp4",
                    cache_path=project_dir / ".gemini_files_cache.json",
                    https_proxy=str(settings.get("https_proxy") or "") or None,
                    verbose=False,
                )
            except Exception:
                video_file_uri = None
    else:
        model_use = model

    agent = _create_interactive_editor_agent(model_use, model_settings=model_settings)
    deps = EditorDeps(
        project_dir=project_dir,
        build_dir=build_dir,
        review_dir=review_dir,
        edl=current_edl,
        initial_edl=initial_edl,
        dry_run=False,
        video_file_uri=video_file_uri,
        verbose=False,
    )

    chat_json_path, msg_bytes_path = _editor_chat_paths(build_dir)
    message_history: list[Any] | None = None
    if msg_bytes_path.is_file():
        try:
            message_history = ModelMessagesTypeAdapter.validate_json(
                msg_bytes_path.read_bytes()
            )
        except Exception:
            message_history = None

    ledger = build_stage1_visual_ledger(current_edl)
    compact_clips = [
        {
            "clip_id": c["clip_id"],
            "seg_id": c["seg_id"],
            "range": [c["placed_start"], c["placed_end"]],
            "tempo": c["tempo"],
            "gain_db": c["gain_db"],
            "gap_prev": c["gap_prev_sec"],
            "gap_next": c["gap_next_sec"],
            "min_safe_tempo": compute_min_safe_tempo(
                current_edl, c["clip_id"], preserve_anchor=True
            ),
            "text": c["text"],
        }
        for c in ledger["clips"]
    ]

    context_lines = [
        f"当前 EDL 实时快照（tempo 硬锁 [{TEMPO_MIN:.2f}, {TEMPO_MAX:.2f}]）：",
        json.dumps(compact_clips, ensure_ascii=False),
    ]
    if active_clip_id or playhead_sec is not None:
        context_lines.append(
            f"用户前端当前状态：预览线={playhead_sec if playhead_sec is not None else '未知'}s，"
            f"当前激活音频片段=Clip #{active_clip_id or '未选'}。"
        )
    if not message_history:
        qa_path = review_dir / "qa_report.json"
        if qa_path.is_file():
            qa_doc = load_json(qa_path)
            context_lines.append(
                "附此前自动审片摘要："
                + json.dumps((qa_doc.get("result") or {}), ensure_ascii=False)[:1500]
            )
    context_lines.append(f"用户剪辑指令：{text}")

    before_max_seq = max(
        [int(current_edl.get("history_seq") or 0)]
        + [int(h.get("seq") or 0) for h in (current_edl.get("edit_history") or [])]
    )
    res = _run_with_retry(
        agent,
        "\n".join(context_lines),
        message_history=message_history,
        deps=deps,
        model_settings=model_settings,
        is_live=is_live,
        tag="editor_chat",
    )
    out: EditorChatReply = res.output
    usage = usage_to_dict(res)

    new_actions = [
        h
        for h in (deps.edl.get("edit_history") or [])
        if int(h.get("seq") or 0) > before_max_seq
    ]
    for act in new_actions:
        act["actor"] = "editor_chat"

    saved_manual = False
    if new_actions:
        atomic_write_json(manual_dir / "timeline_edl.json", deps.edl)
        saved_manual = True

    session = load_editor_chat_session(build_dir)
    ts = now_iso()
    user_entry = {
        "id": uuid.uuid4().hex[:10],
        "role": "user",
        "content": text,
        "active_clip_id": active_clip_id,
        "playhead_sec": round(playhead_sec, 3) if playhead_sec is not None else None,
        "timestamp": ts,
    }
    assistant_entry = {
        "id": uuid.uuid4().hex[:10],
        "role": "assistant",
        "content": out.reply,
        "timestamp": now_iso(),
        "model": model_name,
        "edited_clip_ids": out.edited_clip_ids,
        "suggest_preview_range": out.suggest_preview_range,
        "actions": [
            {
                "op": a.get("op"),
                "clip_id": a.get("clip_id"),
                "params": a.get("params") or {},
                "reason": a.get("reason") or "",
            }
            for a in new_actions
        ],
        "usage": usage,
    }
    messages = list(session.get("messages") or [])
    messages.extend([user_entry, assistant_entry])
    new_session = {
        "created_at": session.get("created_at") or ts,
        "updated_at": assistant_entry["timestamp"],
        "messages": messages[-80:],
    }
    atomic_write_json(chat_json_path, new_session)
    atomic_write_bytes(msg_bytes_path, _prune_pydantic_history_json(res.all_messages_json()))

    return {
        "message": assistant_entry,
        "messages": new_session["messages"],
        "edit_count": len(new_actions),
        "saved_manual": saved_manual,
        "edl": deps.edl,
    }
