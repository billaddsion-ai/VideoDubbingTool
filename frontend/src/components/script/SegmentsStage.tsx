import { useCallback, useEffect, useRef, useState } from 'react'
import {
  ArrowDownToLine,
  ArrowLeft,
  ArrowRight,
  Check,
  CheckCircle2,
  Edit3,
  FileText,
  Merge,
  Play,
  Scissors,
  SlidersHorizontal,
  Trash2,
  X,
} from 'lucide-react'
import { api } from '../../api/client'
import type {
  JobInfo,
  ProjectDetail,
  SegmentEditPayload,
  SegmentItem,
  SegmentsDetailResponse,
} from '../../types/models'
import { FloatingNotice } from '../layout/FloatingNotice'

interface Props {
  detail: ProjectDetail
  currentTime: number
  syncNonce?: number
  onSeek: (sec: number, loop?: [number, number] | null) => void
  onJobStarted: (job: JobInfo) => void
  onRefreshProject: () => void
}

export function SegmentsStage({
  detail,
  currentTime,
  syncNonce = 0,
  onSeek,
  onJobStarted,
  onRefreshProject,
}: Props) {
  const pid = detail.summary.project_id
  const isReadOnly = detail.summary.protected

  const [segData, setSegData] = useState<SegmentsDetailResponse | null>(null)
  const [reportText, setReportText] = useState<string | null>(detail.segments_report ?? null)
  const [showTuning, setShowTuning] = useState(false)
  const [showReport, setShowReport] = useState(false)
  const [expandAllTokens, setExpandAllTokens] = useState(false)
  const [expandedSplitId, setExpandedSplitId] = useState<number | null>(null)
  const [editingId, setEditingId] = useState<number | null>(null)
  const [confirmDeleteId, setConfirmDeleteId] = useState<number | null>(null)

  // 单句手动编辑表单状态
  const [editZh, setEditZh] = useState('')
  const [editStart, setEditStart] = useState('')
  const [editEnd, setEditEnd] = useState('')
  const [fallbackSplitOffset, setFallbackSplitOffset] = useState('')

  // 自动分句参数状态
  const cfg = segData?.config ?? detail.segments_doc?.config ?? {}
  const [silence, setSilence] = useState(String(cfg.silence ?? 0.7))
  const [softSilence, setSoftSilence] = useState(String(cfg.soft_silence ?? 0.35))
  const [minDur, setMinDur] = useState(String(cfg.min_duration ?? 2.0))
  const [maxDur, setMaxDur] = useState(String(cfg.max_duration ?? 15.0))
  const [targetDur, setTargetDur] = useState(String(cfg.target_duration ?? 7.5))

  const [busy, setBusy] = useState(false)
  const [toast, setToast] = useState<string | null>(null)
  const [err, setErr] = useState<string | null>(null)

  const segmentsDocRef = useRef(detail.segments_doc)
  segmentsDocRef.current = detail.segments_doc

  const loadSegments = useCallback(async () => {
    if (!detail.summary.has_segments) {
      setSegData(null)
      return
    }
    try {
      const res = await api.getSegments(pid)
      setSegData(res)
      if (res.config) {
        setSilence(String(res.config.silence ?? 0.7))
        setSoftSilence(String(res.config.soft_silence ?? 0.35))
        setMinDur(String(res.config.min_duration ?? 2.0))
        setMaxDur(String(res.config.max_duration ?? 15.0))
        setTargetDur(String(res.config.target_duration ?? 7.5))
      }
    } catch {
      const fallbackDoc = segmentsDocRef.current
      if (fallbackDoc) {
        setSegData({
          audio_duration: fallbackDoc.audio_duration,
          config: fallbackDoc.config ?? {},
          stats: fallbackDoc.stats ?? {},
          has_tokens: false,
          segments: fallbackDoc.segments,
        })
      }
    }
  }, [pid, detail.summary.has_segments])

  useEffect(() => {
    loadSegments()
  }, [loadSegments, syncNonce])

  useEffect(() => {
    if (detail.segments_report) {
      setReportText(detail.segments_report)
    }
  }, [detail.segments_report])

  const segments: SegmentItem[] = segData?.segments ?? detail.segments_doc?.segments ?? []
  const stats = segData?.stats ?? detail.segments_doc?.stats ?? {}
  const hasTokens = Boolean(segData?.has_tokens)

  const applyEdit = async (payload: SegmentEditPayload, okMsg: string) => {
    if (isReadOnly) return
    setErr(null)
    setToast(null)
    setBusy(true)
    try {
      const res = await api.editSegment(pid, payload)
      setSegData(res.segments_data)
      setReportText(res.segments_report)
      setEditingId(null)
      setConfirmDeleteId(null)
      setToast(
        `${okMsg}${res.prep_synced ? '（已同步导演参考包）' : ''}`,
      )
      onRefreshProject()
    } catch (e: any) {
      setErr(e.message)
    } finally {
      setBusy(false)
    }
  }

  const startInlineEdit = (seg: SegmentItem) => {
    setEditingId(Number(seg.id))
    setEditZh(seg.zh)
    setEditStart(seg.start.toFixed(3))
    setEditEnd(seg.end.toFixed(3))
    setConfirmDeleteId(null)
  }

  const handleResegment = async () => {
    setErr(null)
    setToast(null)
    try {
      const job = await api.resegment(pid, {
        silence: Number(silence) || undefined,
        soft_silence: Number(softSilence) || undefined,
        min_duration: Number(minDur) || undefined,
        max_duration: Number(maxDur) || undefined,
        target_duration: Number(targetDur) || undefined,
        refresh_prep: true,
        with_video: detail.summary.has_video,
      })
      onJobStarted(job)
    } catch (e: any) {
      setErr(e.message)
    }
  }

  if (segments.length === 0) {
    return (
      <div className="gz-panel p-10 text-center text-sm text-[var(--text-secondary)]">
        当前工程尚未生成分句数据。请先在「01 导入素材」运行预处理，或直接跳至后续步骤导入外部配音。
      </div>
    )
  }

  return (
    <div className="space-y-4">
      {/* 顶部瑞士指标栏与快捷操作 */}
      <div className="gz-panel gz-rule-top flex flex-wrap items-center justify-between gap-3 px-4 py-3">
        <div className="flex flex-wrap items-center gap-4 text-sm">
          <span className="inline-flex items-center gap-1.5 font-semibold text-[var(--ok)]">
            <CheckCircle2 className="h-4 w-4" />共 {segments.length} 句分句
          </span>
          <span className="text-xs text-[var(--text-secondary)]">
            时长{' '}
            <strong className="font-mono-tc text-[var(--text-primary)]">
              {Number(stats.min_duration ?? 0).toFixed(2)}s –{' '}
              {Number(stats.max_duration ?? 0).toFixed(2)}s
            </strong>
          </span>
          <span className="text-xs text-[var(--text-secondary)]">
            均长{' '}
            <strong className="font-mono-tc text-[var(--text-primary)]">
              {Number(stats.mean_duration ?? 0).toFixed(2)}s
            </strong>
          </span>
          <span className="text-xs text-[var(--text-secondary)]">
            区间达标{' '}
            <strong className="font-mono-tc text-[var(--accent-ink)]">
              {((stats.in_range_pct ?? 0) * 100).toFixed(0)}%
            </strong>
          </span>
        </div>

        <div className="flex flex-wrap items-center gap-2">
          {hasTokens && (
            <button
              onClick={() => setExpandAllTokens((v) => !v)}
              className={`gz-btn h-8 px-3 text-xs ${
                expandAllTokens ? 'gz-btn-primary' : 'gz-btn-secondary'
              }`}
              title="展开所有句子的词级边界，点任意词间剪刀即可一刀拆分"
            >
              <Scissors className="h-3.5 w-3.5" />
              {expandAllTokens ? '收起全部词界' : '展开全部词界'}
            </button>
          )}
          <button
            onClick={() => setShowReport((v) => !v)}
            className={`gz-btn h-8 px-3 text-xs ${
              showReport ? 'gz-btn-accent-soft' : 'gz-btn-secondary'
            }`}
          >
            <FileText className="h-3.5 w-3.5" />
            审计报告
          </button>
          <button
            onClick={() => setShowTuning((v) => !v)}
            className={`gz-btn h-8 px-3 text-xs ${
              showTuning ? 'gz-btn-accent-soft' : 'gz-btn-secondary'
            }`}
          >
            <SlidersHorizontal className="h-3.5 w-3.5" />
            自动重分参数
          </button>
        </div>
      </div>

      {/* 手动分句操作指南条 */}
      {!isReadOnly && (
        <div className="gz-panel-subtle flex flex-wrap items-center justify-between gap-2 px-4 py-2 text-xs text-[var(--text-secondary)]">
          <span>
            支持人工逐句调整：点击任意句的
            <strong className="mx-1 text-[var(--text-primary)]">拆句 / 词界</strong>
            可按词精准一刀拆开，也可直接
            <strong className="mx-1 text-[var(--text-primary)]">首词上移 / 尾词下移</strong>、
            <strong className="mx-1 text-[var(--text-primary)]">与下句合并</strong>
            或
            <strong className="mx-1 text-[var(--text-primary)]">改文稿与时间</strong>
            （实时自动重算声学并同步台本参考）。
          </span>
          {detail.summary.has_script && (
            <span className="font-medium text-[var(--warn)]">
              提示：改分句数后建议在台本页核对句数
            </span>
          )}
        </div>
      )}

      <FloatingNotice
        toast={toast}
        error={err}
        onClearToast={() => setToast(null)}
        onClearError={() => setErr(null)}
      />

      {/* 自动重分参数面板 */}
      {showTuning && (
        <div className="gz-panel grid gap-3 p-4 sm:grid-cols-6">
          {[
            { label: '硬静音阈值 (s)', val: silence, set: setSilence },
            { label: '软静音阈值 (s)', val: softSilence, set: setSoftSilence },
            { label: '最短时长 (s)', val: minDur, set: setMinDur },
            { label: '最长时长 (s)', val: maxDur, set: setMaxDur },
            { label: '目标时长 (s)', val: targetDur, set: setTargetDur },
          ].map((f) => (
            <div key={f.label}>
              <label className="mb-1 block text-xs font-medium text-[var(--text-secondary)]">
                {f.label}
              </label>
              <input
                value={f.val}
                onChange={(e) => f.set(e.target.value)}
                disabled={isReadOnly}
                className="gz-input font-mono-tc w-full px-2.5 py-1.5 text-xs"
              />
            </div>
          ))}
          <div className="flex items-end">
            <button
              onClick={handleResegment}
              disabled={isReadOnly}
              className="gz-btn gz-btn-ink h-8 w-full px-3 text-xs"
            >
              重新自动分句
            </button>
          </div>
        </div>
      )}

      {showReport && reportText && (
        <pre className="font-mono-tc max-h-64 overflow-y-auto border border-[var(--line)] bg-[var(--paper-2)] p-4 text-xs leading-relaxed text-[var(--text-body)]">
          {reportText}
        </pre>
      )}

      {/* 分句交互卡片列表 */}
      <div className="space-y-3">
        {segments.map((seg, idx) => {
          const segIdNum = Number(seg.id)
          const isPlaying = currentTime >= seg.start && currentTime <= seg.end
          const events = (seg.audio_events || [])
            .map((e) => e.label || e.text)
            .filter(Boolean)
          const tokens = seg.tokens ?? []
          const showSplitBar = expandAllTokens || expandedSplitId === segIdNum
          const isEditing = editingId === segIdNum
          const isFirst = idx === 0
          const isLast = idx === segments.length - 1

          return (
            <div
              key={seg.id}
              className="gz-panel transition"
              style={{
                borderColor: isPlaying ? 'var(--accent)' : 'var(--line)',
                backgroundColor: isPlaying ? 'var(--accent-soft)' : 'var(--surface)',
              }}
            >
              {/* 句段主行 */}
              <div className="px-4 py-3.5">
                <div className="flex flex-wrap items-center justify-between gap-2">
                  {/* 左：句号 + 时间区间 + 播放按钮 + 音频事件 */}
                  <div className="flex flex-wrap items-center gap-2">
                    <span
                      className="font-mono-tc px-2 py-0.5 text-xs font-bold"
                      style={{
                        backgroundColor: isPlaying ? 'var(--accent)' : 'var(--ink)',
                        color: isPlaying ? 'var(--accent-on)' : 'var(--paper)',
                      }}
                    >
                      #{seg.id}
                    </span>

                    <button
                      type="button"
                      onClick={() => onSeek(seg.start, [seg.start, seg.end])}
                      className="gz-btn gz-btn-secondary font-mono-tc h-7 px-2.5 text-xs"
                      title="循环试听该句"
                    >
                      <Play className="h-3 w-3" />
                      {seg.start.toFixed(2)}s → {seg.end.toFixed(2)}s
                    </button>

                    <span className="font-mono-tc text-xs text-[var(--text-secondary)]">
                      净长 {(seg.speech_duration ?? seg.duration).toFixed(2)}s · 后停顿{' '}
                      {(seg.speech_gap_after ?? seg.gap_after).toFixed(2)}s
                    </span>

                    {seg.manual_edited && (
                      <span className="border border-[var(--accent-border)] bg-[var(--accent-soft)] px-1.5 py-0.5 text-[11px] font-medium text-[var(--accent-ink)]">
                        已手动编辑
                      </span>
                    )}

                    {events.map((ev, i) => (
                      <span
                        key={i}
                        className="border border-[var(--agent-border)] bg-[var(--agent-soft)] px-2 py-0.5 text-[11px] font-medium text-[var(--agent)]"
                      >
                        {ev}
                      </span>
                    ))}
                  </div>

                  {/* 右：声学提示 + 逐句手动操作工具栏 */}
                  <div className="flex flex-wrap items-center gap-1.5">
                    {seg.acoustics?.hint && (
                      <span className="mr-1 hidden text-xs text-[var(--warn)] xl:inline">
                        {seg.acoustics.hint}
                      </span>
                    )}

                    {!isReadOnly && (
                      <>
                        <button
                          type="button"
                          disabled={busy}
                          onClick={() => {
                            setExpandedSplitId((cur) => (cur === segIdNum ? null : segIdNum))
                            setFallbackSplitOffset(String(Math.floor(seg.zh.length / 2)))
                          }}
                          className={`gz-btn h-7 px-2 text-xs ${
                            showSplitBar ? 'gz-btn-primary' : 'gz-btn-secondary'
                          }`}
                          title="展开逐词边界：支持任意词间拆句，以及首词上移 / 尾词下移"
                        >
                          <Scissors className="h-3 w-3" />
                          <span>拆句 / 调界</span>
                        </button>

                        {!isLast && (
                          <button
                            type="button"
                            disabled={busy}
                            onClick={() =>
                              applyEdit(
                                { op: 'merge_next', seg_id: segIdNum },
                                `已将第 #${seg.id} 句与第 #${segIdNum + 1} 句合并`,
                              )
                            }
                            className="gz-btn gz-btn-secondary h-7 px-2 text-xs"
                            title="将本句与下一句合并为一句"
                          >
                            <Merge className="h-3 w-3" />
                            <span>合下句</span>
                          </button>
                        )}

                        <button
                          type="button"
                          disabled={busy}
                          onClick={() =>
                            isEditing ? setEditingId(null) : startInlineEdit(seg)
                          }
                          className={`gz-btn h-7 px-2 text-xs ${
                            isEditing ? 'gz-btn-accent-soft' : 'gz-btn-secondary'
                          }`}
                          title="手动修改该句中文字幕或起止时间"
                        >
                          <Edit3 className="h-3 w-3" />
                          <span>编辑</span>
                        </button>

                        {segments.length > 1 &&
                          (confirmDeleteId === segIdNum ? (
                            <button
                              type="button"
                              disabled={busy}
                              onClick={() =>
                                applyEdit(
                                  { op: 'delete', seg_id: segIdNum },
                                  `已删除第 #${seg.id} 句`,
                                )
                              }
                              className="gz-btn h-7 border border-[var(--danger)] bg-[var(--danger)] px-2 text-xs text-white"
                            >
                              确认删除？
                            </button>
                          ) : (
                            <button
                              type="button"
                              disabled={busy}
                              onClick={() => setConfirmDeleteId(segIdNum)}
                              className="gz-btn gz-btn-secondary h-7 w-7 p-0 text-[var(--text-helper)] hover:text-[var(--danger)]"
                              title="删除此句（例如误识别杂音）"
                            >
                              <Trash2 className="h-3.5 w-3.5" />
                            </button>
                          ))}
                      </>
                    )}
                  </div>
                </div>

                {/* 舒适大号中文正文（点击即可定位试听） */}
                {!isEditing ? (
                  <p
                    onClick={() => onSeek(seg.start, [seg.start, seg.end])}
                    className="mt-2.5 cursor-pointer text-[16px] leading-[1.7] text-[var(--text-primary)]"
                  >
                    {seg.zh}
                  </p>
                ) : (
                  /* 内联编辑表单：修改中文文本与起止时间 */
                  <div className="mt-3 space-y-3 border-t border-[var(--line-subtle)] pt-3">
                    <div>
                      <label className="mb-1 block text-xs font-medium text-[var(--text-secondary)]">
                        中文原声文本（可直接纠错同音错别字或补充标点）
                      </label>
                      <textarea
                        rows={2}
                        value={editZh}
                        onChange={(e) => setEditZh(e.target.value)}
                        className="gz-input w-full px-3 py-2 text-[15px] leading-relaxed"
                      />
                    </div>
                    <div className="flex flex-wrap items-end justify-between gap-3">
                      <div className="flex flex-wrap items-center gap-3">
                        <div>
                          <label className="mb-1 block text-xs text-[var(--text-secondary)]">
                            起点时间 (s)
                          </label>
                          <input
                            type="number"
                            step={0.05}
                            value={editStart}
                            onChange={(e) => setEditStart(e.target.value)}
                            className="gz-input font-mono-tc h-8 w-28 px-2.5 text-xs"
                          />
                        </div>
                        <div>
                          <label className="mb-1 block text-xs text-[var(--text-secondary)]">
                            终点时间 (s)
                          </label>
                          <input
                            type="number"
                            step={0.05}
                            value={editEnd}
                            onChange={(e) => setEditEnd(e.target.value)}
                            className="gz-input font-mono-tc h-8 w-28 px-2.5 text-xs"
                          />
                        </div>
                        <button
                          type="button"
                          onClick={() => setEditStart(currentTime.toFixed(3))}
                          className="gz-btn gz-btn-secondary mt-4 h-8 px-2.5 text-xs"
                          title="将左侧播放器当前时间填入起点"
                        >
                          <ArrowDownToLine className="h-3 w-3" />
                          取当前时间为起点
                        </button>
                        <button
                          type="button"
                          onClick={() => setEditEnd(currentTime.toFixed(3))}
                          className="gz-btn gz-btn-secondary mt-4 h-8 px-2.5 text-xs"
                          title="将左侧播放器当前时间填入终点"
                        >
                          <ArrowDownToLine className="h-3 w-3" />
                          取当前时间为终点
                        </button>
                      </div>

                      <div className="flex items-center gap-2">
                        <button
                          type="button"
                          onClick={() => setEditingId(null)}
                          className="gz-btn gz-btn-secondary h-8 px-3 text-xs"
                        >
                          <X className="h-3.5 w-3.5" />
                          取消
                        </button>
                        <button
                          type="button"
                          disabled={busy}
                          onClick={() =>
                            applyEdit(
                              {
                                op: 'update',
                                seg_id: segIdNum,
                                zh: editZh,
                                start: Number(editStart),
                                end: Number(editEnd),
                              },
                              `已保存第 #${seg.id} 句修改`,
                            )
                          }
                          className="gz-btn gz-btn-ok h-8 px-3.5 text-xs"
                        >
                          <Check className="h-3.5 w-3.5" />
                          保存修改
                        </button>
                      </div>
                    </div>
                  </div>
                )}

                {seg.acoustics?.hint && (
                  <div className="mt-1.5 text-xs text-[var(--warn)] xl:hidden">
                    {seg.acoustics.hint}
                  </div>
                )}
              </div>

              {/* 词级交互拆分与边界微挪条 */}
              {showSplitBar && !isReadOnly && (
                <div className="border-t border-[var(--line)] bg-[var(--paper-2)] px-4 py-3">
                  {tokens.length >= 2 ? (
                    <div className="space-y-2.5">
                      <div className="flex flex-wrap items-center justify-between gap-2 text-xs text-[var(--text-secondary)]">
                        <span>
                          点击词间 <strong className="text-[var(--accent-ink)]">✂ 切点</strong>{' '}
                          按词时间戳拆句，点击词语定位试听
                        </span>
                        <div className="flex items-center gap-1.5">
                          {!isFirst && (
                            <button
                              type="button"
                              disabled={busy}
                              onClick={() =>
                                applyEdit(
                                  { op: 'shift_first_to_prev', seg_id: segIdNum },
                                  `已将第 #${seg.id} 句首词移入上一句`,
                                )
                              }
                              className="gz-btn gz-btn-secondary h-7 px-2 text-xs"
                            >
                              <ArrowLeft className="h-3 w-3" />
                              首词并入上句
                            </button>
                          )}
                          {!isLast && (
                            <button
                              type="button"
                              disabled={busy}
                              onClick={() =>
                                applyEdit(
                                  { op: 'shift_last_to_next', seg_id: segIdNum },
                                  `已将第 #${seg.id} 句尾词移入下一句`,
                                )
                              }
                              className="gz-btn gz-btn-secondary h-7 px-2 text-xs"
                            >
                              尾词并入下句
                              <ArrowRight className="h-3 w-3" />
                            </button>
                          )}
                        </div>
                      </div>
                      <div className="flex flex-wrap items-center gap-y-2">
                        {tokens.map((tok, tIdx) => {
                          const hasNoticeablePause = tok.gap_before >= 0.15
                          return (
                            <div key={tok.i} className="inline-flex items-center">
                              {tIdx > 0 && (
                                <button
                                  type="button"
                                  disabled={busy}
                                  onClick={() =>
                                    applyEdit(
                                      {
                                        op: 'split',
                                        seg_id: segIdNum,
                                        split_speech_idx: tok.speech_idx,
                                      },
                                      `已在「${tok.text}」前拆分为两句`,
                                    )
                                  }
                                  title={`在「${tok.text}」(${tok.start.toFixed(2)}s) 前拆分${
                                    tok.gap_before > 0 ? `，此处停顿 ${tok.gap_before.toFixed(2)}s` : ''
                                  }`}
                                  className={`group mx-0.5 inline-flex items-center gap-0.5 border px-1.5 py-0.5 text-[11px] transition ${
                                    hasNoticeablePause
                                      ? 'border-[var(--warn-border)] bg-[var(--warn-soft)] font-semibold text-[var(--warn)] hover:border-[var(--accent)] hover:bg-[var(--accent)] hover:text-[var(--accent-on)]'
                                      : 'border-dashed border-[var(--line-strong)] bg-[var(--paper)] text-[var(--text-helper)] hover:border-[var(--accent)] hover:bg-[var(--accent)] hover:text-[var(--accent-on)]'
                                  }`}
                                >
                                  <Scissors className="h-3 w-3" />
                                  {hasNoticeablePause && (
                                    <span className="font-mono-tc text-[10px]">
                                      {tok.gap_before.toFixed(2)}s
                                    </span>
                                  )}
                                </button>
                              )}
                              <button
                                type="button"
                                onClick={() => onSeek(tok.start, [tok.start, seg.end])}
                                className="inline-flex items-baseline gap-1 border border-[var(--line)] bg-[var(--surface)] px-2 py-1 text-sm text-[var(--text-primary)] transition hover:border-[var(--accent)] hover:text-[var(--accent-ink)]"
                                title={`${tok.start.toFixed(2)}s – ${tok.end.toFixed(2)}s（点击从此词试听）`}
                              >
                                <span>{tok.text}</span>
                                <span className="font-mono-tc text-[10px] text-[var(--text-helper)]">
                                  {tok.start.toFixed(1)}
                                </span>
                              </button>
                            </div>
                          )
                        })}
                      </div>
                    </div>
                  ) : (
                    /* 无词级时间戳时的字符位置回退拆分 */
                    <div className="flex flex-wrap items-center gap-3 text-xs">
                      <span className="text-[var(--text-secondary)]">
                        当前句不含词级时间戳（或仅有 1 词），可按字符位置手动拆分：
                      </span>
                      <input
                        type="number"
                        min={1}
                        max={Math.max(1, seg.zh.length - 1)}
                        value={fallbackSplitOffset}
                        onChange={(e) => setFallbackSplitOffset(e.target.value)}
                        className="gz-input font-mono-tc h-7 w-20 px-2 text-xs"
                      />
                      <span className="text-[var(--text-helper)]">
                        前半预览：{seg.zh.slice(0, Number(fallbackSplitOffset) || 0)} ｜{' '}
                        {seg.zh.slice(Number(fallbackSplitOffset) || 0)}
                      </span>
                      <button
                        type="button"
                        disabled={busy || seg.zh.length < 2}
                        onClick={() =>
                          applyEdit(
                            {
                              op: 'split',
                              seg_id: segIdNum,
                              split_char_idx: Number(fallbackSplitOffset),
                            },
                            `已将第 #${seg.id} 句按字符位置拆分为两句`,
                          )
                        }
                        className="gz-btn gz-btn-primary ml-auto h-7 px-3 text-xs"
                      >
                        确认拆分
                      </button>
                    </div>
                  )}
                </div>
              )}
            </div>
          )
        })}
      </div>
    </div>
  )
}
