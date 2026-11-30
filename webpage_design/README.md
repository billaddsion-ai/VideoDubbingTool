# 歸藏设计系统与 Skills（Antigravity 适配版）

从 `dsh-guizang-design`（v0.1.4）提取核心设计资产与 5 个 Skill，剥离 DeepSeek Harness（DSH / Cordis）专属插件胶水层，适配 **Antigravity + Windows** 环境。

---

## 目录结构

```text
webpage_design/
├── plugin.json                # Antigravity 原生插件清单
├── package.json               # 可选渲染/导出/字体子集化依赖（统一安装一次即可）
├── README.md                  # 本说明
├── LICENSE                    # 上游 AGPL-3.0 协议（各 skill 保留各自 LICENSE）
├── design-system/             # 独立提取的设计系统真源（可直接复用到前端/网页项目）
│   ├── gz-swiss.css           # 瑞士风 CSS Tokens + 共享组件 + 纹理图层
│   ├── gz-magazine.css        # 杂志风 CSS Tokens + 共享组件 + 纹理图层
│   ├── themes.json            # 主题色板与字体栈清单
│   ├── gz-theme.mjs           # 零依赖 OKLCH + WCAG/APCA 品牌主题生成脚本
│   ├── design-rules.md        # 杂志风 / 瑞士风版式与中文排版规范
│   └── themes.md              # 10 套预设主题速查
└── skills/                    # 5 个适配 Antigravity 的 Skill
    ├── guizang-page-skill/    # Markdown → 精排单页 HTML（可导 PDF / 长图）
    ├── guizang-ppt-skill/     # 单文件横向翻页网页 PPT（含演讲者视图与校验器）
    ├── guizang-social-card-skill/ # 小红书 3:4 组图、公众号 21:9 + 1:1 封面
    ├── humanizer-zh/          # 中文去 AI 味（31 条表达检查线索）
    └── guizang-voice/         # 个人语气档案（已改为直接读写本地 voice.md）
```

> **已剥离的 DSH 专属部分**：`cordis.patch.yml`、`lib/`（DSH Host/Client 绑定、`guizang_library_add`/`guizang_voice` 宿主工具、`$DSH_HOME/sessions/` 聊天记录读取）、`gallery/`（DSH 侧栏展示页 iframe）、`examples/` 静态演示包、`tools/` 与 `test/`。

---

## 在 Antigravity 中启用

### 方式 1：在当前项目注册全部 5 个 Skill（推荐）

在项目根目录创建 `.agents/skills.json`（Antigravity 会自动扫描并按需渐进加载）：

```json
{
  "entries": [
    { "path": "webpage_design/skills" }
  ]
}
```

### 方式 2：作为 Antigravity 插件注册

或在 `.agents/plugins.json` 中指向包含 `webpage_design` 的目录（或将 `webpage_design/` 放到 `.agents/plugins/guizang-design/`）。

### 方式 3：直接引用设计系统

若只为前端网页（如 `frontend/`）复用视觉风格，可直接读取 `design-system/gz-swiss.css` / `gz-magazine.css`、`design-system/design-rules.md`，或运行品牌色生成脚本（**零依赖**，Node.js 直接可跑）：

```powershell
node webpage_design/design-system/gz-theme.mjs brand "#4D6BFE" --family swiss
node webpage_design/design-system/gz-theme.mjs brand "#4D6BFE" --family magazine
```

---

## 5 个 Skill 速查

| Skill | 作用 | 产出 | 依赖说明 |
|---|---|---|---|
| `guizang-page-skill` | 把 Markdown 文章/文档排成杂志风或瑞士风精排单页 HTML | HTML / PDF / 长图 | 基础 HTML 渲染**零依赖**；`--embed` 需 `subset-font`，导 PDF/长图需 `puppeteer-core` + Chrome/Edge |
| `guizang-ppt-skill` | 生成单文件横向翻页网页 PPT（WebGL 背景、演讲者视图、讲稿备注） | 单文件 HTML | 模板编辑与静态校验**零依赖**；真实渲染尺寸校验可选 `playwright` |
| `guizang-social-card-skill` | 小红书 3:4 组图、公众号 21:9 头图 + 1:1 分享卡 | PNG | 出图与自动校验需 `playwright` + `subset-font`（Windows 下 Live Photo 走 GIF/MP4 降级） |
| `humanizer-zh` | 去除中文空话、套话和模板化表达，保留事实与作者语气 | 改写文本 | 纯文本，**零依赖** |
| `guizang-voice` | 从用户文章与修改意见提炼并维护本地 `webpage_design/voice.md` 语气档案 | Markdown 档案 | 纯文本，**零依赖** |

---

## 跨 Skill 内容生产工作流（迁移自 DSH Recipes）

需要组合多个 Skill 时，直接在 Antigravity 对话中参考以下流程说明即可：

1. **一篇文章，三种出口**（`guizang-page-skill` → `guizang-social-card-skill`）：先将文章排成单页网页，再按同一主题制作小红书 3:4 组图和公众号 21:9 + 1:1 封面。
2. **先去 AI 味，再排版**（`humanizer-zh` → `guizang-page-skill`）：先按 `humanizer-zh` 去套话并列出主要改动确认，确认后再排版输出网页。
3. **演讲回收**（`guizang-ppt-skill` 产物 → `humanizer-zh` → `guizang-page-skill`）：读取已完成 PPT 的每页内容与 `SPEAKER_NOTES` 讲稿备注，按讲述顺序整理为文章，过一遍去 AI 味后再排成网页。
4. **品牌套件**（`gz-theme.mjs` → `guizang-ppt-skill` + `guizang-social-card-skill`）：用品牌色生成受约束的 OKLCH/WCAG/APCA 主题，PPT 与卡片封面统一复用。
5. **封面矩阵**（`guizang-social-card-skill`）：一次出齐公众号 21:9 头图、1:1 分享卡与小红书 3:4 首图，保持同主题同关键词并附配对预览。
6. **中英双版本**（`guizang-page-skill`）：同一篇文章出中英双版网页，英文按英文读者习惯重写（不逐字直译），同主题分别渲染。

---

## 可选渲染依赖安装（仅在需要出图 / 导 PDF / 内置字体时）

```powershell
cd webpage_design
npm install
npx playwright install chromium   # 仅卡片出图或 Playwright 尺寸校验需要
```

---

## 本次 Antigravity 适配改动清单

1. **移除 git 自更新步骤**：删除 `guizang-ppt-skill` Step 0 的 `git fetch` / `git pull`，避免本地快照触发无效 git 报错。
2. **工具与环境对齐**：将 Claude Code / Codex / DSH 专属引用统一改为 Antigravity 内置工具（`ask_question`、`read_file`、`write_file`、`edit_file`、`run_command`、`search_web`、`invoke_subagent` 的 `image-generator`）。
3. **重写 `guizang-voice` 存取方式**：移除 DSH 宿主工具 `guizang_voice` 与 `$DSH_HOME/sessions/` 依赖，改为直接读写本地 `webpage_design/voice.md`。
4. **清理非标准 Frontmatter**：移除 `humanizer-zh/SKILL.md` 中 Claude Code 专有的 `allowed-tools` 字段。
5. **修复 Windows 兼容性**：
   - `skills/guizang-social-card-skill/validate-social-deck.mjs`：修复 `"file://" + htmlPath` 在 Windows 盘符路径失效问题，改为 `pathToFileURL(htmlPath).href`。
   - `skills/guizang-page-skill/scripts/export.mjs`：修复 `NODE_PATH` 分隔符（使用 `path.delimiter`），支持向上解析 `webpage_design/node_modules`，补充 Windows Chrome(x86) 与 Edge 路径探测。
   - 各 `SKILL.md` 中的预览/复制命令补充 Windows PowerShell 写法，并在 `guizang-social-card-skill` 中标明 Windows 下 Live Photo 的 GIF/MP4 降级策略。
