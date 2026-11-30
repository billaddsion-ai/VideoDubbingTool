import { useEffect, useState } from 'react'
import {
  ArrowRight,
  Copy,
  Lock,
  Plus,
  RefreshCw,
} from 'lucide-react'
import { api } from '../api/client'
import { ThemeSwitcher } from '../components/layout/ThemeSwitcher'
import type { StudioThemeId } from '../stores/useTheme'
import type { HealthInfo, ProjectSummary, StageId } from '../types/models'

interface Props {
  theme: StudioThemeId
  onChangeTheme: (theme: StudioThemeId) => void
  onOpenProject: (projectId: string, initialStage?: StageId) => void
}

function defaultProjectName(): string {
  const d = new Date()
  const y = d.getFullYear()
  const m = String(d.getMonth() + 1).padStart(2, '0')
  const day = String(d.getDate()).padStart(2, '0')
  return `${y}${m}${day}_dub_01`
}

export function ProjectsPage({ theme, onChangeTheme, onOpenProject }: Props) {
  const [projects, setProjects] = useState<ProjectSummary[]>([])
  const [health, setHealth] = useState<HealthInfo | null>(null)
  const [loading, setLoading] = useState(true)
  const [err, setErr] = useState<string | null>(null)

  const [showCreate, setShowCreate] = useState(false)
  const [newId, setNewId] = useState(defaultProjectName())
  const [newSourceMkv, setNewSourceMkv] = useState('')
  const [createBusy, setCreateBusy] = useState(false)

  const [cloneSource, setCloneSource] = useState<string | null>(null)
  const [cloneTarget, setCloneTarget] = useState('')

  const load = async () => {
    setLoading(true)
    setErr(null)
    try {
      const [pRes, hRes] = await Promise.all([api.listProjects(), api.health()])
      setProjects(pRes.projects)
      setHealth(hRes)
    } catch (e: any) {
      setErr(e.message)
    } finally {
      setLoading(false)
    }
  }

  useEffect(() => {
    load()
  }, [])

  const handleCreate = async () => {
    if (!newId.trim()) return
    setCreateBusy(true)
    setErr(null)
    try {
      const created = await api.createProject(newId.trim(), newSourceMkv.trim() || undefined)
      setShowCreate(false)
      onOpenProject(created.project_id, 'ingest')
    } catch (e: any) {
      setErr(e.message)
    } finally {
      setCreateBusy(false)
    }
  }

  const handleClone = async () => {
    if (!cloneSource || !cloneTarget.trim()) return
    setCreateBusy(true)
    setErr(null)
    try {
      const res = await api.cloneProject(cloneSource, cloneTarget.trim())
      setCloneSource(null)
      onOpenProject(res.project_id)
    } catch (e: any) {
      setErr(e.message)
    } finally {
      setCreateBusy(false)
    }
  }

  return (
    <div className="min-h-screen bg-[var(--paper)] text-[var(--text-primary)]">
      {/* 瑞士顶栏 */}
      <header className="border-b-2 border-[var(--ink)] bg-[var(--surface)]">
        <div className="mx-auto flex max-w-6xl flex-wrap items-center justify-between gap-4 px-6 py-4">
          <div className="flex items-baseline gap-3">
            <span className="font-mono-tc bg-[var(--accent)] px-2 py-0.5 text-xs font-bold tracking-wider text-[var(--accent-on)]">
              STUDIO
            </span>
            <h1 className="text-lg font-semibold tracking-tight text-[var(--text-primary)]">
              VideoDubbingTool
            </h1>
            <span className="hidden text-sm text-[var(--text-secondary)] sm:inline">
              视频英文配音与精剪工作台
            </span>
          </div>

          <div className="flex flex-wrap items-center gap-2.5">
            {health && (
              <div className="font-mono-tc hidden items-center gap-2 border border-[var(--line)] bg-[var(--paper-2)] px-3 py-1.5 text-xs text-[var(--text-secondary)] lg:flex">
                <span className="h-2 w-2 rounded-full bg-[var(--ok)]" />
                <span>导演 {health.defaults.gemini_director_model}</span>
                <span className="text-[var(--line-strong)]">/</span>
                <span>剪辑 {health.defaults.gemini_editor_model}</span>
              </div>
            )}
            <ThemeSwitcher theme={theme} onChange={onChangeTheme} />
            <button
              onClick={load}
              className="gz-btn gz-btn-secondary h-9 w-9 p-0"
              title="刷新工程列表"
            >
              <RefreshCw className={`h-4 w-4 ${loading ? 'animate-spin' : ''}`} />
            </button>
            <button
              onClick={() => {
                setNewId(defaultProjectName())
                setNewSourceMkv('')
                setShowCreate(true)
              }}
              className="gz-btn gz-btn-primary h-9 px-4 text-sm"
            >
              <Plus className="h-4 w-4" />
              新建配音工程
            </button>
          </div>
        </div>
      </header>

      <main className="mx-auto max-w-6xl space-y-8 px-6 py-8">
        {err && (
          <div className="border border-[var(--danger-border)] bg-[var(--danger-soft)] px-4 py-3 text-sm text-[var(--danger)]">
            {err}
          </div>
        )}

        {/* 三列能力说明（瑞士顶粗线卡片） */}
        <section className="grid gap-5 md:grid-cols-3">
          {[
            {
              num: '01',
              title: '多轨视频一键预处理',
              desc: '自动完成无损拆轨、语音转写与自然呼吸分句，并支持逐句手动拆合微调，直达台本编剧。',
            },
            {
              num: '02',
              title: '支持直接导入音频跳步',
              desc: '可直接导入中文人声跳过视频拆轨，或直接导入外部配音成品跳过前 4 步，立即对轨或混音。',
            },
            {
              num: '03',
              title: '自由选择精剪或直出',
              desc: '初剪成品随时一键导出纯人声、混音与视频；需要精修时再启用 AI 两阶段剪辑与轨道微调。',
            },
          ].map((item) => (
            <div
              key={item.num}
              className="border-t-2 border-[var(--ink)] bg-[var(--surface)] p-5 shadow-[0_1px_0_var(--line)]"
            >
              <div className="flex items-baseline justify-between">
                <span className="font-mono-tc text-xs font-bold tracking-widest text-[var(--accent-ink)]">
                  {item.num}
                </span>
              </div>
              <h2 className="mt-2 text-base font-semibold text-[var(--text-primary)]">
                {item.title}
              </h2>
              <p className="mt-2 text-sm leading-relaxed text-[var(--text-secondary)]">
                {item.desc}
              </p>
            </div>
          ))}
        </section>

        {/* 工程列表 */}
        <section className="space-y-4">
          <div className="flex items-baseline justify-between border-b border-[var(--line)] pb-2.5">
            <div className="flex items-baseline gap-3">
              <h2 className="text-base font-semibold text-[var(--text-primary)]">全部配音工程</h2>
              <span className="font-mono-tc text-xs text-[var(--text-helper)]">
                共 {projects.length} 个工作区
              </span>
            </div>
          </div>

          <div className="grid gap-4 md:grid-cols-2">
            {projects.map((p) => (
              <div
                key={p.project_id}
                className="gz-panel flex flex-col justify-between p-5 transition hover:border-[var(--ink)]"
              >
                <div>
                  <div className="flex items-start justify-between gap-3">
                    <div className="min-w-0">
                      <div className="flex flex-wrap items-center gap-2">
                        <h3 className="font-mono-tc truncate text-base font-semibold text-[var(--text-primary)]">
                          {p.project_id}
                        </h3>
                        {p.protected && (
                          <span className="inline-flex items-center gap-1 border border-[var(--warn-border)] bg-[var(--warn-soft)] px-2 py-0.5 text-[11px] font-medium text-[var(--warn)]">
                            <Lock className="h-3 w-3" />
                            只读保护
                          </span>
                        )}
                      </div>
                      <div className="font-mono-tc mt-1.5 text-xs text-[var(--text-secondary)]">
                        {p.width && p.height ? `${p.width} × ${p.height}` : '纯音频 / 待导入'}
                        {' · '}
                        {p.duration > 0 ? `${p.duration.toFixed(1)} s` : '时长待定'}
                        {' · '}
                        状态 {p.status}
                      </div>
                    </div>

                    <span className="font-mono-tc shrink-0 border border-[var(--line)] bg-[var(--paper-2)] px-2.5 py-1 text-xs font-semibold text-[var(--accent-ink)]">
                      {p.build_count} 版本
                    </span>
                  </div>

                  {/* 阶段完成度条 */}
                  <div className="mt-4 flex flex-wrap gap-1.5 text-xs">
                    {[
                      { label: '素材', ok: p.has_media },
                      {
                        label: p.segment_count ? `分句 ${p.segment_count}` : '分句',
                        ok: p.has_segments,
                      },
                      { label: '台本', ok: p.has_cue_sheet || p.has_script },
                      { label: '配音', ok: p.build_count > 0 },
                      { label: 'AI 精剪', ok: p.has_agent_review },
                    ].map((s) => (
                      <span
                        key={s.label}
                        className={`border px-2.5 py-0.5 font-medium ${
                          s.ok
                            ? 'border-[var(--ok-border)] bg-[var(--ok-soft)] text-[var(--ok)]'
                            : 'border-[var(--line-subtle)] bg-[var(--paper)] text-[var(--text-helper)]'
                        }`}
                      >
                        {s.label}
                      </span>
                    ))}
                  </div>
                </div>

                <div className="mt-5 flex items-center justify-between border-t border-[var(--line-subtle)] pt-3.5">
                  <span className="font-mono-tc text-xs text-[var(--text-helper)]">
                    更新于 {(p.updated_at || p.created_at || '—').slice(0, 16).replace('T', ' ')}
                  </span>
                  <div className="flex items-center gap-2">
                    <button
                      onClick={() => {
                        setCloneSource(p.project_id)
                        setCloneTarget(`${p.project_id}_copy`)
                      }}
                      className="gz-btn gz-btn-secondary h-8 px-3 text-xs"
                    >
                      <Copy className="h-3.5 w-3.5" />
                      克隆
                    </button>
                    <button
                      onClick={() => onOpenProject(p.project_id)}
                      className={`gz-btn h-8 px-3.5 text-xs ${
                        p.protected ? 'gz-btn-accent-soft' : 'gz-btn-primary'
                      }`}
                    >
                      <span>{p.protected ? '只读浏览' : '进入工作台'}</span>
                      <ArrowRight className="h-3.5 w-3.5" />
                    </button>
                  </div>
                </div>
              </div>
            ))}
          </div>
        </section>
      </main>

      {/* 新建工程弹窗 */}
      {showCreate && (
        <div className="fixed inset-0 z-50 flex items-center justify-center bg-black/50 p-4 backdrop-blur-[2px]">
          <div className="gz-panel gz-rule-top w-full max-w-md space-y-4 p-6 shadow-2xl">
            <h3 className="text-base font-semibold text-[var(--text-primary)]">新建配音工程</h3>
            <div className="space-y-3.5">
              <div>
                <label className="mb-1.5 block text-xs font-medium text-[var(--text-secondary)]">
                  工程名称（字母、数字、下划线或短横线）
                </label>
                <input
                  value={newId}
                  onChange={(e) => setNewId(e.target.value)}
                  className="gz-input font-mono-tc w-full px-3 py-2 text-sm"
                />
              </div>
              <div>
                <label className="mb-1.5 block text-xs font-medium text-[var(--text-secondary)]">
                  本地源视频路径（选填，留空后可在工作台上传视频或直接导入音频）
                </label>
                <input
                  value={newSourceMkv}
                  onChange={(e) => setNewSourceMkv(e.target.value)}
                  placeholder="留空即可进入工作台自由导入"
                  className="gz-input w-full px-3 py-2 text-sm"
                />
              </div>
            </div>
            <div className="flex justify-end gap-2 pt-1">
              <button
                onClick={() => setShowCreate(false)}
                className="gz-btn gz-btn-secondary h-9 px-4 text-sm"
              >
                取消
              </button>
              <button
                onClick={handleCreate}
                disabled={createBusy}
                className="gz-btn gz-btn-primary h-9 px-4 text-sm"
              >
                创建并进入
              </button>
            </div>
          </div>
        </div>
      )}

      {/* 克隆工程弹窗 */}
      {cloneSource && (
        <div className="fixed inset-0 z-50 flex items-center justify-center bg-black/50 p-4 backdrop-blur-[2px]">
          <div className="gz-panel gz-rule-top w-full max-w-md space-y-4 p-6 shadow-2xl">
            <h3 className="text-base font-semibold text-[var(--text-primary)]">
              克隆工程 {cloneSource}
            </h3>
            <p className="text-sm leading-relaxed text-[var(--text-secondary)]">
              原工程所有文件保持只读不动；克隆为独立可写副本后，即可自由调整分句、修改台本或精剪时间轴。
            </p>
            <input
              value={cloneTarget}
              onChange={(e) => setCloneTarget(e.target.value)}
              className="gz-input font-mono-tc w-full px-3 py-2 text-sm"
            />
            <div className="flex justify-end gap-2 pt-1">
              <button
                onClick={() => setCloneSource(null)}
                className="gz-btn gz-btn-secondary h-9 px-4 text-sm"
              >
                取消
              </button>
              <button
                onClick={handleClone}
                disabled={createBusy}
                className="gz-btn gz-btn-primary h-9 px-4 text-sm"
              >
                确认克隆
              </button>
            </div>
          </div>
        </div>
      )}
    </div>
  )
}
