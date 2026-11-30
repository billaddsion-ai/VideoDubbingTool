import { CheckCircle2, Loader2, X, XCircle } from 'lucide-react'
import type { JobInfo } from '../../types/models'

interface Props {
  open: boolean
  onClose: () => void
  jobs: JobInfo[]
  activeJobId: string | null
  onSelectJob: (id: string) => void
}

export function JobDrawer({ open, onClose, jobs, activeJobId, onSelectJob }: Props) {
  if (!open) return null
  const current = jobs.find((j) => j.job_id === activeJobId) ?? jobs[0] ?? null

  return (
    <div className="fixed inset-x-0 bottom-0 z-40 border-t-2 border-[var(--ink)] bg-[var(--surface)] shadow-xl">
      <div className="mx-auto flex max-w-[1840px] flex-col gap-3 px-5 py-3.5">
        <div className="flex items-center justify-between gap-3">
          <div className="flex flex-wrap items-center gap-3">
            <span className="font-mono-tc text-xs font-semibold uppercase tracking-widest text-[var(--text-primary)]">
              后台任务日志
            </span>
            <div className="flex flex-wrap gap-1.5">
              {jobs.slice(0, 6).map((j) => (
                <button
                  key={j.job_id}
                  onClick={() => onSelectJob(j.job_id)}
                  className={`inline-flex items-center gap-1.5 border px-2.5 py-1 text-xs transition ${
                    current?.job_id === j.job_id
                      ? 'border-[var(--accent)] bg-[var(--accent-soft)] font-medium text-[var(--accent-ink)]'
                      : 'border-[var(--line)] bg-[var(--paper)] text-[var(--text-secondary)] hover:text-[var(--text-primary)]'
                  }`}
                >
                  {j.status === 'running' || j.status === 'queued' ? (
                    <Loader2 className="h-3.5 w-3.5 animate-spin text-[var(--accent)]" />
                  ) : j.status === 'succeeded' ? (
                    <CheckCircle2 className="h-3.5 w-3.5 text-[var(--ok)]" />
                  ) : (
                    <XCircle className="h-3.5 w-3.5 text-[var(--danger)]" />
                  )}
                  <span className="max-w-[200px] truncate">{j.label}</span>
                </button>
              ))}
            </div>
          </div>

          <button
            onClick={onClose}
            className="gz-btn gz-btn-secondary h-7 w-7 p-0"
            title="收起日志面板"
          >
            <X className="h-4 w-4" />
          </button>
        </div>

        {current ? (
          <div className="space-y-2">
            <div className="flex items-center justify-between text-xs">
              <div className="flex items-center gap-2">
                <span className="font-semibold text-[var(--text-primary)]">{current.label}</span>
                {current.stage && (
                  <span className="text-[var(--accent-ink)]">· {current.stage}</span>
                )}
              </div>
              <span className="font-mono-tc font-semibold text-[var(--text-secondary)]">
                {Math.round((current.progress || 0) * 100)}%
              </span>
            </div>
            <div className="h-1.5 w-full overflow-hidden bg-[var(--paper-2)]">
              <div
                className="h-full transition-all duration-300"
                style={{
                  width: `${Math.max(4, Math.round((current.progress || 0) * 100))}%`,
                  backgroundColor:
                    current.status === 'failed'
                      ? 'var(--danger)'
                      : current.status === 'succeeded'
                        ? 'var(--ok)'
                        : 'var(--accent)',
                }}
              />
            </div>
            {current.error && (
              <div className="border border-[var(--danger-border)] bg-[var(--danger-soft)] px-3 py-1.5 text-xs text-[var(--danger)]">
                {current.error}
              </div>
            )}
            <pre className="font-mono-tc max-h-44 overflow-y-auto border border-[var(--line)] bg-[var(--paper-2)] p-3 text-xs leading-relaxed text-[var(--text-body)]">
              {current.logs.length > 0 ? current.logs.join('\n') : '等待后端输出日志...'}
            </pre>
          </div>
        ) : (
          <div className="py-4 text-center text-sm text-[var(--text-helper)]">暂无后台任务记录</div>
        )}
      </div>
    </div>
  )
}
