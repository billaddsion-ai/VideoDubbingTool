import { useEffect, useRef, useState } from 'react'
import {
  Bot,
  CheckCircle2,
  History,
  Loader2,
  Play,
  RotateCcw,
  Send,
  Wrench,
  X,
} from 'lucide-react'
import type { AgentChatMessage, AgentHistoryTurn } from '../../types/models'

interface Props {
  open: boolean
  onClose: () => void
  title: string
  subtitle: string
  messages: AgentChatMessage[]
  legacyHistory?: AgentHistoryTurn[]
  sending: boolean
  readOnly: boolean
  contextBadge?: string | null
  quickPrompts?: string[]
  error?: string | null
  onSend: (text: string) => Promise<void> | void
  onReset: () => Promise<void> | void
  onJumpTarget?: (id: string) => void
  onTriggerPreviewRange?: (range: [number, number]) => void
}

export function AgentChatDrawer({
  open,
  onClose,
  title,
  subtitle,
  messages,
  legacyHistory = [],
  sending,
  readOnly,
  contextBadge,
  quickPrompts = [],
  error,
  onSend,
  onReset,
  onJumpTarget,
  onTriggerPreviewRange,
}: Props) {
  const [input, setInput] = useState('')
  const [showLegacy, setShowLegacy] = useState(false)
  const listEndRef = useRef<HTMLDivElement | null>(null)

  useEffect(() => {
    listEndRef.current?.scrollIntoView({ behavior: 'smooth' })
  }, [messages.length, sending])

  if (!open) return null

  const submit = async (overrideText?: string) => {
    const content = (overrideText ?? input).trim()
    if (!content || sending || readOnly) return
    if (!overrideText) setInput('')
    await onSend(content)
  }

  return (
    <aside className="gz-panel gz-rule-top flex h-full flex-col">
      {/* 顶栏 */}
      <div className="flex items-center justify-between border-b border-[var(--line)] px-4 py-3">
        <div className="flex min-w-0 items-center gap-2.5">
          <div className="flex h-8 w-8 shrink-0 items-center justify-center border border-[var(--agent-border)] bg-[var(--agent-soft)] text-[var(--agent)]">
            <Bot className="h-4 w-4" />
          </div>
          <div className="min-w-0">
            <div className="truncate text-sm font-semibold text-[var(--text-primary)]">{title}</div>
            <div className="truncate text-xs text-[var(--text-helper)]">{subtitle}</div>
          </div>
        </div>
        <div className="flex items-center gap-1">
          {legacyHistory.length > 0 && (
            <button
              type="button"
              onClick={() => setShowLegacy((v) => !v)}
              className={`gz-btn h-7 w-7 p-0 ${
                showLegacy ? 'gz-btn-accent-soft' : 'gz-btn-secondary'
              }`}
              title="查看自动运行历史摘要"
            >
              <History className="h-3.5 w-3.5" />
            </button>
          )}
          {!readOnly && messages.length > 0 && (
            <button
              type="button"
              disabled={sending}
              onClick={onReset}
              className="gz-btn gz-btn-secondary h-7 w-7 p-0"
              title="清空对话并从当前最新状态重新开始"
            >
              <RotateCcw className="h-3.5 w-3.5" />
            </button>
          )}
          <button
            type="button"
            onClick={onClose}
            className="gz-btn gz-btn-secondary h-7 w-7 p-0"
          >
            <X className="h-4 w-4" />
          </button>
        </div>
      </div>

      {/* 消息列表 */}
      <div className="flex-1 space-y-3 overflow-y-auto bg-[var(--paper)] p-4">
        {readOnly && (
          <div className="border border-[var(--warn-border)] bg-[var(--warn-soft)] p-3 text-xs leading-relaxed text-[var(--warn)]">
            当前为只读基准工程，仅支持查看历史记录；请点击顶栏「克隆编辑」后再与助手多轮协作。
          </div>
        )}

        {showLegacy && legacyHistory.length > 0 && (
          <div className="space-y-1.5 border border-[var(--line)] bg-[var(--surface)] p-3">
            <div className="font-mono-tc text-[11px] font-semibold uppercase tracking-wider text-[var(--text-helper)]">
              流水线历史摘要
            </div>
            {legacyHistory.map((item) => (
              <div key={`${item.turn}-${item.role}`} className="text-xs text-[var(--text-secondary)]">
                <span className="font-mono-tc text-[var(--text-helper)]">#{item.turn}</span>{' '}
                {item.summary}
              </div>
            ))}
          </div>
        )}

        {messages.length === 0 && !sending ? (
          <div className="space-y-4 py-4">
            <p className="text-sm leading-relaxed text-[var(--text-secondary)]">
              直接用自然语言提出修改意见，助手会结合当前上下文连续执行改动并独立保存，绝不覆盖初剪资产。
            </p>
            {quickPrompts.length > 0 && !readOnly && (
              <div className="space-y-2">
                <div className="font-mono-tc text-[11px] font-semibold uppercase tracking-wider text-[var(--text-helper)]">
                  常用指令
                </div>
                {quickPrompts.map((q) => (
                  <button
                    key={q}
                    type="button"
                    onClick={() => setInput(q)}
                    className="block w-full border border-[var(--line)] bg-[var(--surface)] px-3 py-2.5 text-left text-xs leading-relaxed text-[var(--text-body)] transition hover:border-[var(--accent)] hover:text-[var(--accent-ink)]"
                  >
                    “{q}”
                  </button>
                ))}
              </div>
            )}
          </div>
        ) : (
          messages.map((m) => (
            <div
              key={m.id}
              className="border p-3 text-sm"
              style={{
                marginLeft: m.role === 'user' ? '1.25rem' : 0,
                marginRight: m.role === 'user' ? 0 : '0.5rem',
                borderColor: m.role === 'user' ? 'var(--accent-border)' : 'var(--line)',
                backgroundColor: m.role === 'user' ? 'var(--accent-soft)' : 'var(--surface)',
              }}
            >
              <div className="mb-1.5 flex items-center justify-between text-xs text-[var(--text-helper)]">
                <span className="font-semibold text-[var(--text-primary)]">
                  {m.role === 'user' ? '你' : m.model || '助手'}
                </span>
                <span className="font-mono-tc">
                  {m.active_clip_id
                    ? `片段 #${m.active_clip_id} · `
                    : m.active_target
                      ? `第 #${m.active_target} 句 · `
                      : ''}
                  {m.timestamp?.slice(11, 19) || ''}
                </span>
              </div>

              <p className="whitespace-pre-wrap break-words text-sm leading-relaxed text-[var(--text-body)]">
                {m.content}
              </p>

              {m.patches && m.patches.length > 0 && (
                <div className="mt-2.5 space-y-1.5 border-t border-[var(--line-subtle)] pt-2">
                  <div className="flex items-center gap-1 text-xs font-semibold text-[var(--ok)]">
                    <CheckCircle2 className="h-3.5 w-3.5" />
                    已修改 {m.patches.length} 句{m.cue_compiled ? '并重新编译台本' : ''}
                  </div>
                  {m.patches.map((p) => (
                    <button
                      key={p.id}
                      type="button"
                      onClick={() => onJumpTarget?.(p.id)}
                      className="block w-full border border-[var(--ok-border)] bg-[var(--ok-soft)] p-2 text-left text-xs transition hover:border-[var(--ok)]"
                    >
                      <div className="font-mono-tc font-semibold text-[var(--ok)]">第 #{p.id} 句</div>
                      <div className="mt-0.5 text-[var(--text-body)]">{p.after.en}</div>
                    </button>
                  ))}
                </div>
              )}

              {m.actions && m.actions.length > 0 && (
                <div className="mt-2.5 space-y-1 border-t border-[var(--line-subtle)] pt-2">
                  <div className="flex items-center gap-1 text-xs font-semibold text-[var(--accent-ink)]">
                    <Wrench className="h-3.5 w-3.5" />
                    已执行 {m.actions.length} 步精剪操作
                  </div>
                  {m.actions.map((a, idx) => (
                    <button
                      key={idx}
                      type="button"
                      onClick={() => onJumpTarget?.(a.clip_id)}
                      className="font-mono-tc block w-full truncate border border-[var(--line)] bg-[var(--paper-2)] px-2 py-1 text-left text-xs text-[var(--text-body)] hover:border-[var(--accent)]"
                      title={a.reason}
                    >
                      {a.op}(#{a.clip_id}) {JSON.stringify(a.params)}
                    </button>
                  ))}
                </div>
              )}

              {m.suggest_preview_range &&
                m.suggest_preview_range.length === 2 &&
                onTriggerPreviewRange && (
                  <button
                    type="button"
                    onClick={() =>
                      onTriggerPreviewRange([
                        Number(m.suggest_preview_range![0]),
                        Number(m.suggest_preview_range![1]),
                      ])
                    }
                    className="gz-btn gz-btn-accent-soft mt-2.5 h-8 px-3 text-xs"
                  >
                    <Play className="h-3 w-3" />
                    试听 {Number(m.suggest_preview_range[0]).toFixed(1)}s–
                    {Number(m.suggest_preview_range[1]).toFixed(1)}s 混音
                  </button>
                )}
            </div>
          ))
        )}

        {sending && (
          <div className="flex items-center gap-2 border border-[var(--agent-border)] bg-[var(--agent-soft)] px-3.5 py-2.5 text-sm text-[var(--agent)]">
            <Loader2 className="h-4 w-4 animate-spin" />
            正在思考并执行修改...
          </div>
        )}

        {error && (
          <div className="border border-[var(--danger-border)] bg-[var(--danger-soft)] px-3 py-2 text-xs text-[var(--danger)]">
            {error}
          </div>
        )}

        <div ref={listEndRef} />
      </div>

      {/* 底部输入栏 */}
      <div className="space-y-2 border-t border-[var(--line)] bg-[var(--surface)] p-3.5">
        {contextBadge && (
          <div className="font-mono-tc truncate text-xs font-medium text-[var(--accent-ink)]">
            当前上下文：{contextBadge}
          </div>
        )}
        <div className="flex items-end gap-2 border border-[var(--line)] bg-[var(--paper)] px-3 py-2 focus-within:border-[var(--accent)]">
          <textarea
            rows={2}
            value={input}
            disabled={readOnly || sending}
            onChange={(e) => setInput(e.target.value)}
            onKeyDown={(e) => {
              if (e.key === 'Enter' && !e.shiftKey) {
                e.preventDefault()
                submit()
              }
            }}
            placeholder={
              readOnly
                ? '只读工程不可发消息，请先克隆'
                : '输入修改需求，Enter 发送，Shift+Enter 换行'
            }
            className="w-full resize-none bg-transparent text-sm text-[var(--text-primary)] outline-none placeholder:text-[var(--text-helper)] disabled:opacity-50"
          />
          <button
            type="button"
            disabled={readOnly || sending || !input.trim()}
            onClick={() => submit()}
            className="gz-btn gz-btn-primary h-9 w-9 shrink-0 p-0"
          >
            {sending ? <Loader2 className="h-4 w-4 animate-spin" /> : <Send className="h-4 w-4" />}
          </button>
        </div>
      </div>
    </aside>
  )
}
