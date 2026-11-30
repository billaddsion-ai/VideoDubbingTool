# 游戏实况配音渐进式两阶段精剪指南总览

本目录采用**渐进式两阶段暴露工具与模态**策略，将后期精剪物理拆分为两个专注阶段（默认模型：`gemini-4-neon` + `thinking="medium"`，媒体全程通过 `Files API` `file_uri` 缓存引用）：

1. **阶段一：纯视觉关键帧对轨**（系统指令见 `editor_stage1_sync_guide.md`）
   - **输入**：`360p 10fps` 烧录 `0.01s` 时间码水印的无声视频（首轮按 `fps=1` 暴露，按需通过工具在云端展开 `fps=10` 局部窗口）+ 全量逐词时间戳表 JSON。
   - **职责**：不听音频、不变速、不调音量；只抓**关键画面动作帧 ↔ 关键实词**对齐（误差 `<= 0.10s`），非关键过渡句不动，底线保证全片相邻片段 `gap >= 0` 零重叠。
   - **暴露工具**：`zoom_video_10fps`、`move_clip`、`split_clip_at_word`、`trim_clip`、`inspect_clip`、`reset_segment`。

2. **阶段二：全片听感语速/音量微调与不自然段落汇总**（系统指令见 `editor_stage2_audio_guide.md`）
   - **输入**：阶段一对轨后渲染的完整混音 `stage1_mix.mp3` + 实测响度/语速/安全减速下限 `min_safe_tempo` 账本 JSON（**不传视频、不传中文原声**）。
   - **职责**：先完整听完一遍音频；若某段语气情绪或音质本身不自然，**不调语速/音量硬救**，直接记入独立汇总文件 `unnatural_segments.md`（供后续选择性重抽 TTS）；仅对演绎自然但语速过慢/过快（限 `[0.90, 1.10]`）或音量过虚/炸耳的段落做微调。
   - **暴露工具**：`set_clip_tempo`、`set_clip_gain`、`reset_audio_params`。
