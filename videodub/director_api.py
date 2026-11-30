from __future__ import annotations

import dataclasses
import json
import re
import time
from pathlib import Path
from typing import Any

from pydantic_ai import Agent, BinaryContent, ModelRetry
from pydantic_ai.exceptions import ModelHTTPError
from pydantic_ai.models.google import GoogleModel, GoogleModelSettings
from pydantic_ai.providers.google import GoogleProvider

from .config import DIRECTOR_EXAMPLES_DIR, PROMPTS_DIR, load_gemini_settings
from .director import FINAL_CONSTRAINTS
from .director_examples import (
    fetch_examples_for_agent,
    render_examples_index_for_prompt,
)
from .director_schema import (
    MAX_SLOT_FIELDS,
    DirectorLine,
    build_slot_model,
    count_english_words,
    find_forbidden_profanity,
    slots_to_lines,
    soft_warnings,
)
from .gemini_files import (
    apply_https_proxy,
    is_transient_network_error,
    make_uploaded_part,
    upload_or_reuse_gemini_file,
    usage_to_dict,
)
from .media import format_size
from .project import (
    atomic_write_bytes,
    atomic_write_json,
    atomic_write_text,
    ensure_project,
    load_json,
    now_iso,
    rel_path,
)

_RUN_NAME_RE = re.compile(r"^[A-Za-z0-9._-]+$")


def validate_director_lines(
    lines: list[DirectorLine], expected_ids: list[str]
) -> None:
    if not lines:
        raise ModelRetry("输出为空；请按导演指南为每个输入分段生成英文配音条目")
    empty_ids = [
        line.id or f"#{idx}"
        for idx, line in enumerate(lines, start=1)
        if not line.en.strip()
    ]
    if empty_ids:
        raise ModelRetry(f"以下分段的英文台词为空，请补全: {empty_ids}")

    actual_ids = [line.id for line in lines]
    if expected_ids and actual_ids != expected_ids:
        missing = [i for i in expected_ids if i not in set(actual_ids)]
        extra = [i for i in actual_ids if i not in set(expected_ids)]
        raise ModelRetry(
            f"输出必须与输入 segments 按顺序 1:1 对应（期望 {len(expected_ids)} 条，实际 {len(actual_ids)} 条；"
            f"缺失 id={missing[:10]}，多余 id={extra[:10]}）。请保持原句段边界重新输出。"
        )

    profanity_hits = [
        f"seg_{line.id}: {', '.join(hits)}"
        for line in lines
        if (hits := find_forbidden_profanity(line.en))
    ]
    if profanity_hits:
        raise ModelRetry(
            "命中禁用脏话（严禁 shit / fuck / bullshit / bitch）："
            + "；".join(profanity_hits)
            + "。请替换为 Holy crap / what the hell / what the— / damn / no shot 等允许表达。"
        )


def run_direct_api(
    project_dir: Path,
    *,
    run_name: str,
    with_video: bool = False,
    force: bool = False,
    model: Any | None = None,
    examples_dir: Path = DIRECTOR_EXAMPLES_DIR,
) -> dict[str, Any]:
    if not _RUN_NAME_RE.fullmatch(run_name or ""):
        raise ValueError("run 名称只能包含字母、数字、点、下划线和短横线")
    project_dir = project_dir.resolve()
    ensure_project(project_dir)
    director_dir = project_dir / "director"
    llm_input_path = director_dir / "llm_input.json"
    audio_path = director_dir / "input_audio.mp3"
    video_path = director_dir / "input_video.mp4"
    guide_path = PROMPTS_DIR / "director_guide.md"
    for path in (llm_input_path, audio_path, guide_path):
        if not path.is_file():
            raise RuntimeError(f"缺少预处理产物: {path}；请先运行 prep")
    if with_video and not video_path.is_file():
        raise RuntimeError(f"缺少低清视频: {video_path}；请先运行 prep --with-video")

    run_dir = director_dir / "runs" / run_name
    output_path = run_dir / "output.json"
    settings = load_gemini_settings()
    llm_input = load_json(llm_input_path)
    guide = guide_path.read_text(encoding="utf-8")
    examples_index_block = render_examples_index_for_prompt(examples_dir)
    full_instructions = f"{guide.rstrip()}\n\n---\n\n{examples_index_block}\n"

    if output_path.is_file() and not force:
        return reuse_existing_run(
            project_dir,
            run_name,
            run_dir,
            output_path,
            settings,
            llm_input,
            with_video,
            audio_path,
            video_path,
        )

    is_live = model is None
    model_settings: GoogleModelSettings | None = None
    if is_live:
        if not settings.get("api_key"):
            raise RuntimeError("GEMINI_API_KEY 未设置，无法调用 Gemini API")
        apply_https_proxy(settings.get("https_proxy"))
        provider = GoogleProvider(api_key=str(settings["api_key"]))
        model_use: Any = GoogleModel(str(settings["model"]), provider=provider)
        model_settings = GoogleModelSettings(
            service_tier=str(settings["service_tier"]),
            thinking=str(settings["thinking_level"]),
        )
    else:
        model_use = model

    expected_ids = [str(seg["id"]) for seg in (llm_input.get("segments") or [])]
    use_slots = 0 < len(expected_ids) <= MAX_SLOT_FIELDS
    output_schema: Any = (
        build_slot_model(expected_ids) if use_slots else list[DirectorLine]
    )

    agent: Agent[None, Any] = Agent(
        model_use,
        output_type=output_schema,
        instructions=full_instructions,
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
    def _validate_output(_ctx: Any, output: Any) -> Any:
        parsed = slots_to_lines(output, expected_ids) if use_slots else list(output)
        validate_director_lines(parsed, expected_ids)
        return output

    lead_prompt = (
        f"请先完整听一遍中文原声并结合视频画面，查阅指令末尾的范例库标签表（如有契合范例请调用 fetch_director_examples 按需调取），"
        f"在思考阶段把整篇英文像真人实况一样连贯顺出来，然后按固定槽位 seg_1 ~ seg_{len(expected_ids)} 填表输出。"
        if use_slots
        else "请先完整听一遍中文原声并结合视频画面，查阅指令末尾的范例库标签表（如有契合范例请调用 fetch_director_examples 按需调取），在思考阶段把整篇英文像真人实况一样连贯顺出来，然后按输入分段顺序 1:1 输出条目列表。"
    )
    if is_live:
        files_cache_path = project_dir / ".gemini_files_cache.json"
        proxy_url = str(settings.get("https_proxy") or "") or None
        audio_uri = upload_or_reuse_gemini_file(
            audio_path,
            api_key=str(settings["api_key"]),
            mime_type="audio/mpeg",
            cache_path=files_cache_path,
            https_proxy=proxy_url,
        )
        audio_part: Any = make_uploaded_part(audio_uri, media_type="audio/mpeg")
    else:
        audio_part = BinaryContent(data=audio_path.read_bytes(), media_type="audio/mpeg")

    parts: list[Any] = [
        lead_prompt,
        audio_part,
    ]
    if with_video:
        if is_live:
            video_uri = upload_or_reuse_gemini_file(
                video_path,
                api_key=str(settings["api_key"]),
                mime_type="video/mp4",
                cache_path=project_dir / ".gemini_files_cache.json",
                https_proxy=str(settings.get("https_proxy") or "") or None,
            )
            parts.append(make_uploaded_part(video_uri, media_type="video/mp4"))
        else:
            parts.append(
                BinaryContent(data=video_path.read_bytes(), media_type="video/mp4")
            )
    parts.append(
        "以下是分段骨架 JSON：\n" + json.dumps(llm_input, ensure_ascii=False)
    )
    parts.append(FINAL_CONSTRAINTS)

    print(
        f"[director:api] model={settings['model'] if is_live else 'injected'} | tier={settings['service_tier']} "
        f"| thinking={settings['thinking_level']} | mode={'slots' if use_slots else 'list'} | key={'已设置' if is_live else 'injected'}"
    )
    print(
        f"[director:api] audio={audio_path.name} ({format_size(audio_path.stat().st_size)})"
        + (
            f" | video={video_path.name} ({format_size(video_path.stat().st_size)})"
            if with_video
            else ""
        )
    )
    print("[director:api] 调用 Gemini...")
    started = time.time()
    max_attempts = 4 if is_live else 1
    used_tier = str(settings["service_tier"]) if is_live else "injected"
    for attempt in range(1, max_attempts + 1):
        call_settings = model_settings
        if is_live and attempt >= 3 and settings.get("service_tier") == "flex":
            call_settings = GoogleModelSettings(
                service_tier="default",
                thinking=str(settings["thinking_level"]),
            )
            used_tier = "default(fallback)"
        try:
            run_kwargs: dict[str, Any] = {"timeout": 900}
            if call_settings is not None:
                run_kwargs["model_settings"] = call_settings
            result = agent.run_sync(parts, **run_kwargs)
            break
        except ModelHTTPError as exc:
            if exc.status_code in (429, 500, 502, 503, 504) and attempt < max_attempts:
                wait_sec = 8 * attempt
                next_note = (
                    "，下次尝试切换至 standard 队列"
                    if attempt == 2 and settings.get("service_tier") == "flex"
                    else ""
                )
                print(
                    f"[director:api] 遇到临时拥塞 HTTP {exc.status_code}，"
                    f"{wait_sec}s 后重试 ({attempt}/{max_attempts - 1}){next_note}..."
                )
                time.sleep(wait_sec)
                continue
            raise
        except Exception as exc:
            if is_live and attempt < max_attempts and is_transient_network_error(exc):
                wait_sec = 6 * attempt
                print(
                    f"[director:api] 网络连接波动 ({type(exc).__name__}: {exc})，"
                    f"{wait_sec}s 后重试 ({attempt}/{max_attempts - 1})...",
                    flush=True,
                )
                time.sleep(wait_sec)
                continue
            raise
    elapsed = time.time() - started

    lines: list[DirectorLine] = (
        slots_to_lines(result.output, expected_ids)
        if use_slots
        else list(result.output)
    )
    warnings = soft_warnings(lines, llm_input)
    usage = usage_to_dict(result)

    run_dir.mkdir(parents=True, exist_ok=True)
    output = [line.model_dump() for line in lines]
    atomic_write_json(output_path, output)
    atomic_write_json(run_dir / "raw.json", response_to_dict(result.response))
    atomic_write_bytes(run_dir / "history.json", result.all_messages_json())
    meta = {
        "run": run_name,
        "created_at": now_iso(),
        "model": settings["model"] if is_live else "injected",
        "service_tier": used_tier,
        "thinking": settings["thinking_level"],
        "with_video": with_video,
        "audio": rel_path(project_dir, audio_path),
        "video": rel_path(project_dir, video_path) if with_video else None,
        "elapsed_sec": round(elapsed, 1),
        "output_lines": len(lines),
        "fetched_examples": fetched_example_ids,
        "warnings": warnings,
        "usage": usage,
        "cache_hit": False,
    }
    atomic_write_json(run_dir / "meta.json", meta)
    atomic_write_text(
        run_dir / "report.md",
        render_run_report(run_name, settings, meta, llm_input, lines),
    )

    print(
        f"[director:api] 完成: {len(lines)} 行 | {elapsed:.1f}s | "
        f"tokens in={usage.get('input_tokens', '?')} out={usage.get('output_tokens', '?')} "
        f"| cost={usage.get('cost', 'N/A')}"
    )
    print(f"[director:api] output: {output_path}")
    print(f"[director:api] report: {run_dir / 'report.md'}")
    if warnings:
        print(f"[director:api] warnings: {len(warnings)} 条，见 report.md")
    return meta


def response_to_dict(response: Any) -> dict[str, Any]:
    if dataclasses.is_dataclass(response):
        data = dataclasses.asdict(response)
    else:
        data = {"repr": repr(response)}
    return json.loads(json.dumps(data, ensure_ascii=False, default=str))


def reuse_existing_run(
    project_dir: Path,
    run_name: str,
    run_dir: Path,
    output_path: Path,
    settings: dict[str, Any],
    llm_input: dict[str, Any],
    with_video: bool,
    audio_path: Path,
    video_path: Path,
) -> dict[str, Any]:
    raw_output = load_json(output_path)
    if not isinstance(raw_output, list):
        raise RuntimeError(f"已有 {output_path} 不是 JSON 数组")
    lines = [DirectorLine.model_validate(item) for item in raw_output]
    warnings = soft_warnings(lines, llm_input)
    meta_path = run_dir / "meta.json"
    if meta_path.is_file():
        meta = load_json(meta_path)
        meta["warnings"] = warnings
        meta["output_lines"] = len(lines)
    else:
        meta = {
            "run": run_name,
            "created_at": now_iso(),
            "model": settings["model"],
            "service_tier": settings["service_tier"],
            "thinking": settings["thinking_level"],
            "with_video": with_video,
            "audio": rel_path(project_dir, audio_path),
            "video": rel_path(project_dir, video_path) if with_video else None,
            "elapsed_sec": None,
            "output_lines": len(lines),
            "warnings": warnings,
            "usage": {},
            "cache_hit": True,
        }
    atomic_write_json(meta_path, meta)
    report_path = run_dir / "report.md"
    atomic_write_text(
        report_path,
        render_run_report(run_name, settings, meta, llm_input, lines),
    )
    print("[director:api] 复用已有 output.json（未调用 API）")
    print(f"[director:api] output: {output_path}")
    print(f"[director:api] report: {report_path}")
    if warnings:
        print(f"[director:api] warnings: {len(warnings)} 条，见 report.md")
    return meta


def render_run_report(
    run_name: str,
    settings: dict[str, Any],
    meta: dict[str, Any],
    llm_input: dict[str, Any],
    lines: list[DirectorLine],
) -> str:
    by_id = {
        str(segment["id"]): segment for segment in llm_input.get("segments") or []
    }
    usage = meta.get("usage") or {}
    out: list[str] = [
        f"# Director Run: {run_name}",
        "",
        f"- 模型：`{settings['model']}` / tier `{settings['service_tier']}` / thinking `{settings['thinking_level']}`",
        f"- 音频：`{meta['audio']}`",
    ]
    if meta.get("video"):
        out.append(f"- 视频：`{meta['video']}`")
    elapsed = meta.get("elapsed_sec")
    out.append(f"- 耗时：{elapsed}s" if elapsed is not None else "- 耗时：—")
    out.append(f"- 输出行数：{meta['output_lines']}")
    fetched_examples = meta.get("fetched_examples") or []
    if fetched_examples:
        out.append(f"- 调取范例：{', '.join(f'`{eid}`' for eid in fetched_examples)}")
    out.append(
        f"- Tokens：in {usage.get('input_tokens', '?')} / out {usage.get('output_tokens', '?')}"
        f" | cost {usage.get('cost', 'N/A')}"
    )
    out.append("")
    if meta.get("warnings"):
        out.append("## 软性提示（不拦截）")
        out.append("")
        for warning in meta["warnings"]:
            out.append(f"- {warning}")
        out.append("")
    out.append("## 台词")
    out.append("")
    for index, line in enumerate(lines, start=1):
        reference = by_id.get(line.id or "")
        out.append(
            f"### Line {index}（id: {line.id or '—'} / stability: "
            f"{line.stability if line.stability is not None else '—'}）"
        )
        if reference:
            out.append(
                f"- 原声时段：{reference.get('start', '?')}s → {reference.get('end', '?')}s"
                f"（dur {reference.get('dur', '?')}s / gap {reference.get('gap_after', '?')}s）"
            )
            out.append(f"- 中文参考：{reference.get('zh', '')}")
        out.append(f"- 表演备注：{line.delivery_note}")
        out.append(f"- 英文：{line.en}")
        words = count_english_words(line.en)
        if reference:
            out.append(
                f"- 词数：{words} / max {reference.get('max_words', '?')}（{line.id}）"
            )
        else:
            out.append(f"- 词数：{words}")
        out.append("")
    return "\n".join(out)
