from __future__ import annotations

import json
import re
import time
from pathlib import Path
from typing import Any

from pydantic import BaseModel, ConfigDict, Field
from pydantic_ai import Agent
from pydantic_ai.exceptions import ModelHTTPError
from pydantic_ai.models.google import GoogleModel, GoogleModelSettings
from pydantic_ai.providers.google import GoogleProvider

from .config import DIRECTOR_EXAMPLES_DIR, load_gemini_settings
from .cue_sheet import CueSheetError, parse_report_md
from .gemini_files import apply_https_proxy, is_transient_network_error
from .project import atomic_write_text, load_json, now_iso
from .text import extract_emotion_tags

_EXAMPLE_ID_RE = re.compile(r"^[A-Za-z0-9._-]+$")
_RESERVED_IDS = {"index", "readme"}
INDEX_FILENAME = "index.md"

_SEG_HEADER_RE = re.compile(r"^###\s+Seg\s+#?([^\s（(]+).*$", re.MULTILINE)
_META_LINE_RE = re.compile(r"^-\s*([^：:]+)[：:]\s*(.*)$")
_TAG_SPLIT_RE = re.compile(r"\s*[/、,，]\s*")
_BRACKET_RE = re.compile(r"\[[^\]]+\]")


class DirectorExampleError(RuntimeError):
    pass


class ExampleTaggingOutput(BaseModel):
    model_config = ConfigDict(extra="ignore")

    title: str = Field(
        description="10~24 字精炼中文标题，准确概括该范例的游戏题材、场景与核心情绪转折"
    )
    game_or_topic: str = Field(
        description="简短游戏品类或视频题材（如 宝石切割模拟 / FPS竞技 / 恐怖生存 / 建造经营）"
    )
    tone_arc: str = Field(
        description="情绪与节奏走势，用 ' -> ' 串联 3~4 个阶段"
    )
    summary: str = Field(
        description="35~80 字中文简介，说明该范例最值得配音编剧借鉴的口语节奏、情绪递进或梗点处理"
    )
    tags: list[str] = Field(
        default_factory=list,
        description="5~8 个简短精准的中文标签（每个 2~6 字），覆盖题材、主播风格、情绪走势、节奏特征，方便按标签检索",
    )


def validate_example_id(example_id: str) -> str:
    cleaned = (example_id or "").strip()
    if not cleaned or not _EXAMPLE_ID_RE.fullmatch(cleaned):
        raise DirectorExampleError(
            "范例 ID 仅允许包含字母、数字、点、下划线和短横线"
        )
    if cleaned.lower() in _RESERVED_IDS:
        raise DirectorExampleError(f"范例 ID 不能使用保留名: {cleaned}")
    return cleaned


def example_file_path(
    example_id: str,
    examples_dir: Path = DIRECTOR_EXAMPLES_DIR,
) -> Path:
    safe_id = validate_example_id(example_id)
    return examples_dir.resolve() / f"{safe_id}.md"


def index_file_path(examples_dir: Path = DIRECTOR_EXAMPLES_DIR) -> Path:
    return examples_dir.resolve() / INDEX_FILENAME


def _single_line(text: Any) -> str:
    return re.sub(r"\s*\r?\n\s*", " ", str(text or "")).strip()


def _md_cell(text: Any) -> str:
    return _single_line(text).replace("|", "｜")


def normalize_example_segments(
    raw_segments: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    if not raw_segments:
        raise DirectorExampleError("范例分段不能为空")
    normalized: list[dict[str, Any]] = []
    for idx, item in enumerate(raw_segments, start=1):
        seg_id = str(item.get("id") or idx).strip()
        zh = _single_line(item.get("zh"))
        en = _single_line(item.get("en"))
        if not zh and not en:
            continue
        raw_tags = item.get("emotion_tags")
        if isinstance(raw_tags, list):
            emotion_tags = [str(t).strip() for t in raw_tags if str(t).strip()]
        else:
            emotion_tags = extract_emotion_tags(en)
        delivery_note = _single_line(
            item.get("delivery_note") or item.get("note") or ""
        )
        stab_raw = item.get("stability")
        try:
            stability = round(float(stab_raw), 2) if stab_raw is not None else None
        except (TypeError, ValueError):
            stability = None
        normalized.append(
            {
                "id": seg_id,
                "zh": zh,
                "en": en,
                "emotion_tags": emotion_tags,
                "delivery_note": delivery_note,
                "stability": stability,
            }
        )
    if not normalized:
        raise DirectorExampleError("范例中没有任何有效中英文分段")
    return normalized


def _dedupe_tags(tags: list[str], *, has_emotion_tags: bool) -> list[str]:
    out: list[str] = []
    seen: set[str] = set()
    for raw in tags:
        cleaned = str(raw).strip().lstrip("#").strip()
        if not cleaned:
            continue
        if cleaned not in seen:
            seen.add(cleaned)
            out.append(cleaned)
    marker = "含情绪标签" if has_emotion_tags else "无情绪标签"
    if marker not in seen:
        out.append(marker)
    return out[:10]


def render_example_md(example_doc: dict[str, Any]) -> str:
    """将单篇范例渲染为干净可读的纯 Markdown 文档。"""
    has_emo = bool(example_doc.get("has_emotion_tags"))
    tags_str = " / ".join(str(t) for t in (example_doc.get("tags") or []))
    segments = example_doc.get("segments") or []

    out: list[str] = [
        f"# {_single_line(example_doc.get('title') or example_doc['example_id'])}",
        "",
        f"- example_id：{example_doc['example_id']}",
        f"- project_id：{example_doc.get('project_id') or example_doc['example_id']}",
        f"- 题材：{_single_line(example_doc.get('game_or_topic'))}",
        f"- 情绪走势：{_single_line(example_doc.get('tone_arc'))}",
        f"- 标签：{tags_str}",
        f"- 情绪标签状态：{'有' if has_emo else '无'}",
        f"- 分段数：{len(segments)}",
        f"- 简介：{_single_line(example_doc.get('summary'))}",
    ]
    if example_doc.get("source_note"):
        out.append(f"- 备注：{_single_line(example_doc['source_note'])}")
    if example_doc.get("tagging_source"):
        out.append(f"- 打标来源：{_single_line(example_doc['tagging_source'])}")
    if example_doc.get("created_at"):
        out.append(f"- 创建时间：{_single_line(example_doc['created_at'])}")
    if example_doc.get("updated_at"):
        out.append(f"- 更新时间：{_single_line(example_doc['updated_at'])}")

    out.extend(["", "## 分段对照", ""])
    for idx, seg in enumerate(segments, start=1):
        sid = str(seg.get("id") or idx).strip()
        emo_tags = seg.get("emotion_tags") or []
        out.append(f"### Seg {sid}")
        out.append(f"- 中文：{_single_line(seg.get('zh'))}")
        out.append(f"- 英文：{_single_line(seg.get('en'))}")
        out.append(f"- 情绪标签：{' '.join(emo_tags) if emo_tags else '无'}")
        note = _single_line(seg.get("delivery_note"))
        if note:
            out.append(f"- 表演备注：{note}")
        stab = seg.get("stability")
        if stab is not None:
            out.append(f"- stability：{stab}")
        out.append("")
    return "\n".join(out)


def parse_example_md(text: str, *, fallback_id: str) -> dict[str, Any]:
    """从纯 Markdown 范例文件解析结构化字段，兼容手改格式。"""
    title = ""
    for line in text.splitlines():
        stripped = line.strip()
        if stripped.startswith("# "):
            title = stripped[2:].strip()
            break

    section_split = re.split(r"^##\s+分段对照\s*$", text, maxsplit=1, flags=re.MULTILINE)
    header_part = section_split[0]
    body_part = section_split[1] if len(section_split) > 1 else text

    meta: dict[str, str] = {}
    for line in header_part.splitlines():
        m = _META_LINE_RE.match(line.strip())
        if m:
            meta[m.group(1).strip().lower()] = m.group(2).strip()

    matches = list(_SEG_HEADER_RE.finditer(body_part))
    if not matches:
        raise DirectorExampleError(f"范例 Markdown 缺少 '### Seg ...' 分段区块: {fallback_id}")

    segments: list[dict[str, Any]] = []
    for idx, match in enumerate(matches):
        seg_id = match.group(1).strip()
        start_pos = match.end()
        end_pos = matches[idx + 1].start() if idx + 1 < len(matches) else len(body_part)
        block = body_part[start_pos:end_pos]
        fields: dict[str, str] = {}
        for line in block.splitlines():
            m = _META_LINE_RE.match(line.strip())
            if m:
                fields[m.group(1).strip().lower()] = m.group(2).strip()

        zh = fields.get("中文") or fields.get("中文对比") or ""
        en = fields.get("英文") or fields.get("英文文案") or ""
        raw_emo = fields.get("情绪标签") or ""
        if raw_emo and raw_emo not in {"无", "（无）", "-", "—"}:
            found_brackets = _BRACKET_RE.findall(raw_emo)
            if found_brackets:
                emotion_tags = found_brackets
            else:
                emotion_tags = [t for t in _TAG_SPLIT_RE.split(raw_emo) if t]
        else:
            emotion_tags = extract_emotion_tags(en)

        note = fields.get("表演备注") or ""
        stab_raw = fields.get("stability")
        try:
            stability = round(float(stab_raw), 2) if stab_raw else None
        except ValueError:
            stability = None

        segments.append(
            {
                "id": seg_id,
                "zh": zh,
                "en": en,
                "emotion_tags": emotion_tags,
                "delivery_note": note,
                "stability": stability,
            }
        )

    example_id = (meta.get("example_id") or fallback_id).strip().strip("`")
    project_id = (meta.get("project_id") or example_id).strip().strip("`")
    raw_tags = meta.get("标签") or ""
    tags = [t.strip() for t in _TAG_SPLIT_RE.split(raw_tags) if t.strip()]
    has_emo = any(bool(s["emotion_tags"]) for s in segments)
    if not has_emo and meta.get("情绪标签状态") in {"有", "是", "true", "True"}:
        has_emo = True

    return {
        "example_id": example_id,
        "project_id": project_id,
        "file": f"{example_id}.md",
        "title": title or example_id,
        "game_or_topic": meta.get("题材") or "",
        "tone_arc": meta.get("情绪走势") or "",
        "summary": meta.get("简介") or "",
        "tags": tags,
        "has_emotion_tags": has_emo,
        "segment_count": len(segments),
        "tagging_source": meta.get("打标来源") or "",
        "source_note": meta.get("备注") or "",
        "created_at": meta.get("创建时间") or None,
        "updated_at": meta.get("更新时间") or None,
        "segments": segments,
    }


def render_index_md(index_doc: dict[str, Any]) -> str:
    """将单文件标签表渲染为纯 Markdown 表格。"""
    updated_at = index_doc.get("updated_at") or ""
    entries = index_doc.get("examples") or []
    lines = [
        "# 文案范例库标签表",
        "",
        f"> 更新时间：{updated_at}",
        "> 说明：初次仅向文案 Agent 暴露本标签表，不暴露范例正文；Agent 根据标签选定后，调用 `fetch_director_examples(example_ids=[...])` 按需获取对应 `.md` 范例文件。",
        "",
    ]
    if not entries:
        lines.append("（当前范例库暂无条目）")
        lines.append("")
        return "\n".join(lines)

    lines.append(
        "| example_id | 标题 | 题材 | 情绪走势 | 标签 | 情绪标签 | 句数 | 简介 | 更新时间 |"
    )
    lines.append("| :--- | :--- | :--- | :--- | :--- | :---: | :---: | :--- | :--- |")
    for item in entries:
        tags_str = " / ".join(str(t) for t in (item.get("tags") or []))
        has_emo = "有" if item.get("has_emotion_tags") else "无"
        row = [
            f"`{_md_cell(item.get('example_id'))}`",
            _md_cell(item.get("title")),
            _md_cell(item.get("game_or_topic")),
            _md_cell(item.get("tone_arc")),
            _md_cell(tags_str),
            has_emo,
            str(item.get("segment_count", 0)),
            _md_cell(item.get("summary")),
            _md_cell(item.get("updated_at") or ""),
        ]
        lines.append("| " + " | ".join(row) + " |")
    lines.append("")
    return "\n".join(lines)


def parse_index_md(text: str) -> dict[str, Any]:
    """解析单文件 Markdown 标签表 index.md。"""
    updated_at: str | None = None
    m_upd = re.search(r"^>\s*更新时间[：:]\s*(.+)$", text, re.MULTILINE)
    if m_upd:
        updated_at = m_upd.group(1).strip() or None

    entries: list[dict[str, Any]] = []
    in_table = False
    for line in text.splitlines():
        stripped = line.strip()
        if not stripped.startswith("|"):
            continue
        cells = [c.strip() for c in stripped.strip("|").split("|")]
        if len(cells) < 8:
            continue
        if cells[0].lower().replace("`", "") == "example_id":
            in_table = True
            continue
        if all(set(c) <= {":", "-", " "} for c in cells):
            continue
        if not in_table:
            continue
        eid = cells[0].strip("`").strip()
        if not eid:
            continue
        tags = [t.strip() for t in _TAG_SPLIT_RE.split(cells[4]) if t.strip()]
        try:
            seg_count = int(cells[6])
        except ValueError:
            seg_count = 0
        row_updated = cells[8].strip() if len(cells) >= 9 and cells[8].strip() else None
        entries.append(
            {
                "example_id": eid,
                "project_id": eid,
                "file": f"{eid}.md",
                "title": cells[1],
                "game_or_topic": cells[2],
                "tone_arc": cells[3],
                "tags": tags,
                "has_emotion_tags": cells[5] in {"有", "是", "true", "True"},
                "segment_count": seg_count,
                "summary": cells[7],
                "updated_at": row_updated,
            }
        )
    return {
        "version": 1,
        "updated_at": updated_at,
        "examples": entries,
    }


def _fallback_tagging(
    segments: list[dict[str, Any]],
    *,
    example_id: str,
    title_hint: str | None = None,
    has_emotion_tags: bool = False,
) -> ExampleTaggingOutput:
    joined_zh = " ".join(s["zh"] for s in segments)
    tags: list[str] = ["游戏实况", "单人主播"]
    topic = "游戏实况"
    tone_arc = "轻松开场 -> 推进互动 -> 情绪起伏收尾"

    if any(k in joined_zh for k in ("宝石", "绿", "刮", "石头", "裂纹", "笔刷")):
        topic = "宝石切割/开盲盒模拟"
        tags.extend(["宝石切割", "开盲盒"])
    if any(k in joined_zh for k in ("赌", "卖", "贪", "回本", "赚", "利润")):
        tags.append("赌徒博弈")
    if any(k in joined_zh for k in ("完了", "亏大了", "过头", "翻车", "炸了", "破防")):
        tags.append("高能反转")
        tone_arc = "轻松开场 -> 惊喜升温 -> 贪心加码 -> 翻车破防"
    if has_emotion_tags:
        tags.append("情绪标签示范")
    else:
        tags.append("口语节奏参考")

    title = (title_hint or "").strip() or f"{topic}配音范例（{example_id}）"
    summary = (
        f"共 {len(segments)} 段中英对照实况台本，呈现「{tone_arc}」节奏"
        + (
            "，包含完整中文情绪方括号标签。"
            if has_emotion_tags
            else "，不含中文情绪标签，重点参考口语表达与情绪起伏。"
        )
    )
    return ExampleTaggingOutput(
        title=title,
        game_or_topic=topic,
        tone_arc=tone_arc,
        summary=summary,
        tags=_dedupe_tags(tags, has_emotion_tags=has_emotion_tags),
    )


def generate_example_tags(
    segments: list[dict[str, Any]],
    *,
    example_id: str = "",
    title_hint: str | None = None,
    has_emotion_tags: bool = False,
    model: Any | None = None,
    allow_fallback: bool = True,
) -> tuple[ExampleTaggingOutput, str]:
    """调用 AI 为配音范例自动生成标题、题材、情绪走势、摘要与检索标签。"""
    sample_payload = {
        "example_id": example_id,
        "title_hint": title_hint or "",
        "segment_count": len(segments),
        "has_emotion_tags": has_emotion_tags,
        "segments": [
            {
                "id": s["id"],
                "zh": s["zh"],
                "en": s["en"],
                "emotion_tags": s["emotion_tags"],
            }
            for s in segments
        ],
    }

    is_live = model is None
    model_settings: GoogleModelSettings | None = None
    tagging_source = "ai:injected"

    if is_live:
        settings = load_gemini_settings()
        api_key = settings.get("api_key")
        if not api_key:
            if allow_fallback:
                return (
                    _fallback_tagging(
                        segments,
                        example_id=example_id,
                        title_hint=title_hint,
                        has_emotion_tags=has_emotion_tags,
                    ),
                    "fallback:no_api_key",
                )
            raise DirectorExampleError("GEMINI_API_KEY 未设置，无法为范例自动打标签")
        apply_https_proxy(settings.get("https_proxy"))
        model_name = str(
            settings.get("editor_model") or settings.get("model") or "gemini-4-neon"
        )
        tagging_source = f"ai:{model_name}"
        provider = GoogleProvider(api_key=str(api_key))
        model_use: Any = GoogleModel(model_name, provider=provider)
        model_settings = GoogleModelSettings(
            service_tier="default",
            thinking="low",
        )
    else:
        model_use = model

    instructions = (
        "你是配音范例库编目专家。请阅读提供的中英双语游戏实况配音范例，"
        "提炼精准的中文检索元数据与标签，便于下游配音编剧 Agent 仅凭标签表判断何时应该按需调取这篇范例。\n"
        "要求：\n"
        "1. tags 给 5~8 个简短、有区分度的中文标签（每个 2~6 字），覆盖游戏题材、主播人设、情绪转折、表达特色；\n"
        "2. 若 has_emotion_tags=true，标签中可强调情绪标签示范；若为 false，切勿编造不存在的情绪标签，可标注其口语节奏价值；\n"
        "3. summary 用 35~80 字说明最值得借鉴的点，禁止空话套话。"
    )
    agent: Agent[None, ExampleTaggingOutput] = Agent(
        model_use,
        output_type=ExampleTaggingOutput,
        instructions=instructions,
        model_settings=model_settings,
        retries=2,
    )
    prompt = (
        "请为以下配音范例生成中文编目与检索标签：\n"
        + json.dumps(sample_payload, ensure_ascii=False, indent=2)
    )

    max_attempts = 3 if is_live else 1
    last_exc: Exception | None = None
    for attempt in range(1, max_attempts + 1):
        try:
            kwargs: dict[str, Any] = {"timeout": 120}
            if model_settings is not None:
                kwargs["model_settings"] = model_settings
            res = agent.run_sync(prompt, **kwargs)
            out: ExampleTaggingOutput = res.output
            out.tags = _dedupe_tags(out.tags, has_emotion_tags=has_emotion_tags)
            if title_hint and not out.title.strip():
                out.title = title_hint.strip()
            return out, tagging_source
        except ModelHTTPError as exc:
            last_exc = exc
            if exc.status_code in (429, 500, 502, 503, 504) and attempt < max_attempts:
                time.sleep(4 * attempt)
                continue
            break
        except Exception as exc:
            last_exc = exc
            if is_live and is_transient_network_error(exc) and attempt < max_attempts:
                time.sleep(4 * attempt)
                continue
            break

    if allow_fallback:
        return (
            _fallback_tagging(
                segments,
                example_id=example_id,
                title_hint=title_hint,
                has_emotion_tags=has_emotion_tags,
            ),
            f"fallback:{type(last_exc).__name__ if last_exc else 'error'}",
        )
    raise DirectorExampleError(f"范例 AI 打标签失败: {last_exc}") from last_exc


def load_examples_index(
    examples_dir: Path = DIRECTOR_EXAMPLES_DIR,
) -> dict[str, Any]:
    idx_path = index_file_path(examples_dir)
    if not idx_path.is_file():
        return {"version": 1, "updated_at": None, "examples": []}
    return parse_index_md(idx_path.read_text(encoding="utf-8"))


def load_example(
    example_id: str,
    examples_dir: Path = DIRECTOR_EXAMPLES_DIR,
) -> dict[str, Any]:
    path = example_file_path(example_id, examples_dir)
    if not path.is_file():
        raise DirectorExampleError(f"找不到范例: {example_id}")
    return parse_example_md(path.read_text(encoding="utf-8"), fallback_id=path.stem)


def _build_index_entry(example_doc: dict[str, Any]) -> dict[str, Any]:
    return {
        "example_id": example_doc["example_id"],
        "project_id": example_doc.get("project_id") or example_doc["example_id"],
        "file": f"{example_doc['example_id']}.md",
        "title": example_doc.get("title", ""),
        "game_or_topic": example_doc.get("game_or_topic", ""),
        "tone_arc": example_doc.get("tone_arc", ""),
        "summary": example_doc.get("summary", ""),
        "tags": list(example_doc.get("tags") or []),
        "has_emotion_tags": bool(example_doc.get("has_emotion_tags")),
        "segment_count": int(
            example_doc.get("segment_count") or len(example_doc.get("segments") or [])
        ),
        "tagging_source": example_doc.get("tagging_source", ""),
        "updated_at": example_doc.get("updated_at"),
    }


def rebuild_examples_index(
    examples_dir: Path = DIRECTOR_EXAMPLES_DIR,
) -> dict[str, Any]:
    """扫描独立 .md 范例文件并原子重建单文件标签表 index.md。"""
    examples_dir = examples_dir.resolve()
    examples_dir.mkdir(parents=True, exist_ok=True)
    entries: list[dict[str, Any]] = []
    for path in sorted(examples_dir.glob("*.md")):
        if path.name.lower() in {INDEX_FILENAME, "readme.md"}:
            continue
        try:
            doc = parse_example_md(
                path.read_text(encoding="utf-8"), fallback_id=path.stem
            )
        except Exception:
            continue
        if doc.get("example_id"):
            entries.append(_build_index_entry(doc))
    entries.sort(key=lambda item: str(item.get("updated_at") or ""), reverse=True)
    index_doc = {
        "version": 1,
        "updated_at": now_iso(),
        "examples": entries,
    }
    atomic_write_text(index_file_path(examples_dir), render_index_md(index_doc))
    return index_doc


def upsert_example(
    example_id: str,
    raw_segments: list[dict[str, Any]],
    *,
    project_id: str | None = None,
    title: str | None = None,
    source_note: str = "",
    auto_tag: bool = True,
    manual_meta: dict[str, Any] | None = None,
    model: Any | None = None,
    allow_fallback: bool = True,
    examples_dir: Path = DIRECTOR_EXAMPLES_DIR,
) -> dict[str, Any]:
    """按 example_id（通常为 project_id）新增或更新单份 .md 范例文件，并同步写入单文件标签表 index.md。"""
    safe_id = validate_example_id(example_id)
    segments = normalize_example_segments(raw_segments)
    has_emotion_tags = any(bool(seg["emotion_tags"]) for seg in segments)

    examples_dir = examples_dir.resolve()
    examples_dir.mkdir(parents=True, exist_ok=True)
    target_path = example_file_path(safe_id, examples_dir)
    existed = target_path.is_file()
    existing_doc = (
        parse_example_md(target_path.read_text(encoding="utf-8"), fallback_id=safe_id)
        if existed
        else {}
    )
    now = now_iso()

    if manual_meta and not auto_tag:
        tag_result = ExampleTaggingOutput(
            title=str(manual_meta.get("title") or title or safe_id),
            game_or_topic=str(manual_meta.get("game_or_topic") or "游戏实况"),
            tone_arc=str(manual_meta.get("tone_arc") or ""),
            summary=str(manual_meta.get("summary") or ""),
            tags=_dedupe_tags(
                list(manual_meta.get("tags") or []),
                has_emotion_tags=has_emotion_tags,
            ),
        )
        tagging_source = str(manual_meta.get("tagging_source") or "manual")
    elif auto_tag:
        tag_result, tagging_source = generate_example_tags(
            segments,
            example_id=safe_id,
            title_hint=title or existing_doc.get("title"),
            has_emotion_tags=has_emotion_tags,
            model=model,
            allow_fallback=allow_fallback,
        )
    else:
        tag_result = _fallback_tagging(
            segments,
            example_id=safe_id,
            title_hint=title or existing_doc.get("title"),
            has_emotion_tags=has_emotion_tags,
        )
        tagging_source = "fallback:disabled"

    example_doc = {
        "example_id": safe_id,
        "project_id": (
            project_id or existing_doc.get("project_id") or safe_id
        ).strip(),
        "file": f"{safe_id}.md",
        "title": (title.strip() if title and title.strip() else tag_result.title),
        "game_or_topic": tag_result.game_or_topic,
        "tone_arc": tag_result.tone_arc,
        "summary": tag_result.summary,
        "tags": _dedupe_tags(tag_result.tags, has_emotion_tags=has_emotion_tags),
        "has_emotion_tags": has_emotion_tags,
        "segment_count": len(segments),
        "tagging_source": tagging_source,
        "source_note": (source_note or existing_doc.get("source_note") or "").strip(),
        "created_at": (
            (manual_meta or {}).get("created_at")
            or existing_doc.get("created_at")
            or now
        ),
        "updated_at": now,
        "segments": segments,
    }
    atomic_write_text(target_path, render_example_md(example_doc))
    index_doc = rebuild_examples_index(examples_dir)
    return {
        "action": "updated" if existed else "created",
        "tagging_source": tagging_source,
        "example": example_doc,
        "index": index_doc,
    }


def submit_project_as_example(
    project_dir: Path,
    *,
    title: str | None = None,
    source_note: str = "",
    auto_tag: bool = True,
    model: Any | None = None,
    allow_fallback: bool = True,
    examples_dir: Path = DIRECTOR_EXAMPLES_DIR,
) -> dict[str, Any]:
    """从工程的当前台本提取分段中英对照与情绪标签，按 project_id 新增或更新至 .md 范例库。"""
    project_dir = project_dir.resolve()
    if not project_dir.is_dir():
        raise DirectorExampleError(f"工程目录不存在: {project_dir}")

    project_id = project_dir.name
    script_md = project_dir / "director" / "script.md"
    cue_path = project_dir / "director" / "cue_sheet.json"
    llm_input_path = project_dir / "director" / "llm_input.json"
    segments_path = project_dir / "segments.json"

    zh_by_id: dict[str, str] = {}
    if llm_input_path.is_file():
        llm_doc = load_json(llm_input_path)
        for seg in llm_doc.get("segments") or []:
            zh_by_id[str(seg["id"])] = str(seg.get("zh") or "").strip()

    cue_doc: dict[str, Any] | None = load_json(cue_path) if cue_path.is_file() else None
    if cue_doc and isinstance(cue_doc.get("cues"), list):
        for cue in cue_doc["cues"]:
            cid = str(cue["id"])
            if not zh_by_id.get(cid):
                zh_by_id[cid] = str(cue.get("zh") or "").strip()

    if not zh_by_id and segments_path.is_file():
        seg_doc = load_json(segments_path)
        for seg in seg_doc.get("segments") or []:
            zh_by_id[str(seg["id"])] = str(seg.get("zh") or "").strip()

    raw_items: list[dict[str, Any]] = []
    if script_md.is_file():
        try:
            raw_items = parse_report_md(script_md)
        except CueSheetError as exc:
            raise DirectorExampleError(f"解析 director/script.md 失败: {exc}") from exc
    elif cue_doc and isinstance(cue_doc.get("cues"), list):
        raw_items = [
            {
                "id": str(c["id"]),
                "delivery_note": c.get("delivery_note", ""),
                "en": c.get("en", ""),
                "stability": c.get("stability"),
            }
            for c in cue_doc["cues"]
        ]

    if not raw_items:
        raise DirectorExampleError(
            "当前工程尚无已保存台本（缺少 director/script.md 或 director/cue_sheet.json），无法提交为范例"
        )

    example_segments: list[dict[str, Any]] = []
    for item in raw_items:
        sid = str(item.get("id", "")).strip()
        en = str(item.get("en", "")).strip()
        if not en:
            continue
        example_segments.append(
            {
                "id": sid,
                "zh": zh_by_id.get(sid, ""),
                "en": en,
                "emotion_tags": extract_emotion_tags(en),
                "delivery_note": str(
                    item.get("delivery_note") or item.get("note") or ""
                ).strip(),
                "stability": item.get("stability"),
            }
        )

    if not example_segments:
        raise DirectorExampleError("当前台本的英文台词全部为空，无法提交为范例")

    note = source_note.strip() or f"来自工程 {project_id} 的已审校台本"
    return upsert_example(
        project_id,
        example_segments,
        project_id=project_id,
        title=title,
        source_note=note,
        auto_tag=auto_tag,
        model=model,
        allow_fallback=allow_fallback,
        examples_dir=examples_dir,
    )


def render_examples_index_for_prompt(
    examples_dir: Path = DIRECTOR_EXAMPLES_DIR,
) -> str:
    """仅暴露单文件 Markdown 标签表 index.md（绝不暴露范例正文），供导演 Agent 按需选看。"""
    index_doc = load_examples_index(examples_dir)
    entries = index_doc.get("examples") or []
    if not entries:
        return (
            "## 范例库标签表（仅目录索引，正文需调用工具按需获取）\n\n"
            "当前范例库暂无条目，直接按操作说明独立创作即可。"
        )
    idx_path = index_file_path(examples_dir)
    return idx_path.read_text(encoding="utf-8").strip()


def fetch_examples_for_agent(
    example_ids: list[str],
    *,
    examples_dir: Path = DIRECTOR_EXAMPLES_DIR,
    max_examples: int = 3,
) -> tuple[str, list[str]]:
    """供 Agent 工具调用：按 example_id 列表直接读取对应 .md 范例原文返回。"""
    cleaned_ids: list[str] = []
    for raw in example_ids or []:
        cid = str(raw).strip().strip("`")
        if cid and cid not in cleaned_ids:
            cleaned_ids.append(cid)

    if not cleaned_ids:
        index_doc = load_examples_index(examples_dir)
        avail = [item["example_id"] for item in (index_doc.get("examples") or [])]
        return (
            f"未提供有效的 example_id。当前可选范例 ID：{avail}",
            [],
        )

    selected = cleaned_ids[: max(1, int(max_examples))]
    blocks: list[str] = []
    found_ids: list[str] = []
    missing_ids: list[str] = []
    for eid in selected:
        try:
            path = example_file_path(eid, examples_dir)
        except DirectorExampleError:
            missing_ids.append(eid)
            continue
        if not path.is_file():
            missing_ids.append(eid)
            continue
        found_ids.append(path.stem)
        blocks.append(path.read_text(encoding="utf-8").strip())

    if missing_ids:
        index_doc = load_examples_index(examples_dir)
        avail = [item["example_id"] for item in (index_doc.get("examples") or [])]
        blocks.append(
            f"提示：以下 example_id 不存在：{missing_ids}；当前可用 ID：{avail}"
        )

    if len(cleaned_ids) > len(selected):
        blocks.append(
            f"提示：单次最多返回 {len(selected)} 篇范例，已截断其余请求。"
        )

    return "\n\n---\n\n".join(blocks), found_ids
