import { useEffect } from 'react'
import { AlertTriangle, CheckCircle2, X } from 'lucide-react'

interface Props {
  toast?: string | null
  error?: string | null
  onClearToast?: () => void
  onClearError?: () => void
  autoHideMs?: number
}

/**
 * 悬浮反馈条（fixed 定位，完全脱离文档流）：
 * 彻底杜绝操作后提示条出现/消失导致时间轴或台本卡片整页上下跳动 44px 的交互抖动。
 */
export function FloatingNotice({
  toast,
  error,
  onClearToast,
  onClearError,
  autoHideMs = 4200,
}: Props) {
  useEffect(() => {
    if (!toast || !onClearToast || autoHideMs <= 0) return
    const timer = window.setTimeout(() => onClearToast(), autoHideMs)
    return () => window.clearTimeout(timer)
  }, [toast, onClearToast, autoHideMs])

  if (!toast && !error) return null

  return (
    <div className="pointer-events-none fixed bottom-5 right-5 z-50 flex max-w-md flex-col gap-2">
      {error && (
        <div className="pointer-events-auto flex items-start gap-2.5 border border-[var(--danger-border)] bg-[var(--danger-soft)] px-4 py-2.5 text-sm text-[var(--danger)] shadow-lg">
          <AlertTriangle className="mt-0.5 h-4 w-4 shrink-0" />
          <div className="min-w-0 flex-1 break-words leading-snug">{error}</div>
          {onClearError && (
            <button
              type="button"
              onClick={onClearError}
              className="shrink-0 opacity-70 transition hover:opacity-100"
              aria-label="关闭错误提示"
            >
              <X className="h-4 w-4" />
            </button>
          )}
        </div>
      )}
      {toast && (
        <div className="pointer-events-auto flex items-start gap-2.5 border border-[var(--ok-border)] bg-[var(--ok-soft)] px-4 py-2.5 text-sm text-[var(--ok)] shadow-lg">
          <CheckCircle2 className="mt-0.5 h-4 w-4 shrink-0" />
          <div className="min-w-0 flex-1 break-words leading-snug">{toast}</div>
          {onClearToast && (
            <button
              type="button"
              onClick={onClearToast}
              className="shrink-0 opacity-70 transition hover:opacity-100"
              aria-label="关闭提示"
            >
              <X className="h-4 w-4" />
            </button>
          )}
        </div>
      )}
    </div>
  )
}
