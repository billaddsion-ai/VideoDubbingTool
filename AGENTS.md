# AGENTS.md — VideoDubbingTool 工程规范与当下架构图

> 本文件为 **VideoDubbingTool** 长期有效的代码规范、文件规范与架构基线，适用于核心流水线（`videodub/`）、薄 API 层（`webapi/`）及 Web 工作台（`frontend/`）的全部迭代会话。

---

## 一、代码规范（工程红线）

### 1. 单一真源（Single Source of Truth）与严格单向数据流
- **严禁跨级回溯拼表**：每一级步骤只允许读取上一级的正式交付产物（大体积媒体流 `media/video_only.mp4`、`media/track2_3_sfx.wav` 除外，按 `project.json` 路径引用）。
  - `director.py` 只读 `segments.json`，严禁读取 `stt_tokens.json` 或回写 `segments.json`。
  - 下游 `tts_*.py`（含 `tts_reroll.py`）与 `editor_agent.py` 只消费 `director/cue_sheet.json` 与 `timeline_edl.json`，严禁直接读取 `segments.json` 或 `stt_tokens.json`。
- **消除“一物二主”**：严禁两个不同步骤先后原地覆写同一份 JSON 产物；`07_agent_review/`（剪辑 Agent 精剪产物）与 `08_manual_edit/`（Web 手动剪辑、单句/子句重抽与即时试听混音产物）严禁覆盖初剪 `04~06` 目录。
- **配置集中真源**：全局采样率（`AUDIO_SR = 48000`）、EDL 倍速边界（`DEFAULT_EDL`）、模型与默认参数统一归口 `videodub/config.py`，严禁在业务模块散落硬编码。

### 2. 单一实现 & 彻底清除死代码
- **同一功能全项目只允许一种实现**：
  - 文本标点、TTS `[标签]` 剥离与英文词数统计 → `videodub/text.py`
  - FFmpeg 探测与 WAV→MP3 转码（`encode_wav_to_mp3`）→ `videodub/media.py`
  - Gemini Files API 缓存、代理设置、瞬断重试判定与 usage 序列化 → `videodub/gemini_files.py`
  - 字符级对齐无损切片（`extract_turn_slice_from_audio` / `slice_dialogue_turns`）→ `videodub/tts_slice.py`（整片初剪与 `tts_reroll.py` 单句/子句重抽共用）
  - 侧链闪避混音滤镜（`build_sidechain_mix_filter`）与全套交付渲染（`render_edl_deliverables`）→ `videodub/tts_mix.py`
- **统一渲染链路**：初剪渲染、剪辑 Agent 精剪重渲染、Web 手动编辑后的即时试听同步（`export_mp4=False`）与成品导出（`export_mp4=True`），**必须统一读写声明式 `TimelineEDL` 并调用同一套底层渲染函数**，严禁另起一套拼轨或混音实现。
- **零死代码**：替换旧逻辑时直接删除旧函数/旧路由/旧 Schema，不保留 `_old` / `_v1` 备份函数、未用常量、未用导入、错位 docstring 及无人调用的死接口。

### 3. 核心业务硬约束
- **无损切片**：`tts_slice.py` 严禁使用 `librosa.effects.trim(..., top_db=...)` 相对峰值盲切，必须基于字符级 `alignment` + 绝对底噪门限（`-55 dBFS`）+ 能量波谷过零点 + 余弦淡入淡出。
- **声明式 EDL 原子操作**：时间轴的一切修改（`move` / `split` / `split_at_time` / `trim` / `set_tempo` / `set_gain` / `replace_clip_audio` / `reset_segment` / `reset_audio_params` / `undo`）一律调用 `videodub/tts_edl.py` 确定性纯函数，强制参数边界（`tempo ∈ [0.90, 1.10]`、`gain_db ∈ [-12, +12]`、相邻 `gap >= 0`）并自动写入 `edit_history`。
- **子句级独立重抽隔离**：按词拆分后的子句（如 `#5a`、`#5b`）重抽必须按 `clip_id` 粒度执行（`tts_reroll.py`），仅替换目标子句并在 `08_manual_edit/rerolls/clip_<clip_id>/` 持久化独立子句原版切片，严禁覆盖同句兄弟子句。
- **独立 Agent 上下文**：剪辑/审核 Agent（`editor_agent.py`）与 Web 多轮对话服务（`webapi/services/agent_chat.py`）必须使用隔离上下文，严禁混接编剧阶段 `history.json`。

---

## 二、文件规范与资产保护

### 1. 编码与原子写入红线
- 所有文本与 JSON 读写（覆盖 `videodub/` 与 `webapi/`）必须显式指定 `encoding="utf-8"`。
- 关键文件落盘统一通过 `videodub/project.py` 的 `atomic_write_json()`、`atomic_write_text()`、`atomic_write_bytes()` 完成（`.tmp` + `os.replace`）。
- 严禁使用 PowerShell `Set-Content` / `Out-File` / `>` 修改源码或文档。

### 2. 项目目录分类规范
| 目录 / 文件 | 职责定位 | 读写约定 |
| :--- | :--- | :--- |
| `videodub/` | 核心 Python 流水线、EDL 引擎、单句/子句重抽、Agent 与 CLI（共 24 模块） | 核心源码区；保持单向低耦合，零 Web 框架依赖 |
| `webapi/` | 薄 FastAPI + SSE + Range 媒体流适配层与多轮 Agent 对话服务（共 18 模块） | 仅调用 `videodub/` 公开函数，所有写接口强制只读资产守卫 |
| `frontend/` | Vite + React + TypeScript + Tailwind Web 工作台（歸藏设计系统，共 21 源码文件） | 独立构建为 `frontend/dist/`，由 `python -m webapi` 单端口托管 |
| `prompts/` | 编剧与两阶段剪辑 Agent 的系统提示词及总览指南（4 份） | 提示词真源区 |
| `tests/` | 单元测试、耦合/UTF-8 门禁测试、Web API 集成测试、离线回归与扰动评测脚本（7 份） | 测试脚本产生的 `projects/_tmp_*` 必须自动清理 |
| `projects/<project_id>/` | 独立视频任务工作区（`media/`、`stt/`、`segments.json`、`reports/`、`director/`、`output/<build>/01~08`） | 新任务按独立目录隔离；手动精修统一落盘 `08_manual_edit/` |
| `misc/` | 原始实验视频、黄金范例、对比件与历史设计归档 | **只读保护** |
| `.env` | API Key、默认音色与模型配置 | **只读保护**；严禁打印或向前端暴露明文 Key |
| `README.md` / `AGENTS.md` | 项目索引文档与工程规范真源 | 架构变更后同步维护 |

### 3. 既有资产零破坏红线
- **严禁修改、覆盖或删除**以下既有工程与资产（`webapi/services/protection.py` 强制 403 拦截，只允许浏览、播放与克隆副本）：
  - `projects/20261124_gem_exp01/`
  - `projects/20261126_dialogue_v1/`
  - `projects/20261126_full_v2/`
  - `projects/20261127_perturb_eval/`
  - `misc/*`
  - `.env`
- 端到端实跑验证必须在独立临时目录（如 `projects/_tmp_*`）中执行，验证结束后彻底删除。

### 4. 前后端边界与 Web 工作台接口规范
- **零侵入边界**：`webapi/` 作为独立薄适配层调度 `videodub/` 核心函数，**严禁在 `videodub/` 中引入 FastAPI / Starlette / Web 框架或前端耦合逻辑**（由 `tests/test_webapi.py` 门禁强制校验）。
- **前端职责边界**：前端只作为“工程与账本可视化 + 分句/台本/EDL 交互操作 + 多轮 Agent 对话层”：
  - **灵活入口与出口**：支持直接导入音频跳过前置步骤（`webapi/services/audio_import.py`），以及跳过剪辑 Agent 直接导出成品；
  - **人工分句精调**：通过 `videodub/segment.py` 原子编辑函数修改 `segments.json` 并增量刷新声学与 `director/llm_input.json`；
  - **台本审改与多轮文案对话**：读写 `director/script.md` 并调用 `compile_cue_sheet()` 编译 `cue_sheet.json`；
  - **可视化 EDL 剪辑与子句重抽**：一律调用 `tts_edl.py` / `tts_reroll.py` 修改 `08_manual_edit/timeline_edl.json`，并通过 `tts_mix.render_edl_deliverables()` 即时刷新左侧播放器音轨（`export_mp4=False`）或导出完整成片（`export_mp4=True`）；
  - **密钥隔离**：`/api/health` 与所有接口严禁返回 `.env` 中的任何密钥，媒体流接口严格防路径穿越并屏蔽 `.env`。

---

## 三、当下项目结构与数据流程图

```mermaid
flowchart TD
    subgraph Root["根目录与配置真源"]
        ENV[".env (只读密钥与模型配置)"]
        PROMPTS["prompts/\ndirector_guide.md\neditor_stage1_sync_guide.md\neditor_stage2_audio_guide.md"]
        SRC["源素材\n多轨 .mkv 或 直接导入音频 (.wav/.mp3)"]
    end

    subgraph Infra["基础设施共享层 (videodub/)"]
        CFG["config.py (AUDIO_SR / DEFAULT_EDL / 模型配置)\nproject.py (atomic_write_* / 路径约定)"]
        UTIL["media.py (FFmpeg / encode_wav_to_mp3)\ntext.py (标点 / 标签剥离 / 词数统计)\ngemini_files.py (Files API 缓存 / 重试 / usage)"]
        CLI["cli.py (__main__.py)\nextract | stt | segment | report | prep\ndirect-api | compile-script | tts | edit-review | voices"]
    end

    subgraph Pipeline["7 步严格单向核心流水线 (videodub/)"]
        S1["Step 1: extract.py\n无损拆轨 -> media/video_only.mp4\ntrack1_zh.wav + track2_3_sfx.wav"]
        S2["Step 2: stt.py\nScribe v3 转写 + 粘连拆分 + 词重叠修复\n-> stt/stt_tokens.json + stt_ledger.json"]
        S3["Step 3: segment.py + acoustics.py + audit.py\n自然呼吸 DP 分句 + 手动逐句调整 + 声学计算\n-> segments.json (唯一写者) + segment_ledger.json + segments_report.txt"]
        S4["Step 4: director.py (prep)\n纯只读 segments.json，打包视听参考\n-> director/input_audio.mp3 + input_video.mp4 + llm_input.json"]
        S5["Step 5: director_api.py + director_schema.py + cue_sheet.py\ngemini-4-carbon 填槽 + 标签软审计 -> 人工审定 script.md\n-> 唯一自包含台本 director/cue_sheet.json"]
        S6A["Step 6.1-6.2: tts.py -> tts_dialogue.py\n只读 cue_sheet.json，eleven_v4 一镜到底合成\n-> 01_dialogue_input/ + 02_dialogue_raw/"]
        S6B["Step 6.3: tts_slice.py\n字符 alignment + -55dBFS + 波谷过零点无损切片\n-> 03_turn_slices/ + slice_ledger.json"]
        S6C["Step 6.4: tts_edl.py + tts_reroll.py\n纯 1.0x 首实词初排 + 确定性 EDL 原子操作/撤销\n+ 整句/拆分子句独立重抽 -> 04_timeline_aligned/ & 08_manual_edit/"]
        S6D["Step 6.5-6.6: tts_mix.py (render_edl_deliverables)\n唯一侧链闪避滤镜混音 + SRT + MP4 无损封装\n-> 05_sfx_mix/ + 06_final_mux/ 或 08_manual_edit/"]
        S7["Step 7 (可选): editor_agent.py (gemini-4-neon)\nStage 1 10fps 时间码视觉对轨 -> stage1_edl_synced.json\nStage 2 纯盲听语速/音量精调 -> 不自然段落汇总\n复用 render_edl_deliverables -> 07_agent_review/refined/"]
    end

    subgraph WebLayer["Web 薄适配层与交互工作台 (webapi/ + frontend/)"]
        API["webapi/ (FastAPI + SSE + Range 流 + 资产保护)\nrouters: projects / pipeline / segments / script / edl / chat / media\nservices: jobs / audio_import / agent_chat / protection"]
        FE["frontend/ (Vite + React + TS · 歸藏设计系统)\n1. 媒体导入与跳过前置  2. 逐句手动分句  3. 台本审校与文案对话\n4. TTS/音频导入  5. 可视化多轨剪辑/子句重抽/剪辑对话  6. 成品导出"]
    end

    SRC --> S1
    SRC -. 直接导入音频 .-> API
    S1 --> S2
    S2 --> S3
    S3 --> S4
    S4 --> S5
    S5 --> S6A
    S6A --> S6B
    S6B --> S6C
    S6C --> S6D
    S6D -. "可选：--agent-edit 或 edit-review" .-> S7

    ENV -. 只读加载 .-> CFG
    PROMPTS -. 系统指令 .-> S5
    PROMPTS -. 两阶段指令 .-> S7
    CLI -. CLI 入口 .-> Pipeline
    CFG & UTIL -. 共享支撑 .-> Pipeline

    FE <--> API
    API -. 逐句分句 .-> S3
    API -. 读写台本与多轮对话 .-> S5
    API -. 原子编辑 EDL 与子句重抽 .-> S6C
    API -. 即时音轨同步与成品导出 .-> S6D
    API -. 审片报告与精剪调度 .-> S7
```

---

## 四、变更验收门禁

每次代码或目录改动交付前必须通过：
1. **静态编译检查**：`python -m compileall -q videodub webapi tests` 零报错。
2. **前端类型与生产构建**（涉及前端改动时）：`cd frontend && npm run build`（`tsc -b && vite build`）零报错。
3. **全量单元测试与规范门禁**：`python -m unittest discover -s tests -p "test_*.py" -v` 全项通过（含单向数据流、全后端 UTF-8 显式编码、`videodub/` 零 Web 框架耦合、统一渲染入口与受保护工程 403 门禁）。
4. **隔离离线回归**（涉及流水线改动时）：运行 `tests/offline_tts_edl.py`、`tests/offline_full_tts.py`（有本地源 `.mkv` 时同步运行 `tests/offline_pipeline.py`），确认全部通过且 `projects/` 下无残留 `_tmp_*` 目录、既有受保护资产零改动。
