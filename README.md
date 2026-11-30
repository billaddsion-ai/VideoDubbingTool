# VideoDubbingTool — 项目介绍与全局目录索引

> 更新时间：2026-11-29  
> 定位：根目录全局概览文档，提供项目简介、完整目录树、以及各文件夹与文件的职责索引，供后续代码审查、目录整理或开发会话快速检索。

---

## 一、项目简介

**VideoDubbingTool** 是一套面向游戏实况录屏出海的 **Python 3.12 全链路自动化英文配音、可视化精剪与多模态 Agent 协作工作台**。  
它支持通过 **CLI** 或 **Web 前端工作台（`python -m webapi`）** 接收 OBS 多音轨 `.mkv` 视频（独立中文人声轨 + 游戏音效轨）或直接导入音频文件，输出口语地道、画面卡点精准、混音自然的英文成品视频（`.mp4` + `.srt`）。

### 核心工作流（7 步单向流水线 + 可视化手动精修）

1. **无损拆轨或直导音频（`extract` / Web 导入）**：从多轨 `.mkv` 无损分离无声画面流（`video_only.mp4`）、中文人声轨（`track1_zh.wav`）与立体声游戏音效轨（`track2_3_sfx.wav`）；Web 端亦支持直接导入原声音频跳过拆轨，或直接导入配音音频跳过前置步骤直达时间轴与导出。
2. **语音转写与词时间清洗（`stt`）**：通过 ElevenLabs Scribe v3 获取中文词级时间戳，归一化标点粘连与静音重叠，产出清洗账本。
3. **自然呼吸分句、人工逐句微调与声学测算（`segment`）**：基于动态规划（DP）按自然气口切分句子，支持 Web 端按词拆分、合并下句、词界微挪与文本/时间修改，一次性增量测算声学特征并同步更新 `segments.json` 与 `director/llm_input.json`。
4. **多模态编剧输入打包（`prep`）**：为编剧模型打包带序号的压缩视听素材与槽位输入表。
5. **多模态英文口语本土化、多轮文案对话与台本编译（`direct-api` + `compile-script`）**：调用 `gemini-4-carbon` 结合画面与原声生成带**中文正向组合情绪标签**（如 `[自然平调]`、`[故作高手，微微升调]`）的美式口语台词，支持 Web 端与文案 Agent 多轮对话微调，编译为自包含台本 `cue_sheet.json`。
6. **一镜到底配音、声明式 EDL 手动精剪与子句级独立重抽（`tts` + `08_manual_edit/`）**：
   - 调用 ElevenLabs `eleven_v4`（`text-to-dialogue`）一次合成整段上下文连贯语音，在能量波谷过零点无损切分单句，构建纯 `1.0x` 原速对齐的 `TimelineEDL` 并完成侧链闪避混音与封装；
   - Web 时间轴支持直接拖拽平移、左右边缘裁剪、预览线按词拆分（`S`）、多步 `Ctrl+Z` 撤销，以及**整句或拆分子句粒度的独立重抽与版本切换**（仅替换目标 `clip_id`，同句兄弟子句保持不变），每次修改自动 1~2 秒刷新左侧视频播放器混音，并可直接跳过剪辑 Agent 导出成品。
7. **渐进式两阶段多模态精剪与多轮剪辑 Agent（可选：`edit-review` / Web 剪辑对话）**：基于 `gemini-4-neon` 与 Gemini `Files API` 缓存：
   - **Stage 1（纯视觉关键帧卡点）**：读取 `10fps` 烧录时间码无声视频（默认 `1fps` 浏览，按需 `zoom_video_10fps` 展开关键区间）与全量词级时间表，执行移动、按词切分、裁剪，对准画面弹窗/特写/落笔帧；
   - **Stage 2（纯盲听声学润色与质检）**：仅盲听 Stage 1 混音音频与声学统计表，在 `[0.90, 1.10]` 安全区间微调语速与电平，并输出剪辑报告与不自然段落汇总；Web 端亦支持与剪辑 Agent 多轮对话直接下发 EDL 原子操作。

### 运行入口

```powershell
# 0. 复制环境变量模板并填入你自己的 ElevenLabs / Gemini API Key
Copy-Item .env.example .env

# 1. CLI 命令行入口
python -m videodub --help

# 2. 构建前端并单端口启动 Web 工作台（默认 http://127.0.0.1:8000）
Push-Location frontend; npm run build; Pop-Location
python -m webapi
```

CLI 支持子命令：`extract` / `stt` / `segment` / `report` / `prep` / `direct-api` / `compile-script` / `tts` / `edit-review` / `voices`。

---

## 二、全局目录结构树

```text
VideoDubbingTool/
├── README.md                       # 本文件：项目介绍、目录结构与全局索引
├── AGENTS.md                       # 工程规范、文件与资产保护红线及当下架构流程图
├── .gitignore                      # Git 忽略规则（严格排除 .env 与本地私有工程目录）
├── .env.example                    # 环境变量配置模板（复制为 .env 后填入个人密钥）
├── .env                            # 本地 API 密钥与模型/音色配置（Git 已忽略，严禁外泄）
├── requirements.txt                # Python 依赖清单（pydantic-ai, google-genai, fastapi, uvicorn 等）
│
├── videodub/                       # 【核心源码包 · 24 模块】CLI 与 7 步流水线全部核心模块
│   ├── __init__.py / __main__.py / cli.py
│   ├── config.py / project.py / media.py / text.py / gemini_files.py
│   ├── extract.py / stt.py / segment.py / acoustics.py / audit.py
│   ├── director.py / director_schema.py / director_api.py / cue_sheet.py
│   ├── tts.py / tts_dialogue.py / tts_slice.py / tts_edl.py / tts_mix.py / tts_reroll.py
│   └── editor_agent.py
│
├── webapi/                         # 【薄 API 适配层 · 18 模块】FastAPI + SSE + Range 流（零侵入 videodub/）
│   ├── __init__.py / __main__.py / app.py
│   ├── routers/                    # projects / pipeline / segments / script / edl / chat / media
│   ├── services/                   # protection / jobs / audio_import / agent_chat
│   └── schemas/                    # api.py（Pydantic 请求体定义）
│
├── frontend/                       # 【Web 前端工作台 · 21 源码文件】Vite + React + TS + Tailwind
│   ├── package.json / vite.config.ts / dist/
│   └── src/
│       ├── api/client.ts           # 全量类型化 API 客户端
│       ├── types/models.ts         # 前后端数据契约定义
│       ├── stores/                 # useJobStream.ts（SSE 任务流）/ useTheme.ts（4 套配色主题）
│       ├── pages/                  # ProjectsPage.tsx / WorkspacePage.tsx
│       ├── styles/index.css        # 歸藏设计系统视觉令牌与组件样式
│       └── components/
│           ├── layout/             # TopNav / JobDrawer / ThemeSwitcher
│           ├── media/              # MediaPlayer（多音轨无缝切换 + 空格播放/暂停）
│           ├── script/             # IngestStage / SegmentsStage / DirectorScriptStage / TtsStage
│           ├── timeline/           # TimelineStage（多轨拖拽/裁剪/拆分/撤销）/ RerollStudioModal
│           └── review/             # ExportStage / AgentChatDrawer（文案 & 剪辑多轮对话）
│
├── prompts/                        # 【系统提示词目录 · 4 份】编剧 Agent 与两阶段剪辑 Agent 提示词
│   ├── director_guide.md
│   ├── editor_stage1_sync_guide.md
│   ├── editor_stage2_audio_guide.md
│   └── editor_agent_guide.md
│
├── tests/                          # 【测试与离线验证脚本 · 7 份】单测、耦合门禁、Web API 测试与离线回归
│   ├── test_tts_edl.py
│   ├── test_coupling.py
│   ├── test_webapi.py
│   ├── eval_perturbed_human.py
│   ├── offline_pipeline.py
│   ├── offline_full_tts.py
│   └── offline_tts_edl.py
│
├── projects/                       # 【项目工作区目录】每次视频任务独立生成的全链路数据目录
│   ├── 20261124_gem_exp01/         # 【只读保护】主基准实验项目（多版本对比与最终精剪成片）
│   ├── 20261126_dialogue_v1/       # 【只读保护】一镜到底 Dialogue 接口早期实验项目
│   ├── 20261126_full_v2/           # 【只读保护】全链路模块化重构验证项目
│   ├── 20261127_perturb_eval/      # 【只读保护】剪辑 Agent 人为错位扰动恢复评测工作区
│   └── <new_project_id>/           # 新建或克隆的可写任务工作区（如 20261129_dub_01）
│
└── misc/                           # 【只读保护】原始素材、黄金范例、对比件与历史设计归档
    ├── 带标签脚本范例.txt
    ├── 带标签脚本范例_配音256k.mp3
    ├── 手调标签对比临时目录/
    └── *.md / *.json / *.txt       # 历次架构文档、对话记录与输入输出范例
```

---

## 三、各文件夹与核心文件详细索引

### 1. 根目录文件

| 文件名 | 简介与用途 |
| :--- | :--- |
| `.env` | 存放 `ELEVENLABS_API_KEY`、`GEMINI_API_KEY`、默认 Voice ID 及模型配置（只读保护，严禁外泄）。 |
| `requirements.txt` | 核心流水线与 Web API 运行所需的全部 Python 依赖包列表。 |
| `README.md` | 项目总览、目录树与各文件夹/文件索引说明（本文档）。 |
| `AGENTS.md` | 代码规范、文件与资产保护红线、当下全栈架构流程图及变更验收门禁。 |

---

### 2. `videodub/` — 核心源码包（共 24 个模块）

按流水线阶段与职责划分为 5 组：

#### (1) 入口与基础设施
| 文件 | 职责说明 |
| :--- | :--- |
| `__init__.py` / `__main__.py` | Python 包声明与 `python -m videodub` 模块启动入口。 |
| `cli.py` | 命令行参数解析与全部子命令路由入口。 |
| `config.py` | 全局采样率、EDL 边界、`.env` 加载、编剧模型（`gemini-4-carbon`）与剪辑模型（`gemini-4-neon`）配置真源。 |
| `project.py` | 项目工作区目录初始化、路径约定与 UTF-8 原子读写封装（`atomic_write_json` / `atomic_write_text` / `atomic_write_bytes`）。 |
| `media.py` | FFmpeg / FFprobe 音视频探测、WAV→MP3 转码（`encode_wav_to_mp3`）、拆轨与滤镜调用底层封装。 |
| `text.py` | 中英文标点分类、文本清洗、TTS `[标签]` 剥离与词数统计工具。 |
| `gemini_files.py` | Gemini `Files API` 上传、`ACTIVE` 状态轮询、代理与瞬断重试，以及基于 SHA256 的云端 `file_uri` 本地缓存。 |

#### (2) 前处理、转写与自然分句（Step 1 ~ Step 3）
| 文件 | 职责说明 |
| :--- | :--- |
| `extract.py` | Step 1：从多音轨 `.mkv` 无损提取视频流、中文人声轨与游戏音效轨。 |
| `stt.py` | Step 2：调用 ElevenLabs Scribe v3 转写（或导入本地 JSON），归一化标点静音与词级时间重叠，输出 `stt_tokens.json` 与 `stt_ledger.json`。 |
| `segment.py` | Step 3：基于呼吸停顿的 DP 自动分句、孤词保护，以及人工逐句原子编辑（拆句、合并下句、词界微挪、更新、删除），是 `segments.json` 的唯一写入方。 |
| `acoustics.py` | 计算分句人声能量（RMS dBFS）、语速等声学指标供编剧与混音参考。 |
| `audit.py` | 分句覆盖率、时间单调性与静音账本审计，输出 `segments_report.txt`。 |

#### (3) 多模态编剧与台本编译（Step 4 ~ Step 5）
| 文件 | 职责说明 |
| :--- | :--- |
| `director.py` | Step 4：只读 `segments.json`，打包压缩参考视频/音频与提示词尾部强约束（`FINAL_CONSTRAINTS`）。 |
| `director_schema.py` | 编剧结构化输出 Pydantic Schema（`DirectorLine` 等）及中文情绪标签/反向词/感叹号密度软审计（`soft_warnings`）。 |
| `director_api.py` | Step 5：调用 Gemini 多模态接口生成英文配音初稿与逐句审校报告。 |
| `cue_sheet.py` | 将 `segments.json` 时间骨架与审定台词编译为下游 TTS 唯一消费的自包含台本 `director/cue_sheet.json`。 |

#### (4) TTS 合成、无损切分、声明式 EDL、子句重抽与混音封装（Step 6）
| 文件 | 职责说明 |
| :--- | :--- |
| `tts.py` | Step 6 顶层薄编排入口，串联合成、切片、EDL 初排、混音封装及可选 Agent 精剪。 |
| `tts_dialogue.py` | 调用 ElevenLabs `eleven_v4` `text-to-dialogue` 一镜到底接口（同时兼容标准单句 `with-timestamps` 模式）。 |
| `tts_slice.py` | 基于字符级 `alignment` 还原词级时间戳，通过 `-55 dBFS` 底噪门限 + 能量波谷过零点 + 余弦淡入淡出无损切分单句/单段音频。 |
| `tts_edl.py` | 声明式时间线核心（`TimelineEDL`）：纯 `1.0x` 原速首词对齐初排，提供锁锚移动、按词/按时间点拆分、边缘裁剪、`[0.90, 1.10]` 防撞变速、增益调节、按 `clip_id` 替换音频与多步 `undo` 撤销。 |
| `tts_reroll.py` | 单句与拆分子句（`clip_id` 粒度）独立重抽引擎：自动带入精确相邻片段夹心上下文、复用 `tts_slice` 无损切出目标段、持久化独立子句原版基线 WAV 与多 Take 历史（`08_manual_edit/rerolls/clip_<id>/`）。 |
| `tts_mix.py` | 统一渲染链路（`render_edl_deliverables` / `render_preview_window`）：将任意 `TimelineEDL` 渲染为对齐人声轨、执行游戏音效侧链闪避混音、生成 `.srt` 字幕并可选无损封装 `.mp4`。 |

#### (5) 渐进式两阶段多模态剪辑 Agent（Step 7）
| 文件 | 职责说明 |
| :--- | :--- |
| `editor_agent.py` | 基于 `pydantic-ai` 与 `gemini-4-neon` 的两阶段精剪 Agent：Stage 1 视觉时间码关键帧对轨 + Stage 2 纯音频盲听微调，产出精剪成片、`qa_report.md` 及 `unnatural_segments.md/.json`。 |

---

### 3. `webapi/` — 薄 API 适配层（共 18 个模块）

零侵入 `videodub/` 核心包，提供 HTTP REST、SSE 后台任务日志流与 Range 音视频分段流：

| 路径 | 职责说明 |
| :--- | :--- |
| `__main__.py` / `app.py` | `python -m webapi` 启动入口、`/api/health` 就绪检查（严禁返回密钥）及 `frontend/dist/` 单端口 SPA 托管。 |
| `routers/projects.py` | 工程列表、新建、安全克隆、本地媒体路径 `ffprobe` 探测与工程详情汇总。 |
| `routers/pipeline.py` | 后台异步流水线调度（一键预处理、直导音频跳过前置、自动重分句、编剧 API、TTS 合成、直导配音、剪辑 Agent 复审）及 `/api/jobs` SSE 进度流。 |
| `routers/segments.py` | 分句列表与逐句手动编辑接口（拆句/合并/词界微挪/文本时间修改/删除）及 `llm_input.json` 自动同步。 |
| `routers/script.py` | 台本读取、保存编译 `cue_sheet.json` 与采纳导演历史版本。 |
| `routers/edl.py` | EDL 查询、原子剪辑操作（`op`）、子句级重抽（`/clips/{clip_id}/takes|reroll|apply-take`）、即时试听音轨刷新（`/edl/sync-audio`）与完整成片导出（`/edl/render`）。 |
| `routers/chat.py` | 文案导演 Agent 与剪辑 Agent 的多轮对话读取、发送与重置接口。 |
| `routers/media.py` | 音频/视频 HTTP Range 流式播放、附件下载与本地素材上传（内置路径穿越与 `.env` 拦截）。 |
| `services/protection.py` | 既有基准工程只读保护（403 拦截）、标识符校验、安全路径解析与工程克隆。 |
| `services/jobs.py` | 线程安全后台任务管理器与 SSE 实时事件广播。 |
| `services/audio_import.py` | 直接导入原声音频（跳过拆轨）或成品配音音频（跳过前置步直达 EDL/导出）适配逻辑。 |
| `services/agent_chat.py` | 隔离持久化的文案多轮对话（自动回写 `script.md` 并重编译）与剪辑多轮对话（自动调用 `tts_edl` 原子操作并落盘 `08_manual_edit/`）。 |
| `schemas/api.py` | 全部 Web API 请求体 Pydantic Schema 定义。 |

---

### 4. `frontend/` — Web 前端工作台（`src/` 共 21 个源码文件）

基于 **Vite + React 19 + TypeScript + Tailwind v4**，采用 **歸藏设计系统**（瑞士国际主义亮色纸感默认主题 + 4 套主题实时切换）：

| 模块 | 职责说明 |
| :--- | :--- |
| `pages/ProjectsPage.tsx` | 工程总览大厅：新建工程、一键克隆只读基准工程与任务进度一览。 |
| `pages/WorkspacePage.tsx` | 6 阶段工作台主框架（导入 → 分句 → 台本 → 配音 → 剪辑 → 导出）、左侧多轨视频监视器与右侧任务抽屉/多轮 Agent 对话抽屉。 |
| `components/media/MediaPlayer.tsx` | 独立音轨同步视频监视器（原声 / 初剪混音 / Agent 精剪 / 手修混音 / 手修干音切换，支持全局空格键播放/暂停与自动热刷新）。 |
| `components/script/` | `IngestStage`（多轨视频或直导音频入口）、`SegmentsStage`（词级交互式手动分句）、`DirectorScriptStage`（逐句审校与台本编译）、`TtsStage`（音色选择、TTS 合成与外部配音直导）。 |
| `components/timeline/` | `TimelineStage`（多轨时间轴、拖拽平移、左右边缘裁剪、点击/拖拉预览线、按词拆分 `S`、撤销 `Ctrl+Z`、自动同步混音）与 `RerollStudioModal`（整句/拆分子句独立重抽、上下文夹心模式与多 Take 对比采用）。 |
| `components/review/` | `ExportStage`（一键跳过剪辑 Agent 直接导出或触发两阶段 Agent 精剪与报告/成片下载）与 `AgentChatDrawer`（文案/剪辑 Agent 多轮对话抽屉）。 |
| `api/client.ts` / `types/models.ts` / `stores/` | 类型化 API 封装、数据契约、SSE 任务流与主题状态持久化。 |

---

### 5. `prompts/` — 系统提示词目录（4 份）

| 文件 | 对应模块与作用 |
| :--- | :--- |
| `director_guide.md` | Step 5 编剧 Agent 主提示词：定义美式口语本土化原则、中文正向组合情绪标签规范（禁用反向提示词）及 26 句黄金中英对照范例。 |
| `editor_stage1_sync_guide.md` | Step 7 剪辑 Agent 第一阶段提示词：指导模型通过 `1fps` 全局扫描 + `10fps` 局部放大工具将关键台词卡准画面事件帧。 |
| `editor_stage2_audio_guide.md` | Step 7 剪辑 Agent 第二阶段提示词：指导模型在不看画面的纯盲听模式下微调 `[0.90, 1.10]` 语速与音量，并登记不自然 TTS 句段供重配。 |
| `editor_agent_guide.md` | Step 7 渐进式两阶段剪辑 Agent 架构与阶段分工总览说明文档。 |

---

### 6. `tests/` — 测试与离线验证脚本目录（7 份）

| 文件 | 作用说明 |
| :--- | :--- |
| `test_tts_edl.py` | `TimelineEDL` 初排、锚点保持移动、按词切分、防撞变速边界、`tts_slice` 波谷过零点防串音与两阶段 Agent 工具隔离单元测试。 |
| `test_coupling.py` | 架构门禁测试：验证单向数据流（覆盖 `tts_reroll.py` 在内的全部下游模块）、全后端（`videodub/` + `webapi/`）显式 UTF-8 编码与统一渲染入口。 |
| `test_webapi.py` | Web API 离线集成测试：覆盖直导音频跳过前置、手动分句、拆分子句级独立重抽与自动同步左侧混音、多轮文案/剪辑对话、只读工程 403 保护、密钥零暴露及 `videodub/` 零 Web 框架耦合门禁。 |
| `eval_perturbed_human.py` | 人为构造时间偏移、语速异常与电平失衡的扰动测试集，端到端评测两阶段剪辑 Agent 的检测与修复能力。 |
| `offline_pipeline.py` | 不消耗外部 API 额度的前处理与分句离线回归脚本。 |
| `offline_full_tts.py` | 基于本地缓存响应复现完整 Step 6 TTS 切片、对齐与混音流程的离线脚本。 |
| `offline_tts_edl.py` | 针对 EDL 时间线操作与渲染的独立离线回归脚本。 |

---

### 7. `projects/` — 项目运行工作区目录

- **4 个受保护历史基准工程（只读，禁止原地修改）**：
  - `20261124_gem_exp01/`：核心基准实验工程（切玉石游戏实况多版本对比与 `output/manual_zh_tags_best/` 最终精剪成品）。
  - `20261126_dialogue_v1/`：一镜到底 `text-to-dialogue` 接口早期验证工作区。
  - `20261126_full_v2/`：模块化拆分后全流程端到端验证工作区。
  - `20261127_perturb_eval/`：两阶段剪辑 Agent 扰动评测工作区。
- **单个 `projects/<project_id>/` 内部标准子目录结构**：
  - `project.json` / `.gemini_files_cache.json`：工程元信息与 Gemini 云端文件 URI 缓存。
  - `media/`：拆轨或导入的无声视频 `video_only.mp4`、中文人声 `track1_zh.wav`、游戏音效 `track2_3_sfx.wav`。
  - `stt/`：Scribe 原始转写、清洗后词表 `stt_tokens.json` 与清洗账本 `stt_ledger.json`。
  - `segments.json` + `reports/`：自然分句真源及分句审计报告。
  - `director/`：多模态编剧输入包、历次模型生成记录（`runs/`）、多轮对话记录与定稿自包含台本 `cue_sheet.json`。
  - `output/<build_name>/`：分步产物（`01_dialogue_input` → `02_dialogue_raw` → `03_turn_slices` → `04_timeline_aligned` → `05_sfx_mix` → `06_final_mux` → `07_agent_review` → `08_manual_edit` 手动剪辑、子句重抽 `rerolls/clip_<id>/` 与即时试听/精修成品隔离目录）。

---

### 8. `misc/` — 设计文档、黄金素材与对比归档目录（只读保护）

存放非代码类的参考素材、黄金台本与配音范例、历次架构演进文档及 `手调标签对比临时目录/` 阶段性试听对比归档。
