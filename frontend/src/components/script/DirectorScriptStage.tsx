import { useEffect, useMemo, useRef, useState } from 'react'
import {
  AlertTriangle,
  BookOpen,
  Bot,
  CheckCircle2,
  Loader2,
  Play,
  Save,
  Sparkles,
  Tag,
  Upload,
  X,
} from 'lucide-react'
import { api } from '../../api/client'
import type {
  AgentChatMessage,
  DirectorExampleDetail,
  DirectorExampleIndexEntry,
  JobInfo,
  ProjectDetail,
  ScriptLine,
  ScriptResponse,
} from '../../types/models'
import { FloatingNotice } from '../layout/FloatingNotice'
import { AgentChatDrawer } from '../review/AgentChatDrawer'

const TAG_GROUPS = [
  {
    name: '日常松弛',
    tags: ['[自然平调]', '[平调快速]', '[平调放松]', '[自然轻快]', '[随意闲聊]'],
  },
  {
    name: '回落刹车',
    tags: ['[恢复平常语调]', '[恢复平常音调]'],
  },
  {
    name: '情绪气口',
    tags: ['[憋笑]', '[轻笑]', '[轻咳]', '[短暂停顿]', '[微微升调]', '[故作高手，微微升调]'],
  },
]

function countWords(text: string): number {
  const cleaned = (text || '').replace(/\[[^\]]*\]/g, ' ')
  const matches = cleaned.match(/[A-Za-z0-9']+/g)
  return matches ? matches.length : 0
}

interface Props {
  detail: ProjectDetail
  currentTime: number
  syncNonce?: number
  onSeek: (sec: number, loop?: [number, number] | null) => void
  onJobStarted: (job: JobInfo) => void
  onRefreshProject: () => void
}

export function DirectorScriptStage({
  detail,
  currentTime,
  syncNonce = 0,
  onSeek,
  onJobStarted,
  onRefreshProject,
}: Props) {
  const pid = detail.summary.project_id
  const isReadOnly = detail.summary.protected

  const [scriptData, setScriptData] = useState<ScriptResponse | null>(null)
  const [lines, setLines] = useState<ScriptLine[]>([])
  const [warnings, setWarnings] = useState<string[]>([])
  const [selectedRun, setSelectedRun] = useState<string>('')
  const [newRunName, setNewRunName] = useState('v1')
  const [withVideo, setWithVideo] = useState(true)
  const [activeLineId, setActiveLineId] = useState<string | null>(null)
  const [chatOpen, setChatOpen] = useState(false)
  const [chatMessages, setChatMessages] = useState<AgentChatMessage[]>([])
  const [chatSending, setChatSending] = useState(false)
  const [chatErr, setChatErr] = useState<string | null>(null)
  const [recentPatchedIds, setRecentPatchedIds] = useState<string[]>([])
  const [saving, setSaving] = useState(false)
  const [submittingExample, setSubmittingExample] = useState(false)
  const [examplesIndex, setExamplesIndex] = useState<DirectorExampleIndexEntry[]>([])
  const [examplesOpen, setExamplesOpen] = useState(false)
  const [selectedExampleId, setSelectedExampleId] = useState<string | null>(null)
  const [selectedExampleDetail, setSelectedExampleDetail] =
    useState<DirectorExampleDetail | null>(null)
  const [loadingExampleDetail, setLoadingExampleDetail] = useState(false)
  const [toast, setToast] = useState<string | null>(null)
  const [err, setErr] = useState<string | null>(null)

  const inputRefs = useRef<Record<string, HTMLTextAreaElement | null>>({})
  const dirtyRef = useRef(false)
  const prevLoadKeyRef = useRef('')

  const loadExamplesIndex = async () => {
    try {
      const res = await api.listDirectorExamples()
      setExamplesIndex(res.examples || [])
    } catch {
      // 范例库读取失败不阻塞主编辑区
    }
  }

  const loadScript = async (runName?: string, preserveDirty = false) => {
    setErr(null)
    try {
      const res = await api.getScript(pid, runName || undefined)
      setScriptData(res)
      if (!preserveDirty || !dirtyRef.current) {
        const segs = res.llm_input.segments || []
        if (res.lines.length > 0) {
          setLines(res.lines)
        } else {
          setLines(
            segs.map((s) => ({
              id: String(s.id),
              delivery_note: '',
              en: '',
              stability: 0.42,
            })),
          )
        }
        setWarnings(res.warnings || [])
        dirtyRef.current = false
      }
    } catch (e: any) {
      setErr(e.message)
    }
  }

  useEffect(() => {
    const loadKey = `${pid}::${selectedRun}`
    const isSyncOnly = prevLoadKeyRef.current === loadKey
    prevLoadKeyRef.current = loadKey
    void loadScript(selectedRun || undefined, isSyncOnly)
  }, [pid, selectedRun, syncNonce])

  useEffect(() => {
    api
      .getDirectorChat(pid)
      .then((s) => setChatMessages(s.messages || []))
      .catch(() => {})
    loadExamplesIndex()
  }, [pid])

  useEffect(() => {
    if (!examplesOpen || !selectedExampleId) return
    setLoadingExampleDetail(true)
    api
      .getDirectorExample(selectedExampleId)
      .then((doc) => setSelectedExampleDetail(doc))
      .catch((e: any) => setErr(e.message))
      .finally(() => setLoadingExampleDetail(false))
  }, [examplesOpen, selectedExampleId])

  const handleSendDirectorChat = async (text: string) => {
    setChatErr(null)
    setChatSending(true)
    try {
      const res = await api.sendDirectorChat(pid, {
        message: text,
        active_line_id: activeLineId,
        apply_changes: true,
      })
      setChatMessages(res.messages)
      dirtyRef.current = false
      setLines(res.lines)
      setWarnings(res.warnings)
      if (res.applied_patches.length > 0) {
        setRecentPatchedIds(res.applied_patches.map((p) => p.id))
        setToast(
          `文案助手已更新 ${res.applied_patches.length} 句台词${res.cue_compiled ? '并重新编译台本' : ''}`,
        )
        onRefreshProject()
      }
    } catch (e: any) {
      setChatErr(e.message)
    } finally {
      setChatSending(false)
    }
  }

  const handleResetDirectorChat = async () => {
    setChatErr(null)
    try {
      await api.resetDirectorChat(pid)
      setChatMessages([])
      setRecentPatchedIds([])
    } catch (e: any) {
      setChatErr(e.message)
    }
  }

  const insertTagAtCursor = (tag: string) => {
    const targetId = activeLineId || lines[0]?.id
    if (!targetId || isReadOnly) return
    dirtyRef.current = true
    const el = inputRefs.current[targetId]
    setLines((prev) =>
      prev.map((line) => {
        if (line.id !== targetId) return line
        const start = el?.selectionStart ?? line.en.length
        const end = el?.selectionEnd ?? line.en.length
        const prefix = line.en.slice(0, start)
        const suffix = line.en.slice(end)
        const spacerL = prefix && !prefix.endsWith(' ') ? ' ' : ''
        const spacerR = suffix && !suffix.startsWith(' ') ? ' ' : ''
        const nextEn = `${prefix}${spacerL}${tag}${spacerR}${suffix}`
        return { ...line, en: nextEn }
      }),
    )
  }

  const handleSaveAndCompile = async () => {
    setErr(null)
    setToast(null)
    setSaving(true)
    try {
      const res = await api.saveScript(pid, lines, true)
      dirtyRef.current = false
      setWarnings(res.warnings)
      setToast(`已保存并编译台本（共 ${res.cue_count} 句）`)
      onRefreshProject()
    } catch (e: any) {
      setErr(e.message)
    } finally {
      setSaving(false)
    }
  }

  const existingExample = examplesIndex.find(
    (item) => item.project_id === pid || item.example_id === pid,
  )
  const hasNonEmptyEnglish = lines.some((l) => l.en.trim().length > 0)

  const handleSubmitExample = async () => {
    setErr(null)
    setToast(null)
    setSubmittingExample(true)
    try {
      const res = await api.submitDirectorExample(pid, {
        auto_tag: true,
        lines: lines.length > 0 ? lines : undefined,
      })
      setExamplesIndex(res.index.examples || [])
      if (selectedExampleId === res.example.example_id) {
        setSelectedExampleDetail(res.example)
      }
      const verb = res.action === 'updated' ? '已更新范例' : '已新建范例'
      const tagPreview = (res.example.tags || []).slice(0, 6).join(' / ')
      setToast(
        `${verb}「${res.example.title}」（ID: ${res.example.example_id}，AI 标签：${tagPreview}）`,
      )
    } catch (e: any) {
      setErr(e.message)
    } finally {
      setSubmittingExample(false)
    }
  }

  const handleOpenExamples = () => {
    setExamplesOpen(true)
    if (!selectedExampleId && examplesIndex.length > 0) {
      setSelectedExampleId(existingExample?.example_id || examplesIndex[0].example_id)
    }
  }

  const handleGenerateAi = async () => {
    setErr(null)
    try {
      const job = await api.runDirectApi(pid, {
        run_name: newRunName.trim() || 'v1',
        with_video: withVideo,
        force: false,
        adopt_to_script: true,
      })
      onJobStarted(job)
    } catch (e: any) {
      setErr(e.message)
    }
  }

  const handleAdoptRun = async () => {
    if (!selectedRun) return
    setErr(null)
    try {
      const res = await api.adoptRun(pid, selectedRun)
      dirtyRef.current = false
      setToast(`已将版本 ${res.adopted} 采纳为定稿台本（共 ${res.cue_count} 句）`)
      setSelectedRun('')
      onRefreshProject()
    } catch (e: any) {
      setErr(e.message)
    }
  }

  const segById = useMemo(
    () =>
      Object.fromEntries(
        (scriptData?.llm_input.segments || []).map((s) => [String(s.id), s]),
      ),
    [scriptData?.llm_input.segments],
  )
  const segmentCountMismatch =
    scriptData &&
    scriptData.llm_input.segments.length > 0 &&
    lines.length > 0 &&
    scriptData.llm_input.segments.length !== lines.length

  return (
    <div className={`grid gap-4 ${chatOpen ? 'xl:grid-cols-[1fr_360px]' : 'grid-cols-1'}`}>
      <div className="min-w-0 space-y-4">
        {/* 顶栏控制 */}
        <div className="gz-panel gz-rule-top flex flex-wrap items-center justify-between gap-3 px-4 py-3">
          <div className="flex flex-wrap items-center gap-2">
            <input
              value={newRunName}
              onChange={(e) => setNewRunName(e.target.value)}
              disabled={isReadOnly}
              placeholder="版本名"
              className="gz-input font-mono-tc h-9 w-24 px-2.5 text-xs"
            />
            <label className="inline-flex cursor-pointer items-center gap-1.5 text-xs text-[var(--text-secondary)]">
              <input
                type="checkbox"
                checked={withVideo}
                onChange={(e) => setWithVideo(e.target.checked)}
                style={{ accentColor: 'var(--accent)' }}
              />
              结合画面
            </label>
            <button
              onClick={handleGenerateAi}
              disabled={isReadOnly}
              className="gz-btn gz-btn-ink h-9 px-3.5 text-xs"
            >
              <Sparkles className="h-3.5 w-3.5" />
              AI 生成英文初稿
            </button>

            {detail.director_runs.length > 0 && (
              <div className="flex items-center gap-1.5 pl-1">
                <select
                  value={selectedRun}
                  onChange={(e) => setSelectedRun(e.target.value)}
                  className="gz-input h-9 px-2.5 text-xs"
                >
                  <option value="">当前定稿台本</option>
                  {detail.director_runs.map((r) => (
                    <option key={r.name} value={r.name}>
                      历史版本：{r.name}（{r.output_lines ?? '?'} 句）
                    </option>
                  ))}
                </select>
                {selectedRun && !isReadOnly && (
                  <button
                    onClick={handleAdoptRun}
                    className="gz-btn gz-btn-accent-soft h-9 px-3 text-xs"
                  >
                    采纳此版
                  </button>
                )}
              </div>
            )}
          </div>

          <div className="flex flex-wrap items-center gap-2">
            <button
              onClick={handleOpenExamples}
              className="gz-btn gz-btn-secondary h-9 px-3 text-xs"
              title="查看文案 Agent 按需检索的范例库与标签表"
            >
              <BookOpen className="h-3.5 w-3.5" />
              范例库（{examplesIndex.length}）
            </button>
            <button
              onClick={handleSubmitExample}
              disabled={submittingExample || !hasNonEmptyEnglish}
              className="gz-btn gz-btn-accent-soft h-9 px-3 text-xs"
              title={
                existingExample
                  ? `范例库已有 ${pid}，点击覆盖更新并由 AI 重新打标签`
                  : `按工程 ID (${pid}) 新建范例并由 AI 自动打标签`
              }
            >
              {submittingExample ? (
                <Loader2 className="h-3.5 w-3.5 animate-spin" />
              ) : (
                <Upload className="h-3.5 w-3.5" />
              )}
              {submittingExample
                ? 'AI 打标签中...'
                : existingExample
                  ? '更新范例'
                  : '提交范例'}
            </button>
            <button
              onClick={() => setChatOpen((v) => !v)}
              className={`gz-btn h-9 px-3 text-xs ${
                chatOpen ? 'gz-btn-primary' : 'gz-btn-secondary'
              }`}
            >
              <Bot className="h-3.5 w-3.5" />
              文案对话助手
            </button>
            <button
              onClick={handleSaveAndCompile}
              disabled={isReadOnly || saving || lines.length === 0}
              className="gz-btn gz-btn-ok h-9 px-3.5 text-xs"
            >
              <Save className="h-3.5 w-3.5" />
              保存并编译
            </button>
          </div>
        </div>

        {/* 情绪标签快捷插入栏 */}
        <div className="gz-panel-subtle space-y-2 px-4 py-3">
          <div className="flex flex-wrap items-center justify-between gap-2 text-xs text-[var(--text-secondary)]">
            <span>选中下方任意英文台词框后，点击标签即可插入光标处（仅使用中文正向表演标签）</span>
            {scriptData?.cue_sheet_compiled && (
              <span className="inline-flex items-center gap-1 font-medium text-[var(--ok)]">
                <CheckCircle2 className="h-3.5 w-3.5" />
                配音台本已编译就绪
              </span>
            )}
          </div>
          <div className="flex flex-wrap items-center gap-x-4 gap-y-2">
            {TAG_GROUPS.map((g) => (
              <div key={g.name} className="flex flex-wrap items-center gap-1.5">
                <span className="text-xs font-semibold text-[var(--text-helper)]">{g.name}</span>
                {g.tags.map((tag) => (
                  <button
                    key={tag}
                    type="button"
                    disabled={isReadOnly}
                    onClick={() => insertTagAtCursor(tag)}
                    className="border border-[var(--warn-border)] bg-[var(--warn-soft)] px-2 py-0.5 text-xs font-medium text-[var(--warn)] transition hover:border-[var(--warn)] disabled:opacity-40"
                  >
                    {tag}
                  </button>
                ))}
              </div>
            ))}
          </div>
        </div>

        {segmentCountMismatch && (
          <div className="flex items-center gap-2 border border-[var(--warn-border)] bg-[var(--warn-soft)] px-4 py-2.5 text-sm text-[var(--warn)]">
            <AlertTriangle className="h-4 w-4 shrink-0" />
            <span>
              当前分句数为 {scriptData.llm_input.segments.length} 句，与已有台本句数（{lines.length}{' '}
              句）不一致；建议重新生成 AI 英文初稿以对齐最新分句。
            </span>
          </div>
        )}

        <FloatingNotice
          toast={toast}
          error={err}
          onClearToast={() => setToast(null)}
          onClearError={() => setErr(null)}
        />

        {warnings.length > 0 && (
          <div className="border border-[var(--warn-border)] bg-[var(--warn-soft)] p-3.5 text-xs text-[var(--warn)]">
            <div className="mb-1.5 flex items-center gap-1.5 text-sm font-semibold">
              <AlertTriangle className="h-4 w-4" />
              软性检查提醒（共 {warnings.length} 条，不影响保存）
            </div>
            <ul className="list-disc space-y-1 pl-5 text-xs leading-relaxed">
              {warnings.map((w, i) => (
                <li key={i}>{w}</li>
              ))}
            </ul>
          </div>
        )}

        {/* 逐句台本卡片列表 */}
        <div className="space-y-3">
          {lines.map((line) => {
            const ref = segById[line.id]
            const wc = countWords(line.en)
            const maxW = ref?.max_words ?? 0
            const overBudget = maxW > 0 && wc > maxW * 1.35
            const nearBudget = maxW > 0 && wc > maxW && !overBudget
            const isPlaying = ref && currentTime >= ref.start && currentTime <= ref.end
            const isActive = activeLineId === line.id || isPlaying
            const isPatched = recentPatchedIds.includes(line.id)

            return (
              <div
                key={line.id}
                className="gz-panel p-4 transition"
                style={{
                  borderColor: isPatched
                    ? 'var(--ok)'
                    : isActive
                      ? 'var(--accent)'
                      : 'var(--line)',
                  backgroundColor: isPatched
                    ? 'var(--ok-soft)'
                    : isActive
                      ? 'var(--accent-soft)'
                      : 'var(--surface)',
                }}
              >
                <div className="mb-2.5 flex flex-wrap items-center justify-between gap-2">
                  <div className="flex flex-wrap items-center gap-2">
                    <span className="font-mono-tc bg-[var(--ink)] px-2 py-0.5 text-xs font-bold text-[var(--paper)]">
                      #{line.id}
                    </span>
                    {ref && (
                      <button
                        type="button"
                        onClick={() => onSeek(ref.start, [ref.start, ref.end])}
                        className="gz-btn gz-btn-secondary font-mono-tc h-7 px-2.5 text-xs"
                      >
                        <Play className="h-3 w-3" />
                        {ref.start.toFixed(2)}s – {ref.end.toFixed(2)}s（{ref.dur.toFixed(1)}s）
                      </button>
                    )}
                    {ref?.acoustic_hint && (
                      <span className="text-xs text-[var(--warn)]">{ref.acoustic_hint}</span>
                    )}
                  </div>

                  <div className="flex items-center gap-3 text-xs">
                    <span
                      className="font-mono-tc border px-2 py-0.5 font-semibold"
                      style={{
                        borderColor: overBudget
                          ? 'var(--danger-border)'
                          : nearBudget
                            ? 'var(--warn-border)'
                            : 'var(--ok-border)',
                        backgroundColor: overBudget
                          ? 'var(--danger-soft)'
                          : nearBudget
                            ? 'var(--warn-soft)'
                            : 'var(--ok-soft)',
                        color: overBudget
                          ? 'var(--danger)'
                          : nearBudget
                            ? 'var(--warn)'
                            : 'var(--ok)',
                      }}
                    >
                      {wc} / {maxW || '?'} 词
                    </span>
                    <label className="inline-flex items-center gap-1.5 text-[var(--text-secondary)]">
                      <span>稳定度</span>
                      <input
                        type="number"
                        step={0.02}
                        min={0.25}
                        max={0.65}
                        disabled={isReadOnly}
                        value={line.stability ?? 0.42}
                        onChange={(e) => {
                          dirtyRef.current = true
                          const v = Number(e.target.value)
                          setLines((prev) =>
                            prev.map((x) =>
                              x.id === line.id ? { ...x, stability: Number.isFinite(v) ? v : 0.42 } : x,
                            ),
                          )
                        }}
                        className="gz-input font-mono-tc w-16 px-2 py-1 text-xs"
                      />
                    </label>
                  </div>
                </div>

                {ref && (
                  <p className="mb-2.5 text-[15px] leading-relaxed text-[var(--text-body)]">
                    {ref.zh}
                  </p>
                )}

                <div className="grid gap-2.5 md:grid-cols-[220px_1fr]">
                  <input
                    value={line.delivery_note}
                    disabled={isReadOnly}
                    onFocus={() => setActiveLineId(line.id)}
                    onChange={(e) => {
                      dirtyRef.current = true
                      setLines((prev) =>
                        prev.map((x) =>
                          x.id === line.id ? { ...x, delivery_note: e.target.value } : x,
                        ),
                      )
                    }}
                    placeholder="表演备注（10 字以内）"
                    className="gz-input px-3 py-2 text-sm"
                  />
                  <textarea
                    ref={(el) => {
                      inputRefs.current[line.id] = el
                    }}
                    rows={2}
                    value={line.en}
                    disabled={isReadOnly}
                    onFocus={() => setActiveLineId(line.id)}
                    onChange={(e) => {
                      dirtyRef.current = true
                      setLines((prev) =>
                        prev.map((x) => (x.id === line.id ? { ...x, en: e.target.value } : x)),
                      )
                    }}
                    placeholder="[自然平调] 输入带中文表演标签的英文配音台词..."
                    className="gz-input w-full px-3 py-2 text-[15px] leading-relaxed"
                  />
                </div>
              </div>
            )
          })}
        </div>
      </div>

      {/* 右侧：文案导演多轮对话抽屉 */}
      {chatOpen && (
        <div className="sticky top-[68px] h-[calc(100vh-84px)]">
          <AgentChatDrawer
            open={chatOpen}
            onClose={() => setChatOpen(false)}
            title="文案导演助手"
            subtitle="多轮台本打磨与自动重编"
            messages={chatMessages}
            legacyHistory={scriptData?.agent_history ?? []}
            sending={chatSending}
            readOnly={isReadOnly}
            contextBadge={activeLineId ? `聚焦第 #${activeLineId} 句` : '全篇台本上下文'}
            quickPrompts={[
              '检查全片有没有生硬或过于激动的句子，把过激句段调回自然松弛的口语风格',
              activeLineId
                ? `把第 ${activeLineId} 句改得更短更顺口，标签换成 [自然平调]`
                : '把前 3 句开场改得更像自然闲聊',
              '去掉常规句里的感叹号，保留结尾情绪爆发句的张力',
            ]}
            error={chatErr}
            onSend={handleSendDirectorChat}
            onReset={handleResetDirectorChat}
            onJumpTarget={(segId) => {
              setActiveLineId(segId)
              const ref = segById[segId]
              if (ref) onSeek(ref.start, [ref.start, ref.end])
              inputRefs.current[segId]?.focus()
            }}
          />
        </div>
      )}

      {/* 范例库标签表与分段对照抽屉 */}
      {examplesOpen && (
        <div
          className="fixed inset-0 z-50 flex items-center justify-center bg-black/50 p-4"
          onClick={() => setExamplesOpen(false)}
        >
          <div
            className="gz-panel flex h-[84vh] w-full max-w-5xl flex-col overflow-hidden"
            onClick={(e) => e.stopPropagation()}
          >
            <div className="flex items-center justify-between border-b border-[var(--line)] px-5 py-3.5">
              <div>
                <h3 className="text-sm font-semibold text-[var(--text-primary)]">
                  文案 Agent 范例库与标签索引（共 {examplesIndex.length} 篇）
                </h3>
                <p className="mt-0.5 text-xs text-[var(--text-secondary)]">
                  初次对话仅向 Agent 暴露左侧标签索引表，Agent 选定后按需调取右侧分段正文（独立存盘于 prompts/director_examples/）
                </p>
              </div>
              <button
                onClick={() => setExamplesOpen(false)}
                className="gz-btn gz-btn-secondary h-8 w-8 p-0"
              >
                <X className="h-4 w-4" />
              </button>
            </div>

            <div className="grid min-h-0 flex-1 grid-cols-1 md:grid-cols-[320px_1fr]">
              {/* 左侧：单文件标签表 */}
              <div className="overflow-y-auto border-r border-[var(--line)] bg-[var(--paper-2)] p-3 space-y-2">
                {examplesIndex.length === 0 ? (
                  <div className="p-4 text-center text-xs text-[var(--text-helper)]">
                    范例库暂无条目，点击上方「提交范例」即可入库
                  </div>
                ) : (
                  examplesIndex.map((item) => {
                    const active = selectedExampleId === item.example_id
                    return (
                      <button
                        key={item.example_id}
                        type="button"
                        onClick={() => setSelectedExampleId(item.example_id)}
                        className={`w-full border p-3 text-left transition ${
                          active
                            ? 'border-[var(--accent)] bg-[var(--surface)]'
                            : 'border-[var(--line)] bg-[var(--surface)]/70 hover:border-[var(--line-strong)]'
                        }`}
                      >
                        <div className="flex items-center justify-between gap-2">
                          <span className="font-mono-tc text-[11px] font-semibold text-[var(--accent)]">
                            {item.example_id}
                          </span>
                          <span className="text-[11px] text-[var(--text-helper)]">
                            {item.segment_count} 段 · {item.has_emotion_tags ? '含情绪标签' : '无情绪标签'}
                          </span>
                        </div>
                        <div className="mt-1 text-xs font-semibold text-[var(--text-primary)]">
                          {item.title}
                        </div>
                        <div className="mt-1 text-[11px] text-[var(--text-secondary)]">
                          {item.tone_arc}
                        </div>
                        <div className="mt-2 flex flex-wrap gap-1">
                          {(item.tags || []).map((t) => (
                            <span
                              key={t}
                              className="inline-flex items-center gap-0.5 border border-[var(--line)] bg-[var(--paper-2)] px-1.5 py-0.5 text-[10px] text-[var(--text-secondary)]"
                            >
                              <Tag className="h-2.5 w-2.5" />
                              {t}
                            </span>
                          ))}
                        </div>
                      </button>
                    )
                  })
                )}
              </div>

              {/* 右侧：单篇范例分段中英对照详情 */}
              <div className="overflow-y-auto p-4 space-y-3">
                {loadingExampleDetail ? (
                  <div className="flex items-center justify-center py-12 text-xs text-[var(--text-helper)]">
                    <Loader2 className="mr-2 h-4 w-4 animate-spin" />
                    加载范例详情...
                  </div>
                ) : selectedExampleDetail ? (
                  <>
                    <div className="gz-panel-subtle space-y-1.5 p-3">
                      <div className="flex flex-wrap items-center justify-between gap-2">
                        <span className="text-sm font-semibold text-[var(--text-primary)]">
                          {selectedExampleDetail.title}
                        </span>
                        <span className="font-mono-tc text-[11px] text-[var(--text-helper)]">
                          {selectedExampleDetail.file}
                        </span>
                      </div>
                      <p className="text-xs text-[var(--text-secondary)]">
                        {selectedExampleDetail.summary}
                      </p>
                      {selectedExampleDetail.source_note && (
                        <p className="text-[11px] text-[var(--text-helper)]">
                          备注：{selectedExampleDetail.source_note}
                        </p>
                      )}
                    </div>

                    <div className="space-y-2.5">
                      {selectedExampleDetail.segments.map((seg) => (
                        <div
                          key={seg.id}
                          className="border border-[var(--line)] bg-[var(--surface)] p-3 space-y-1.5"
                        >
                          <div className="flex flex-wrap items-center justify-between gap-2">
                            <span className="font-mono-tc text-xs font-semibold text-[var(--text-primary)]">
                              Seg #{seg.id}
                            </span>
                            <div className="flex flex-wrap gap-1">
                              {seg.emotion_tags && seg.emotion_tags.length > 0 ? (
                                seg.emotion_tags.map((et) => (
                                  <span
                                    key={et}
                                    className="border border-[var(--warn-border)] bg-[var(--warn-soft)] px-1.5 py-0.5 text-[11px] text-[var(--warn)]"
                                  >
                                    {et}
                                  </span>
                                ))
                              ) : (
                                <span className="text-[11px] text-[var(--text-helper)]">
                                  无情绪标签
                                </span>
                              )}
                            </div>
                          </div>
                          <div className="text-xs leading-relaxed text-[var(--text-secondary)]">
                            <span className="mr-1.5 font-semibold text-[var(--text-helper)]">
                              中
                            </span>
                            {seg.zh || '（无中文参考）'}
                          </div>
                          <div className="text-xs leading-relaxed text-[var(--text-primary)]">
                            <span className="mr-1.5 font-semibold text-[var(--accent)]">
                              英
                            </span>
                            {seg.en}
                          </div>
                        </div>
                      ))}
                    </div>
                  </>
                ) : (
                  <div className="py-12 text-center text-xs text-[var(--text-helper)]">
                    从左侧选择一篇范例查看中英分段对照
                  </div>
                )}
              </div>
            </div>
          </div>
        </div>
      )}
    </div>
  )
}
