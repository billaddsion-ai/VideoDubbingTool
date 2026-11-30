# VideoDubbingTool Frontend

本目录为独立 Web 前端工作台工程（规划技术栈：Vite + React + TypeScript + Tailwind CSS），通过根目录 `webapi/` 薄适配层对接 `videodub/` 核心流水线。

## 目录结构

```text
frontend/
├── public/                 # 静态资源
└── src/
    ├── api/                # REST 与 SSE 实时日志客户端
    ├── stores/             # 工程状态、流水线步骤与 EDL 草稿状态
    ├── types/              # 与后端 JSON 产物 1:1 对应的 TypeScript 类型
    ├── pages/              # 工程列表页、视频配音工作台主页面
    ├── components/
    │   ├── layout/         # 顶部阶段步进条、工程/版本切换器、后台任务抽屉
    │   ├── media/          # 适配 9:16 竖屏 & 16:9 横屏的视频播放器与多音轨切换器
    │   ├── script/         # 分句核对、台本审校器、中文情绪标签芯片与实时软审计
    │   ├── timeline/       # 声明式 TimelineEDL 多轨交互编辑器与局部选区试听
    │   └── review/         # 两阶段 AI 剪辑审片报告与不自然段落重抽清单
    └── styles/             # 剪辑软件风格暗色高对比主题
```
