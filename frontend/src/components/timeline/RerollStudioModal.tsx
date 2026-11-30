import { useCallback, useEffect, useRef, useState } from 'react'
import {
  Check,
  Headphones,
  Loader2,
  Pause,
  Play,
  RefreshCw,
  Sparkles,
  Trash2,
  Volume2,
  X,
} from 'lucide-react'
import { api, mediaStreamUrl } from '../../api/client'
import type { ClipTakesResponse, EdlDocument, RerollTakeItem } from '../../types/models'

const QUICK_TAGS = [
  '[自然平调]',
  '[平调快速]',
  '[自然轻快]',
  '[恢复平常语调]',
  '[憋笑]',
  '[轻笑]',
  '[短暂停顿]',
  '[微微升调]',
]

interface Props {
  open: boolean
  projectId: string
  buildName: string
  clipId: string | null
  sourceVariant: 'initial' | 'agent' | 'manual'
  readOnly: boolean
  onClose: () => void
  onPauseMainPlayer: () => void
  onPlayOriginalRange: (start: number, end: number) => void
  onTakeApplied: (
    edl: EdlDocument,
    previewFiles: { manual_voice_mp3?: string; manual_mix_mp3?: string; manual_srt?: string } | undefined,
    toastMsg: string,
  ) => void
}

export function RerollStudioModal({
  open,
  projectId,
  buildName,
  clipId,
  sourceVariant,
  readOnly,
  onClose,
  onPauseMainPlayer,
  onPlayOriginalRange,
  onTakeApplied,
}: Props) {
  const [data, setData] = useState<ClipTakesResponse | null>(null)
  const [loading, setLoading] = useState(false)
  const [rerolling, setRerolling] = useState(false)
  const [applyingId, setApplyingId] = useState<string | null>(null)
  const [deletingId, setDeletingId] = useState<string | null>(null)
  const [err, setErr] = useState<string | null>(null)
  const [info, setInfo] = useState<string | null>(null)

  const [enDraft, setEnDraft] = useState('')
  const [stability, setStability] = useState(0.42)
  const [seedText, setSeedText] = useState('')
  const [contextMode, setContextMode] = useState<'sandwich' | 'single'>('sandwich')
  const [syncScript, setSyncScript] = useState(true)

  const audioRef = useRef<HTMLAudioElement | null>(null)
  const sessionRef = useRef(0)
  const [playingTakeId, setPlayingTakeId] = useState<string | null>(null)
  const textareaRef = useRef<HTMLTextAreaElement | null>(null)
  const onPauseMainPlayerRef = useRef(onPauseMainPlayer)
  onPauseMainPlayerRef.current = onPauseMainPlayer
  const onCloseRef = useRef(onClose)
  onCloseRef.current = onClose

  const stopTakeAudio = useCallback(() => {
    if (audioRef.current) {
      audioRef.current.pause()
      audioRef.current.onended = null
      audioRef.current.onerror = null
      audioRef.current.src = ''
      audioRef.current = null
    }
    setPlayingTakeId(null)
  }, [])

  useEffect(() => {
    sessionRef.current += 1
    if (!open || !clipId) {
      stopTakeAudio()
      return
    }
    const mySession = sessionRef.current
    onPauseMainPlayerRef.current()
    let cancelled = false
    setLoading(true)
    setErr(null)
    setInfo(null)
    api
      .getClipTakes(projectId, buildName, clipId, sourceVariant)
      .then((res) => {
        if (cancelled || mySession !== sessionRef.current) return
        setData(res)
        setEnDraft(res.current_en || '')
        setStability(res.default_stability || 0.42)
        setSeedText('')
      })
      .catch((e: any) => {
        if (!cancelled && mySession === sessionRef.current) setErr(e.message)
      })
      .finally(() => {
        if (!cancelled && mySession === sessionRef.current) setLoading(false)
      })
    return () => {
      cancelled = true
      sessionRef.current += 1
      stopTakeAudio()
    }
  }, [open, projectId, buildName, clipId, sourceVariant, stopTakeAudio])

  useEffect(() => {
    if (!open) return
    const onEsc = (e: KeyboardEvent) => {
      if (e.key === 'Escape') {
        stopTakeAudio()
        onCloseRef.current()
      }
    }
    window.addEventListener('keydown', onEsc)
    return () => window.removeEventListener('keydown', onEsc)
  }, [open, stopTakeAudio])

  if (!open || !clipId) return null

  const insertTag = (tag: string) => {
    const el = textareaRef.current
    const start = el?.selectionStart ?? enDraft.length
    const end = el?.selectionEnd ?? enDraft.length
    const prefix = enDraft.slice(0, start)
    const suffix = enDraft.slice(end)
    const sL = prefix && !prefix.endsWith(' ') ? ' ' : ''
    const sR = suffix && !suffix.startsWith(' ') ? ' ' : ''
    setEnDraft(`${prefix}${sL}${tag}${sR}${suffix}`)
    requestAnimationFrame(() => el?.focus())
  }

  const togglePlayTake = (take: RerollTakeItem) => {
    if (!take.stream_rel_path) return
    if (playingTakeId === take.take_id) {
      stopTakeAudio()
      return
    }
    onPauseMainPlayer()
    stopTakeAudio()
    const url = `${mediaStreamUrl(projectId, take.stream_rel_path)}?t=${Date.now()}`
    const audio = new Audio(url)
    audioRef.current = audio
    setPlayingTakeId(take.take_id)
    audio.onended = () => setPlayingTakeId(null)
    audio.onerror = () => setPlayingTakeId(null)
    audio.play().catch(() => setPlayingTakeId(null))
  }

  const handleReroll = async () => {
    if (!enDraft.trim() || readOnly) return
    const mySession = sessionRef.current
    setErr(null)
    setInfo(null)
    setRerolling(true)
    onPauseMainPlayer()
    stopTakeAudio()
    try {
      const parsedSeed = seedText.trim() ? Number(seedText.trim()) : null
      const res = await api.rerollClip(projectId, buildName, clipId, {
        en: enDraft.trim(),
        stability,
        seed: parsedSeed !== null && Number.isFinite(parsedSeed) ? parsedSeed : null,
        context_mode: contextMode,
        source_variant: sourceVariant,
        auto_apply: false,
        sync_script: syncScript,
      })
      if (mySession !== sessionRef.current) return
      setData((prev) => (prev ? { ...prev, takes: res.takes } : prev))
      setInfo(`已生成 ${res.take.label}（${res.take.wav_total_dur.toFixed(2)}s），正在自动试听`)
      if (res.take.stream_rel_path) {
        togglePlayTake(res.take)
      }
    } catch (e: any) {
      if (mySession === sessionRef.current) {
        setErr(e.message)
      }
    } finally {
      if (mySession === sessionRef.current) {
        setRerolling(false)
      }
    }
  }

  const handleApplyTake = async (take: RerollTakeItem) => {
    if (readOnly) return
    setErr(null)
    setInfo(null)
    setApplyingId(take.take_id)
    stopTakeAudio()
    try {
      const res = await api.applyClipTake(projectId, buildName, clipId, {
        take_id: take.take_id,
        source_variant: sourceVariant,
        preserve_anchor_screen: true,
        sync_script: syncScript,
      })
      setData((prev) => (prev ? { ...prev, current_take_id: take.take_id } : prev))
      const scopeLabel = data?.is_subclip ? `子句 #${clipId}` : `第 #${clipId} 句`
      onTakeApplied(
        res.edl,
        res.preview_files,
        `${scopeLabel}已采用「${take.label}」，左侧监视器已同步最新配音${res.script_synced ? '（台本已同步）' : ''}`,
      )
      setInfo(
        `已仅替换${scopeLabel}并同步至左侧监视器${
          data?.is_subclip && data.sibling_clip_ids.length > 0
            ? `（同句 ${data.sibling_clip_ids.map((x) => `#${x}`).join('、')} 保持不变）`
            : ''
        }`,
      )
    } catch (e: any) {
      setErr(e.message)
    } finally {
      setApplyingId(null)
    }
  }

  const handleDeleteTake = async (take: RerollTakeItem) => {
    if (readOnly || take.is_original) return
    setErr(null)
    setInfo(null)
    setDeletingId(take.take_id)
    if (playingTakeId === take.take_id) {
      stopTakeAudio()
    }
    try {
      const res = await api.deleteClipTake(projectId, buildName, clipId, take.take_id, sourceVariant)
      setData((prev) => (prev ? { ...prev, takes: res.takes } : prev))
      setInfo(`已删除重抽记录「${take.label}」及其音频缓存`)
    } catch (e: any) {
      setErr(e.message)
    } finally {
      setDeletingId(null)
    }
  }

  const takes = data?.takes ?? []
  const compareDur = data ? (data.is_subclip ? data.slot_dur : data.orig_dur) : 0

  return (
    <div className="fixed inset-0 z-50 flex items-center justify-center bg-black/55 p-4 backdrop-blur-[2px]">
      <div className="gz-panel flex max-h-[90vh] w-full max-w-3xl flex-col border-2 border-[var(--ink)] shadow-2xl">
        {/* 顶栏 */}
        <div className="flex items-center justify-between gap-3 border-b-2 border-[var(--ink)] bg-[var(--surface)] px-5 py-3.5">
          <div className="flex flex-wrap items-center gap-2.5">
            <span className="font-mono-tc bg-[var(--accent)] px-2 py-0.5 text-xs font-bold text-[var(--accent-on)]">
              {data?.is_subclip ? '子句独立重抽' : '单句重抽'}
            </span>
            <h3 className="text-base font-semibold text-[var(--text-primary)]">
              片段 #{clipId} 配音重抽实验室
            </h3>
            {data && (
              <span className="font-mono-tc text-xs text-[var(--text-secondary)]">
                {data.slot_start.toFixed(2)}s – {data.slot_end.toFixed(2)}s（
                {data.slot_dur.toFixed(2)}s）
              </span>
            )}
          </div>
          <div className="flex items-center gap-2">
            {data && (
              <button
                type="button"
                onClick={() => {
                  stopTakeAudio()
                  onPlayOriginalRange(data.slot_start, data.slot_end)
                }}
                className="gz-btn gz-btn-secondary h-8 px-2.5 text-xs"
              >
                <Volume2 className="h-3.5 w-3.5" />
                听左侧视频
              </button>
            )}
            <button
              type="button"
              onClick={() => {
                stopTakeAudio()
                onClose()
              }}
              className="gz-btn gz-btn-secondary h-8 w-8 p-0"
            >
              <X className="h-4 w-4" />
            </button>
          </div>
        </div>

        {/* 主体 */}
        <div className="flex-1 space-y-5 overflow-y-auto bg-[var(--paper)] p-5">
          {loading ? (
            <div className="flex items-center justify-center gap-2 py-12 text-sm text-[var(--text-secondary)]">
              <Loader2 className="h-4 w-4 animate-spin" />
              正在加载片段 #{clipId} 的配音版本...
            </div>
          ) : (
            <>
              {data?.is_subclip && (
                <div className="border border-[var(--accent-border)] bg-[var(--accent-soft)] px-4 py-2.5 text-xs leading-relaxed text-[var(--accent-ink)]">
                  当前重抽的是拆分子句 <strong>#{data.clip_id}</strong>（隶属第 #{data.seg_id}{' '}
                  句）。采用新版本时<strong>只替换 #{data.clip_id}</strong>，同句其他部分
                  {data.sibling_clip_ids.length > 0
                    ? `（${data.sibling_clip_ids.map((id) => `#${id}`).join('、')}）`
                    : ''}
                  保持完全不变。
                </div>
              )}

              {readOnly && (
                <div className="border border-[var(--warn-border)] bg-[var(--warn-soft)] px-4 py-2.5 text-xs text-[var(--warn)]">
                  当前为只读基准工程，仅支持试听原版；请先克隆为可写工程再重抽。
                </div>
              )}
              {err && (
                <div className="border border-[var(--danger-border)] bg-[var(--danger-soft)] px-4 py-2.5 text-sm text-[var(--danger)]">
                  {err}
                </div>
              )}
              {info && (
                <div className="border border-[var(--ok-border)] bg-[var(--ok-soft)] px-4 py-2.5 text-sm text-[var(--ok)]">
                  {info}
                </div>
              )}

              {data && (
                <section className="gz-panel space-y-3 p-4">
                  <div className="space-y-1.5 border-l-2 border-[var(--line-strong)] pl-3 text-xs">
                    {data.prev_en && (
                      <div className="truncate text-[var(--text-helper)]">
                        前段{data.prev_clip_id ? ` (#${data.prev_clip_id})` : ''}：{data.prev_en}
                      </div>
                    )}
                    <div className="text-sm font-medium text-[var(--text-primary)]">
                      整句中文参考：{data.zh}
                    </div>
                    {data.next_en && (
                      <div className="truncate text-[var(--text-helper)]">
                        后段{data.next_clip_id ? ` (#${data.next_clip_id})` : ''}：{data.next_en}
                      </div>
                    )}
                  </div>

                  <div>
                    <div className="mb-1.5 flex items-center justify-between">
                      <label className="text-xs font-semibold text-[var(--text-primary)]">
                        {data.is_subclip
                          ? `子句 #${data.clip_id} 重抽英文台词（仅此子句内容）`
                          : '重抽英文台词（支持直接改词或替换中文情绪标签）'}
                      </label>
                      <span className="font-mono-tc text-[11px] text-[var(--text-helper)]">
                        {data.default_model_id}
                      </span>
                    </div>
                    <textarea
                      ref={textareaRef}
                      rows={2}
                      value={enDraft}
                      disabled={readOnly || rerolling}
                      onChange={(e) => setEnDraft(e.target.value)}
                      className="gz-input w-full px-3 py-2 text-[15px] leading-relaxed"
                    />
                    <div className="mt-2 flex flex-wrap gap-1.5">
                      {QUICK_TAGS.map((tag) => (
                        <button
                          key={tag}
                          type="button"
                          disabled={readOnly || rerolling}
                          onClick={() => insertTag(tag)}
                          className="border border-[var(--warn-border)] bg-[var(--warn-soft)] px-2 py-0.5 text-xs font-medium text-[var(--warn)] transition hover:border-[var(--warn)] disabled:opacity-40"
                        >
                          {tag}
                        </button>
                      ))}
                    </div>
                  </div>

                  <div className="grid gap-3 border-t border-[var(--line-subtle)] pt-3 sm:grid-cols-2">
                    <div>
                      <div className="mb-1.5 text-xs font-medium text-[var(--text-secondary)]">
                        上下文模式
                      </div>
                      <div className="grid grid-cols-2 border border-[var(--line)] bg-[var(--paper-2)] p-0.5">
                        <button
                          type="button"
                          onClick={() => setContextMode('sandwich')}
                          className={`py-1.5 text-xs font-medium transition ${
                            contextMode === 'sandwich'
                              ? 'bg-[var(--surface)] text-[var(--accent-ink)] ring-1 ring-[var(--ink)]'
                              : 'text-[var(--text-secondary)]'
                          }`}
                        >
                          带前后片段上下文
                        </button>
                        <button
                          type="button"
                          onClick={() => setContextMode('single')}
                          className={`py-1.5 text-xs font-medium transition ${
                            contextMode === 'single'
                              ? 'bg-[var(--surface)] text-[var(--accent-ink)] ring-1 ring-[var(--ink)]'
                              : 'text-[var(--text-secondary)]'
                          }`}
                        >
                          仅本片段独立
                        </button>
                      </div>
                    </div>

                    <div className="grid grid-cols-[1fr_105px] gap-2.5">
                      <div>
                        <div className="mb-1 flex items-center justify-between text-xs">
                          <span className="text-[var(--text-secondary)]">稳定度</span>
                          <span className="font-mono-tc font-bold text-[var(--accent-ink)]">
                            {stability.toFixed(2)}
                          </span>
                        </div>
                        <input
                          type="range"
                          min={0.25}
                          max={0.7}
                          step={0.01}
                          disabled={readOnly || rerolling}
                          value={stability}
                          onChange={(e) => setStability(Number(e.target.value))}
                          style={{ accentColor: 'var(--accent)' }}
                          className="w-full cursor-pointer"
                        />
                      </div>
                      <div>
                        <label className="mb-1 block text-xs text-[var(--text-secondary)]">
                          Seed
                        </label>
                        <input
                          value={seedText}
                          disabled={readOnly || rerolling}
                          onChange={(e) => setSeedText(e.target.value)}
                          placeholder="留空随机"
                          className="gz-input font-mono-tc h-8 w-full px-2 text-xs"
                        />
                      </div>
                    </div>
                  </div>

                  <div className="flex flex-wrap items-center justify-between gap-3 pt-1">
                    <label className="inline-flex cursor-pointer items-center gap-1.5 text-xs text-[var(--text-secondary)]">
                      <input
                        type="checkbox"
                        checked={syncScript}
                        onChange={(e) => setSyncScript(e.target.checked)}
                        style={{ accentColor: 'var(--accent)' }}
                      />
                      台词改动同步写回台本
                    </label>

                    <button
                      type="button"
                      disabled={readOnly || rerolling || !enDraft.trim()}
                      onClick={handleReroll}
                      className="gz-btn gz-btn-primary h-9 px-4 text-sm"
                    >
                      {rerolling ? (
                        <>
                          <Loader2 className="h-4 w-4 animate-spin" />
                          正在合成新版本...
                        </>
                      ) : (
                        <>
                          <Sparkles className="h-4 w-4" />
                          生成新版本
                        </>
                      )}
                    </button>
                  </div>
                </section>
              )}

              {/* 版本对比试听 */}
              <section className="space-y-2.5">
                <div className="flex items-center justify-between">
                  <div className="flex items-center gap-2">
                    <Headphones className="h-4 w-4 text-[var(--accent-ink)]" />
                    <h4 className="text-sm font-semibold text-[var(--text-primary)]">
                      版本对比试听（共 {takes.length} 版）
                    </h4>
                  </div>
                  <span className="text-xs text-[var(--text-helper)]">
                    采用后左侧监视器自动切换为新配音
                  </span>
                </div>

                <div className="space-y-2">
                  {takes.map((t) => {
                    const isCurrent = data?.current_take_id === t.take_id
                    const isPlaying = playingTakeId === t.take_id
                    const durDiff = compareDur > 0 ? t.wav_total_dur - compareDur : 0
                    return (
                      <div
                        key={t.take_id}
                        className="gz-panel flex flex-wrap items-center justify-between gap-3 px-4 py-3 transition"
                        style={{
                          borderColor: isCurrent ? 'var(--ok)' : 'var(--line)',
                          backgroundColor: isCurrent ? 'var(--ok-soft)' : 'var(--surface)',
                        }}
                      >
                        <div className="flex min-w-0 flex-1 items-start gap-3">
                          <button
                            type="button"
                            disabled={!t.stream_rel_path}
                            onClick={() => togglePlayTake(t)}
                            className={`gz-btn mt-0.5 h-9 w-9 shrink-0 p-0 ${
                              isPlaying ? 'gz-btn-primary' : 'gz-btn-secondary'
                            }`}
                            title="试听干音"
                          >
                            {isPlaying ? (
                              <Pause className="h-4 w-4" />
                            ) : (
                              <Play className="h-4 w-4" />
                            )}
                          </button>

                          <div className="min-w-0 flex-1">
                            <div className="flex flex-wrap items-center gap-2">
                              <span className="text-sm font-semibold text-[var(--text-primary)]">
                                {t.label}
                              </span>
                              <span className="font-mono-tc text-xs text-[var(--text-secondary)]">
                                {t.wav_total_dur.toFixed(2)}s
                                {compareDur > 0 && (
                                  <span className="ml-1 text-[var(--text-helper)]">
                                    ({durDiff >= 0 ? '+' : ''}
                                    {durDiff.toFixed(2)}s)
                                  </span>
                                )}
                              </span>
                              {t.stability != null && (
                                <span className="font-mono-tc border border-[var(--line)] bg-[var(--paper)] px-1.5 py-0.5 text-[11px] text-[var(--text-secondary)]">
                                  stab {t.stability.toFixed(2)}
                                </span>
                              )}
                              {t.context_mode && (
                                <span className="border border-[var(--line)] bg-[var(--paper)] px-1.5 py-0.5 text-[11px] text-[var(--text-secondary)]">
                                  {t.context_mode === 'sandwich' ? '带上下文' : '独立重抽'}
                                </span>
                              )}
                              {isCurrent && (
                                <span className="inline-flex items-center gap-1 border border-[var(--ok-border)] bg-[var(--surface)] px-2 py-0.5 text-[11px] font-semibold text-[var(--ok)]">
                                  <Check className="h-3 w-3" />
                                  当前在轨
                                </span>
                              )}
                            </div>
                            <div className="mt-1 text-xs leading-relaxed text-[var(--text-body)]">
                              {t.en}
                            </div>
                          </div>
                        </div>

                        <div className="flex shrink-0 items-center gap-1.5">
                          {isCurrent ? (
                            <span className="font-mono-tc text-xs font-medium text-[var(--ok)]">
                              已采用
                            </span>
                          ) : (
                            <>
                              <button
                                type="button"
                                disabled={readOnly || applyingId !== null || deletingId !== null}
                                onClick={() => handleApplyTake(t)}
                                className="gz-btn gz-btn-ok h-8 px-3 text-xs"
                              >
                                {applyingId === t.take_id ? (
                                  <>
                                    <Loader2 className="h-3.5 w-3.5 animate-spin" />
                                    正在应用并同步...
                                  </>
                                ) : (
                                  <>
                                    <RefreshCw className="h-3.5 w-3.5" />
                                    采用此版本
                                  </>
                                )}
                              </button>
                              {!t.is_original && (
                                <button
                                  type="button"
                                  disabled={readOnly || applyingId !== null || deletingId !== null}
                                  onClick={() => handleDeleteTake(t)}
                                  className="gz-btn gz-btn-secondary h-8 w-8 p-0 text-[var(--danger)] hover:border-[var(--danger)]"
                                  title={`删除重抽记录 ${t.label}`}
                                >
                                  {deletingId === t.take_id ? (
                                    <Loader2 className="h-3.5 w-3.5 animate-spin" />
                                  ) : (
                                    <Trash2 className="h-3.5 w-3.5" />
                                  )}
                                </button>
                              )}
                            </>
                          )}
                        </div>
                      </div>
                    )
                  })}
                </div>
              </section>
            </>
          )}
        </div>

        {/* 简洁底栏 */}
        <div className="flex items-center justify-between gap-3 border-t border-[var(--line)] bg-[var(--surface)] px-5 py-3">
          <span className="text-xs text-[var(--text-secondary)]">
            采用后仅替换当前片段并刷新左侧监视器，随时可切回原版或按 Ctrl+Z 撤销。
          </span>
          <button
            type="button"
            onClick={() => {
              stopTakeAudio()
              onClose()
            }}
            className="gz-btn gz-btn-secondary h-8 px-4 text-xs"
          >
            完成
          </button>
        </div>
      </div>
    </div>
  )
}
