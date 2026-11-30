from __future__ import annotations

import copy
import json
import math
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal

import numpy as np
import soundfile as sf
from pydantic import BaseModel, Field
from pydantic_ai import Agent, ModelRetry, RunContext
from pydantic_ai.exceptions import ModelHTTPError
from pydantic_ai.messages import ToolReturn
from pydantic_ai.models.google import GoogleModel, GoogleModelSettings
from pydantic_ai.providers.google import GoogleProvider

from .config import PROMPTS_DIR, load_gemini_settings
from .gemini_files import (
    apply_https_proxy,
    is_transient_network_error,
    make_uploaded_part,
    upload_or_reuse_gemini_file,
    usage_to_dict,
)
from .media import encode_wav_to_mp3, resolve_tool, run
from .project import (
    abs_path,
    atomic_write_bytes,
    atomic_write_json,
    atomic_write_text,
    ensure_project,
    load_json,
    now_iso,
    save_project,
)
from .tts_edl import (
    SR,
    TEMPO_MAX,
    TEMPO_MIN,
    EdlError,
    assemble_edl_timeline,
    compute_min_safe_tempo,
    edl_inspect_clip,
    edl_move_clip,
    edl_reset_audio_params,
    edl_reset_segment,
    edl_set_gain,
    edl_set_tempo,
    edl_split_clip,
    edl_trim_clip,
    find_edl_overlaps,
)
from .tts_mix import (
    mix_voice_with_sfx,
    render_edl_deliverables,
    resolve_ducking_config,
)


class EditorAgentError(RuntimeError):
    pass


class ProblemSegment(BaseModel):
    seg_id: str = Field(description="问题片段 id，对应 EDL clip_id 或 seg_id")
    time_range: str = Field(
        description="问题在成片时间轴上的秒数范围，如 '14.62-17.32s'"
    )
    issue_type: Literal["sync", "volume", "pacing"] = Field(
        description="问题类型：sync(画面关键帧对轨) / volume(音量听感) / pacing(语速松紧)"
    )
    severity: Literal["minor", "moderate", "major"] = Field(
        default="moderate",
        description="严重程度：minor(细微瑕疵) / moderate(明显可感) / major(严重错位或失衡)",
    )
    observation: str = Field(
        description="观察到的具体画面动作偏差或听感现象（精确到秒与具体实词）"
    )
    ledger_root_cause: str = Field(
        default="",
        description="结合词表或声学账本定位的根因（引用具体秒数、时间码、dB 或语速指标）",
    )
    action_taken_or_suggested: str = Field(
        default="",
        description="已执行的具体剪辑工具调用（非 dry-run 时）或建议的精确修复参数（dry-run 时）",
    )


class UnnaturalSegmentItem(BaseModel):
    seg_id: str = Field(description="语气情绪或发音本身不自然、建议重新生成 TTS 的片段 seg_id / clip_id")
    time_range: str = Field(description="该片段在成片时间轴上的秒数范围，如 '70.84-73.20s'")
    text: str = Field(default="", description="该片段对应的台词文本")
    category: Literal[
        "emotion_unnatural",
        "fake_hype",
        "flat_robotic",
        "whisper_broken",
        "tts_glitch",
    ] = Field(
        default="emotion_unnatural",
        description="不自然类别：emotion_unnatural(语气情绪违和) / fake_hype(过度亢奋假嗨) / flat_robotic(机械生硬) / whisper_broken(气声发虚破碎) / tts_glitch(吞字破音串音)",
    )
    reason: str = Field(
        description="听感上为什么判定该段本身不自然（此类段落不强调倍速/音量，留待人工选择性重抽 TTS）"
    )


class SyncIssueNote(BaseModel):
    seg_id: str = Field(description="涉及关键帧核查或移动拆分的片段 id")
    time_range: str = Field(description="调整后的屏幕时间范围，如 '14.62-17.32s'")
    severity: Literal["minor", "moderate", "major"] = Field(default="moderate")
    observation: str = Field(
        description="画面关键帧时间码与对应关键实词的原始对齐偏差说明"
    )
    ledger_root_cause: str = Field(
        default="",
        description="原词表坐标与画面动作帧秒数差值说明",
    )
    action_taken_or_suggested: str = Field(
        default="",
        description="本阶段执行的 move_clip / split_clip_at_word / trim_clip 参数或 dry-run 建议",
    )


class VisualSyncStageResult(BaseModel):
    overall_sync_verdict: Literal["tight", "minor_drift", "needs_fix"] = Field(
        default="tight",
        description="全片关键帧同步判定：tight(严丝合缝) / minor_drift(局部偏移已校准或轻微可接受) / needs_fix(仍存物理时长无法消化的冲突)",
    )
    sync_summary: str = Field(
        description="阶段一全片关键动作帧对轨总结与调整前后变化说明"
    )
    sync_issues: list[SyncIssueNote] = Field(
        default_factory=list,
        description="本阶段核查并调整（或 dry-run 建议调整）的关键帧对轨条目清单",
    )


class AudioPolishStageResult(BaseModel):
    audio_polish_summary: str = Field(
        description="完整听完配音混音后的整体听感流畅度、语速自然度与混音音量平衡总结"
    )
    polished_segments: list[ProblemSegment] = Field(
        default_factory=list,
        description="本阶段针对演绎自然段落实际执行的语速(pacing)或音量(volume)微调记录（或 dry-run 建议）",
    )
    unnatural_segments: list[UnnaturalSegmentItem] = Field(
        default_factory=list,
        description="语气情绪本身违和或存在 TTS 生成瑕疵的段落汇总（此类段落不微调语速和音量，供人工选择性重抽 TTS；若全片自然则为空列表）",
    )


class EditorReviewResult(BaseModel):
    overall_sync_verdict: Literal["tight", "minor_drift", "needs_fix"] = Field(
        default="tight"
    )
    sync_summary: str
    audio_polish_summary: str
    problem_segments: list[ProblemSegment] = Field(default_factory=list)
    unnatural_segments: list[UnnaturalSegmentItem] = Field(default_factory=list)


MAX_ZOOM_CALLS = 5
_WINDOWS_CONSOLAS = Path("C:/Windows/Fonts/consola.ttf")


@dataclass
class EditorDeps:
    project_dir: Path
    build_dir: Path
    review_dir: Path
    edl: dict[str, Any]
    dry_run: bool = False
    initial_edl: dict[str, Any] | None = None
    video_file_uri: str | None = None
    audio_duration: float = 0.0
    verbose: bool = False
    zoom_count: int = 0
    zoom_windows: list[dict[str, float]] = field(default_factory=list)

    def __post_init__(self) -> None:
        if self.initial_edl is None:
            self.initial_edl = copy.deepcopy(self.edl)
        if not self.audio_duration:
            self.audio_duration = float(self.edl.get("audio_duration") or 0.0)


def _tool_error(exc: Exception) -> dict[str, Any]:
    return {"error": str(exc)}


def _dry_run_result(op: str, **preview_params: Any) -> dict[str, Any]:
    return {
        "dry_run": True,
        "op": op,
        "would_apply": preview_params,
        "message": "当前为 dry-run 只读审片模式，未修改 EDL；请将该精确参数写入阶段报告的建议字段中。",
    }


def _build_google_model_settings(
    settings: dict[str, Any] | None,
) -> GoogleModelSettings | None:
    if not settings:
        return None
    tier = str(settings.get("editor_service_tier") or "default")
    thinking = str(
        settings.get("editor_thinking_level")
        or settings.get("thinking_level")
        or "medium"
    )
    return GoogleModelSettings(service_tier=tier, thinking=thinking)


def create_visual_sync_agent(
    model: Any = None,
    *,
    guide: str | None = None,
    settings: dict[str, Any] | None = None,
) -> Agent[EditorDeps, VisualSyncStageResult]:
    """创建阶段一纯视觉关键帧对轨 Agent（仅暴露画面 10fps 展开与时间轴位置工具，不暴露倍速/音量）。"""
    guide = guide or (PROMPTS_DIR / "editor_stage1_sync_guide.md").read_text(
        encoding="utf-8"
    )
    agent: Agent[EditorDeps, VisualSyncStageResult] = Agent(
        model,
        deps_type=EditorDeps,
        output_type=VisualSyncStageResult,
        instructions=guide,
        model_settings=_build_google_model_settings(settings),
        retries=3,
    )

    @agent.output_validator
    def _validate_stage1_non_overlap(
        ctx: RunContext[EditorDeps], output: VisualSyncStageResult
    ) -> VisualSyncStageResult:
        if not ctx.deps.dry_run:
            overlaps = find_edl_overlaps(ctx.deps.edl)
            if overlaps:
                raise ModelRetry(
                    "阶段一提交失败：当前 EDL 存在负间距重叠片段（违反 gap >= 0 底线），"
                    "请调用 move_clip / trim_clip / reset_segment 消除重叠后再提交："
                    + json.dumps(overlaps, ensure_ascii=False)
                )
        return output

    @agent.tool
    def zoom_video_10fps(
        ctx: RunContext[EditorDeps],
        start_sec: float,
        end_sec: float,
    ) -> ToolReturn:
        """将已上传无声时间码视频的 [start_sec, end_sec] 区间（建议 2.0~8.0 秒）按 10fps（0.10s/帧）展开以读取精确关键帧秒数，单场限最多 5 次。"""
        s = round(max(0.0, float(start_sec)), 2)
        max_end = ctx.deps.audio_duration if ctx.deps.audio_duration > 0 else s + 10.0
        e = round(min(max_end, float(end_sec)), 2)
        if e - s < 0.8 or e - s > 12.0:
            return ToolReturn(
                return_value="zoom_video_10fps 窗口长度须在 0.8~12.0 秒之间（聚焦关键动作前后数秒即可）。"
            )
        if ctx.deps.zoom_count >= MAX_ZOOM_CALLS:
            return ToolReturn(
                return_value=(
                    f"已达到 10fps 局部展开上限（{MAX_ZOOM_CALLS}/{MAX_ZOOM_CALLS} 次），"
                    "请直接依据已有时间码与词表完成位置微调并提交阶段一结果。"
                )
            )
        ctx.deps.zoom_count += 1
        ctx.deps.zoom_windows.append({"start_sec": s, "end_sec": e, "fps": 10})
        if ctx.deps.verbose:
            print(
                f"[editor:stage1] zoom_video_10fps #{ctx.deps.zoom_count}/{MAX_ZOOM_CALLS}: {s:.2f}s -> {e:.2f}s",
                flush=True,
            )
        if ctx.deps.video_file_uri:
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
                return_value=(
                    f"已按 10fps（每帧 0.10s）展开视频窗口 {s:.2f}s ~ {e:.2f}s "
                    f"(#{ctx.deps.zoom_count}/{MAX_ZOOM_CALLS})，请读取画面左上角时间码水印确定关键动作帧秒数。"
                ),
                content=[
                    f"10fps 局部时间码画面 ({s:.2f}s ~ {e:.2f}s)：",
                    part,
                ],
            )
        return ToolReturn(
            return_value=(
                f"[offline_test] zoom_video_10fps #{ctx.deps.zoom_count}: {s:.2f}s ~ {e:.2f}s @ 10fps"
            )
        )

    @agent.tool
    def move_clip(
        ctx: RunContext[EditorDeps],
        clip_id: str,
        new_placed_start: float,
        reason: str,
        anchor_word_idx: int = 0,
    ) -> dict[str, Any]:
        """平移片段起点秒数（new_placed_start = 目标动作帧秒数 - 关键实词 clip_offset），并记录对齐的关键实词索引 anchor_word_idx。"""
        if ctx.deps.dry_run:
            return _dry_run_result(
                "move_clip",
                clip_id=clip_id,
                new_placed_start=new_placed_start,
                anchor_word_idx=anchor_word_idx,
                reason=reason,
            )
        try:
            res = edl_move_clip(
                ctx.deps.edl,
                clip_id,
                new_placed_start,
                anchor_word_idx=anchor_word_idx,
                reason=reason,
            )
            if ctx.deps.verbose:
                print(
                    f"[editor:stage1] move_clip({clip_id} -> {res['clip']['placed_start']:.3f}s, "
                    f"anchor_idx={res['anchor_word_idx']}, gap_prev={res['gap_prev_sec']}, gap_next={res['gap_next_sec']})",
                    flush=True,
                )
            return res
        except EdlError as exc:
            return _tool_error(exc)

    @agent.tool
    def split_clip_at_word(
        ctx: RunContext[EditorDeps],
        clip_id: str,
        split_before_word_idx: int,
        reason: str,
    ) -> dict[str, Any]:
        """在指定词索引 split_before_word_idx 之前将片段无损一分为二（用于单句跨停顿分别对准两个画面动作帧）。"""
        if ctx.deps.dry_run:
            return _dry_run_result(
                "split_clip_at_word",
                clip_id=clip_id,
                split_before_word_idx=split_before_word_idx,
                reason=reason,
            )
        try:
            left, right = edl_split_clip(
                ctx.deps.edl,
                clip_id,
                split_before_word_idx,
                wav_root=ctx.deps.build_dir,
                reason=reason,
            )
            if ctx.deps.verbose:
                print(
                    f"[editor:stage1] split_clip_at_word({clip_id}, word_idx={split_before_word_idx}) -> {left}, {right}",
                    flush=True,
                )
            return {
                "left": _compact_clip_view(ctx.deps.edl, left),
                "right": _compact_clip_view(ctx.deps.edl, right),
            }
        except EdlError as exc:
            return _tool_error(exc)

    @agent.tool
    def trim_clip(
        ctx: RunContext[EditorDeps],
        clip_id: str,
        new_source_in: float | None,
        new_source_out: float | None,
        reason: str,
    ) -> dict[str, Any]:
        """仅在两段紧邻轻微撞车时微裁片段纯静音头/尾（底层硬锁严禁裁进首尾实词）。"""
        if ctx.deps.dry_run:
            return _dry_run_result(
                "trim_clip",
                clip_id=clip_id,
                new_source_in=new_source_in,
                new_source_out=new_source_out,
                reason=reason,
            )
        try:
            edl_trim_clip(
                ctx.deps.edl,
                clip_id,
                new_source_in,
                new_source_out,
                reason=reason,
            )
            return _compact_clip_view(ctx.deps.edl, clip_id)
        except EdlError as exc:
            return _tool_error(exc)

    @agent.tool
    def inspect_clip(ctx: RunContext[EditorDeps], clip_id: str) -> dict[str, Any]:
        """查询单个片段当前最新的逐词屏幕秒数、clip_offset 与前后间距。"""
        try:
            return _compact_clip_view(ctx.deps.edl, clip_id)
        except EdlError as exc:
            return _tool_error(exc)

    @agent.tool
    def reset_segment(
        ctx: RunContext[EditorDeps],
        seg_id: str,
        reason: str,
    ) -> dict[str, Any]:
        """将该 seg_id 下的所有片段一键回滚到初剪状态。"""
        if ctx.deps.dry_run:
            return _dry_run_result("reset_segment", seg_id=seg_id, reason=reason)
        try:
            assert ctx.deps.initial_edl is not None
            restored = edl_reset_segment(
                ctx.deps.edl, ctx.deps.initial_edl, seg_id, reason=reason
            )
            return {
                "restored_clip_ids": [str(c["clip_id"]) for c in restored],
                "count": len(restored),
            }
        except EdlError as exc:
            return _tool_error(exc)

    return agent


def create_audio_polish_agent(
    model: Any = None,
    *,
    guide: str | None = None,
    settings: dict[str, Any] | None = None,
) -> Agent[EditorDeps, AudioPolishStageResult]:
    """创建阶段二纯听觉语速/音量微调与不自然段落筛查 Agent（仅暴露 0.90~1.10 倍速与音量工具）。"""
    guide = guide or (PROMPTS_DIR / "editor_stage2_audio_guide.md").read_text(
        encoding="utf-8"
    )
    agent: Agent[EditorDeps, AudioPolishStageResult] = Agent(
        model,
        deps_type=EditorDeps,
        output_type=AudioPolishStageResult,
        instructions=guide,
        model_settings=_build_google_model_settings(settings),
        retries=3,
    )

    @agent.output_validator
    def _validate_stage2_non_overlap(
        ctx: RunContext[EditorDeps], output: AudioPolishStageResult
    ) -> AudioPolishStageResult:
        if not ctx.deps.dry_run:
            overlaps = find_edl_overlaps(ctx.deps.edl)
            if overlaps:
                raise ModelRetry(
                    "阶段二提交失败：语速调整引发了相邻片段负间距重叠，请调高对应片段 tempo 或调用 reset_audio_params 恢复："
                    + json.dumps(overlaps, ensure_ascii=False)
                )
        return output

    @agent.tool
    def set_clip_tempo(
        ctx: RunContext[EditorDeps],
        clip_id: str,
        tempo: float,
        reason: str,
    ) -> dict[str, Any]:
        """微调单片段语速（硬锁 0.90~1.10，仅限演绎自然但说话本身过慢/过快时使用；若段落语气本身不自然请勿调用）。"""
        if ctx.deps.dry_run:
            return _dry_run_result(
                "set_clip_tempo",
                clip_id=clip_id,
                tempo=tempo,
                reason=reason,
            )
        try:
            edl_set_tempo(
                ctx.deps.edl,
                clip_id,
                tempo,
                preserve_anchor=True,
                prevent_overlap=True,
                reason=reason,
            )
            view = _compact_clip_view(ctx.deps.edl, clip_id)
            if ctx.deps.verbose:
                print(
                    f"[editor:stage2] set_clip_tempo({clip_id} -> {tempo:.2f}x, "
                    f"gap_prev={view['gap_prev_sec']}, gap_next={view['gap_next_sec']})",
                    flush=True,
                )
            return view
        except EdlError as exc:
            return _tool_error(exc)

    @agent.tool
    def set_clip_gain(
        ctx: RunContext[EditorDeps],
        clip_id: str,
        gain_db: float,
        reason: str,
    ) -> dict[str, Any]:
        """微调单片段独立音量增益（硬锁 -12.0~+12.0 dB，仅限演绎自然但混音听感偏虚听不清或突兀炸耳时使用）。"""
        if ctx.deps.dry_run:
            return _dry_run_result(
                "set_clip_gain",
                clip_id=clip_id,
                gain_db=gain_db,
                reason=reason,
            )
        try:
            clip = edl_set_gain(ctx.deps.edl, clip_id, gain_db, reason=reason)
            if ctx.deps.verbose:
                print(
                    f"[editor:stage2] set_clip_gain({clip_id} -> {clip['gain_db']:+.2f} dB)",
                    flush=True,
                )
            return {
                "clip_id": str(clip["clip_id"]),
                "gain_db": clip["gain_db"],
                "tempo": clip["tempo"],
            }
        except EdlError as exc:
            return _tool_error(exc)

    @agent.tool
    def reset_audio_params(
        ctx: RunContext[EditorDeps],
        clip_id: str,
        reason: str,
    ) -> dict[str, Any]:
        """将该片段的倍速与音量恢复为阶段一对轨后的默认状态（tempo=1.0x, gain_db=0.0dB）。"""
        if ctx.deps.dry_run:
            return _dry_run_result(
                "reset_audio_params", clip_id=clip_id, reason=reason
            )
        try:
            edl_reset_audio_params(ctx.deps.edl, clip_id, reason=reason)
            return _compact_clip_view(ctx.deps.edl, clip_id)
        except EdlError as exc:
            return _tool_error(exc)

    return agent


def _clip_script_text(clip: dict[str, Any]) -> str:
    return str(clip.get("en") or clip.get("zh") or "").strip()


def _compact_clip_view(edl: dict[str, Any], clip_id: str) -> dict[str, Any]:
    """返回含逐词 clip_offset 与屏幕起止秒数的紧凑片段视图。"""
    inspected = edl_inspect_clip(edl, clip_id)
    clip = inspected["clip"]
    src_in = float(clip["source_in_sec"])
    tempo = max(0.1, float(clip["tempo"]))
    words_compact = [
        {
            "idx": int(w["idx"]),
            "w": str(w["word"]),
            "clip_offset": round((float(w["clip_rel_start"]) - src_in) / tempo, 3),
            "screen": [w["screen_start"], w["screen_end"]],
        }
        for w in inspected["words"]
    ]
    return {
        "clip_id": str(clip["clip_id"]),
        "seg_id": str(clip.get("seg_id") or clip["clip_id"]),
        "placed_start": clip["placed_start"],
        "placed_end": inspected["placed_end_sec"],
        "source_in_sec": clip["source_in_sec"],
        "source_out_sec": clip["source_out_sec"],
        "wav_total_dur": clip["wav_total_dur"],
        "anchor_word_idx": int(clip.get("anchor_word_idx") or 0),
        "tempo": clip["tempo"],
        "gain_db": clip["gain_db"],
        "gap_prev_sec": inspected["gap_prev_sec"],
        "gap_next_sec": inspected["gap_next_sec"],
        "text": _clip_script_text(clip),
        "words": words_compact,
    }


def build_stage1_visual_ledger(edl: dict[str, Any]) -> dict[str, Any]:
    """构建阶段一首包全量词级时间戳词表（无需调 inspect_clip 即可直接算准关键实词平移量）。"""
    clips_out = [
        _compact_clip_view(edl, str(clip["clip_id"]))
        for clip in (edl.get("clips") or [])
    ]
    return {
        "video_duration_sec": edl.get("audio_duration"),
        "clip_count": len(clips_out),
        "formula_hint": "若要让某关键实词 w 精准落在画面时间码 T_frame 秒，调用 move_clip(clip_id, new_placed_start = round(T_frame - w.clip_offset, 3), anchor_word_idx = w.idx)",
        "clips": clips_out,
    }


def _measure_clip_acoustics_on_timeline(
    edl: dict[str, Any],
    calibrated_timeline: np.ndarray,
) -> dict[str, dict[str, float]]:
    """在阶段一对轨并完成整轨峰值校准后，实测每个片段的实际 RMS / Peak / 相对全片中位数 dB。"""
    stats: dict[str, dict[str, float]] = {}
    rms_values: list[float] = []
    for clip in edl.get("clips") or []:
        cid = str(clip["clip_id"])
        p_start = float(clip["placed_start"])
        dur = max(
            0.0, float(clip["source_out_sec"]) - float(clip["source_in_sec"])
        ) / max(0.1, float(clip["tempo"]))
        s0 = max(0, int(round(p_start * SR)))
        s1 = min(len(calibrated_timeline), int(round((p_start + dur) * SR)))
        seg = calibrated_timeline[s0:s1]
        if seg.size == 0:
            stats[cid] = {"rms_db": -60.0, "peak_db": -60.0, "rel_db": -20.0}
            continue
        peak = float(np.max(np.abs(seg)))
        active = seg[np.abs(seg) > 10.0 ** (-50.0 / 20.0)]
        target = active if active.size >= int(0.02 * SR) else seg
        rms = float(np.sqrt(np.mean(np.square(target)))) if target.size else 0.0
        rms_db = round(20.0 * math.log10(max(rms, 1e-6)), 2)
        peak_db = round(20.0 * math.log10(max(peak, 1e-6)), 2)
        stats[cid] = {"rms_db": rms_db, "peak_db": peak_db, "rel_db": 0.0}
        if rms > 1e-5:
            rms_values.append(rms_db)

    median_rms = float(np.median(rms_values)) if rms_values else -20.0
    for cid, item in stats.items():
        item["rel_db"] = round(item["rms_db"] - median_rms, 2)
    return stats


def build_stage2_audio_ledger(
    edl: dict[str, Any],
    measured_acoustics: dict[str, dict[str, float]],
) -> dict[str, Any]:
    """构建阶段二全片声学响度与语速数据表（不含原片对比项，附每句安全减速下限 min_safe_tempo）。"""
    clips_out: list[dict[str, Any]] = []
    for clip in edl.get("clips") or []:
        cid = str(clip["clip_id"])
        inspected = edl_inspect_clip(edl, cid)
        p_start = float(clip["placed_start"])
        p_end = float(inspected["placed_end_sec"])
        dur = max(0.05, p_end - p_start)
        words = inspected["words"]
        anchor_idx = min(
            max(0, int(clip.get("anchor_word_idx") or 0)),
            max(0, len(words) - 1),
        )
        anchor_word = words[anchor_idx]["word"] if words else ""
        ac = measured_acoustics.get(cid) or {}
        clips_out.append(
            {
                "clip_id": cid,
                "seg_id": str(clip.get("seg_id") or cid),
                "screen_range": [round(p_start, 3), round(p_end, 3)],
                "duration_sec": round(dur, 3),
                "token_count": len(words),
                "wps": round(len(words) / dur, 2) if words else 0.0,
                "rms_db": ac.get("rms_db", clip.get("en_rms_db")),
                "peak_db": ac.get("peak_db"),
                "rel_db": ac.get("rel_db", clip.get("en_rel_db")),
                "gap_prev_sec": inspected["gap_prev_sec"],
                "gap_next_sec": inspected["gap_next_sec"],
                "min_safe_tempo": compute_min_safe_tempo(
                    edl, cid, preserve_anchor=True
                ),
                "tempo_bounds": [TEMPO_MIN, TEMPO_MAX],
                "anchor_word": f"#{anchor_idx}:{anchor_word}" if anchor_word else None,
                "text": _clip_script_text(clip),
            }
        )
    return {
        "audio_duration_sec": edl.get("audio_duration"),
        "clip_count": len(clips_out),
        "clips": clips_out,
    }


def _build_visual_timecode_video(
    project_dir: Path,
    review_dir: Path,
    *,
    force: bool = False,
) -> Path:
    """生成一份无声 10fps、短边 360p、左上角带 0.01s 精确时间码水印的视觉对轨底片。"""
    out_mp4 = review_dir / "visual_timecode_10fps.mp4"
    if out_mp4.is_file() and not force:
        return out_mp4

    project = ensure_project(project_dir)
    media = project.get("media") or {}
    video_info = media.get("video_only") or {}
    if not video_info:
        raise EditorAgentError("project.json 缺少 media.video_only")
    video_path = abs_path(project_dir, video_info["path"])
    if not video_path.is_file():
        raise EditorAgentError(f"无声源视频不存在: {video_path}")

    review_dir.mkdir(parents=True, exist_ok=True)
    scale_expr = "scale='if(gt(iw,ih),-2,360)':'if(gt(iw,ih),360,-2)',fps=10"
    if _WINDOWS_CONSOLAS.is_file():
        font_opt = "fontfile='C\\:/Windows/Fonts/consola.ttf':"
    else:
        font_opt = ""
    drawtext_expr = (
        f"drawtext={font_opt}"
        "text='%{eif\\:t\\:d}.%{eif\\:mod(t*100\\,100)\\:d\\:2}s':"
        "x=10:y=10:fontsize=22:fontcolor=white:box=1:boxcolor=black@0.78:boxborderw=5"
    )
    vf = f"{scale_expr},{drawtext_expr}"

    ffmpeg = resolve_tool("ffmpeg")
    run(
        [
            ffmpeg,
            "-y",
            "-hide_banner",
            "-nostdin",
            "-i",
            str(video_path),
            "-an",
            "-vf",
            vf,
            "-c:v",
            "libx264",
            "-preset",
            "veryfast",
            "-crf",
            "30",
            "-pix_fmt",
            "yuv420p",
            "-movflags",
            "+faststart",
            str(out_mp4),
        ],
        timeout=600,
    )
    return out_mp4


def _render_stage1_mix_and_acoustics(
    project_dir: Path,
    build_dir: Path,
    review_dir: Path,
    edl: dict[str, Any],
) -> tuple[Path, dict[str, dict[str, float]]]:
    """阶段一完成后，快速合成全片人声与闪避背景音效供阶段二完整试听，并返回每句实测响度。"""
    stage1_audio_dir = review_dir / "stage1_audio"
    stage1_audio_dir.mkdir(parents=True, exist_ok=True)

    assembled = assemble_edl_timeline(edl, project_dir, build_dir=build_dir)
    cal = assembled["timeline_calibrated"]
    acoustics = _measure_clip_acoustics_on_timeline(edl, cal)

    voice_wav = stage1_audio_dir / "stage1_voice_calibrated.wav"
    voice_mp3 = stage1_audio_dir / "stage1_voice_calibrated.mp3"
    sf.write(str(voice_wav), cal, SR, subtype="PCM_16")
    encode_wav_to_mp3(voice_wav, voice_mp3, bitrate="192k", timeout=180)

    project = ensure_project(project_dir)
    media = project.get("media") or {}
    sfx_info = media.get("track2_3_sfx") or media.get("track2_sfx")
    sfx_path = abs_path(project_dir, sfx_info["path"]) if sfx_info else None
    duck_cfg = resolve_ducking_config(project)
    mix = mix_voice_with_sfx(
        stage1_audio_dir / "mix",
        voice_wav,
        voice_mp3,
        sfx_path=sfx_path,
        ducking=duck_cfg,
    )
    return mix["mix_mp3"], acoustics


def _run_agent_with_retry(
    agent: Agent[EditorDeps, Any],
    parts: list[Any],
    *,
    base_edl: dict[str, Any],
    initial_edl: dict[str, Any],
    project_dir: Path,
    build_dir: Path,
    review_dir: Path,
    dry_run: bool,
    video_file_uri: str | None,
    is_live_google: bool,
    settings: dict[str, Any] | None,
    stage_label: str,
) -> tuple[Any, EditorDeps, float]:
    started = time.time()
    max_attempts = 4 if is_live_google else 1
    call_settings = _build_google_model_settings(settings) if is_live_google else None

    for attempt in range(1, max_attempts + 1):
        deps = EditorDeps(
            project_dir=project_dir,
            build_dir=build_dir,
            review_dir=review_dir,
            edl=copy.deepcopy(base_edl),
            initial_edl=copy.deepcopy(initial_edl),
            dry_run=dry_run,
            video_file_uri=video_file_uri,
            verbose=is_live_google,
        )
        try:
            res = agent.run_sync(
                parts,
                deps=deps,
                model_settings=call_settings,
                timeout=600,
            )
            return res, deps, round(time.time() - started, 2)
        except ModelHTTPError as exc:
            if exc.status_code in (429, 500, 502, 503, 504) and attempt < max_attempts:
                wait_s = min(45, 8 * attempt)
                print(
                    f"[editor:{stage_label}] HTTP {exc.status_code}，{wait_s}s 后重试 ({attempt}/{max_attempts})...",
                    flush=True,
                )
                time.sleep(wait_s)
                continue
            raise
        except Exception as exc:
            if (
                is_live_google
                and is_transient_network_error(exc)
                and attempt < max_attempts
            ):
                wait_s = min(45, 8 * attempt)
                print(
                    f"[editor:{stage_label}] 网络瞬断 ({type(exc).__name__}: {exc})，{wait_s}s 后重试 ({attempt}/{max_attempts})...",
                    flush=True,
                )
                time.sleep(wait_s)
                continue
            raise
    raise EditorAgentError(f"阶段 {stage_label} 重试耗尽仍未成功")


def _merge_stage_results(
    stage1_out: VisualSyncStageResult,
    stage2_out: AudioPolishStageResult,
) -> EditorReviewResult:
    merged_problems: list[ProblemSegment] = [
        ProblemSegment(
            seg_id=item.seg_id,
            time_range=item.time_range,
            issue_type="sync",
            severity=item.severity,
            observation=item.observation,
            ledger_root_cause=item.ledger_root_cause,
            action_taken_or_suggested=item.action_taken_or_suggested,
        )
        for item in stage1_out.sync_issues
    ]
    merged_problems.extend(stage2_out.polished_segments)
    return EditorReviewResult(
        overall_sync_verdict=stage1_out.overall_sync_verdict,
        sync_summary=stage1_out.sync_summary,
        audio_polish_summary=stage2_out.audio_polish_summary,
        problem_segments=merged_problems,
        unnatural_segments=stage2_out.unnatural_segments,
    )


def _render_unnatural_markdown(
    build_name: str,
    created_at: str,
    model_name: str,
    items: list[dict[str, Any]],
) -> str:
    seg_ids = [str(x.get("seg_id")) for x in items if x.get("seg_id")]
    lines = [
        f"# 需选择性重新生成 TTS 的不自然段落汇总: {build_name}",
        "",
        f"- 时间：`{created_at}`",
        f"- 审听模型：`{model_name}`",
        f"- 待重抽段落数量：`{len(items)}`",
        f"- 待重抽 `seg_id` 列表：`{seg_ids}`",
        "",
        "> 说明：以下段落因语气情绪违和或 TTS 发音瑕疵被标记，剪辑 Agent 已遵循规则**未对其强行微调语速或音量**，供后续选择性重抽 TTS。",
        "",
    ]
    if not items:
        lines.append("当前全片配音语气与音质自然，未发现需重抽 TTS 的不自然段落。")
    else:
        lines.extend(
            [
                "| 片段 ID | 成片时间区间 | 问题类别 | 对应台词 | 不自然听感原因 |",
                "| :-: | :--- | :-: | :--- | :--- |",
            ]
        )
        for item in items:
            txt = str(item.get("text", "")).replace("|", "\\|").replace("\n", " ")
            rsn = str(item.get("reason", "")).replace("|", "\\|").replace("\n", " ")
            lines.append(
                f"| `{item.get('seg_id')}` | {item.get('time_range')} | "
                f"`{item.get('category')}` | {txt} | {rsn} |"
            )
    lines.append("")
    return "\n".join(lines)


def _render_qa_markdown(qa: dict[str, Any]) -> str:
    result = qa.get("result") or {}
    s1_usage = (qa.get("stage1") or {}).get("usage") or {}
    s2_usage = (qa.get("stage2") or {}).get("usage") or {}
    lines = [
        f"# 渐进式两阶段剪辑报告: {qa.get('build', '')}",
        "",
        f"- 时间：`{qa.get('created_at')}`",
        f"- 模式：`{'dry-run（只审不改）' if qa.get('dry_run') else 'live-edit（两阶段渐进精修）'}`",
        f"- 模型：`{qa.get('model', 'test')}` / tier `{qa.get('service_tier', '—')}` / thinking `{qa.get('thinking_level', '—')}`",
        f"- 总耗时：`{qa.get('elapsed_sec', '—')}s`（阶段一视觉对轨 `{qa.get('stage1', {}).get('elapsed_sec', '—')}s` + 阶段二听觉精调 `{qa.get('stage2', {}).get('elapsed_sec', '—')}s`）",
        f"- 阶段一 10fps 展开次数：`{qa.get('zoom_count', 0)}` 次 | 总剪辑动作：`{qa.get('edit_count', 0)}` 步（阶段一 `{qa.get('stage1', {}).get('edit_count', 0)}` 步 + 阶段二 `{qa.get('stage2', {}).get('edit_count', 0)}` 步）",
        f"- Tokens：阶段一 `in={s1_usage.get('input_tokens', '?')}, out={s1_usage.get('output_tokens', '?')}` | 阶段二 `in={s2_usage.get('input_tokens', '?')}, out={s2_usage.get('output_tokens', '?')}`",
        "",
        f"## 一、阶段一：关键帧视觉对轨总结（判定：`{result.get('overall_sync_verdict', '—')}`）",
        "",
        str(result.get("sync_summary", "")),
        "",
        "## 二、阶段二：全片听感语速与音量精调总结",
        "",
        str(result.get("audio_polish_summary", "")),
        "",
        "## 三、对轨与微调片段明细",
        "",
    ]
    problems = result.get("problem_segments") or []
    if not problems:
        lines.append("- 全片画面同步与语速音量均无需额外微调。")
    else:
        lines.extend(
            [
                "| 片段 ID | 时间区间 | 类型 / 级别 | 现象描述 | 根因定位 | 执行动作或建议 |",
                "| :-: | :--- | :-: | :--- | :--- | :--- |",
            ]
        )
        for p in problems:
            obs = str(p.get("observation", "")).replace("|", "\\|").replace("\n", " ")
            cause = (
                str(p.get("ledger_root_cause", ""))
                .replace("|", "\\|")
                .replace("\n", " ")
            )
            act = (
                str(p.get("action_taken_or_suggested", ""))
                .replace("|", "\\|")
                .replace("\n", " ")
            )
            lines.append(
                f"| `{p.get('seg_id')}` | {p.get('time_range')} | "
                f"`{p.get('issue_type')}` / `{p.get('severity')}` | "
                f"{obs} | {cause} | {act} |"
            )

    lines.extend(
        [
            "",
            "## 四、不自然段落汇总（已同步生成独立文件 `unnatural_segments.md`）",
            "",
        ]
    )
    unnatural = result.get("unnatural_segments") or []
    if not unnatural:
        lines.append("- 未发现语气情绪本身违和或 TTS 发音损坏的段落。")
    else:
        for item in unnatural:
            lines.append(
                f"- **`seg {item.get('seg_id')}`** ({item.get('time_range')}, `{item.get('category')}`)：{item.get('reason')}"
            )

    lines.extend(["", "## 五、两阶段 EDL 剪辑动作账本（Edit History）", ""])
    edits = [
        e
        for e in (qa.get("edit_history") or [])
        if e.get("actor") == "editor_agent"
    ]
    if not edits:
        lines.append("- 本轮未修改 EDL。")
    else:
        for item in edits:
            lines.append(
                f"- `{item.get('op')}` target=`{item.get('clip_id')}` "
                f"params=`{json.dumps(item.get('params', {}), ensure_ascii=False)}`："
                f"{item.get('reason', '')}"
            )

    artifacts = qa.get("artifacts") or {}
    if artifacts:
        lines.extend(["", "## 六、留档产物路径", ""])
        for k, v in artifacts.items():
            if v:
                lines.append(f"- `{k}`: `{v}`")
    lines.append("")
    return "\n".join(lines)


def run_editor_agent(
    project_dir: Path,
    *,
    build_name: str,
    dry_run: bool = False,
    force: bool = False,
    model: Any | None = None,
    stage1_model: Any | None = None,
    stage2_model: Any | None = None,
) -> dict[str, Any]:
    """执行渐进式两阶段精剪：Stage 1 纯画面+词表关键帧对轨 -> Stage 2 纯音频语速/音量微调与不自然段落汇总。"""
    project_dir = project_dir.resolve()
    project = ensure_project(project_dir)
    build_dir = project_dir / "output" / build_name
    if not build_dir.is_dir():
        raise EditorAgentError(f"找不到 build: {build_dir}")
    review_dir = build_dir / "07_agent_review"
    qa_json_path = review_dir / "qa_report.json"
    qa_md_path = review_dir / "qa_report.md"
    unnatural_json_path = review_dir / "unnatural_segments.json"
    unnatural_md_path = review_dir / "unnatural_segments.md"

    if qa_json_path.is_file() and not force:
        existing = load_json(qa_json_path)
        if bool(existing.get("dry_run")) == bool(dry_run):
            summary_out = {
                "review_dir": str(review_dir),
                "qa_report_json": str(qa_json_path),
                "qa_report_md": str(qa_md_path),
                "unnatural_segments_json": str(unnatural_json_path),
                "unnatural_segments_md": str(unnatural_md_path),
                "visual_timecode_mp4": str(
                    (existing.get("artifacts") or {}).get("visual_timecode_mp4", "")
                ),
                "zoom_count": existing.get("zoom_count", 0),
                "edit_count": existing.get("edit_count", 0),
                "dry_run": dry_run,
                "reused": True,
                "artifacts": existing.get("artifacts") or {},
            }
            _persist_review_metadata(
                project_dir, project, build_dir, build_name, summary_out
            )
            return summary_out

    edl_path = build_dir / "04_timeline_aligned" / "timeline_edl.json"
    if not edl_path.is_file():
        raise EditorAgentError(
            f"找不到 EDL: {edl_path}；请先运行 tts 生成 timeline_edl.json"
        )
    initial_edl = load_json(edl_path)
    review_dir.mkdir(parents=True, exist_ok=True)

    s1_guide_path = PROMPTS_DIR / "editor_stage1_sync_guide.md"
    s2_guide_path = PROMPTS_DIR / "editor_stage2_audio_guide.md"
    for p in (s1_guide_path, s2_guide_path):
        if not p.is_file():
            raise EditorAgentError(f"缺少阶段提示词文件: {p}")
    s1_guide = s1_guide_path.read_text(encoding="utf-8")
    s2_guide = s2_guide_path.read_text(encoding="utf-8")

    total_t0 = time.time()
    visual_mp4 = _build_visual_timecode_video(project_dir, review_dir, force=force)

    settings: dict[str, Any] | None = None
    model_name = "injected_model"
    used_tier = "test"
    thinking_level = "medium"
    is_live_google = model is None and stage1_model is None and stage2_model is None
    files_cache_path = project_dir / ".gemini_files_cache.json"
    video_file_uri: str | None = None

    if is_live_google:
        settings = load_gemini_settings()
        if not settings.get("api_key"):
            raise EditorAgentError("GEMINI_API_KEY 未设置，无法启动剪辑 Agent")
        apply_https_proxy(settings.get("https_proxy"))
        model_name = str(settings.get("editor_model") or "gemini-4-neon")
        used_tier = str(settings.get("editor_service_tier") or "default")
        thinking_level = str(settings.get("editor_thinking_level") or "medium")
        provider = GoogleProvider(api_key=str(settings["api_key"]))
        live_model = GoogleModel(model_name, provider=provider)
        s1_model_use: Any = live_model
        s2_model_use: Any = live_model
        print(
            f"[editor] model={model_name} | tier={used_tier} | thinking={thinking_level} | "
            f"mode={'dry-run' if dry_run else 'progressive-2stage'}",
            flush=True,
        )
        video_file_uri = upload_or_reuse_gemini_file(
            visual_mp4,
            api_key=str(settings["api_key"]),
            mime_type="video/mp4",
            cache_path=files_cache_path,
            https_proxy=str(settings.get("https_proxy") or "") or None,
        )
    else:
        s1_model_use = stage1_model or model
        s2_model_use = stage2_model or model

    # ==================== 阶段一：纯画面 + 全量词级时间戳词表对轨 ====================
    s1_agent = create_visual_sync_agent(
        s1_model_use, guide=s1_guide, settings=settings
    )
    stage1_ledger = build_stage1_visual_ledger(initial_edl)
    s1_banner = (
        "【当前模式：dry_run=True（只审不改）】请勿调用写工具修改 EDL，但可调 zoom_video_10fps 查看关键动作帧时间码，并在 sync_issues 中给出精确修复参数。"
        if dry_run
        else "【当前模式：阶段一 视觉关键帧对轨】请对照 1fps 无声时间码视频与全量逐词时间戳表，用 zoom_video_10fps 展开关键动作帧（精确到 0.10s），将关键实词对准关键帧，非关键句保持不动，确保全片 gap >= 0 零重叠！"
    )
    s1_video_part: Any = (
        make_uploaded_part(
            video_file_uri,
            media_type="video/mp4",
            vendor_metadata={"fps": 1},
        )
        if video_file_uri
        else f"[offline_video_ref: {visual_mp4.name} @ initial 1fps]"
    )
    s1_parts: list[Any] = [
        s1_banner,
        "1. 全片无声时间码视频（10fps 底片，初始按 1fps 暴露供宏观定位；关键动作请调 zoom_video_10fps 展开 10fps 读左上角精确秒数）：",
        s1_video_part,
        "2. 全片逐句与逐词精确时间戳词表 JSON：\n"
        + json.dumps(stage1_ledger, ensure_ascii=False, indent=2),
    ]

    init_max_seq = max(
        [int(initial_edl.get("history_seq") or 0)]
        + [int(h.get("seq") or 0) for h in (initial_edl.get("edit_history") or [])]
    )
    s1_res, s1_deps, s1_elapsed = _run_agent_with_retry(
        s1_agent,
        s1_parts,
        base_edl=initial_edl,
        initial_edl=initial_edl,
        project_dir=project_dir,
        build_dir=build_dir,
        review_dir=review_dir,
        dry_run=dry_run,
        video_file_uri=video_file_uri,
        is_live_google=is_live_google,
        settings=settings,
        stage_label="stage1",
    )
    stage1_edl = s1_deps.edl
    s1_edits = [
        e
        for e in (stage1_edl.get("edit_history") or [])
        if int(e.get("seq") or 0) > init_max_seq and e.get("actor") == "editor_agent"
    ]
    stage1_edl_path = review_dir / "stage1_edl_synced.json"
    atomic_write_json(stage1_edl_path, stage1_edl)
    atomic_write_bytes(
        review_dir / "stage1_messages.bytes.json", s1_res.all_messages_json()
    )

    # ==================== 阶段衔接：合成对轨后混音并实测响度 ====================
    stage1_mix_mp3, measured_acoustics = _render_stage1_mix_and_acoustics(
        project_dir, build_dir, review_dir, stage1_edl
    )
    stage2_ledger = build_stage2_audio_ledger(stage1_edl, measured_acoustics)

    mix_file_uri: str | None = None
    if is_live_google and settings is not None:
        mix_file_uri = upload_or_reuse_gemini_file(
            stage1_mix_mp3,
            api_key=str(settings["api_key"]),
            mime_type="audio/mpeg",
            cache_path=files_cache_path,
            https_proxy=str(settings.get("https_proxy") or "") or None,
        )

    # ==================== 阶段二：纯音频完整试听 + 语速/音量精调 + 不自然段落汇总 ====================
    s2_agent = create_audio_polish_agent(
        s2_model_use, guide=s2_guide, settings=settings
    )
    s2_banner = (
        "【当前模式：dry_run=True（只审不改）】请先从头到尾完整听完 stage1_mix.mp3，不要调用写工具；将语气本身不自然的段落记入 unnatural_segments，将语速/音量微调建议记入 polished_segments。"
        if dry_run
        else "【当前模式：阶段二 听感语速/音量微调与不自然段落筛查】请先从头到尾完整听完一遍 stage1_mix.mp3！若某段语气情绪本身就不自然，请直接记入 unnatural_segments 且不要调整其语速和音量；仅对演绎本身自然但语速过慢/过快（限 [0.90, 1.10]）或混音听感过虚/炸耳的段落调用工具微调。"
    )
    s2_mix_part: Any = (
        make_uploaded_part(mix_file_uri, media_type="audio/mpeg")
        if mix_file_uri
        else f"[offline_audio_ref: {stage1_mix_mp3.name}]"
    )
    s2_parts: list[Any] = [
        s2_banner,
        "1. 阶段一对准画面后的完整配音成片混音 stage1_mix.mp3（请先完整听完一遍）：",
        s2_mix_part,
        "2. 全片逐句实测响度、语速与防撞最低安全倍速账本 JSON：\n"
        + json.dumps(stage2_ledger, ensure_ascii=False, indent=2),
    ]

    s1_max_seq = max(
        [int(stage1_edl.get("history_seq") or 0)]
        + [int(h.get("seq") or 0) for h in (stage1_edl.get("edit_history") or [])]
    )
    s2_res, s2_deps, s2_elapsed = _run_agent_with_retry(
        s2_agent,
        s2_parts,
        base_edl=stage1_edl,
        initial_edl=initial_edl,
        project_dir=project_dir,
        build_dir=build_dir,
        review_dir=review_dir,
        dry_run=dry_run,
        video_file_uri=None,
        is_live_google=is_live_google,
        settings=settings,
        stage_label="stage2",
    )
    final_edl = s2_deps.edl
    s2_edits = [
        e
        for e in (final_edl.get("edit_history") or [])
        if int(e.get("seq") or 0) > s1_max_seq and e.get("actor") == "editor_agent"
    ]
    all_edits = s1_edits + s2_edits
    atomic_write_bytes(
        review_dir / "stage2_messages.bytes.json", s2_res.all_messages_json()
    )

    merged_output = _merge_stage_results(s1_res.output, s2_res.output)
    total_elapsed = round(time.time() - total_t0, 2)
    created_ts = now_iso()

    unnatural_dump = [x.model_dump() for x in merged_output.unnatural_segments]
    atomic_write_json(
        unnatural_json_path,
        {
            "created_at": created_ts,
            "build": build_name,
            "model": model_name,
            "count": len(unnatural_dump),
            "re_tts_seg_ids": [str(x["seg_id"]) for x in unnatural_dump],
            "unnatural_segments": unnatural_dump,
        },
    )
    atomic_write_text(
        unnatural_md_path,
        _render_unnatural_markdown(build_name, created_ts, model_name, unnatural_dump),
    )

    artifacts: dict[str, str | None] = {
        "visual_timecode_mp4": str(visual_mp4),
        "edl_initial": str(edl_path),
        "stage1_edl_synced": str(stage1_edl_path),
        "stage1_mix_mp3": str(stage1_mix_mp3),
        "unnatural_segments_json": str(unnatural_json_path),
        "unnatural_segments_md": str(unnatural_md_path),
        "stage1_messages": str(review_dir / "stage1_messages.bytes.json"),
        "stage2_messages": str(review_dir / "stage2_messages.bytes.json"),
    }

    if all_edits and not dry_run:
        refined_root = review_dir / "timeline_edl_refined.json"
        atomic_write_json(refined_root, final_edl)
        refined_dir = review_dir / "refined"
        delivered = render_edl_deliverables(
            project_dir,
            final_edl,
            build_dir=build_dir,
            voice_dir=refined_dir,
            mix_dir=refined_dir / "mix",
            srt_path=refined_dir / "final.srt",
            final_mp4=refined_dir / "final.mp4",
            export_mp4=True,
        )
        artifacts.update(
            {
                "timeline_edl_refined": str(refined_root),
                "refined_voice_mp3": str(delivered["render"]["voice_calibrated_mp3"]),
                "refined_mix_mp3": str(delivered["mix"]["mix_mp3"]),
                "refined_srt": str(delivered["srt_path"]),
                "refined_mp4": (
                    str(delivered["final_mp4"])
                    if delivered["final_mp4"] is not None
                    else None
                ),
            }
        )

    qa = {
        "created_at": created_ts,
        "dry_run": dry_run,
        "build": build_name,
        "model": model_name,
        "service_tier": used_tier,
        "thinking_level": thinking_level,
        "elapsed_sec": total_elapsed,
        "zoom_count": s1_deps.zoom_count,
        "zoom_windows": s1_deps.zoom_windows,
        "stage1": {
            "elapsed_sec": s1_elapsed,
            "edit_count": len(s1_edits),
            "usage": usage_to_dict(s1_res),
        },
        "stage2": {
            "elapsed_sec": s2_elapsed,
            "edit_count": len(s2_edits),
            "usage": usage_to_dict(s2_res),
        },
        "result": merged_output.model_dump(),
        "edit_count": len(all_edits),
        "edit_history": final_edl.get("edit_history") or [],
        "artifacts": artifacts,
    }
    atomic_write_json(qa_json_path, qa)
    atomic_write_text(qa_md_path, _render_qa_markdown(qa))

    summary_out = {
        "review_dir": str(review_dir),
        "qa_report_json": str(qa_json_path),
        "qa_report_md": str(qa_md_path),
        "unnatural_segments_json": str(unnatural_json_path),
        "unnatural_segments_md": str(unnatural_md_path),
        "visual_timecode_mp4": str(visual_mp4),
        "zoom_count": s1_deps.zoom_count,
        "edit_count": len(all_edits),
        "dry_run": dry_run,
        "artifacts": artifacts,
    }
    _persist_review_metadata(project_dir, project, build_dir, build_name, summary_out)
    return summary_out


def _persist_review_metadata(
    project_dir: Path,
    project: dict[str, Any],
    build_dir: Path,
    build_name: str,
    summary_out: dict[str, Any],
) -> None:
    manifest_path = build_dir / "tts_manifest.json"
    if manifest_path.is_file():
        manifest = load_json(manifest_path)
        if manifest.get("agent_review") != summary_out:
            manifest["agent_review"] = summary_out
            atomic_write_json(manifest_path, manifest)
    builds = project.get("tts_builds") or {}
    if build_name in builds and builds[build_name].get("agent_review") != summary_out:
        builds[build_name]["agent_review"] = summary_out
        save_project(project_dir, project)
