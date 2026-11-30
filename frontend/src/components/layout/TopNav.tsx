import {
  ArrowLeft,
  Check,
  Copy,
  Lock,
  Terminal,
} from 'lucide-react'
import type { StudioThemeId } from '../../stores/useTheme'
import type { BuildInfo, ProjectSummary, StageId } from '../../types/models'
import { ThemeSwitcher } from './ThemeSwitcher'

const STAGES: Array<{ id: StageId; num: string; label: string; short: string }> = [
  { id: 'ingest', num: '01', label: '导入素材', short: '导入' },
  { id: 'segments', num: '02', label: '分句校对', short: '分句' },
  { id: 'script', num: '03', label: '导演台本', short: '台本' },
  { id: 'tts', num: '04', label: '配音合成', short: '配音' },
  { id: 'timeline', num: '05', label: '轨道精剪', short: '精剪' },
  { id: 'export', num: '06', label: '成品导出', short: '导出' },
]

interface Props {
  summary: ProjectSummary
  builds: BuildInfo[]
  selectedBuild: string | null
  onSelectBuild: (name: string) => void
  activeStage: StageId
  onSelectStage: (stage: StageId) => void
  onBackHome: () => void
  onCloneClick: () => void
  runningJobCount: number
  onToggleJobDrawer: () => void
  theme: StudioThemeId
  onChangeTheme: (theme: StudioThemeId) => void
}

export function TopNav({
  summary,
  builds,
  selectedBuild,
  onSelectBuild,
  activeStage,
  onSelectStage,
  onBackHome,
  onCloneClick,
  runningJobCount,
  onToggleJobDrawer,
  theme,
  onChangeTheme,
}: Props) {
  const stageDone: Record<StageId, boolean> = {
    ingest: summary.has_media,
    segments: summary.has_segments,
    script: summary.has_cue_sheet || summary.has_script,
    tts: builds.length > 0,
    timeline: summary.has_agent_review || builds.some((b) => b.has_manual_edl),
    export: builds.length > 0,
  }

  return (
    <header className="sticky top-0 z-30 border-b-2 border-[var(--ink)] bg-[var(--surface)]/95 backdrop-blur">
      <div className="mx-auto flex h-[54px] max-w-[1840px] items-center justify-between gap-3 px-4">
        {/* 左侧：返回大厅 + 工程标识 */}
        <div className="flex min-w-0 items-center gap-2.5">
          <button
            onClick={onBackHome}
            className="gz-btn gz-btn-secondary h-8 shrink-0 px-2.5 text-xs"
            title="返回工程大厅"
          >
            <ArrowLeft className="h-3.5 w-3.5" />
            <span>大厅</span>
          </button>

          <div className="h-4 w-px bg-[var(--line)]" />

          <div className="flex min-w-0 items-center gap-2">
            <span className="font-mono-tc truncate text-sm font-semibold tracking-tight text-[var(--text-primary)]">
              {summary.project_id}
            </span>
            {summary.protected && (
              <>
                <span className="inline-flex shrink-0 items-center gap-1 border border-[var(--warn-border)] bg-[var(--warn-soft)] px-2 py-0.5 text-[11px] font-medium text-[var(--warn)]">
                  <Lock className="h-3 w-3" />
                  只读基准
                </span>
                <button
                  onClick={onCloneClick}
                  className="gz-btn gz-btn-accent-soft h-7 shrink-0 px-2 text-xs"
                >
                  <Copy className="h-3 w-3" />
                  克隆编辑
                </button>
              </>
            )}
          </div>
        </div>

        {/* 中部：6 步瑞士网格步进导航（支持自由跳步） */}
        <nav className="flex items-center border border-[var(--line)] bg-[var(--paper-2)] p-0.5">
          {STAGES.map((stage) => {
            const active = activeStage === stage.id
            const done = stageDone[stage.id]
            return (
              <button
                key={stage.id}
                onClick={() => onSelectStage(stage.id)}
                className={`inline-flex items-center gap-1.5 px-3 py-1.5 text-[13px] font-medium transition ${
                  active
                    ? 'bg-[var(--accent)] text-[var(--accent-on)]'
                    : 'text-[var(--text-secondary)] hover:bg-[var(--surface)] hover:text-[var(--text-primary)]'
                }`}
                style={{ borderRadius: 'var(--radius-ctl)' }}
              >
                <span
                  className={`font-mono-tc text-[11px] font-semibold ${
                    active ? 'opacity-85' : 'text-[var(--text-helper)]'
                  }`}
                >
                  {stage.num}
                </span>
                <span className="hidden xl:inline">{stage.label}</span>
                <span className="xl:hidden">{stage.short}</span>
                {done && (
                  <Check
                    className={`h-3.5 w-3.5 ${
                      active ? 'text-[var(--accent-on)]' : 'text-[var(--ok)]'
                    }`}
                  />
                )}
              </button>
            )
          })}
        </nav>

        {/* 右侧：配音版本 + 主题切换 + 日志抽屉 */}
        <div className="flex shrink-0 items-center gap-2">
          {builds.length > 0 && (
            <div className="flex h-8 items-center gap-1.5 border border-[var(--line)] bg-[var(--paper)] px-2.5">
              <span className="font-mono-tc text-[11px] font-semibold uppercase tracking-wider text-[var(--text-helper)]">
                版本
              </span>
              <select
                value={selectedBuild ?? ''}
                onChange={(e) => onSelectBuild(e.target.value)}
                className="max-w-[160px] bg-transparent text-xs font-semibold text-[var(--text-primary)] outline-none"
              >
                {builds.map((b) => (
                  <option
                    key={b.name}
                    value={b.name}
                    className="bg-[var(--surface)] text-[var(--text-primary)]"
                  >
                    {b.name}
                    {b.has_manual_edl ? ' · 手修' : b.has_agent_review ? ' · 精剪' : ' · 初剪'}
                  </option>
                ))}
              </select>
            </div>
          )}

          <ThemeSwitcher theme={theme} onChange={onChangeTheme} />

          <button
            onClick={onToggleJobDrawer}
            className={`gz-btn h-8 px-2.5 text-xs ${
              runningJobCount > 0 ? 'gz-btn-primary' : 'gz-btn-secondary'
            }`}
          >
            <Terminal className="h-3.5 w-3.5" />
            <span>任务</span>
            {runningJobCount > 0 && (
              <span className="font-mono-tc inline-flex h-4 min-w-4 items-center justify-center bg-[var(--accent-on)] px-1 text-[10px] font-bold text-[var(--accent)]">
                {runningJobCount}
              </span>
            )}
          </button>
        </div>
      </div>
    </header>
  )
}
