from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, Field


class CreateProjectRequest(BaseModel):
    project_id: str = Field(description="新建工程 ID，仅限字母数字点下划线短横线")
    source_mkv: str | None = Field(default=None, description="可选：本地源 .mkv 绝对路径")


class CloneProjectRequest(BaseModel):
    new_project_id: str = Field(description="克隆后的新工程 ID")


class ProbePathRequest(BaseModel):
    path: str = Field(description="待探测的本地音视频路径")


class AutoIngestRequest(BaseModel):
    source_mkv: str | None = Field(default=None, description="源多轨 .mkv 路径（模式一）")
    from_stt_json: str | None = Field(default=None, description="可选：直接导入本地 STT JSON 跳过 API")
    keyterms: list[str] = Field(default_factory=list, description="可选：游戏专有名词列表")
    with_video: bool = Field(default=True, description="prep 阶段是否生成低清参考视频")
    force: bool = Field(default=False)


class ImportAudioIngestRequest(BaseModel):
    """直接导入音频文件跳过拆轨（甚至跳过 STT/分句）的预处理请求。"""

    audio_path: str = Field(description="本地音频文件路径（.wav / .mp3 / .m4a / .flac）")
    mode: Literal["source_zh", "final_dub"] = Field(
        default="source_zh",
        description="source_zh=作为原声人声轨跳过拆轨进入 STT/分句；final_dub=直接导入配音音频跳过前置进入时间轴/导出",
    )
    sfx_path: str | None = Field(default=None, description="可选：独立游戏音效轨路径")
    video_path: str | None = Field(default=None, description="可选：附带原视频或无声画面路径")
    from_stt_json: str | None = Field(default=None, description="可选：本地 STT JSON")
    keyterms: list[str] = Field(default_factory=list)
    with_video: bool = Field(default=False)
    build_name: str = Field(default="imported_audio", description="mode=final_dub 时的 build 名称")
    alignment_json: str | None = Field(default=None, description="可选：外部配音对应的 raw_dialogue_response.json")
    run_stt_pipeline: bool = Field(
        default=True,
        description="mode=source_zh 时是否自动串行运行 stt -> segment -> prep",
    )


class SegmentConfigRequest(BaseModel):
    silence: float | None = None
    soft_silence: float | None = None
    min_duration: float | None = None
    max_duration: float | None = None
    target_duration: float | None = None
    refresh_prep: bool = True
    with_video: bool = False


class SegmentEditRequest(BaseModel):
    """分句阶段人工逐句编辑请求（拆句 / 合并 / 词界微挪 / 文本时间编辑 / 删除）。"""

    op: Literal[
        "split",
        "merge_next",
        "shift_first_to_prev",
        "shift_last_to_next",
        "update",
        "delete",
    ]
    seg_id: int
    split_speech_idx: int | None = None
    split_char_idx: int | None = None
    zh: str | None = None
    start: float | None = None
    end: float | None = None


class DirectApiRequest(BaseModel):
    run_name: str = Field(description="导演运行版本名，如 v1")
    with_video: bool = True
    force: bool = False
    adopt_to_script: bool = Field(
        default=True,
        description="若 director/script.md 不存在或显式要求采纳，自动将 report.md 写入 script.md",
    )


class ScriptLinePayload(BaseModel):
    id: str
    delivery_note: str = ""
    en: str = ""
    stability: float | None = None


class SaveScriptRequest(BaseModel):
    lines: list[ScriptLinePayload]
    compile_cue: bool = True


class SubmitExampleRequest(BaseModel):
    """将当前工程台本按 project_id 提交（新建或更新）到文案范例库，并由 AI 自动打标签。"""

    title: str | None = None
    source_note: str = ""
    auto_tag: bool = True
    lines: list[ScriptLinePayload] | None = None


class TtsRunRequest(BaseModel):
    build_name: str | None = None
    run_name: str | None = None
    voice_id: str | None = None
    model_id: str | None = None
    seed: int | None = None
    stability: float | None = None
    tts_speed: float = 1.05
    base_tempo: float = 1.0
    export_mp4: bool = True
    force: bool = False
    agent_edit: bool = False


class ImportDubAudioRequest(BaseModel):
    """在阶段 4 直接导入外部配音音频，跳过 ElevenLabs TTS 合成。"""

    audio_path: str = Field(description="外部配音音频路径（.mp3 / .wav）")
    build_name: str = Field(default="imported_dub", description="生成的 build 目录名")
    alignment_json: str | None = Field(
        default=None,
        description="可选：匹配的 ElevenLabs response/alignment JSON；提供时自动走 tts_slice -> tts_edl 逐句对轨",
    )
    export_mp4: bool = True


class EditorReviewRequest(BaseModel):
    build_name: str
    dry_run: bool = False
    force: bool = False


class EdlOpRequest(BaseModel):
    source_variant: Literal["initial", "agent", "manual"] = "manual"
    op: Literal[
        "move",
        "batch_move_clips",
        "delete_clips",
        "split",
        "split_at_time",
        "trim",
        "set_tempo",
        "set_gain",
        "reset_segment",
        "reset_audio_params",
        "undo",
        "video_split",
        "video_move",
        "video_delete",
        "video_set_speed",
        "video_trim",
        "video_close_gap",
        "video_reorder",
        "video_reset",
    ]
    clip_id: str | None = None
    clip_ids: list[str] | None = None
    seg_id: str | None = None
    vclip_id: str | None = None
    target_index: int | None = None
    delta_sec: float | None = None
    new_placed_start: float | None = None
    anchor_word_idx: int | None = None
    split_before_word_idx: int | None = None
    screen_sec: float | None = None
    new_source_in: float | None = None
    new_source_out: float | None = None
    tempo: float | None = None
    speed: float | None = None
    gain_db: float | None = None
    preserve_anchor: bool = True
    prevent_overlap: bool = True
    ripple: bool = False
    link_audio: bool = False
    reason: str = "manual web edit"


class RerollClipRequest(BaseModel):
    """单句或拆分子句独立重抽配音请求（结果独立落盘在 08_manual_edit/rerolls/clip_<id>/）。"""

    en: str = Field(min_length=1, description="重抽用的英文台词（支持中文情绪标签）")
    stability: float | None = Field(default=None, ge=0.20, le=0.75)
    seed: int | None = None
    voice_id: str | None = None
    model_id: str | None = None
    context_mode: Literal["sandwich", "single"] = "sandwich"
    source_variant: Literal["initial", "agent", "manual"] = "manual"
    auto_apply: bool = False
    sync_script: bool = True


class ApplyTakeRequest(BaseModel):
    """将指定重抽版本（或原版 original）应用到当前手动 EDL 时间轴的目标片段。"""

    take_id: str = Field(min_length=1)
    source_variant: Literal["initial", "agent", "manual"] = "manual"
    preserve_anchor_screen: bool = True
    sync_script: bool = True


class RenderManualRequest(BaseModel):
    source_variant: Literal["initial", "agent", "manual"] = "manual"
    export_mp4: bool = True


class DirectorChatRequest(BaseModel):
    message: str = Field(min_length=1, description="用户给文案导演 Agent 的自然语言指令或问题")
    active_line_id: str | None = Field(default=None, description="可选：前端当前聚焦的台本句段 id")
    apply_changes: bool = Field(
        default=True,
        description="是否自动将 Agent 返回的句段补丁写入 script.md 并编译 cue_sheet.json",
    )


class EditorChatRequest(BaseModel):
    message: str = Field(min_length=1, description="用户给剪辑 Agent 的多轮精剪指令")
    source_variant: Literal["initial", "agent", "manual"] = "manual"
    active_clip_id: str | None = Field(default=None, description="可选：前端预览线当前激活的 clip_id")
    playhead_sec: float | None = Field(default=None, description="可选：前端预览线当前秒数")
