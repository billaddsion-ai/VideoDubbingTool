import { useCallback, useEffect, useMemo, useRef, useState } from 'react'
import {
  AlertTriangle,
  ArrowLeftToLine,
  Bot,
  CheckSquare,
  Film,
  Gauge,
  History,
  Link2,
  Magnet,
  Music,
  Play,
  RefreshCw,
  RotateCcw,
  Scissors,
  Sparkles,
  Trash2,
  Undo2,
  Volume2,
  Zap,
  ZoomIn,
  ZoomOut,
} from 'lucide-react'
import { api, mediaStreamUrl } from '../../api/client'
import type {
  AgentChatMessage,
  BuildInfo,
  EdlClipView,
  EdlDocument,
  EdlResponse,
  EdlVideoClipView,
  JobInfo,
  ProjectDetail,
  ReviewBundle,
} from '../../types/models'
import {
  projectSourceSegmentsToVideoTimeline,
  type SourceSegmentItem,
  type WaveformData,
} from '../../utils/liveEdlAudio'
import { FloatingNotice } from '../layout/FloatingNotice'
import { AgentChatDrawer } from '../review/AgentChatDrawer'
import { ClipWaveform } from './ClipWaveform'
import { RerollStudioModal } from './RerollStudioModal'

interface Props {
  detail: ProjectDetail
  selectedBuild: BuildInfo | null
  currentTime: number
  syncNonce?: number
  waveforms: Map<string, WaveformData>
  registerPlayheadListener?: (fn: ((sec: number) => void) | null) => void
  onSeek: (sec: number, loop?: [number, number] | null, autoPlay?: boolean) => void
  onPreviewSourceFrame: (sourceSec: number | null) => void
  onPauseMainPlayer: () => void
  onModalActiveChange: (open: boolean) => void
  onLiveEdlChange: (edl: EdlDocument | null) => void
  onManualAudioSynced: (previewFiles?: {
    manual_voice_mp3?: string
    manual_mix_mp3?: string
    manual_srt?: string
  }) => void
  onJobStarted: (job: JobInfo) => void
  onGoScript: () => void
}

interface AudioClipDragState {
  track: 'audio'
  mode: 'move' | 'trim-left' | 'trim-right'
  clipId: string
  batchIds: string[]
  minBatchStart: number
  startClientX: number
  origPlacedStart: number
  origSourceIn: number
  origSourceOut: number
  wavTotalDur: number
  tempo: number
  firstWordStart: number | null
  lastWordEnd: number | null
  prevEnd: number | null
  nextStart: number | null
  hasMoved: boolean
  livePlacedStart: number
  liveDeltaSec: number
  liveSourceIn: number
  liveSourceOut: number
  snapped: boolean
  snapGuideSec: number | null
}

interface VideoClipDragState {
  track: 'video'
  mode: 'move' | 'trim-left' | 'trim-right'
  vclipId: string
  origIndex: number
  startClientX: number
  origPlacedStart: number
  origSourceIn: number
  origSourceOut: number
  maxSourceDur: number
  speed: number
  prevEnd: number | null
  nextStart: number | null
  hasMoved: boolean
  livePlacedStart: number
  liveSourceIn: number
  liveSourceOut: number
  snapped: boolean
  snapGuideSec: number | null
  reorderTargetIdx: number | null
  reorderInsertSec: number | null
}

type ClipDragState = AudioClipDragState | VideoClipDragState

interface ContextMenuState {
  x: number
  y: number
  kind: 'audio' | 'video'
  id: string
}

const RAIL_W = 94
const VIDEO_SPEED_PRESETS = [0.5, 0.75, 1.0, 1.25, 1.5, 2.0, 3.0]

function formatSplitSilenceMsg(base: string, opResult: any): string {
  const tl = Number(opResult?.trimmed_left_sec || 0)
  const tr = Number(opResult?.trimmed_right_sec || 0)
  if (tl > 0.005 || tr > 0.005) {
    const parts: string[] = []
    if (tl > 0.005) parts.push(`左尾 ${tl.toFixed(2)}s`)
    if (tr > 0.005) parts.push(`右头 ${tr.toFixed(2)}s`)
    return `${base}（已自动抹除切口极低静音：${parts.join(' · ')}）`
  }
  return base
}

export function TimelineStage({
  detail,
  selectedBuild,
  currentTime,
  syncNonce = 0,
  waveforms,
  registerPlayheadListener,
  onSeek,
  onPreviewSourceFrame,
  onPauseMainPlayer,
  onModalActiveChange,
  onLiveEdlChange,
  onManualAudioSynced,
  onJobStarted,
  onGoScript,
}: Props) {
  const pid = detail.summary.project_id
  const isReadOnly = detail.summary.protected
  const buildName = selectedBuild?.name ?? null
  const showVideoTrack = Boolean(detail.summary.has_video || detail.summary.has_sfx)
  const hasSeparateBgm = Boolean(detail.media_files.track2_sfx && detail.media_files.track3_bgm)

  const [variant, setVariant] = useState<'initial' | 'agent' | 'manual'>('manual')
  const [edlRes, setEdlRes] = useState<EdlResponse | null>(null)
  const [review, setReview] = useState<ReviewBundle | null>(null)
  const [activeTrackKind, setActiveTrackKind] = useState<'audio' | 'video'>('audio')
  const [selectedClipId, setSelectedClipId] = useState<string | null>(null)
  const [selectedClipIds, setSelectedClipIds] = useState<string[]>([])
  const [selectedVideoClipId, setSelectedVideoClipId] = useState<string | null>(null)
  const [magneticLink, setMagneticLink] = useState(true)
  const [pxPerSec, setPxPerSec] = useState(52)
  const [isScrubbing, setIsScrubbing] = useState(false)
  const [clipDrag, setClipDrag] = useState<ClipDragState | null>(null)
  const clipDragRef = useRef<ClipDragState | null>(null)
  clipDragRef.current = clipDrag
  const [contextMenu, setContextMenu] = useState<ContextMenuState | null>(null)

  const timelineScrollRef = useRef<HTMLDivElement | null>(null)
  const timelineCanvasRef = useRef<HTMLDivElement | null>(null)
  const playheadLineRef = useRef<HTMLDivElement | null>(null)
  const playheadBadgeRef = useRef<HTMLDivElement | null>(null)
  const railTimeRef = useRef<HTMLDivElement | null>(null)
  const currentTimeRef = useRef(currentTime)
  const isScrubbingRef = useRef(isScrubbing)
  isScrubbingRef.current = isScrubbing
  const variantRef = useRef(variant)
  variantRef.current = variant
  const loadSeqRef = useRef(0)
  const skipVariantReloadRef = useRef(false)

  const [rerollClipId, setRerollClipId] = useState<string | null>(null)
  const [chatOpen, setChatOpen] = useState(false)
  const [editorChatMessages, setEditorChatMessages] = useState<AgentChatMessage[]>([])
  const [editorChatSending, setEditorChatSending] = useState(false)
  const [editorChatErr, setEditorChatErr] = useState<string | null>(null)
  const [showHistory, setShowHistory] = useState(false)
  const [busy, setBusy] = useState(false)
  const [err, setErr] = useState<string | null>(null)
  const [toast, setToast] = useState<string | null>(null)

  // Audio inspector drafts
  const [moveDraft, setMoveDraft] = useState('0')
  const [anchorDraft, setAnchorDraft] = useState(0)
  const [trimInDraft, setTrimInDraft] = useState('0')
  const [trimOutDraft, setTrimOutDraft] = useState('0')
  const [tempoDraft, setTempoDraft] = useState(1.0)
  const [gainDraft, setGainDraft] = useState(0.0)

  // Video inspector drafts
  const [vMoveDraft, setVMoveDraft] = useState('0')
  const [vTrimInDraft, setVTrimInDraft] = useState('0')
  const [vTrimOutDraft, setVTrimOutDraft] = useState('0')
  const [vSpeedDraft, setVSpeedDraft] = useState(1.0)

  useEffect(() => {
    onModalActiveChange(rerollClipId !== null)
    return () => onModalActiveChange(false)
  }, [rerollClipId, onModalActiveChange])

  useEffect(() => {
    onLiveEdlChange(edlRes?.edl ?? null)
  }, [edlRes?.edl, onLiveEdlChange])

  useEffect(() => {
    return () => onLiveEdlChange(null)
  }, [onLiveEdlChange])

  // 点击任意处或按 Esc 关闭右键菜单
  useEffect(() => {
    if (!contextMenu) return
    const close = () => setContextMenu(null)
    const onEsc = (e: KeyboardEvent) => {
      if (e.key === 'Escape') setContextMenu(null)
    }
    window.addEventListener('click', close)
    window.addEventListener('keydown', onEsc)
    return () => {
      window.removeEventListener('click', close)
      window.removeEventListener('keydown', onEsc)
    }
  }, [contextMenu])

  // Ctrl+滚轮围绕光标平滑缩放，Shift+滚轮横向滚动时间轴
  const pxPerSecRef = useRef(pxPerSec)
  pxPerSecRef.current = pxPerSec
  useEffect(() => {
    const el = timelineScrollRef.current
    if (!el) return
    const onWheel = (e: WheelEvent) => {
      if (e.ctrlKey || e.metaKey) {
        e.preventDefault()
        const oldPx = pxPerSecRef.current
        const factor = e.deltaY < 0 ? 1.14 : 1 / 1.14
        const nextPx = Math.max(20, Math.min(150, Math.round(oldPx * factor)))
        if (nextPx === oldPx) return
        const rect = el.getBoundingClientRect()
        const mouseX = e.clientX - rect.left
        const timeUnderCursor = (el.scrollLeft + mouseX) / oldPx
        setPxPerSec(nextPx)
        requestAnimationFrame(() => {
          el.scrollLeft = Math.max(0, timeUnderCursor * nextPx - mouseX)
        })
      } else if (e.shiftKey && Math.abs(e.deltaY) > 0) {
        e.preventDefault()
        el.scrollLeft += e.deltaY
      }
    }
    el.addEventListener('wheel', onWheel, { passive: false })
    return () => el.removeEventListener('wheel', onWheel)
  }, [Boolean(buildName)])

  // 60~120fps 命令式红线驱动与平滑跟滚（避免每帧触发顶层 React 重绘与键盘监听反复解绑）
  const prevScrollTimeRef = useRef(currentTime)
  const syncPlayheadDom = useCallback((sec: number, autoScroll: boolean) => {
    const prevT = prevScrollTimeRef.current
    prevScrollTimeRef.current = sec
    currentTimeRef.current = sec

    if (playheadLineRef.current) {
      playheadLineRef.current.style.transform = `translateX(${sec * pxPerSecRef.current}px)`
    }
    if (railTimeRef.current) {
      railTimeRef.current.textContent = `${sec.toFixed(2)}s`
    }
    if (playheadBadgeRef.current) {
      playheadBadgeRef.current.textContent = `${sec.toFixed(2)}s`
    }

    if (!autoScroll || clipDragRef.current || isScrubbingRef.current) return
    const delta = sec - prevT
    // 只有正常播放前进（0 < delta < 0.45s）才自动跟滚，避免缩放/点选时画布跳动
    if (delta <= 0.0005 || delta > 0.45) return
    const el = timelineScrollRef.current
    if (!el) return
    const headX = sec * pxPerSecRef.current
    const leftEdge = el.scrollLeft + 24
    const rightEdge = el.scrollLeft + el.clientWidth - 48
    if (headX > rightEdge) {
      el.scrollLeft = Math.max(0, headX - el.clientWidth * 0.25)
    } else if (headX < leftEdge && el.scrollLeft > 0) {
      el.scrollLeft = Math.max(0, headX - el.clientWidth * 0.25)
    }
  }, [])

  useEffect(() => {
    if (!registerPlayheadListener) return
    registerPlayheadListener((sec) => syncPlayheadDom(sec, true))
    return () => registerPlayheadListener(null)
  }, [registerPlayheadListener, syncPlayheadDom])

  useEffect(() => {
    if (Math.abs(currentTime - currentTimeRef.current) > 0.002) {
      syncPlayheadDom(currentTime, !registerPlayheadListener)
    } else if (playheadLineRef.current) {
      playheadLineRef.current.style.transform = `translateX(${currentTimeRef.current * pxPerSec}px)`
    }
  }, [currentTime, pxPerSec, registerPlayheadListener, syncPlayheadDom])

  const applyNewManualEdl = useCallback((nextEdl: EdlDocument, message?: string) => {
    loadSeqRef.current += 1
    if (variantRef.current !== 'manual') {
      skipVariantReloadRef.current = true
      setVariant('manual')
    }
    setEdlRes((prev) =>
      prev
        ? {
            ...prev,
            requested_variant: 'manual',
            resolved_variant: 'manual',
            available_variants: { ...prev.available_variants, manual: true },
            edl: nextEdl,
          }
        : prev,
    )
    if (message) setToast(message)
  }, [])

  const loadData = async () => {
    if (!buildName) return
    if (skipVariantReloadRef.current) {
      skipVariantReloadRef.current = false
      return
    }
    const seq = ++loadSeqRef.current
    setErr(null)
    try {
      const [eRes, rRes] = await Promise.all([
        api.getEdl(pid, buildName, variant),
        api.getReview(pid, buildName),
      ])
      if (seq !== loadSeqRef.current) return
      setEdlRes(eRes)
      setReview(rRes)
      const nextClips = eRes.edl.clips_view || []
      if (nextClips.length > 0) {
        const keep = nextClips.find((c) => c.clip_id === selectedClipId)
        const nextId = keep ? keep.clip_id : nextClips[0].clip_id
        setSelectedClipId(nextId)
        setSelectedClipIds((prev) => {
          const valid = prev.filter((id) => nextClips.some((c) => c.clip_id === id))
          return valid.length > 0 ? valid : [nextId]
        })
      }
      const nextVClips = eRes.edl.video_clips_view || []
      if (nextVClips.length > 0) {
        const keepV = nextVClips.find((v) => v.vclip_id === selectedVideoClipId)
        setSelectedVideoClipId(keepV ? keepV.vclip_id : nextVClips[0].vclip_id)
      }
    } catch (e: any) {
      if (seq === loadSeqRef.current) {
        setErr(e.message)
      }
    }
  }

  useEffect(() => {
    loadData()
  }, [pid, buildName, variant, syncNonce])

  useEffect(() => {
    if (!buildName) return
    api
      .getEditorChat(pid, buildName)
      .then((s) => setEditorChatMessages(s.messages || []))
      .catch(() => {})
  }, [pid, buildName])

  const clips: EdlClipView[] = edlRes?.edl.clips_view ?? []
  const videoClips: EdlVideoClipView[] = edlRes?.edl.video_clips_view ?? []
  const activeClip = clips.find((c) => c.clip_id === selectedClipId) ?? clips[0] ?? null
  const activeVideoClip =
    videoClips.find((v) => v.vclip_id === selectedVideoClipId) ?? videoClips[0] ?? null

  // 构造去重后的原始中文参考句段（按 seg_id 去重，优先用 segments_doc 的精准边界）
  const origChineseSegments: SourceSegmentItem[] = useMemo(() => {
    const segsFromDoc = detail.segments_doc?.segments
    if (segsFromDoc && segsFromDoc.length > 0) {
      return segsFromDoc.map((s) => ({
        seg_id: String(s.id),
        orig_start: Number(s.speech_start ?? s.start),
        orig_end: Number(s.speech_end ?? s.end),
        zh: String(s.zh || ''),
      }))
    }
    const map = new Map<string, SourceSegmentItem>()
    for (const c of clips) {
      if (!map.has(c.seg_id)) {
        map.set(c.seg_id, {
          seg_id: c.seg_id,
          orig_start: c.orig_start,
          orig_end: c.orig_end,
          zh: c.zh,
        })
      }
    }
    return Array.from(map.values())
  }, [detail.segments_doc?.segments, clips])

  // 将当前视频轨（含拖拽中的实时位移/裁切态）投影为中文原声参考块 -> 严丝合缝跟随视频！
  const liveVideoClipsForProjection: EdlVideoClipView[] = useMemo(() => {
    if (!clipDrag || clipDrag.track !== 'video' || !clipDrag.hasMoved) {
      return videoClips
    }
    return videoClips.map((vc) => {
      if (vc.vclip_id !== clipDrag.vclipId) return vc
      const dur = Math.max(
        0.1,
        (clipDrag.liveSourceOut - clipDrag.liveSourceIn) / Math.max(0.25, vc.speed),
      )
      return {
        ...vc,
        placed_start: clipDrag.livePlacedStart,
        source_in_sec: clipDrag.liveSourceIn,
        source_out_sec: clipDrag.liveSourceOut,
        placed_dur_sec: dur,
        placed_end_sec: clipDrag.livePlacedStart + dur,
      }
    })
  }, [videoClips, clipDrag])

  const projectedChineseRefs = useMemo(
    () => projectSourceSegmentsToVideoTimeline(origChineseSegments, liveVideoClipsForProjection),
    [origChineseSegments, liveVideoClipsForProjection],
  )

  // 播放/拖动预览线时，只按当前激活轨道自动跟随（且多选配音时不破坏多选集）
  useEffect(() => {
    if (clipDragRef.current) return
    if (activeTrackKind === 'video') {
      if (videoClips.length === 0) return
      const hitV = videoClips.find(
        (v) => currentTime >= v.placed_start - 0.005 && currentTime <= v.placed_end_sec + 0.005,
      )
      if (hitV && hitV.vclip_id !== selectedVideoClipId) {
        setSelectedVideoClipId(hitV.vclip_id)
      }
      return
    }
    if (clips.length === 0 || selectedClipIds.length > 1) return
    const underPlayhead = clips.find(
      (c) => currentTime >= c.placed_start - 0.005 && currentTime <= c.placed_end_sec + 0.005,
    )
    if (underPlayhead && underPlayhead.clip_id !== selectedClipId) {
      setSelectedClipId(underPlayhead.clip_id)
      setSelectedClipIds([underPlayhead.clip_id])
    }
  }, [currentTime, clips, videoClips, selectedClipId, selectedClipIds.length, selectedVideoClipId, activeTrackKind])

  useEffect(() => {
    if (!activeClip) return
    setMoveDraft(activeClip.placed_start.toFixed(3))
    setAnchorDraft(activeClip.anchor_word_idx ?? 0)
    setTrimInDraft(activeClip.source_in_sec.toFixed(3))
    setTrimOutDraft(activeClip.source_out_sec.toFixed(3))
    setTempoDraft(activeClip.tempo)
    setGainDraft(activeClip.gain_db)
  }, [
    activeClip?.clip_id,
    activeClip?.placed_start,
    activeClip?.source_in_sec,
    activeClip?.source_out_sec,
    activeClip?.tempo,
    activeClip?.gain_db,
    activeClip?.wav_path,
  ])

  useEffect(() => {
    if (!activeVideoClip) return
    setVMoveDraft(activeVideoClip.placed_start.toFixed(3))
    setVTrimInDraft(activeVideoClip.source_in_sec.toFixed(3))
    setVTrimOutDraft(activeVideoClip.source_out_sec.toFixed(3))
    setVSpeedDraft(activeVideoClip.speed)
  }, [
    activeVideoClip?.vclip_id,
    activeVideoClip?.placed_start,
    activeVideoClip?.source_in_sec,
    activeVideoClip?.source_out_sec,
    activeVideoClip?.speed,
  ])

  const runEdlOp = useCallback(
    async (
      payload: Record<string, any>,
      successMsg: string | ((opResult: any) => string),
    ) => {
      if (isReadOnly || !buildName) return
      setErr(null)
      setToast(null)
      setBusy(true)
      try {
        const res = await api.applyEdlOp(pid, buildName, {
          source_variant: edlRes?.resolved_variant ?? variant,
          ...payload,
        })
        const finalMsg =
          typeof successMsg === 'function' ? successMsg(res.op_result) : successMsg
        applyNewManualEdl(res.edl, finalMsg)
        const nextClips = res.edl.clips_view || []
        const nextVClips = res.edl.video_clips_view || []

        if (payload.op === 'split' || payload.op === 'split_at_time') {
          if (res.op_result?.left_clip_id) {
            const lid = String(res.op_result.left_clip_id)
            setSelectedClipId(lid)
            setSelectedClipIds([lid])
          }
        } else if (nextClips.length === 0) {
          setSelectedClipId(null)
          setSelectedClipIds([])
        } else if (!nextClips.some((c) => c.clip_id === selectedClipId)) {
          setSelectedClipId(nextClips[0].clip_id)
          setSelectedClipIds([nextClips[0].clip_id])
        } else {
          setSelectedClipIds((prev) => {
            const valid = prev.filter((id) => nextClips.some((c) => c.clip_id === id))
            return valid.length > 0 ? valid : [selectedClipId!]
          })
        }

        if (payload.op === 'video_split') {
          if (res.op_result?.right_vclip_id) {
            setSelectedVideoClipId(String(res.op_result.right_vclip_id))
          }
        } else if (
          nextVClips.length > 0 &&
          !nextVClips.some((v) => v.vclip_id === selectedVideoClipId)
        ) {
          setSelectedVideoClipId(nextVClips[0].vclip_id)
        }
      } catch (e: any) {
        setErr(e.message)
      } finally {
        setBusy(false)
      }
    },
    [
      isReadOnly,
      buildName,
      pid,
      edlRes?.resolved_variant,
      variant,
      applyNewManualEdl,
      selectedClipId,
      selectedVideoClipId,
    ],
  )

  const selectAllClipsFrom = useCallback(
    (anchorClip: EdlClipView) => {
      const rightIds = clips
        .filter((c) => c.placed_start >= anchorClip.placed_start - 0.005)
        .map((c) => c.clip_id)
      setActiveTrackKind('audio')
      setSelectedClipId(anchorClip.clip_id)
      setSelectedClipIds(rightIds)
      setToast(`已选中 #${anchorClip.clip_id} 及右侧共 ${rightIds.length} 条配音，可直接整体拖拽平移`)
    },
    [clips],
  )

  const canSplitAudioAtPlayhead = Boolean(
    activeClip &&
      !isReadOnly &&
      currentTime > activeClip.placed_start + 0.04 &&
      currentTime < activeClip.placed_end_sec - 0.04,
  )

  const videoUnderPlayhead = useMemo(
    () =>
      videoClips.find(
        (v) => currentTime > v.placed_start + 0.06 && currentTime < v.placed_end_sec - 0.06,
      ) ?? null,
    [videoClips, currentTime],
  )

  const canSplitVideoAtPlayhead = Boolean(showVideoTrack && !isReadOnly && videoUnderPlayhead)

  // 键盘快捷键：Ctrl+Z 撤销 / S 截断 / Delete 删除视频 / M 切换磁性联动 / ←→ 微移
  useEffect(() => {
    if (rerollClipId !== null || isReadOnly) return
    const onKeyDown = (e: KeyboardEvent) => {
      const target = e.target as HTMLElement | null
      const tag = target?.tagName
      if (tag === 'INPUT' || tag === 'TEXTAREA' || tag === 'SELECT' || target?.isContentEditable) {
        return
      }
      if ((e.ctrlKey || e.metaKey) && e.key.toLowerCase() === 'z' && !e.shiftKey) {
        if (edlRes?.edl.can_undo && !busy) {
          e.preventDefault()
          runEdlOp({ op: 'undo', reason: 'keyboard undo' }, '已撤销上一步时间轴编辑')
        }
        return
      }
      if (e.ctrlKey || e.metaKey || e.altKey) return

      if (e.key.toLowerCase() === 'm') {
        e.preventDefault()
        setMagneticLink((v) => {
          const next = !v
          setToast(
            next
              ? '已开启「磁性联动」：删/裁/变速/换位视频时自动吸附并联动配音'
              : '已关闭「磁性联动」：视频与配音轨道独立自由调整',
          )
          return next
        })
        return
      }

      if (e.key.toLowerCase() === 's' && !busy) {
        const nowSec = currentTimeRef.current
        if (activeTrackKind === 'video') {
          const hitVideo = videoClips.find(
            (v) => nowSec > v.placed_start + 0.06 && nowSec < v.placed_end_sec - 0.06,
          )
          if (hitVideo) {
            e.preventDefault()
            runEdlOp(
              {
                op: 'video_split',
                vclip_id: hitVideo.vclip_id,
                screen_sec: Number(nowSec.toFixed(3)),
                reason: `keyboard split video at ${nowSec.toFixed(2)}s`,
              },
              `已在 ${nowSec.toFixed(2)}s 截断视频 #${hitVideo.vclip_id}（游戏音效同步截断）`,
            )
            return
          }
        }
        if (
          activeClip &&
          nowSec > activeClip.placed_start + 0.04 &&
          nowSec < activeClip.placed_end_sec - 0.04
        ) {
          e.preventDefault()
          runEdlOp(
            {
              op: 'split_at_time',
              clip_id: activeClip.clip_id,
              screen_sec: Number(nowSec.toFixed(3)),
              reason: `split at playhead ${nowSec.toFixed(2)}s`,
            },
            (res) =>
              formatSplitSilenceMsg(
                `已在预览线 ${nowSec.toFixed(2)}s 拆分音频 #${activeClip.clip_id}`,
                res,
              ),
          )
          return
        }
      }

      if ((e.key === 'Delete' || e.key === 'Backspace') && !busy) {
        if (activeTrackKind === 'video' && activeVideoClip && videoClips.length > 1) {
          e.preventDefault()
          const useRipple = e.shiftKey ? !magneticLink : magneticLink
          runEdlOp(
            {
              op: 'video_delete',
              vclip_id: activeVideoClip.vclip_id,
              ripple: useRipple,
              link_audio: useRipple,
              reason: `keyboard delete video #${activeVideoClip.vclip_id}`,
            },
            (res) =>
              useRipple
                ? `已删除视频 #${activeVideoClip.vclip_id}，后续视频及 ${res?.linked_audio_moved ?? 0} 条配音已自动磁吸前移`
                : `已原地删除视频 #${activeVideoClip.vclip_id}（保留空隙）`,
          )
          return
        }
        if (activeTrackKind === 'audio' && (selectedClipIds.length > 0 || activeClip)) {
          e.preventDefault()
          const delIds =
            selectedClipIds.length > 0 ? selectedClipIds : activeClip ? [activeClip.clip_id] : []
          if (delIds.length > 0) {
            runEdlOp(
              {
                op: 'delete_clips',
                clip_ids: delIds,
                reason: `keyboard delete audio clips ${delIds.join(',')}`,
              },
              delIds.length > 1
                ? `已删除 ${delIds.length} 条配音片段（重抽上下文已自动同步，Ctrl+Z 可撤销）`
                : `已删除配音 #${delIds[0]}（重抽上下文已自动同步，Ctrl+Z 可撤销）`,
            )
          }
          return
        }
      }

      if ((e.key === 'ArrowLeft' || e.key === 'ArrowRight') && !busy) {
        const step = e.shiftKey ? 0.2 : 0.05
        const delta = e.key === 'ArrowLeft' ? -step : step
        if (activeTrackKind === 'video' && activeVideoClip) {
          e.preventDefault()
          const nextStart = Math.max(0, Number((activeVideoClip.placed_start + delta).toFixed(3)))
          runEdlOp(
            {
              op: 'video_move',
              vclip_id: activeVideoClip.vclip_id,
              new_placed_start: nextStart,
              prevent_overlap: true,
              reason: `keyboard nudge video ${delta >= 0 ? '+' : ''}${delta.toFixed(2)}s`,
            },
            `视频 #${activeVideoClip.vclip_id} ${delta < 0 ? '左移' : '右移'} ${Math.abs(delta).toFixed(2)}s → ${nextStart.toFixed(2)}s`,
          )
          return
        }
        if (selectedClipIds.length > 1) {
          e.preventDefault()
          runEdlOp(
            {
              op: 'batch_move_clips',
              clip_ids: selectedClipIds,
              delta_sec: delta,
              reason: `keyboard batch nudge ${selectedClipIds.length} clips`,
            },
            `已批量${delta < 0 ? '左移' : '右移'} ${selectedClipIds.length} 条配音 ${Math.abs(delta).toFixed(2)}s`,
          )
          return
        }
        if (activeClip) {
          e.preventDefault()
          const nextStart = Math.max(0, Number((activeClip.placed_start + delta).toFixed(3)))
          runEdlOp(
            {
              op: 'move',
              clip_id: activeClip.clip_id,
              new_placed_start: nextStart,
              anchor_word_idx: anchorDraft,
              reason: `keyboard nudge ${delta >= 0 ? '+' : ''}${delta.toFixed(2)}s`,
            },
            `#${activeClip.clip_id} ${delta < 0 ? '左移' : '右移'} ${Math.abs(delta).toFixed(2)}s → ${nextStart.toFixed(2)}s`,
          )
        }
      }
    }
    window.addEventListener('keydown', onKeyDown)
    return () => window.removeEventListener('keydown', onKeyDown)
  }, [
    rerollClipId,
    isReadOnly,
    edlRes?.edl.can_undo,
    busy,
    magneticLink,
    activeTrackKind,
    activeClip,
    selectedClipIds,
    activeVideoClip,
    videoClips,
    anchorDraft,
    runEdlOp,
  ])

  const handleSendEditorChat = async (text: string) => {
    if (!buildName) return
    setEditorChatErr(null)
    setEditorChatSending(true)
    try {
      const res = await api.sendEditorChat(pid, buildName, {
        message: text,
        source_variant: edlRes?.resolved_variant ?? variant,
        active_clip_id: activeClip?.clip_id ?? null,
        playhead_sec: Number(currentTimeRef.current.toFixed(3)),
      })
      setEditorChatMessages(res.messages)
      if (res.saved_manual) {
        applyNewManualEdl(
          res.edl,
          `剪辑助手已执行 ${res.edit_count} 步轨道调整，实时监视器已 0ms 生效`,
        )
      }
    } catch (e: any) {
      setEditorChatErr(e.message)
    } finally {
      setEditorChatSending(false)
    }
  }

  const handleResetEditorChat = async () => {
    if (!buildName) return
    setEditorChatErr(null)
    try {
      await api.resetEditorChat(pid, buildName)
      setEditorChatMessages([])
    } catch (e: any) {
      setEditorChatErr(e.message)
    }
  }

  if (!buildName) {
    return (
      <div className="gz-panel p-10 text-center text-sm text-[var(--text-secondary)]">
        当前工程暂无配音版本。请先在「04 配音合成」生成配音，或直接导入外部配音音频。
      </div>
    )
  }

  const handleTriggerAgent = async () => {
    setErr(null)
    try {
      const job = await api.runEditReview(pid, {
        build_name: buildName,
        dry_run: false,
        force: true,
      })
      onJobStarted(job)
    } catch (e: any) {
      setErr(e.message)
    }
  }

  const handleRenderManual = async () => {
    setErr(null)
    try {
      const job = await api.renderManual(pid, buildName, {
        source_variant: edlRes?.resolved_variant ?? variant,
        export_mp4: detail.summary.has_video,
      })
      onJobStarted(job)
    } catch (e: any) {
      setErr(e.message)
    }
  }

  const maxClipEnd = clips.reduce((acc, c) => Math.max(acc, c.placed_end_sec), 0)
  const maxVideoEnd = videoClips.reduce((acc, v) => Math.max(acc, v.placed_end_sec), 0)
  const totalDur = Math.max(
    edlRes?.edl.timeline_duration || edlRes?.edl.audio_duration || 10,
    maxClipEnd + 0.5,
    maxVideoEnd + 0.5,
    5,
  )
  const sourceDurMax = Math.max(detail.summary.duration || 0, edlRes?.edl.audio_duration || 0, 1)
  const trackContentWidth = Math.max(820, Math.ceil(totalDur * pxPerSec))

  const scrubAtClientX = (clientX: number) => {
    const canvas = timelineCanvasRef.current
    if (!canvas) return
    const rect = canvas.getBoundingClientRect()
    const sec = Math.max(0, Math.min(totalDur, (clientX - rect.left) / pxPerSec))
    onSeek(sec, null, false)
    if (activeTrackKind === 'video') {
      const hitV = videoClips.find(
        (v) => sec >= v.placed_start - 0.005 && sec <= v.placed_end_sec + 0.005,
      )
      if (hitV) setSelectedVideoClipId(hitV.vclip_id)
    } else if (selectedClipIds.length <= 1) {
      const hit = clips.find(
        (c) => sec >= c.placed_start - 0.005 && sec <= c.placed_end_sec + 0.005,
      )
      if (hit) {
        setSelectedClipId(hit.clip_id)
        setSelectedClipIds([hit.clip_id])
      }
    }
  }

  const handleTimelinePointerDown = (e: React.PointerEvent<HTMLDivElement>) => {
    if (e.button !== 0) return
    setContextMenu(null)
    e.preventDefault()
    e.currentTarget.setPointerCapture(e.pointerId)
    setIsScrubbing(true)
    scrubAtClientX(e.clientX)
  }

  const handleTimelinePointerMove = (e: React.PointerEvent<HTMLDivElement>) => {
    const drag = clipDragRef.current
    if (drag) {
      e.preventDefault()
      const dxPx = e.clientX - drag.startClientX
      const hasMoved = drag.hasMoved || Math.abs(dxPx) >= 5
      if (!hasMoved) return

      const dxSec = dxPx / pxPerSec
      if (drag.track === 'audio') {
        if (drag.mode === 'move') {
          const clipLen = (drag.origSourceOut - drag.origSourceIn) / drag.tempo
          const isBatch = drag.batchIds.length > 1
          let delta = isBatch
            ? Math.max(-drag.minBatchStart, dxSec)
            : Math.max(-drag.origPlacedStart, dxSec)
          let nextStart = Math.max(0, drag.origPlacedStart + delta)
          let snapped = false
          let snapGuideSec: number | null = null

          if (!e.altKey) {
            const snapTol = 0.14
            if (nextStart <= snapTol && (!isBatch || drag.minBatchStart <= snapTol)) {
              nextStart = 0
              snapped = true
              snapGuideSec = 0
            }
            if (!isBatch && drag.prevEnd !== null) {
              const safeLeft = drag.prevEnd + 0.01
              if (
                (nextStart < safeLeft && nextStart > safeLeft - 0.35) ||
                Math.abs(nextStart - safeLeft) <= snapTol
              ) {
                nextStart = safeLeft
                snapped = true
                snapGuideSec = drag.prevEnd
              }
            }
            if (!isBatch && drag.nextStart !== null) {
              const safeRight = Math.max(0, drag.nextStart - clipLen - 0.01)
              if (
                (nextStart > safeRight && nextStart < safeRight + 0.35) ||
                Math.abs(nextStart - safeRight) <= snapTol
              ) {
                nextStart = safeRight
                snapped = true
                snapGuideSec = drag.nextStart
              }
            }
            const playheadNow = currentTimeRef.current
            if (!snapped && Math.abs(nextStart - playheadNow) <= snapTol * 0.75) {
              nextStart = playheadNow
              snapped = true
              snapGuideSec = playheadNow
            }
            // 对齐到中文原声参考块起点（超实用！）
            if (!snapped) {
              for (const refSeg of projectedChineseRefs) {
                if (Math.abs(nextStart - refSeg.timeline_start) <= snapTol * 0.65) {
                  nextStart = refSeg.timeline_start
                  snapped = true
                  snapGuideSec = refSeg.timeline_start
                  break
                }
              }
            }
          }
          delta = nextStart - drag.origPlacedStart
          if (isBatch && drag.minBatchStart + delta < 0) {
            delta = -drag.minBatchStart
            nextStart = drag.origPlacedStart + delta
          }
          setClipDrag({
            ...drag,
            hasMoved: true,
            livePlacedStart: Number(nextStart.toFixed(3)),
            liveDeltaSec: Number(delta.toFixed(3)),
            snapped,
            snapGuideSec,
          })
        } else if (drag.mode === 'trim-left') {
          const maxIn = Math.min(
            drag.origSourceOut - 0.12,
            drag.firstWordStart !== null ? drag.firstWordStart : drag.origSourceOut - 0.12,
          )
          const nextIn = Math.max(0, Math.min(maxIn, drag.origSourceIn + dxSec * drag.tempo))
          setClipDrag({
            ...drag,
            hasMoved: true,
            liveSourceIn: Number(nextIn.toFixed(3)),
          })
        } else if (drag.mode === 'trim-right') {
          const minOut = Math.max(
            drag.origSourceIn + 0.12,
            drag.lastWordEnd !== null ? drag.lastWordEnd : drag.origSourceIn + 0.12,
          )
          const nextOut = Math.max(
            minOut,
            Math.min(drag.wavTotalDur, drag.origSourceOut + dxSec * drag.tempo),
          )
          setClipDrag({
            ...drag,
            hasMoved: true,
            liveSourceOut: Number(nextOut.toFixed(3)),
          })
        }
        return
      }

      // Video clip drag (move / reorder / trim-left / trim-right)
      if (drag.mode === 'move') {
        const clipLen = (drag.origSourceOut - drag.origSourceIn) / drag.speed
        let nextStart = Math.max(0, drag.origPlacedStart + dxSec)
        let snapped = false
        let snapGuideSec: number | null = null
        let reorderTargetIdx: number | null = null
        let reorderInsertSec: number | null = null

        // 磁性模式下拖越其他视频片段时触发换位插入指示线
        if (magneticLink && videoClips.length > 1) {
          const midSec = nextStart + clipLen * 0.5
          let targetIdx = videoClips.length - 1
          let insertSec = videoClips[videoClips.length - 1].placed_end_sec
          for (let i = 0; i < videoClips.length; i++) {
            const vc = videoClips[i]
            const vcMid = 0.5 * (vc.placed_start + vc.placed_end_sec)
            if (midSec < vcMid) {
              targetIdx = i
              insertSec = vc.placed_start
              break
            }
          }
          if (targetIdx !== drag.origIndex) {
            reorderTargetIdx = targetIdx
            reorderInsertSec = insertSec
            snapGuideSec = insertSec
            snapped = true
          }
        }

        if (reorderTargetIdx === null && !e.altKey) {
          const snapTol = 0.16
          if (nextStart <= snapTol) {
            nextStart = 0
            snapped = true
            snapGuideSec = 0
          }
          if (drag.prevEnd !== null) {
            if (
              Math.abs(nextStart - drag.prevEnd) <= snapTol ||
              (nextStart < drag.prevEnd && nextStart > drag.prevEnd - 0.4)
            ) {
              nextStart = drag.prevEnd
              snapped = true
              snapGuideSec = drag.prevEnd
            }
          }
          if (drag.nextStart !== null) {
            const tightRight = Math.max(0, drag.nextStart - clipLen)
            if (
              Math.abs(nextStart - tightRight) <= snapTol ||
              (nextStart > tightRight && nextStart < tightRight + 0.4)
            ) {
              nextStart = tightRight
              snapped = true
              snapGuideSec = drag.nextStart
            }
          }
          const playheadNow = currentTimeRef.current
          if (!snapped && Math.abs(nextStart - playheadNow) <= snapTol * 0.7) {
            nextStart = playheadNow
            snapped = true
            snapGuideSec = playheadNow
          }
        }

        setClipDrag({
          ...drag,
          hasMoved: true,
          livePlacedStart: Number(nextStart.toFixed(3)),
          snapped,
          snapGuideSec,
          reorderTargetIdx,
          reorderInsertSec,
        })
      } else if (drag.mode === 'trim-left') {
        const maxIn = drag.origSourceOut - 0.1 * drag.speed
        const rawIn = Math.max(0, Math.min(maxIn, drag.origSourceIn + dxSec * drag.speed))
        let nextPlaced = magneticLink
          ? drag.origPlacedStart
          : Math.max(0, drag.origPlacedStart + (rawIn - drag.origSourceIn) / drag.speed)
        if (!magneticLink && drag.prevEnd !== null) {
          nextPlaced = Math.max(drag.prevEnd, nextPlaced)
        }
        const clampedIn = magneticLink
          ? rawIn
          : Math.max(
              0,
              Math.min(maxIn, drag.origSourceIn + (nextPlaced - drag.origPlacedStart) * drag.speed),
            )
        onPreviewSourceFrame(clampedIn)
        setClipDrag({
          ...drag,
          hasMoved: true,
          liveSourceIn: Number(clampedIn.toFixed(3)),
          livePlacedStart: Number(nextPlaced.toFixed(3)),
          snapGuideSec: Number(nextPlaced.toFixed(3)),
        })
      } else if (drag.mode === 'trim-right') {
        const minOut = drag.origSourceIn + 0.1 * drag.speed
        const maxOutByNeighbor =
          !magneticLink && drag.nextStart !== null
            ? drag.origSourceIn +
              Math.max(0.1, drag.nextStart - drag.origPlacedStart) * drag.speed
            : drag.maxSourceDur
        const maxOut = Math.min(drag.maxSourceDur, maxOutByNeighbor)
        const nextOut = Math.max(minOut, Math.min(maxOut, drag.origSourceOut + dxSec * drag.speed))
        onPreviewSourceFrame(nextOut)
        const liveEnd = drag.origPlacedStart + (nextOut - drag.origSourceIn) / drag.speed
        setClipDrag({
          ...drag,
          hasMoved: true,
          liveSourceOut: Number(nextOut.toFixed(3)),
          snapGuideSec: Number(liveEnd.toFixed(3)),
        })
      }
      return
    }

    if (!isScrubbing) return
    e.preventDefault()
    scrubAtClientX(e.clientX)
  }

  const handleTimelinePointerEnd = (e: React.PointerEvent<HTMLDivElement>) => {
    const drag = clipDragRef.current
    if (drag) {
      if (e.currentTarget.hasPointerCapture(e.pointerId)) {
        e.currentTarget.releasePointerCapture(e.pointerId)
      }
      setClipDrag(null)
      if (drag.track === 'video' && drag.mode !== 'move') {
        onPreviewSourceFrame(null)
      }
      if (!drag.hasMoved) {
        scrubAtClientX(e.clientX)
        return
      }

      if (drag.track === 'audio') {
        if (drag.mode === 'move') {
          if (drag.batchIds.length > 1 && Math.abs(drag.liveDeltaSec) >= 0.005) {
            runEdlOp(
              {
                op: 'batch_move_clips',
                clip_ids: drag.batchIds,
                delta_sec: drag.liveDeltaSec,
                reason: `timeline batch drag ${drag.batchIds.length} clips`,
              },
              `已批量平移 ${drag.batchIds.length} 条配音（${drag.liveDeltaSec >= 0 ? '+' : ''}${drag.liveDeltaSec.toFixed(2)}s）`,
            )
          } else if (Math.abs(drag.livePlacedStart - drag.origPlacedStart) >= 0.005) {
            runEdlOp(
              {
                op: 'move',
                clip_id: drag.clipId,
                new_placed_start: drag.livePlacedStart,
                anchor_word_idx: anchorDraft,
                reason: 'timeline direct drag move',
              },
              `已拖动音频 #${drag.clipId} 至 ${drag.livePlacedStart.toFixed(2)}s`,
            )
          }
        } else if (
          (drag.mode === 'trim-left' && Math.abs(drag.liveSourceIn - drag.origSourceIn) >= 0.005) ||
          (drag.mode === 'trim-right' && Math.abs(drag.liveSourceOut - drag.origSourceOut) >= 0.005)
        ) {
          runEdlOp(
            {
              op: 'trim',
              clip_id: drag.clipId,
              new_source_in: drag.liveSourceIn,
              new_source_out: drag.liveSourceOut,
              reason: `timeline edge ${drag.mode}`,
            },
            `已微裁音频 #${drag.clipId} 入出点（${drag.liveSourceIn.toFixed(2)}s → ${drag.liveSourceOut.toFixed(2)}s）`,
          )
        }
        return
      }

      // Commit video drag
      if (drag.mode === 'move') {
        if (drag.reorderTargetIdx !== null && drag.reorderTargetIdx !== drag.origIndex) {
          runEdlOp(
            {
              op: 'video_reorder',
              vclip_id: drag.vclipId,
              target_index: drag.reorderTargetIdx,
              link_audio: magneticLink,
              reason: `timeline drag reorder video #${drag.vclipId}`,
            },
            (res) =>
              `已将视频 #${drag.vclipId} 换位至第 ${drag.reorderTargetIdx! + 1} 段，并同步带走 ${res?.linked_audio_moved ?? 0} 条配音`,
          )
        } else if (Math.abs(drag.livePlacedStart - drag.origPlacedStart) >= 0.005) {
          runEdlOp(
            {
              op: 'video_move',
              vclip_id: drag.vclipId,
              new_placed_start: drag.livePlacedStart,
              prevent_overlap: true,
              reason: 'timeline direct drag video move',
            },
            `已拖动视频 #${drag.vclipId} 至 ${drag.livePlacedStart.toFixed(2)}s（游戏音效同步移动）`,
          )
        }
      } else if (
        (drag.mode === 'trim-left' && Math.abs(drag.liveSourceIn - drag.origSourceIn) >= 0.005) ||
        (drag.mode === 'trim-right' && Math.abs(drag.liveSourceOut - drag.origSourceOut) >= 0.005)
      ) {
        runEdlOp(
          {
            op: 'video_trim',
            vclip_id: drag.vclipId,
            new_source_in: drag.liveSourceIn,
            new_source_out: drag.liveSourceOut,
            ripple: magneticLink,
            link_audio: magneticLink,
            prevent_overlap: !magneticLink,
            reason: `timeline video edge ${drag.mode}`,
          },
          (res) =>
            magneticLink
              ? `已磁性裁切视频 #${drag.vclipId}（${drag.liveSourceIn.toFixed(2)}→${drag.liveSourceOut.toFixed(2)}s），并同步吸附 ${res?.linked_audio_moved ?? 0} 条配音`
              : `已裁切视频 #${drag.vclipId} 源区间（${drag.liveSourceIn.toFixed(2)}s → ${drag.liveSourceOut.toFixed(2)}s）`,
        )
      }
      return
    }

    if (!isScrubbing) return
    if (e.currentTarget.hasPointerCapture(e.pointerId)) {
      e.currentTarget.releasePointerCapture(e.pointerId)
    }
    setIsScrubbing(false)
  }

  const startAudioClipDrag = (
    e: React.PointerEvent,
    clip: EdlClipView,
    clipIdx: number,
    mode: 'move' | 'trim-left' | 'trim-right',
  ) => {
    if (e.button !== 0) return
    setContextMenu(null)
    e.stopPropagation()
    e.preventDefault()
    setActiveTrackKind('audio')
    setSelectedClipId(clip.clip_id)

    // 支持 Shift 区间连选 / Ctrl 多选，方便整体拖拽多条配音
    let nextSelectedIds = selectedClipIds
    if (mode === 'move' && (e.ctrlKey || e.metaKey)) {
      if (selectedClipIds.includes(clip.clip_id)) {
        nextSelectedIds =
          selectedClipIds.length > 1
            ? selectedClipIds.filter((id) => id !== clip.clip_id)
            : [clip.clip_id]
      } else {
        nextSelectedIds = [...selectedClipIds, clip.clip_id]
      }
      setSelectedClipIds(nextSelectedIds)
      return
    } else if (mode === 'move' && e.shiftKey && selectedClipId) {
      const aIdx = clips.findIndex((c) => c.clip_id === selectedClipId)
      if (aIdx >= 0) {
        const lo = Math.min(aIdx, clipIdx)
        const hi = Math.max(aIdx, clipIdx)
        nextSelectedIds = clips.slice(lo, hi + 1).map((c) => c.clip_id)
        setSelectedClipIds(nextSelectedIds)
        return
      }
    } else if (!selectedClipIds.includes(clip.clip_id) || mode !== 'move') {
      nextSelectedIds = [clip.clip_id]
      setSelectedClipIds(nextSelectedIds)
    }

    if (isReadOnly || busy) {
      scrubAtClientX(e.clientX)
      return
    }

    timelineCanvasRef.current?.setPointerCapture(e.pointerId)
    const words = clip.words_screen || []
    const prevClip = clipIdx > 0 ? clips[clipIdx - 1] : null
    const nextClip = clipIdx + 1 < clips.length ? clips[clipIdx + 1] : null
    const batchTargets = clips.filter((c) => nextSelectedIds.includes(c.clip_id))
    const minBatchStart = batchTargets.reduce(
      (m, c) => Math.min(m, c.placed_start),
      clip.placed_start,
    )

    setClipDrag({
      track: 'audio',
      mode,
      clipId: clip.clip_id,
      batchIds: mode === 'move' ? nextSelectedIds : [clip.clip_id],
      minBatchStart,
      startClientX: e.clientX,
      origPlacedStart: clip.placed_start,
      origSourceIn: clip.source_in_sec,
      origSourceOut: clip.source_out_sec,
      wavTotalDur: clip.wav_total_dur,
      tempo: clip.tempo,
      firstWordStart: words.length > 0 ? words[0].clip_rel_start : null,
      lastWordEnd: words.length > 0 ? words[words.length - 1].clip_rel_end : null,
      prevEnd: prevClip ? prevClip.placed_end_sec : null,
      nextStart: nextClip ? nextClip.placed_start : null,
      hasMoved: mode !== 'move',
      livePlacedStart: clip.placed_start,
      liveDeltaSec: 0,
      liveSourceIn: clip.source_in_sec,
      liveSourceOut: clip.source_out_sec,
      snapped: false,
      snapGuideSec: null,
    })
  }

  const startVideoClipDrag = (
    e: React.PointerEvent,
    vc: EdlVideoClipView,
    vcIdx: number,
    mode: 'move' | 'trim-left' | 'trim-right',
  ) => {
    if (e.button !== 0) return
    setContextMenu(null)
    e.stopPropagation()
    e.preventDefault()
    setActiveTrackKind('video')
    setSelectedVideoClipId(vc.vclip_id)

    if (isReadOnly || busy) {
      scrubAtClientX(e.clientX)
      return
    }

    timelineCanvasRef.current?.setPointerCapture(e.pointerId)
    const prevVc = vcIdx > 0 ? videoClips[vcIdx - 1] : null
    const nextVc = vcIdx + 1 < videoClips.length ? videoClips[vcIdx + 1] : null
    setClipDrag({
      track: 'video',
      mode,
      vclipId: vc.vclip_id,
      origIndex: vcIdx,
      startClientX: e.clientX,
      origPlacedStart: vc.placed_start,
      origSourceIn: vc.source_in_sec,
      origSourceOut: vc.source_out_sec,
      maxSourceDur: Math.max(sourceDurMax, vc.source_out_sec),
      speed: vc.speed,
      prevEnd: prevVc ? prevVc.placed_end_sec : null,
      nextStart: nextVc ? nextVc.placed_start : null,
      hasMoved: mode !== 'move',
      livePlacedStart: vc.placed_start,
      liveSourceIn: vc.source_in_sec,
      liveSourceOut: vc.source_out_sec,
      snapped: false,
      snapGuideSec: null,
      reorderTargetIdx: null,
      reorderInsertSec: null,
    })
  }

  const overlaps = edlRes?.edl.overlaps ?? []
  const videoOverlaps = edlRes?.edl.video_overlaps ?? []
  const editorHistory = [
    ...(review?.stage1_history ?? []).map((x) => ({ ...x, summary: `[Stage 1] ${x.summary}` })),
    ...(review?.stage2_history ?? []).map((x) => ({ ...x, summary: `[Stage 2] ${x.summary}` })),
  ]

  const majorStep = pxPerSec >= 60 ? 2 : 5
  const totalSecCeil = Math.ceil(totalDur)
  const canvasHeight = showVideoTrack ? 344 : 260
  const activeSnapGuide = clipDrag?.hasMoved ? clipDrag.snapGuideSec : null
  const reorderBarSec =
    clipDrag?.track === 'video' && clipDrag.hasMoved ? clipDrag.reorderInsertSec : null

  return (
    <div className={`grid gap-4 ${chatOpen ? 'xl:grid-cols-[1fr_360px]' : 'grid-cols-1'}`}>
      <div className="min-w-0 space-y-4">
        {/* 顶栏：轨道基线 + 0ms 实时监听 + BGM 独立状态 + AI 精剪 + 剪辑助手 + 封装 */}
        <div className="gz-panel gz-rule-top flex flex-wrap items-center justify-between gap-3 px-4 py-3">
          <div className="flex flex-wrap items-center gap-2">
            <span className="font-mono-tc text-xs font-semibold uppercase tracking-wider text-[var(--text-helper)]">
              轨道基线
            </span>
            {(['initial', 'agent', 'manual'] as const).map((v) => {
              const available =
                v === 'initial'
                  ? edlRes?.available_variants.initial
                  : v === 'agent'
                    ? edlRes?.available_variants.agent
                    : edlRes?.available_variants.manual
              const label =
                v === 'initial' ? '初剪基线' : v === 'agent' ? 'AI 精剪' : '手动精修'
              const isCur = edlRes?.resolved_variant === v
              return (
                <button
                  key={v}
                  disabled={!available && v !== 'manual'}
                  onClick={() => setVariant(v)}
                  className={`gz-btn h-8 px-3 text-xs ${
                    isCur ? 'gz-btn-primary' : 'gz-btn-secondary'
                  }`}
                >
                  {label}
                </button>
              )
            })}

            <span className="hidden items-center gap-1 border border-[var(--ok-border)] bg-[var(--ok-soft)] px-2 py-0.5 text-xs font-medium text-[var(--ok)] lg:inline-flex">
              <Zap className="h-3 w-3" />
              0ms 实时监听
            </span>

            {hasSeparateBgm && (
              <span
                className="hidden items-center gap-1 border border-[var(--line)] bg-[var(--paper)] px-2 py-0.5 text-xs text-[var(--text-secondary)] xl:inline-flex"
                title="音轨 3 背景音乐已自动独立并始终固定在最左端 0.00s 原速连续播放，不随视频截断或加速跳动"
              >
                <Music className="h-3 w-3 text-[var(--accent-ink)]" />
                BGM 轨3独立连续
              </span>
            )}
          </div>

          <div className="flex flex-wrap items-center gap-2">
            <button
              onClick={handleTriggerAgent}
              disabled={isReadOnly}
              className="gz-btn gz-btn-ink h-8 px-3 text-xs"
            >
              <Sparkles className="h-3.5 w-3.5" />
              AI 两阶段精剪
            </button>
            <button
              onClick={() => setChatOpen((v) => !v)}
              className={`gz-btn h-8 px-3 text-xs ${
                chatOpen ? 'gz-btn-primary' : 'gz-btn-secondary'
              }`}
            >
              <Bot className="h-3.5 w-3.5" />
              剪辑助手
            </button>
            <button
              onClick={handleRenderManual}
              disabled={isReadOnly}
              className="gz-btn gz-btn-ok h-8 px-3.5 text-xs"
              title="使用 FFmpeg 将当前视频轨、绑定游戏音效(轨2)、独立连续BGM(轨3)、配音与字幕封装为最终 MP4"
            >
              <Film className="h-3.5 w-3.5" />
              {detail.summary.has_video ? '封装精修 MP4' : '导出精修音频'}
            </button>
          </div>
        </div>

        <FloatingNotice
          toast={toast}
          error={err}
          onClearToast={() => setToast(null)}
          onClearError={() => setErr(null)}
        />
        {(overlaps.length > 0 || videoOverlaps.length > 0) && (
          <div className="flex items-center gap-2 border border-[var(--danger-border)] bg-[var(--danger-soft)] px-4 py-2.5 text-sm text-[var(--danger)]">
            <AlertTriangle className="h-4 w-4 shrink-0" />
            检测到 {overlaps.length + videoOverlaps.length} 处相邻片段重叠，直接拖动片段即可拉开安全间距。
          </div>
        )}

        {/* 多轨手动剪辑区 */}
        <div className="gz-panel overflow-hidden">
          <div className="flex min-h-[52px] flex-wrap items-center justify-between gap-2 border-b border-[var(--line)] bg-[var(--surface)] px-4 py-2">
            <div className="flex flex-wrap items-center gap-2">
              {showVideoTrack && (
                <button
                  type="button"
                  onClick={() => setMagneticLink((v) => !v)}
                  className={`gz-btn h-8 px-2.5 text-xs ${
                    magneticLink ? 'gz-btn-accent-soft' : 'gz-btn-secondary'
                  }`}
                  title="快捷键 M：开启后，删/裁/变速/换位视频时自动吸附收口，并联动前移/跟随对应配音片段"
                >
                  <Magnet className="h-3.5 w-3.5" />
                  磁性联动：{magneticLink ? '开' : '关'}
                </button>
              )}

              {showVideoTrack && (
                <button
                  type="button"
                  disabled={isReadOnly || busy || !canSplitVideoAtPlayhead}
                  onClick={() => {
                    const nowSec = currentTimeRef.current
                    const hitV =
                      videoClips.find(
                        (v) => nowSec > v.placed_start + 0.06 && nowSec < v.placed_end_sec - 0.06,
                      ) ?? videoUnderPlayhead
                    if (!hitV) return
                    setActiveTrackKind('video')
                    runEdlOp(
                      {
                        op: 'video_split',
                        vclip_id: hitV.vclip_id,
                        screen_sec: Number(nowSec.toFixed(3)),
                        reason: `toolbar split video at ${nowSec.toFixed(2)}s`,
                      },
                      `已在 ${nowSec.toFixed(2)}s 截断视频 #${hitV.vclip_id}（游戏音效同步截断）`,
                    )
                  }}
                  className={`gz-btn h-8 px-2.5 text-xs ${
                    activeTrackKind === 'video' ? 'gz-btn-primary' : 'gz-btn-secondary'
                  }`}
                  title="在红线位置截断视频轨与绑定的游戏音效（BGM 保持连续不变）"
                >
                  <Scissors className="h-3.5 w-3.5" />
                  截断视频{activeTrackKind === 'video' ? ' (S)' : ''}
                </button>
              )}

              <button
                type="button"
                disabled={isReadOnly || busy || !canSplitAudioAtPlayhead}
                onClick={() => {
                  if (!activeClip) return
                  const nowSec = currentTimeRef.current
                  setActiveTrackKind('audio')
                  runEdlOp(
                    {
                      op: 'split_at_time',
                      clip_id: activeClip.clip_id,
                      screen_sec: Number(nowSec.toFixed(3)),
                      reason: `toolbar split at ${nowSec.toFixed(2)}s`,
                    },
                    (res) =>
                      formatSplitSilenceMsg(
                        `已在预览线 ${nowSec.toFixed(2)}s 拆分音频 #${activeClip.clip_id}`,
                        res,
                      ),
                  )
                }}
                className={`gz-btn h-8 px-2.5 text-xs ${
                  activeTrackKind === 'audio' ? 'gz-btn-primary' : 'gz-btn-secondary'
                }`}
                title="在红线位置无损拆分配音，并自动抹除切口两端的极低静音区域"
              >
                <Scissors className="h-3.5 w-3.5" />
                截断配音{activeTrackKind === 'audio' ? ' (S)' : ''}
              </button>

              {showVideoTrack && activeTrackKind === 'video' && activeVideoClip && (
                <button
                  type="button"
                  disabled={isReadOnly || busy || videoClips.length <= 1}
                  onClick={() =>
                    runEdlOp(
                      {
                        op: 'video_delete',
                        vclip_id: activeVideoClip.vclip_id,
                        ripple: magneticLink,
                        link_audio: magneticLink,
                        reason: `toolbar delete video #${activeVideoClip.vclip_id}`,
                      },
                      (res) =>
                        magneticLink
                          ? `已删除视频 #${activeVideoClip.vclip_id}，后续视频及 ${res?.linked_audio_moved ?? 0} 条配音已自动磁吸前移`
                          : `已原地删除视频 #${activeVideoClip.vclip_id}（留黑屏空隙）`,
                    )
                  }
                  className="gz-btn gz-btn-secondary h-8 px-2.5 text-xs text-[var(--danger)]"
                  title={
                    magneticLink
                      ? '删除视频片段并自动磁吸前移后续视频与配音（快捷键 Delete）'
                      : '原地删除视频片段（快捷键 Delete）'
                  }
                >
                  <Trash2 className="h-3.5 w-3.5" />
                  {magneticLink ? '删视频并吸附' : '删除视频'}
                </button>
              )}

              {activeTrackKind === 'audio' && activeClip && (
                <>
                  <button
                    type="button"
                    disabled={isReadOnly || busy}
                    onClick={() => {
                      const delIds =
                        selectedClipIds.length > 0 ? selectedClipIds : [activeClip.clip_id]
                      runEdlOp(
                        {
                          op: 'delete_clips',
                          clip_ids: delIds,
                          reason: `toolbar delete audio clips ${delIds.join(',')}`,
                        },
                        delIds.length > 1
                          ? `已删除 ${delIds.length} 条配音片段（重抽上下文已自动同步，Ctrl+Z 可撤销）`
                          : `已删除配音 #${delIds[0]}（重抽上下文已自动同步，Ctrl+Z 可撤销）`,
                      )
                    }}
                    className="gz-btn gz-btn-secondary h-8 px-2.5 text-xs text-[var(--danger)]"
                    title="删除选中的配音片段（快捷键 Delete，重抽上下文自动同步，Ctrl+Z 可撤销）"
                  >
                    <Trash2 className="h-3.5 w-3.5" />
                    {selectedClipIds.length > 1
                      ? `删除 ${selectedClipIds.length} 条配音`
                      : '删除配音'}
                  </button>
                  <button
                    type="button"
                    disabled={isReadOnly || busy}
                    onClick={() => selectAllClipsFrom(activeClip)}
                    className={`gz-btn h-8 px-2.5 text-xs ${
                      selectedClipIds.length > 1 ? 'gz-btn-accent-soft' : 'gz-btn-secondary'
                    }`}
                    title="一键选中当前配音及其右侧全部配音，方便一起左右拖拽平移（也可 Ctrl/Shift+点击多选）"
                  >
                    <CheckSquare className="h-3.5 w-3.5" />
                    {selectedClipIds.length > 1 ? `已多选 ${selectedClipIds.length} 条` : '选右侧全部'}
                  </button>
                </>
              )}

              <button
                type="button"
                disabled={isReadOnly || busy || !edlRes?.edl.can_undo}
                onClick={() =>
                  runEdlOp({ op: 'undo', reason: 'toolbar undo' }, '已撤销上一步时间轴修改')
                }
                className="gz-btn gz-btn-secondary h-8 px-2.5 text-xs"
                title="快捷键 Ctrl+Z（联动操作可一键同时撤销视频与配音）"
              >
                <Undo2 className="h-3.5 w-3.5" />
                撤销
              </button>
            </div>

            <div className="flex items-center gap-1.5">
              <span className="hidden text-[11px] text-[var(--text-helper)] 2xl:inline">
                Ctrl+滚轮缩放 · Shift+滚轮横移 · 右键菜单
              </span>
              <button
                onClick={() => setPxPerSec((p) => Math.max(20, p - 10))}
                className="gz-btn gz-btn-secondary h-7 w-7 p-0"
                title="缩小时间轴"
              >
                <ZoomOut className="h-3.5 w-3.5" />
              </button>
              <span className="font-mono-tc w-14 text-center text-xs text-[var(--text-secondary)]">
                {pxPerSec}px/s
              </span>
              <button
                onClick={() => setPxPerSec((p) => Math.min(150, p + 12))}
                className="gz-btn gz-btn-secondary h-7 w-7 p-0"
                title="放大时间轴"
              >
                <ZoomIn className="h-3.5 w-3.5" />
              </button>
              <button
                onClick={() => setShowHistory((v) => !v)}
                className={`gz-btn ml-1 h-7 px-2.5 text-xs ${
                  showHistory ? 'gz-btn-accent-soft' : 'gz-btn-secondary'
                }`}
              >
                <History className="h-3.5 w-3.5" />
                记录 ({edlRes?.edl.edit_history?.length ?? 0})
              </button>
            </div>
          </div>

          <div className="flex overflow-hidden bg-[var(--paper-2)]">
            {/* 左侧轨道标签栏 */}
            <div
              className="z-20 shrink-0 border-r border-[var(--line-strong)] bg-[var(--surface)] select-none"
              style={{ width: `${RAIL_W}px` }}
            >
              <div
                ref={railTimeRef}
                className="font-mono-tc flex h-9 items-center justify-center border-b border-[var(--line)] text-[11px] font-semibold text-[var(--text-helper)]"
              >
                {currentTimeRef.current.toFixed(2)}s
              </div>

              {showVideoTrack && (
                <div
                  onClick={() => setActiveTrackKind('video')}
                  className={`flex h-[84px] cursor-pointer flex-col justify-center border-b border-[var(--line)] px-2 transition-colors ${
                    activeTrackKind === 'video' ? 'bg-[var(--accent-soft)]/55' : ''
                  }`}
                >
                  <span className="inline-flex items-center gap-1 text-xs font-semibold text-[var(--text-primary)]">
                    <Film className="h-3 w-3 text-[var(--accent-ink)]" />
                    视频主轨
                  </span>
                  <span className="mt-0.5 inline-flex items-center gap-0.5 text-[10px] font-medium text-[var(--ok)]">
                    <Link2 className="h-2.5 w-2.5 shrink-0" />
                    {hasSeparateBgm
                      ? '绑定音效(轨2)'
                      : detail.summary.has_sfx
                        ? '绑定音效'
                        : '画面同步'}
                  </span>
                </div>
              )}

              <div className="flex h-[60px] flex-col justify-center border-b border-[var(--line)] px-2">
                <span className="text-xs font-semibold text-[var(--text-secondary)]">原声参考</span>
                <span className="font-mono-tc text-[10px] text-[var(--ok)]">实时跟视频</span>
              </div>

              <div
                onClick={() => setActiveTrackKind('audio')}
                className={`flex h-[160px] cursor-pointer flex-col justify-center px-2 transition-colors ${
                  activeTrackKind === 'audio' ? 'bg-[var(--accent-soft)]/55' : ''
                }`}
              >
                <span className="text-xs font-semibold text-[var(--accent-ink)]">配音轨道</span>
                <span className="font-mono-tc text-[10px] text-[var(--text-helper)]">
                  波形 · 可多选
                </span>
              </div>
            </div>

            {/* 右侧可滚动画布 */}
            <div ref={timelineScrollRef} className="flex-1 overflow-x-auto">
              <div
                ref={timelineCanvasRef}
                onPointerDown={handleTimelinePointerDown}
                onPointerMove={handleTimelinePointerMove}
                onPointerUp={handleTimelinePointerEnd}
                onPointerCancel={handleTimelinePointerEnd}
                className={`relative select-none touch-none ${
                  clipDrag?.mode === 'move'
                    ? 'cursor-grabbing'
                    : clipDrag
                      ? 'cursor-col-resize'
                      : isScrubbing
                        ? 'cursor-ew-resize'
                        : 'cursor-pointer'
                }`}
                style={{ width: `${trackContentWidth}px`, height: `${canvasHeight}px` }}
              >
                {Array.from({ length: Math.ceil(totalDur / majorStep) + 1 }).map((_, idx) => {
                  const sec = idx * majorStep
                  return (
                    <div
                      key={`grid-${sec}`}
                      className="pointer-events-none absolute inset-y-0 border-l border-[var(--line-subtle)]"
                      style={{ left: `${sec * pxPerSec}px` }}
                    />
                  )
                })}

                {/* 跨轨垂直磁吸对齐参考线 */}
                {activeSnapGuide !== null && (
                  <div
                    className="pointer-events-none absolute inset-y-0 z-30 w-0 border-l-2 border-dashed"
                    style={{
                      left: `${activeSnapGuide * pxPerSec}px`,
                      borderColor: reorderBarSec !== null ? 'var(--accent)' : 'var(--ok)',
                    }}
                  />
                )}

                {/* 红色高对比预览线 */}
                <div
                  ref={playheadLineRef}
                  className="pointer-events-none absolute inset-y-0 left-0 z-30 w-[2px]"
                  style={{
                    transform: `translateX(${currentTimeRef.current * pxPerSec}px)`,
                    willChange: 'transform',
                    backgroundColor: 'var(--playhead)',
                  }}
                >
                  <div
                    className="absolute -left-[6px] top-0 h-3.5 w-3.5"
                    style={{
                      backgroundColor: 'var(--playhead)',
                      clipPath: 'polygon(0 0, 100% 0, 100% 55%, 50% 100%, 0 55%)',
                    }}
                  />
                  {isScrubbing && (
                    <div
                      ref={playheadBadgeRef}
                      className="font-mono-tc absolute left-2.5 top-1 whitespace-nowrap px-1.5 py-0.5 text-[11px] font-bold text-white shadow"
                      style={{ backgroundColor: 'var(--playhead)' }}
                    >
                      {currentTimeRef.current.toFixed(2)}s
                    </div>
                  )}
                </div>

                {/* 时间标尺 */}
                <div className="relative h-9 border-b border-[var(--line)] bg-[var(--surface)]">
                  {Array.from({ length: totalSecCeil + 1 }).map((_, sec) => {
                    const isMajor = sec % majorStep === 0
                    return (
                      <div
                        key={`tick-${sec}`}
                        className="pointer-events-none absolute bottom-0 border-l"
                        style={{
                          left: `${sec * pxPerSec}px`,
                          height: isMajor ? '18px' : '7px',
                          borderColor: isMajor ? 'var(--line-strong)' : 'var(--line)',
                        }}
                      >
                        {isMajor && (
                          <span className="font-mono-tc absolute -top-3.5 left-1 text-[11px] font-medium text-[var(--text-secondary)]">
                            {sec}s
                          </span>
                        )}
                      </div>
                    )
                  })}
                </div>

                {/* Track 1: 视频主轨（绑定游戏音效轨 2；BGM 轨 3 独立左对齐不占轨道） */}
                {showVideoTrack && (
                  <div className="relative h-[84px] border-b border-[var(--line)] bg-[var(--paper-3)]/55">
                    {/* 拖拽换位高亮插入线 */}
                    {reorderBarSec !== null && (
                      <div
                        className="pointer-events-none absolute top-1 bottom-1 z-40 w-1 bg-[var(--accent)] shadow"
                        style={{ left: `${Math.max(0, reorderBarSec * pxPerSec - 2)}px` }}
                      />
                    )}

                    {videoClips.map((vc, vcIdx) => {
                      const isDraggingThis =
                        clipDrag?.track === 'video' &&
                        clipDrag.vclipId === vc.vclip_id &&
                        clipDrag.hasMoved
                      const effStart = isDraggingThis ? clipDrag.livePlacedStart : vc.placed_start
                      const effIn = isDraggingThis ? clipDrag.liveSourceIn : vc.source_in_sec
                      const effOut = isDraggingThis ? clipDrag.liveSourceOut : vc.source_out_sec
                      const effDur = Math.max(0.1, (effOut - effIn) / Math.max(0.25, vc.speed))
                      const left = effStart * pxPerSec
                      const width = Math.max(30, effDur * pxPerSec)
                      const isSel =
                        activeTrackKind === 'video' && activeVideoClip?.vclip_id === vc.vclip_id

                      const isReordering =
                        isDraggingThis && clipDrag.reorderTargetIdx !== null
                      const liveOverlap =
                        !isReordering &&
                        (isDraggingThis
                          ? (clipDrag.prevEnd !== null && effStart < clipDrag.prevEnd - 0.005) ||
                            (clipDrag.nextStart !== null &&
                              effStart + effDur > clipDrag.nextStart + 0.005)
                          : vc.gap_prev_sec < -0.005 ||
                            (vc.gap_next_sec !== null && vc.gap_next_sec < -0.005))

                      const prevEnd = vcIdx > 0 ? videoClips[vcIdx - 1].placed_end_sec : 0
                      const hasVisibleGap = !isDraggingThis && vc.gap_prev_sec > 0.06
                      const gapLeft = prevEnd * pxPerSec
                      const gapWidth = Math.max(0, (vc.placed_start - prevEnd) * pxPerSec)

                      return (
                        <div key={vc.vclip_id}>
                          {hasVisibleGap && gapWidth >= 22 && (
                            <div
                              onPointerDown={(e) => e.stopPropagation()}
                              onClick={(e) => {
                                e.stopPropagation()
                                if (isReadOnly || busy) return
                                runEdlOp(
                                  {
                                    op: 'video_close_gap',
                                    vclip_id: vc.vclip_id,
                                    ripple: true,
                                    link_audio: magneticLink,
                                    reason: `click gap before ${vc.vclip_id}`,
                                  },
                                  (res) =>
                                    `已消除视频 #${vc.vclip_id} 之前的 ${vc.gap_prev_sec.toFixed(2)}s 空隙${
                                      magneticLink && res?.linked_audio_moved
                                        ? `，并同步前移 ${res.linked_audio_moved} 条配音`
                                        : ''
                                    }`,
                                )
                              }}
                              title={`黑屏空隙 ${vc.gap_prev_sec.toFixed(2)}s，点击吸附消除`}
                              className="absolute top-2.5 flex h-[62px] cursor-pointer items-center justify-center border border-dashed border-[var(--line-strong)] bg-black/5 px-1 text-[10px] font-medium text-[var(--text-helper)] transition hover:border-[var(--accent)] hover:bg-[var(--accent-soft)] hover:text-[var(--accent-ink)]"
                              style={{ left: `${gapLeft}px`, width: `${gapWidth}px` }}
                            >
                              {gapWidth >= 56 ? `← 吸附 ${vc.gap_prev_sec.toFixed(1)}s` : '←'}
                            </div>
                          )}

                          <div
                            onPointerDown={(e) => startVideoClipDrag(e, vc, vcIdx, 'move')}
                            onContextMenu={(e) => {
                              e.preventDefault()
                              e.stopPropagation()
                              setActiveTrackKind('video')
                              setSelectedVideoClipId(vc.vclip_id)
                              setContextMenu({
                                x: e.clientX,
                                y: e.clientY,
                                kind: 'video',
                                id: vc.vclip_id,
                              })
                            }}
                            className={`absolute top-2.5 flex h-[62px] flex-col justify-between overflow-visible border px-2 py-1.5 text-left ${
                              isDraggingThis ? 'shadow-lg' : 'transition-colors'
                            } ${!isReadOnly ? 'cursor-grab active:cursor-grabbing' : 'cursor-pointer'}`}
                            style={{
                              left: `${left}px`,
                              width: `${width}px`,
                              borderColor: liveOverlap
                                ? 'var(--danger)'
                                : isSel || isDraggingThis
                                  ? 'var(--accent)'
                                  : 'var(--ink)',
                              borderWidth: isSel || liveOverlap || isDraggingThis ? '2px' : '1px',
                              backgroundColor: liveOverlap
                                ? 'var(--danger-soft)'
                                : isSel || isDraggingThis
                                  ? 'var(--accent-soft)'
                                  : 'var(--surface)',
                              opacity: isReordering ? 0.85 : 1,
                              zIndex: isDraggingThis ? 25 : isSel ? 15 : 6,
                            }}
                          >
                            {isDraggingThis && (
                              <div
                                className="font-mono-tc pointer-events-none absolute -top-6 left-0 z-40 whitespace-nowrap px-1.5 py-0.5 text-[11px] font-bold text-white shadow"
                                style={{
                                  backgroundColor: liveOverlap
                                    ? 'var(--danger)'
                                    : isReordering
                                      ? 'var(--accent)'
                                      : clipDrag.snapped
                                        ? 'var(--ok)'
                                        : 'var(--accent)',
                                }}
                              >
                                {isReordering
                                  ? `松开换位至第 ${clipDrag.reorderTargetIdx! + 1} 段${magneticLink ? ' (含配音)' : ''}`
                                  : clipDrag.mode === 'move'
                                    ? `${effStart.toFixed(2)}s${liveOverlap ? ' 重叠!' : clipDrag.snapped ? ' 已吸附' : ''}`
                                    : `源 ${effIn.toFixed(2)}s → ${effOut.toFixed(2)}s`}
                              </div>
                            )}

                            {!isReadOnly && (
                              <div
                                onPointerDown={(e) => startVideoClipDrag(e, vc, vcIdx, 'trim-left')}
                                title={
                                  magneticLink
                                    ? '拖动裁切片头（磁性联动：松手后自动吸附到 0s 并前移配音）'
                                    : '拖动裁切视频入点'
                                }
                                className="absolute inset-y-0 -left-1 z-20 w-2.5 cursor-col-resize hover:bg-[var(--accent)]/40"
                              />
                            )}
                            {!isReadOnly && (
                              <div
                                onPointerDown={(e) => startVideoClipDrag(e, vc, vcIdx, 'trim-right')}
                                title="拖动裁切视频与音效出点"
                                className="absolute inset-y-0 -right-1 z-20 w-2.5 cursor-col-resize hover:bg-[var(--accent)]/40"
                              />
                            )}

                            <div className="flex items-center justify-between gap-1 overflow-hidden">
                              <div className="flex items-center gap-1 overflow-hidden">
                                <span
                                  className="font-mono-tc shrink-0 px-1 py-0.5 text-[10px] font-bold"
                                  style={{
                                    backgroundColor: isSel ? 'var(--accent)' : 'var(--ink)',
                                    color: isSel ? 'var(--accent-on)' : 'var(--paper)',
                                  }}
                                >
                                  #{vc.vclip_id}
                                </span>
                                {Math.abs(vc.speed - 1.0) > 0.005 && (
                                  <span className="font-mono-tc shrink-0 border border-[var(--warn-border)] bg-[var(--warn-soft)] px-1 py-0.5 text-[10px] font-bold text-[var(--warn)]">
                                    {vc.speed.toFixed(2)}x
                                  </span>
                                )}
                                <span className="font-mono-tc truncate text-[10px] text-[var(--text-secondary)]">
                                  源 {effIn.toFixed(1)}–{effOut.toFixed(1)}s
                                </span>
                              </div>
                              <span className="font-mono-tc shrink-0 text-[10px] font-semibold text-[var(--text-helper)]">
                                {effDur.toFixed(2)}s
                              </span>
                            </div>

                            <div className="flex items-center justify-between gap-1 border-t border-[var(--ok-border)] bg-[var(--ok-soft)]/70 px-1.5 py-0.5 text-[10px] text-[var(--ok)]">
                              <span className="inline-flex items-center gap-1 truncate font-medium">
                                <Link2 className="h-2.5 w-2.5 shrink-0" />
                                {hasSeparateBgm
                                  ? `游戏音效(轨2)同步${Math.abs(vc.speed - 1) > 0.005 ? ` · ${vc.speed.toFixed(2)}x` : ''}`
                                  : detail.summary.has_sfx
                                    ? `游戏音效自动绑定${Math.abs(vc.speed - 1) > 0.005 ? ` · ${vc.speed.toFixed(2)}x` : ''}`
                                    : '画面片段'}
                              </span>
                            </div>
                          </div>
                        </div>
                      )
                    })}
                  </div>
                )}

                {/* Track 2: 实时跟随视频轨投影的中文原声参考轨 */}
                <div className="relative h-[60px] border-b border-[var(--line)] bg-[var(--paper)]">
                  {projectedChineseRefs.map((refSeg) => {
                    const left = refSeg.timeline_start * pxPerSec
                    const width = Math.max(12, (refSeg.timeline_end - refSeg.timeline_start) * pxPerSec)
                    const isSel = activeTrackKind === 'audio' && activeClip?.seg_id === refSeg.seg_id
                    return (
                      <div
                        key={refSeg.key}
                        className="pointer-events-none absolute top-2 flex h-[44px] flex-col justify-center overflow-hidden border px-1.5 text-xs transition-colors"
                        style={{
                          left: `${left}px`,
                          width: `${width}px`,
                          borderColor: isSel ? 'var(--accent-border)' : 'var(--line)',
                          borderLeftStyle: refSeg.clipped_left ? 'dashed' : 'solid',
                          borderRightStyle: refSeg.clipped_right ? 'dashed' : 'solid',
                          backgroundColor: isSel ? 'var(--accent-soft)' : 'var(--paper-2)',
                          color: 'var(--text-secondary)',
                        }}
                      >
                        <div className="font-mono-tc flex items-center justify-between gap-1 text-[10px] font-semibold text-[var(--text-helper)]">
                          <span className="truncate">原声 #{refSeg.seg_id}</span>
                          {Math.abs(refSeg.speed - 1.0) > 0.01 && (
                            <span className="shrink-0 text-[var(--warn)]">
                              {refSeg.speed.toFixed(1)}x
                            </span>
                          )}
                        </div>
                        <div className="truncate text-[11px] text-[var(--text-body)]">
                          {refSeg.zh}
                        </div>
                      </div>
                    )
                  })}
                </div>

                {/* Track 3: 配音轨道（内嵌真实 RMS 波形 + 多选批量平移 + 磁吸对齐） */}
                <div className="relative h-[160px] bg-[var(--paper-2)]">
                  {clips.map((c, cIdx) => {
                    const isPrimaryDrag =
                      clipDrag?.track === 'audio' &&
                      clipDrag.clipId === c.clip_id &&
                      clipDrag.hasMoved
                    const isBatchMemberDrag =
                      clipDrag?.track === 'audio' &&
                      clipDrag.mode === 'move' &&
                      clipDrag.hasMoved &&
                      clipDrag.batchIds.includes(c.clip_id)

                    const effStart = isPrimaryDrag
                      ? clipDrag.livePlacedStart
                      : isBatchMemberDrag
                        ? Math.max(0, c.placed_start + clipDrag.liveDeltaSec)
                        : c.placed_start
                    const effIn = isPrimaryDrag ? clipDrag.liveSourceIn : c.source_in_sec
                    const effOut = isPrimaryDrag ? clipDrag.liveSourceOut : c.source_out_sec
                    const dur = Math.max(0.12, (effOut - effIn) / Math.max(0.1, c.tempo))
                    const left = effStart * pxPerSec
                    const width = Math.max(28, dur * pxPerSec)
                    const isSel =
                      activeTrackKind === 'audio' &&
                      (activeClip?.clip_id === c.clip_id || selectedClipIds.includes(c.clip_id))
                    const isRerolled = Boolean(c.take_id && c.take_id !== 'original')

                    const liveOverlap = isPrimaryDrag && clipDrag.batchIds.length <= 1
                      ? (clipDrag.prevEnd !== null && effStart < clipDrag.prevEnd - 0.005) ||
                        (clipDrag.nextStart !== null && effStart + dur > clipDrag.nextStart + 0.005)
                      : !isBatchMemberDrag &&
                        ((c.gap_prev_sec !== null && c.gap_prev_sec < -0.005) ||
                          (c.gap_next_sec !== null && c.gap_next_sec < -0.005))

                    const borderColor = liveOverlap
                      ? 'var(--danger)'
                      : isSel || isPrimaryDrag || isBatchMemberDrag
                        ? 'var(--accent)'
                        : 'var(--line-strong)'
                    const bgColor = liveOverlap
                      ? 'var(--danger-soft)'
                      : isSel || isPrimaryDrag || isBatchMemberDrag
                        ? 'var(--accent-soft)'
                        : 'var(--surface)'

                    const wfUrl = c.stream_rel_path
                      ? mediaStreamUrl(pid, c.stream_rel_path)
                      : null
                    const wfData = wfUrl ? waveforms.get(wfUrl) : null

                    return (
                      <div
                        key={c.clip_id}
                        onPointerDown={(e) => startAudioClipDrag(e, c, cIdx, 'move')}
                        onContextMenu={(e) => {
                          e.preventDefault()
                          e.stopPropagation()
                          setActiveTrackKind('audio')
                          setSelectedClipId(c.clip_id)
                          if (!selectedClipIds.includes(c.clip_id)) {
                            setSelectedClipIds([c.clip_id])
                          }
                          setContextMenu({
                            x: e.clientX,
                            y: e.clientY,
                            kind: 'audio',
                            id: c.clip_id,
                          })
                        }}
                        className={`absolute top-3 flex h-[132px] flex-col justify-between overflow-visible border p-2 text-left ${
                          isPrimaryDrag || isBatchMemberDrag ? 'shadow-lg' : 'transition-colors'
                        } ${!isReadOnly ? 'cursor-grab active:cursor-grabbing' : 'cursor-pointer'}`}
                        style={{
                          left: `${left}px`,
                          width: `${width}px`,
                          borderColor,
                          borderWidth:
                            isSel || liveOverlap || isPrimaryDrag || isBatchMemberDrag
                              ? '2px'
                              : '1px',
                          backgroundColor: bgColor,
                          zIndex: isPrimaryDrag || isBatchMemberDrag ? 25 : isSel ? 15 : 5,
                        }}
                      >
                        {isPrimaryDrag && (
                          <div
                            className="font-mono-tc pointer-events-none absolute -top-6 left-0 z-40 whitespace-nowrap px-1.5 py-0.5 text-[11px] font-bold text-white shadow"
                            style={{
                              backgroundColor: liveOverlap
                                ? 'var(--danger)'
                                : clipDrag.snapped
                                  ? 'var(--ok)'
                                  : 'var(--accent)',
                            }}
                          >
                            {clipDrag.mode === 'move'
                              ? clipDrag.batchIds.length > 1
                                ? `批量 ${clipDrag.batchIds.length} 条 (${clipDrag.liveDeltaSec >= 0 ? '+' : ''}${clipDrag.liveDeltaSec.toFixed(2)}s)`
                                : `${effStart.toFixed(2)}s${liveOverlap ? ' 重叠!' : clipDrag.snapped ? ' 已吸附' : ''}`
                              : `入 ${effIn.toFixed(2)}s / 出 ${effOut.toFixed(2)}s`}
                          </div>
                        )}

                        {!isReadOnly && (
                          <div
                            onPointerDown={(e) => startAudioClipDrag(e, c, cIdx, 'trim-left')}
                            title="按住拖动裁剪句首空白"
                            className="absolute inset-y-0 -left-1 z-20 w-2.5 cursor-col-resize hover:bg-[var(--accent)]/40"
                          />
                        )}
                        {!isReadOnly && (
                          <div
                            onPointerDown={(e) => startAudioClipDrag(e, c, cIdx, 'trim-right')}
                            title="按住拖动裁剪句尾空白"
                            className="absolute inset-y-0 -right-1 z-20 w-2.5 cursor-col-resize hover:bg-[var(--accent)]/40"
                          />
                        )}

                        <div className="flex items-center justify-between gap-1 overflow-hidden">
                          <div className="flex items-center gap-1">
                            <span
                              className="font-mono-tc px-1.5 py-0.5 text-[11px] font-bold"
                              style={{
                                backgroundColor: liveOverlap
                                  ? 'var(--danger)'
                                  : isSel
                                    ? 'var(--accent)'
                                    : 'var(--ink)',
                                color: liveOverlap
                                  ? '#ffffff'
                                  : isSel
                                    ? 'var(--accent-on)'
                                    : 'var(--paper)',
                              }}
                            >
                              #{c.clip_id}
                            </span>
                            {isRerolled && (
                              <span className="border border-[var(--ok-border)] bg-[var(--ok-soft)] px-1 py-0.5 text-[10px] font-semibold text-[var(--ok)]">
                                重抽
                              </span>
                            )}
                          </div>

                          <span className="font-mono-tc truncate text-[11px] font-semibold">
                            {c.tempo !== 1 && (
                              <span className="mr-1 text-[var(--accent-ink)]">
                                {c.tempo.toFixed(2)}x
                              </span>
                            )}
                            {c.gain_db !== 0 && (
                              <span className="text-[var(--ok)]">
                                {c.gain_db > 0 ? '+' : ''}
                                {c.gain_db.toFixed(1)}dB
                              </span>
                            )}
                            {c.tempo === 1 && c.gain_db === 0 && (
                              <span className="text-[var(--text-helper)]">{dur.toFixed(2)}s</span>
                            )}
                          </span>
                        </div>

                        <div className="line-clamp-2 overflow-hidden text-[12px] font-medium leading-snug text-[var(--text-primary)]">
                          {c.en}
                        </div>

                        {/* 内嵌真实 RMS 音频波形（固定 22px 高度，解码完成不撑高卡片） */}
                        <div className="h-[27px] overflow-hidden border-t border-[var(--line-subtle)] pt-1">
                          {wfData ? (
                            <ClipWaveform
                              waveform={wfData}
                              sourceIn={effIn}
                              sourceOut={effOut}
                              widthPx={Math.max(18, width - 16)}
                              heightPx={22}
                              active={isSel}
                            />
                          ) : (
                            <div className="h-[22px] truncate text-[10px] leading-[22px] text-[var(--text-secondary)]">
                              {c.zh}
                            </div>
                          )}
                        </div>
                      </div>
                    )
                  })}
                </div>
              </div>
            </div>
          </div>

          {showHistory && (
            <div className="max-h-44 space-y-1.5 overflow-y-auto border-t border-[var(--line)] bg-[var(--paper)] px-4 py-3 text-xs">
              {(edlRes?.edl.edit_history || []).length === 0 ? (
                <div className="text-[var(--text-helper)]">暂无时间轴修改记录</div>
              ) : (
                (edlRes?.edl.edit_history || []).map((h, i) => (
                  <div key={i} className="font-mono-tc text-[var(--text-body)]">
                    <span className="text-[var(--text-helper)]">{h.timestamp}</span>{' '}
                    <span className="border border-[var(--line)] bg-[var(--surface)] px-1.5 py-0.5 text-[var(--accent-ink)]">
                      {h.actor || 'system'}
                    </span>{' '}
                    <span className="font-semibold text-[var(--warn)]">{h.op}</span> #{h.clip_id}{' '}
                    <span className="text-[var(--text-secondary)]">{h.reason}</span>
                  </div>
                ))
              )}
            </div>
          )}
        </div>

        {/* 下半区：左侧激活片段精调（视频轨或配音轨自动切换） + 右侧 AI 审片与重抽清单 */}
        {(activeVideoClip || activeClip) && (
          <div className="grid gap-4 lg:grid-cols-[1.35fr_1fr]">
            {showVideoTrack && activeTrackKind === 'video' && activeVideoClip ? (
              <div className="gz-panel space-y-4 p-4">
                <div className="flex flex-wrap items-center justify-between gap-2 border-b border-[var(--line-subtle)] pb-3">
                  <div className="flex flex-wrap items-center gap-2">
                    <span className="font-mono-tc bg-[var(--accent)] px-2 py-0.5 text-xs font-bold text-[var(--accent-on)]">
                      视频片段 #{activeVideoClip.vclip_id}
                    </span>
                    <span className="inline-flex items-center gap-1 border border-[var(--ok-border)] bg-[var(--ok-soft)] px-2 py-0.5 text-xs font-medium text-[var(--ok)]">
                      <Link2 className="h-3 w-3" />
                      {hasSeparateBgm ? '游戏音效(轨2)已绑定 · BGM(轨3)独立连续' : '游戏音效已绑定'}
                    </span>
                    <span className="font-mono-tc text-xs text-[var(--text-secondary)]">
                      时间轴 {activeVideoClip.placed_start.toFixed(2)}s →{' '}
                      {activeVideoClip.placed_end_sec.toFixed(2)}s（源{' '}
                      {activeVideoClip.source_in_sec.toFixed(2)}–
                      {activeVideoClip.source_out_sec.toFixed(2)}s）
                    </span>
                  </div>

                  <div className="flex flex-wrap items-center gap-1.5">
                    <button
                      onClick={() =>
                        onSeek(activeVideoClip.placed_start, [
                          activeVideoClip.placed_start,
                          activeVideoClip.placed_end_sec,
                        ])
                      }
                      className="gz-btn gz-btn-secondary h-8 px-2.5 text-xs"
                    >
                      <Play className="h-3.5 w-3.5" />
                      循环预览
                    </button>
                    <button
                      disabled={isReadOnly || busy || !edlRes?.edl.has_video_edits}
                      onClick={() =>
                        runEdlOp(
                          { op: 'video_reset', reason: 'UI reset video track' },
                          '已将视频与绑定音效轨重置为原始未剪辑状态',
                        )
                      }
                      className="gz-btn gz-btn-secondary h-8 px-2.5 text-xs"
                      title="恢复视频轨和音效轨为原始完整状态"
                    >
                      <RotateCcw className="h-3.5 w-3.5" />
                      重置视频轨
                    </button>
                  </div>
                </div>

                {/* 视频倍速（同步无变调加速绑定游戏音效；BGM 保持 1.0x 不变） */}
                <div className="border border-[var(--line)] bg-[var(--paper)] p-3.5">
                  <div className="mb-2 flex flex-wrap items-center justify-between gap-2 text-xs">
                    <span className="inline-flex items-center gap-1.5 font-semibold text-[var(--text-primary)]">
                      <Gauge className="h-3.5 w-3.5 text-[var(--accent-ink)]" />
                      视频加速 / 变速（游戏音效自动同步变速，BGM 保持 1.0x 不变）
                    </span>
                    <span className="font-mono-tc font-bold text-[var(--accent-ink)]">
                      {vSpeedDraft.toFixed(2)}x
                    </span>
                  </div>

                  <div className="mb-3 flex flex-wrap gap-1.5">
                    {VIDEO_SPEED_PRESETS.map((sp) => {
                      const isCur = Math.abs(activeVideoClip.speed - sp) < 0.01
                      return (
                        <button
                          key={sp}
                          type="button"
                          disabled={isReadOnly || busy}
                          onClick={() => {
                            setVSpeedDraft(sp)
                            runEdlOp(
                              {
                                op: 'video_set_speed',
                                vclip_id: activeVideoClip.vclip_id,
                                speed: sp,
                                ripple: magneticLink,
                                link_audio: magneticLink,
                                prevent_overlap: !magneticLink,
                                reason: `preset speed ${sp}x`,
                              },
                              (res) =>
                                `视频 #${activeVideoClip.vclip_id} 与游戏音效已设为 ${sp.toFixed(2)}x${
                                  magneticLink && res?.linked_audio_moved
                                    ? `，并同步调整 ${res.linked_audio_moved} 条配音`
                                    : ''
                                }`,
                            )
                          }}
                          className={`gz-btn font-mono-tc h-7 px-2.5 text-xs ${
                            isCur ? 'gz-btn-primary' : 'gz-btn-secondary'
                          }`}
                        >
                          {sp}x
                        </button>
                      )
                    })}
                  </div>

                  <input
                    type="range"
                    min={0.25}
                    max={4.0}
                    step={0.05}
                    disabled={isReadOnly}
                    value={vSpeedDraft}
                    onChange={(e) => setVSpeedDraft(Number(e.target.value))}
                    style={{ accentColor: 'var(--accent)' }}
                    className="w-full cursor-pointer"
                  />

                  <div className="mt-2.5 flex flex-wrap items-center justify-between gap-2">
                    <span className="text-xs text-[var(--text-secondary)]">
                      {magneticLink
                        ? '磁性联动已开：变速后自动紧贴后续视频与配音'
                        : '磁性联动已关：仅调整当前片段倍速'}
                    </span>
                    <button
                      disabled={isReadOnly || busy}
                      onClick={() =>
                        runEdlOp(
                          {
                            op: 'video_set_speed',
                            vclip_id: activeVideoClip.vclip_id,
                            speed: vSpeedDraft,
                            ripple: magneticLink,
                            link_audio: magneticLink,
                            prevent_overlap: !magneticLink,
                            reason: `slider speed ${vSpeedDraft.toFixed(2)}x`,
                          },
                          (res) =>
                            `视频 #${activeVideoClip.vclip_id} 已设为 ${vSpeedDraft.toFixed(2)}x${
                              magneticLink && res?.linked_audio_moved
                                ? `，并同步调整 ${res.linked_audio_moved} 条配音`
                                : ''
                            }`,
                        )
                      }
                      className="gz-btn gz-btn-primary h-7 px-3 text-xs"
                    >
                      应用倍速
                    </button>
                  </div>
                </div>

                {/* 起点位置与源入出点微调 */}
                <div className="grid gap-3 sm:grid-cols-2">
                  <div className="border border-[var(--line)] bg-[var(--paper)] p-3">
                    <div className="mb-2 flex items-center justify-between text-xs">
                      <span className="font-semibold text-[var(--text-primary)]">视频落点（秒）</span>
                      {activeVideoClip.gap_prev_sec > 0.01 && !isReadOnly && (
                        <button
                          type="button"
                          disabled={busy}
                          onClick={() =>
                            runEdlOp(
                              {
                                op: 'video_close_gap',
                                vclip_id: activeVideoClip.vclip_id,
                                ripple: true,
                                link_audio: magneticLink,
                                reason: 'inspector close gap',
                              },
                              `已消除前空隙 ${activeVideoClip.gap_prev_sec.toFixed(2)}s`,
                            )
                          }
                          className="text-[11px] font-medium text-[var(--accent-ink)] underline hover:opacity-80"
                        >
                          吸附前段（消 {activeVideoClip.gap_prev_sec.toFixed(2)}s 空隙）
                        </button>
                      )}
                    </div>
                    <div className="flex items-center gap-1.5">
                      <button
                        disabled={isReadOnly || busy}
                        onClick={() =>
                          runEdlOp(
                            {
                              op: 'video_move',
                              vclip_id: activeVideoClip.vclip_id,
                              new_placed_start: Math.max(
                                0,
                                Number((activeVideoClip.placed_start - 0.1).toFixed(3)),
                              ),
                              prevent_overlap: true,
                            },
                            `视频 #${activeVideoClip.vclip_id} 左移 0.10s`,
                          )
                        }
                        className="gz-btn gz-btn-secondary font-mono-tc h-8 px-2 text-xs"
                      >
                        -0.1
                      </button>
                      <input
                        value={vMoveDraft}
                        disabled={isReadOnly}
                        onChange={(e) => setVMoveDraft(e.target.value)}
                        className="gz-input font-mono-tc h-8 w-20 flex-1 px-2 text-xs"
                      />
                      <button
                        disabled={isReadOnly || busy}
                        onClick={() =>
                          runEdlOp(
                            {
                              op: 'video_move',
                              vclip_id: activeVideoClip.vclip_id,
                              new_placed_start: Number((activeVideoClip.placed_start + 0.1).toFixed(3)),
                              prevent_overlap: true,
                            },
                            `视频 #${activeVideoClip.vclip_id} 右移 0.10s`,
                          )
                        }
                        className="gz-btn gz-btn-secondary font-mono-tc h-8 px-2 text-xs"
                      >
                        +0.1
                      </button>
                      <button
                        disabled={isReadOnly || busy}
                        onClick={() =>
                          runEdlOp(
                            {
                              op: 'video_move',
                              vclip_id: activeVideoClip.vclip_id,
                              new_placed_start: Number(vMoveDraft),
                              prevent_overlap: true,
                            },
                            `视频 #${activeVideoClip.vclip_id} 已移至 ${vMoveDraft}s`,
                          )
                        }
                        className="gz-btn gz-btn-primary h-8 px-2.5 text-xs"
                      >
                        应用
                      </button>
                    </div>
                  </div>

                  <div className="border border-[var(--line)] bg-[var(--paper)] p-3">
                    <div className="mb-2 text-xs font-semibold text-[var(--text-primary)]">
                      源素材入出点（总长 {sourceDurMax.toFixed(2)}s）
                    </div>
                    <div className="flex items-center gap-1.5">
                      <input
                        value={vTrimInDraft}
                        disabled={isReadOnly}
                        onChange={(e) => setVTrimInDraft(e.target.value)}
                        className="gz-input font-mono-tc h-8 w-20 px-2 text-xs"
                      />
                      <span className="text-xs text-[var(--text-helper)]">→</span>
                      <input
                        value={vTrimOutDraft}
                        disabled={isReadOnly}
                        onChange={(e) => setVTrimOutDraft(e.target.value)}
                        className="gz-input font-mono-tc h-8 w-20 px-2 text-xs"
                      />
                      <button
                        disabled={isReadOnly || busy}
                        onClick={() =>
                          runEdlOp(
                            {
                              op: 'video_trim',
                              vclip_id: activeVideoClip.vclip_id,
                              new_source_in: Number(vTrimInDraft),
                              new_source_out: Number(vTrimOutDraft),
                              ripple: magneticLink,
                              link_audio: magneticLink,
                              prevent_overlap: !magneticLink,
                            },
                            `已更新视频 #${activeVideoClip.vclip_id} 源入出点`,
                          )
                        }
                        className="gz-btn gz-btn-secondary ml-auto h-8 px-3 text-xs"
                      >
                        应用
                      </button>
                    </div>
                  </div>
                </div>

                {/* 快捷截断与删除操作栏 */}
                <div className="flex flex-wrap items-center justify-between gap-2 border-t border-[var(--line-subtle)] pt-3">
                  <div className="flex flex-wrap items-center gap-2">
                    <button
                      type="button"
                      disabled={isReadOnly || busy || !canSplitVideoAtPlayhead}
                      onClick={() => {
                        if (!videoUnderPlayhead) return
                        runEdlOp(
                          {
                            op: 'video_split',
                            vclip_id: videoUnderPlayhead.vclip_id,
                            screen_sec: Number(currentTime.toFixed(3)),
                          },
                          `已在 ${currentTime.toFixed(2)}s 截断视频 #${videoUnderPlayhead.vclip_id}`,
                        )
                      }}
                      className="gz-btn gz-btn-primary h-8 px-3 text-xs"
                    >
                      <Scissors className="h-3.5 w-3.5" />
                      在预览线 {currentTime.toFixed(2)}s 截断 (S)
                    </button>
                    <button
                      type="button"
                      disabled={isReadOnly || busy || videoClips.length <= 1}
                      onClick={() =>
                        runEdlOp(
                          {
                            op: 'video_delete',
                            vclip_id: activeVideoClip.vclip_id,
                            ripple: true,
                            link_audio: true,
                          },
                          (res) =>
                            `已删除视频 #${activeVideoClip.vclip_id}，后续视频及 ${res?.linked_audio_moved ?? 0} 条配音已自动吸附前移`,
                        )
                      }
                      className="gz-btn gz-btn-secondary h-8 px-3 text-xs text-[var(--danger)]"
                    >
                      <ArrowLeftToLine className="h-3.5 w-3.5" />
                      删除并吸附联动
                    </button>
                    <button
                      type="button"
                      disabled={isReadOnly || busy || videoClips.length <= 1}
                      onClick={() =>
                        runEdlOp(
                          {
                            op: 'video_delete',
                            vclip_id: activeVideoClip.vclip_id,
                            ripple: false,
                            link_audio: false,
                          },
                          `已原地删除视频 #${activeVideoClip.vclip_id}（保留空隙，配音不动）`,
                        )
                      }
                      className="gz-btn gz-btn-secondary h-8 px-3 text-xs"
                    >
                      <Trash2 className="h-3.5 w-3.5" />
                      原地删除
                    </button>
                  </div>
                  <button
                    type="button"
                    onClick={() => setActiveTrackKind('audio')}
                    className="text-xs font-medium text-[var(--accent-ink)] underline hover:opacity-80"
                  >
                    切回配音片段精调 →
                  </button>
                </div>
              </div>
            ) : activeClip ? (
              <div className="gz-panel space-y-4 p-4">
                <div className="flex flex-wrap items-center justify-between gap-2 border-b border-[var(--line-subtle)] pb-3">
                  <div className="flex flex-wrap items-center gap-2">
                    <span className="font-mono-tc bg-[var(--accent)] px-2 py-0.5 text-xs font-bold text-[var(--accent-on)]">
                      配音片段 #{activeClip.clip_id}
                    </span>
                    {selectedClipIds.length > 1 && (
                      <span className="border border-[var(--accent-border)] bg-[var(--accent-soft)] px-2 py-0.5 text-xs font-semibold text-[var(--accent-ink)]">
                        已多选 {selectedClipIds.length} 条
                      </span>
                    )}
                    {activeClip.take_id && activeClip.take_id !== 'original' && (
                      <span className="border border-[var(--ok-border)] bg-[var(--ok-soft)] px-2 py-0.5 text-xs font-semibold text-[var(--ok)]">
                        {activeClip.take_id}
                      </span>
                    )}
                    <span className="font-mono-tc text-xs text-[var(--text-secondary)]">
                      {activeClip.placed_start.toFixed(3)}s → {activeClip.placed_end_sec.toFixed(3)}s
                      （前距 {activeClip.gap_prev_sec?.toFixed(2) ?? '—'}s · 后距{' '}
                      {activeClip.gap_next_sec?.toFixed(2) ?? '—'}s）
                    </span>
                  </div>
                  <div className="flex flex-wrap items-center gap-1.5">
                    <button
                      onClick={() =>
                        onSeek(activeClip.placed_start, [
                          activeClip.placed_start,
                          activeClip.placed_end_sec,
                        ])
                      }
                      className="gz-btn gz-btn-secondary h-8 px-2.5 text-xs"
                    >
                      <Play className="h-3.5 w-3.5" />
                      循环试听
                    </button>
                    <button
                      onClick={() => setRerollClipId(activeClip.clip_id)}
                      className="gz-btn gz-btn-primary h-8 px-3 text-xs"
                    >
                      <RefreshCw className="h-3.5 w-3.5" />
                      {activeClip.clip_id !== activeClip.seg_id ? '重抽此子句' : '单句重抽'}
                    </button>
                    <button
                      disabled={isReadOnly || busy}
                      onClick={() =>
                        runEdlOp(
                          {
                            op: 'reset_segment',
                            seg_id: activeClip.seg_id,
                            reason: 'UI reset segment',
                          },
                          `已将第 #${activeClip.seg_id} 句回滚到初剪状态`,
                        )
                      }
                      className="gz-btn gz-btn-secondary h-8 px-2.5 text-xs"
                      title="将该段恢复为初剪状态"
                    >
                      <RotateCcw className="h-3.5 w-3.5" />
                      回滚初剪
                    </button>
                    <button
                      disabled={isReadOnly || busy}
                      onClick={() =>
                        runEdlOp(
                          {
                            op: 'delete_clips',
                            clip_ids: [activeClip.clip_id],
                            reason: `inspector delete clip #${activeClip.clip_id}`,
                          },
                          `已删除配音 #${activeClip.clip_id}（重抽上下文已自动同步，Ctrl+Z 可撤销）`,
                        )
                      }
                      className="gz-btn gz-btn-secondary h-8 px-2.5 text-xs text-[var(--danger)]"
                      title="删除当前配音片段（重抽上下文自动更新，Ctrl+Z 可恢复）"
                    >
                      <Trash2 className="h-3.5 w-3.5" />
                      删除片段
                    </button>
                  </div>
                </div>

                <div className="border-l-2 border-[var(--accent)] bg-[var(--paper)] px-3.5 py-2.5">
                  <div className="text-xs text-[var(--text-secondary)]">{activeClip.zh}</div>
                  <div className="mt-1 text-[15px] font-medium leading-relaxed text-[var(--text-primary)]">
                    {activeClip.en}
                  </div>
                </div>

                <div className="grid gap-3 sm:grid-cols-2">
                  <div className="border border-[var(--line)] bg-[var(--paper)] p-3">
                    <div className="mb-2 text-xs font-semibold text-[var(--text-primary)]">
                      起点微调（秒）
                    </div>
                    <div className="flex items-center gap-1.5">
                      <button
                        disabled={isReadOnly || busy}
                        onClick={() =>
                          runEdlOp(
                            {
                              op: 'move',
                              clip_id: activeClip.clip_id,
                              new_placed_start: Math.max(
                                0,
                                Number((activeClip.placed_start - 0.05).toFixed(3)),
                              ),
                              anchor_word_idx: anchorDraft,
                            },
                            `#${activeClip.clip_id} 左移 0.05 秒`,
                          )
                        }
                        className="gz-btn gz-btn-secondary font-mono-tc h-8 px-2 text-xs"
                      >
                        -0.05
                      </button>
                      <input
                        value={moveDraft}
                        disabled={isReadOnly}
                        onChange={(e) => setMoveDraft(e.target.value)}
                        className="gz-input font-mono-tc h-8 w-20 flex-1 px-2 text-xs"
                      />
                      <button
                        disabled={isReadOnly || busy}
                        onClick={() =>
                          runEdlOp(
                            {
                              op: 'move',
                              clip_id: activeClip.clip_id,
                              new_placed_start: Number((activeClip.placed_start + 0.05).toFixed(3)),
                              anchor_word_idx: anchorDraft,
                            },
                            `#${activeClip.clip_id} 右移 0.05 秒`,
                          )
                        }
                        className="gz-btn gz-btn-secondary font-mono-tc h-8 px-2 text-xs"
                      >
                        +0.05
                      </button>
                      <button
                        disabled={isReadOnly || busy}
                        onClick={() =>
                          runEdlOp(
                            {
                              op: 'move',
                              clip_id: activeClip.clip_id,
                              new_placed_start: Number(moveDraft),
                              anchor_word_idx: anchorDraft,
                            },
                            `#${activeClip.clip_id} 已移动至 ${moveDraft}s`,
                          )
                        }
                        className="gz-btn gz-btn-primary h-8 px-2.5 text-xs"
                      >
                        应用
                      </button>
                    </div>
                  </div>

                  <div className="border border-[var(--line)] bg-[var(--paper)] p-3">
                    <div className="mb-2 text-xs font-semibold text-[var(--text-primary)]">
                      头尾静音微裁（总长 {activeClip.wav_total_dur.toFixed(2)}s）
                    </div>
                    <div className="flex items-center gap-1.5">
                      <input
                        value={trimInDraft}
                        disabled={isReadOnly}
                        onChange={(e) => setTrimInDraft(e.target.value)}
                        className="gz-input font-mono-tc h-8 w-20 px-2 text-xs"
                      />
                      <span className="text-xs text-[var(--text-helper)]">→</span>
                      <input
                        value={trimOutDraft}
                        disabled={isReadOnly}
                        onChange={(e) => setTrimOutDraft(e.target.value)}
                        className="gz-input font-mono-tc h-8 w-20 px-2 text-xs"
                      />
                      <button
                        disabled={isReadOnly || busy}
                        onClick={() =>
                          runEdlOp(
                            {
                              op: 'trim',
                              clip_id: activeClip.clip_id,
                              new_source_in: Number(trimInDraft),
                              new_source_out: Number(trimOutDraft),
                            },
                            `#${activeClip.clip_id} 已更新裁切入出点`,
                          )
                        }
                        className="gz-btn gz-btn-secondary ml-auto h-8 px-3 text-xs"
                      >
                        应用
                      </button>
                    </div>
                  </div>
                </div>

                <div className="grid gap-3 sm:grid-cols-2">
                  <div className="border border-[var(--line)] bg-[var(--paper)] p-3">
                    <div className="mb-1.5 flex items-center justify-between text-xs">
                      <span className="font-medium text-[var(--text-primary)]">
                        语速倍率（下限 {activeClip.min_safe_tempo.toFixed(2)}x）
                      </span>
                      <div className="flex items-center gap-2">
                        {Math.abs(tempoDraft - 1.0) > 0.005 && !isReadOnly && (
                          <button
                            type="button"
                            onClick={() => setTempoDraft(1.0)}
                            className="text-[11px] text-[var(--text-helper)] underline hover:text-[var(--text-primary)]"
                          >
                            1.0x
                          </button>
                        )}
                        <span className="font-mono-tc font-bold text-[var(--accent-ink)]">
                          {tempoDraft.toFixed(2)}x
                        </span>
                      </div>
                    </div>
                    <input
                      type="range"
                      min={0.9}
                      max={1.1}
                      step={0.01}
                      disabled={isReadOnly}
                      value={tempoDraft}
                      onChange={(e) => setTempoDraft(Number(e.target.value))}
                      style={{ accentColor: 'var(--accent)' }}
                      className="w-full cursor-pointer"
                    />
                    <div className="mt-2 flex justify-end">
                      <button
                        disabled={isReadOnly || busy}
                        onClick={() =>
                          runEdlOp(
                            {
                              op: 'set_tempo',
                              clip_id: activeClip.clip_id,
                              tempo: tempoDraft,
                              preserve_anchor: true,
                              prevent_overlap: true,
                            },
                            `#${activeClip.clip_id} 语速设为 ${tempoDraft.toFixed(2)}x`,
                          )
                        }
                        className="gz-btn gz-btn-primary h-7 px-3 text-xs"
                      >
                        应用倍速
                      </button>
                    </div>
                  </div>

                  <div className="border border-[var(--line)] bg-[var(--paper)] p-3">
                    <div className="mb-1.5 flex items-center justify-between text-xs">
                      <span className="inline-flex items-center gap-1 font-medium text-[var(--text-primary)]">
                        <Volume2 className="h-3.5 w-3.5" />
                        单句音量（-12 ~ +12 dB）
                      </span>
                      <div className="flex items-center gap-2">
                        {Math.abs(gainDraft) > 0.05 && !isReadOnly && (
                          <button
                            type="button"
                            onClick={() => setGainDraft(0)}
                            className="text-[11px] text-[var(--text-helper)] underline hover:text-[var(--text-primary)]"
                          >
                            0 dB
                          </button>
                        )}
                        <span className="font-mono-tc font-bold text-[var(--ok)]">
                          {gainDraft >= 0 ? '+' : ''}
                          {gainDraft.toFixed(1)} dB
                        </span>
                      </div>
                    </div>
                    <input
                      type="range"
                      min={-12}
                      max={12}
                      step={0.5}
                      disabled={isReadOnly}
                      value={gainDraft}
                      onChange={(e) => setGainDraft(Number(e.target.value))}
                      style={{ accentColor: 'var(--ok)' }}
                      className="w-full cursor-pointer"
                    />
                    <div className="mt-2 flex justify-end">
                      <button
                        disabled={isReadOnly || busy}
                        onClick={() =>
                          runEdlOp(
                            { op: 'set_gain', clip_id: activeClip.clip_id, gain_db: gainDraft },
                            `#${activeClip.clip_id} 音量设为 ${gainDraft >= 0 ? '+' : ''}${gainDraft.toFixed(1)} dB`,
                          )
                        }
                        className="gz-btn gz-btn-ok h-7 px-3 text-xs"
                      >
                        应用音量
                      </button>
                    </div>
                  </div>
                </div>

                <div className="border border-[var(--line)] bg-[var(--paper)] p-3">
                  <div className="mb-2 text-xs text-[var(--text-secondary)]">
                    逐词时间锚点（点单词定位跳播；点剪刀拆分并自动抹除切口极低静音）
                  </div>
                  <div className="flex flex-wrap items-center gap-1.5">
                    {activeClip.words_screen.map((w) => (
                      <div
                        key={w.idx}
                        className="inline-flex items-center gap-1 border border-[var(--line)] bg-[var(--surface)] px-2 py-1 text-xs"
                      >
                        {w.idx > 0 && !isReadOnly && (
                          <button
                            type="button"
                            disabled={busy}
                            onClick={() =>
                              runEdlOp(
                                {
                                  op: 'split',
                                  clip_id: activeClip.clip_id,
                                  split_before_word_idx: w.idx,
                                  reason: `split before '${w.word}'`,
                                },
                                (res) =>
                                  formatSplitSilenceMsg(`已在 "${w.word}" 之前拆分为两段`, res),
                              )
                            }
                            className="mr-0.5 text-[var(--warn)] hover:text-[var(--danger)]"
                            title={`在 "${w.word}" 前拆分并自动清除切口极低静音`}
                          >
                            <Scissors className="h-3.5 w-3.5" />
                          </button>
                        )}
                        <button
                          type="button"
                          onClick={() => {
                            setAnchorDraft(w.idx)
                            onSeek(w.screen_start, null)
                          }}
                          className={`font-medium ${
                            anchorDraft === w.idx
                              ? 'text-[var(--accent-ink)] underline'
                              : 'text-[var(--text-primary)]'
                          }`}
                        >
                          {w.word}
                        </button>
                        <span className="font-mono-tc text-[11px] text-[var(--text-helper)]">
                          {w.screen_start.toFixed(2)}s
                        </span>
                      </div>
                    ))}
                  </div>
                </div>
              </div>
            ) : null}

            {/* 右侧：AI 审片与重抽清单 */}
            <div className="gz-panel space-y-3 p-4">
              <div className="flex items-center justify-between gap-2">
                <span className="text-sm font-semibold text-[var(--text-primary)]">
                  AI 审片与重抽清单
                </span>
                {review?.has_review && (
                  <span className="font-mono-tc text-xs text-[var(--agent)]">
                    {review.qa_report?.model} · {review.qa_report?.edit_count} 步调整
                  </span>
                )}
              </div>

              {!review?.has_review ? (
                <p className="text-sm leading-relaxed text-[var(--text-secondary)]">
                  尚未运行 AI 剪辑精修。你可以直接拖拽视频轨与配音轨微调（左侧监视器 0ms 实时生效，中文原声参考轨实时跟随视频），点击「单句重抽」替换不满意的句子，或点击顶部「AI 两阶段精剪」自动对轨润色。
                </p>
              ) : (
                <>
                  <div className="space-y-2 border border-[var(--line)] bg-[var(--paper)] p-3 text-xs leading-relaxed text-[var(--text-body)]">
                    <div>
                      <strong className="text-[var(--accent-ink)]">阶段一 · 画面对轨：</strong>
                      {review.qa_report?.result?.sync_summary}
                    </div>
                    <div>
                      <strong className="text-[var(--ok)]">阶段二 · 听感润色：</strong>
                      {review.qa_report?.result?.audio_polish_summary}
                    </div>
                  </div>

                  <div className="border border-[var(--warn-border)] bg-[var(--warn-soft)] p-3">
                    <div className="mb-2 flex items-center justify-between">
                      <span className="text-xs font-semibold text-[var(--warn)]">
                        建议单独重抽段落（{review.unnatural?.count ?? 0} 段）
                      </span>
                      <button
                        onClick={onGoScript}
                        className="text-xs font-medium text-[var(--warn)] underline hover:opacity-80"
                      >
                        查看台本 →
                      </button>
                    </div>
                    {(review.unnatural?.unnatural_segments || []).length === 0 ? (
                      <div className="text-xs text-[var(--ok)]">
                        全片听感自然，未标记需重抽段落。
                      </div>
                    ) : (
                      <div className="space-y-2">
                        {(review.unnatural?.unnatural_segments || []).map((u, i) => (
                          <div
                            key={i}
                            onClick={() => {
                              const hit = clips.find(
                                (c) => c.seg_id === u.seg_id || c.clip_id === u.seg_id,
                              )
                              if (hit) {
                                setActiveTrackKind('audio')
                                setSelectedClipId(hit.clip_id)
                                setSelectedClipIds([hit.clip_id])
                                onSeek(hit.placed_start, [hit.placed_start, hit.placed_end_sec])
                              }
                            }}
                            className="cursor-pointer border border-[var(--warn-border)] bg-[var(--surface)] p-2.5 text-xs transition hover:border-[var(--ink)]"
                          >
                            <div className="flex items-center justify-between gap-2">
                              <span className="font-mono-tc font-semibold text-[var(--warn)]">
                                第 #{u.seg_id} 句（{u.time_range}）
                              </span>
                              <div className="flex items-center gap-1.5">
                                <span className="border border-[var(--warn-border)] bg-[var(--warn-soft)] px-1.5 py-0.5 text-[11px] text-[var(--warn)]">
                                  {u.category}
                                </span>
                                <button
                                  type="button"
                                  onClick={(e) => {
                                    e.stopPropagation()
                                    const targetClip =
                                      (activeClip && activeClip.seg_id === String(u.seg_id)
                                        ? activeClip
                                        : clips.find(
                                            (c) =>
                                              c.clip_id === String(u.seg_id) ||
                                              c.seg_id === String(u.seg_id),
                                          )) ?? null
                                    if (targetClip) {
                                      setActiveTrackKind('audio')
                                      setSelectedClipId(targetClip.clip_id)
                                      setSelectedClipIds([targetClip.clip_id])
                                      setRerollClipId(targetClip.clip_id)
                                    }
                                  }}
                                  className="gz-btn gz-btn-primary h-6 px-2 text-[11px]"
                                >
                                  <RefreshCw className="h-3 w-3" />
                                  重抽
                                </button>
                              </div>
                            </div>
                            <p className="mt-1 leading-relaxed text-[var(--text-body)]">
                              {u.reason}
                            </p>
                          </div>
                        ))}
                      </div>
                    )}
                  </div>
                </>
              )}
            </div>
          </div>
        )}
      </div>

      {/* 右键上下文菜单 */}
      {contextMenu && !isReadOnly && (
        <div
          onClick={(e) => e.stopPropagation()}
          style={{ left: `${contextMenu.x}px`, top: `${contextMenu.y}px` }}
          className="gz-panel fixed z-50 min-w-[190px] border-[var(--line-strong)] py-1 text-xs shadow-xl"
        >
          {contextMenu.kind === 'video' ? (() => {
            const vc = videoClips.find((v) => v.vclip_id === contextMenu.id)
            if (!vc) return null
            const canCutHere = currentTime > vc.placed_start + 0.06 && currentTime < vc.placed_end_sec - 0.06
            return (
              <>
                <div className="font-mono-tc border-b border-[var(--line-subtle)] px-3 py-1.5 text-[11px] font-bold text-[var(--text-helper)]">
                  视频 #{vc.vclip_id} ({vc.speed.toFixed(2)}x)
                </div>
                <button
                  disabled={!canCutHere}
                  onClick={() => {
                    setContextMenu(null)
                    runEdlOp(
                      {
                        op: 'video_split',
                        vclip_id: vc.vclip_id,
                        screen_sec: Number(currentTime.toFixed(3)),
                      },
                      `已在 ${currentTime.toFixed(2)}s 截断视频 #${vc.vclip_id}`,
                    )
                  }}
                  className="flex w-full items-center gap-2 px-3 py-1.5 text-left hover:bg-[var(--accent-soft)] disabled:opacity-40"
                >
                  <Scissors className="h-3.5 w-3.5" />
                  在红线 {currentTime.toFixed(2)}s 截断
                </button>
                <button
                  disabled={videoClips.length <= 1}
                  onClick={() => {
                    setContextMenu(null)
                    runEdlOp(
                      {
                        op: 'video_delete',
                        vclip_id: vc.vclip_id,
                        ripple: true,
                        link_audio: true,
                      },
                      (res) =>
                        `已删除视频 #${vc.vclip_id}，后续视频及 ${res?.linked_audio_moved ?? 0} 条配音已自动吸附前移`,
                    )
                  }}
                  className="flex w-full items-center gap-2 px-3 py-1.5 text-left text-[var(--danger)] hover:bg-[var(--danger-soft)] disabled:opacity-40"
                >
                  <ArrowLeftToLine className="h-3.5 w-3.5" />
                  删除并吸附联动配音
                </button>
                <button
                  disabled={videoClips.length <= 1}
                  onClick={() => {
                    setContextMenu(null)
                    runEdlOp(
                      {
                        op: 'video_delete',
                        vclip_id: vc.vclip_id,
                        ripple: false,
                        link_audio: false,
                      },
                      `已原地删除视频 #${vc.vclip_id}`,
                    )
                  }}
                  className="flex w-full items-center gap-2 px-3 py-1.5 text-left hover:bg-[var(--paper-2)] disabled:opacity-40"
                >
                  <Trash2 className="h-3.5 w-3.5" />
                  原地删除（留空隙）
                </button>
                {vc.gap_prev_sec > 0.02 && (
                  <button
                    onClick={() => {
                      setContextMenu(null)
                      runEdlOp(
                        {
                          op: 'video_close_gap',
                          vclip_id: vc.vclip_id,
                          ripple: true,
                          link_audio: magneticLink,
                        },
                        `已消除前空隙 ${vc.gap_prev_sec.toFixed(2)}s`,
                      )
                    }}
                    className="flex w-full items-center gap-2 px-3 py-1.5 text-left hover:bg-[var(--accent-soft)]"
                  >
                    <Magnet className="h-3.5 w-3.5" />
                    吸附消除前空隙 ({vc.gap_prev_sec.toFixed(1)}s)
                  </button>
                )}
                <div className="my-1 border-t border-[var(--line-subtle)]" />
                {[1.0, 1.5, 2.0].map((sp) => (
                  <button
                    key={sp}
                    onClick={() => {
                      setContextMenu(null)
                      runEdlOp(
                        {
                          op: 'video_set_speed',
                          vclip_id: vc.vclip_id,
                          speed: sp,
                          ripple: magneticLink,
                          link_audio: magneticLink,
                          prevent_overlap: !magneticLink,
                        },
                        `视频 #${vc.vclip_id} 与游戏音效已设为 ${sp.toFixed(1)}x`,
                      )
                    }}
                    className="flex w-full items-center gap-2 px-3 py-1.5 text-left hover:bg-[var(--accent-soft)]"
                  >
                    <Gauge className="h-3.5 w-3.5" />
                    设为 {sp.toFixed(1)}x 倍速
                  </button>
                ))}
              </>
            )
          })() : (() => {
            const c = clips.find((x) => x.clip_id === contextMenu.id)
            if (!c) return null
            const canCutHere = currentTime > c.placed_start + 0.04 && currentTime < c.placed_end_sec - 0.04
            return (
              <>
                <div className="font-mono-tc border-b border-[var(--line-subtle)] px-3 py-1.5 text-[11px] font-bold text-[var(--text-helper)]">
                  配音 #{c.clip_id}
                </div>
                <button
                  disabled={!canCutHere}
                  onClick={() => {
                    setContextMenu(null)
                    runEdlOp(
                      {
                        op: 'split_at_time',
                        clip_id: c.clip_id,
                        screen_sec: Number(currentTime.toFixed(3)),
                      },
                      (res) => formatSplitSilenceMsg(`已在 ${currentTime.toFixed(2)}s 拆分 #${c.clip_id}`, res),
                    )
                  }}
                  className="flex w-full items-center gap-2 px-3 py-1.5 text-left hover:bg-[var(--accent-soft)] disabled:opacity-40"
                >
                  <Scissors className="h-3.5 w-3.5" />
                  在红线截断并去极低静音
                </button>
                <button
                  onClick={() => {
                    setContextMenu(null)
                    selectAllClipsFrom(c)
                  }}
                  className="flex w-full items-center gap-2 px-3 py-1.5 text-left hover:bg-[var(--accent-soft)]"
                >
                  <CheckSquare className="h-3.5 w-3.5" />
                  选中此句及右侧全部配音
                </button>
                <button
                  onClick={() => {
                    setContextMenu(null)
                    onSeek(c.placed_start, [c.placed_start, c.placed_end_sec], true)
                  }}
                  className="flex w-full items-center gap-2 px-3 py-1.5 text-left hover:bg-[var(--accent-soft)]"
                >
                  <Play className="h-3.5 w-3.5" />
                  循环试听此句
                </button>
                <button
                  onClick={() => {
                    setContextMenu(null)
                    setRerollClipId(c.clip_id)
                  }}
                  className="flex w-full items-center gap-2 px-3 py-1.5 text-left hover:bg-[var(--accent-soft)]"
                >
                  <RefreshCw className="h-3.5 w-3.5" />
                  单句 / 子句重抽
                </button>
                <button
                  onClick={() => {
                    setContextMenu(null)
                    runEdlOp(
                      { op: 'reset_segment', seg_id: c.seg_id },
                      `已将第 #${c.seg_id} 句回滚到初剪状态`,
                    )
                  }}
                  className="flex w-full items-center gap-2 px-3 py-1.5 text-left hover:bg-[var(--paper-2)]"
                >
                  <RotateCcw className="h-3.5 w-3.5" />
                  回滚初剪状态
                </button>
                <div className="my-1 border-t border-[var(--line-subtle)]" />
                <button
                  onClick={() => {
                    setContextMenu(null)
                    const delIds =
                      selectedClipIds.length > 1 && selectedClipIds.includes(c.clip_id)
                        ? selectedClipIds
                        : [c.clip_id]
                    runEdlOp(
                      { op: 'delete_clips', clip_ids: delIds },
                      delIds.length > 1
                        ? `已删除 ${delIds.length} 条配音片段（重抽上下文已自动同步）`
                        : `已删除配音 #${c.clip_id}（重抽上下文已自动同步）`,
                    )
                  }}
                  className="flex w-full items-center gap-2 px-3 py-1.5 text-left text-[var(--danger)] hover:bg-[var(--danger-soft)]"
                >
                  <Trash2 className="h-3.5 w-3.5" />
                  {selectedClipIds.length > 1 && selectedClipIds.includes(c.clip_id)
                    ? `删除已选 ${selectedClipIds.length} 条配音`
                    : '删除此配音片段'}
                </button>
              </>
            )
          })()}
        </div>
      )}

      {/* 剪辑助手多轮对话抽屉 */}
      {chatOpen && (
        <div className="sticky top-[68px] h-[calc(100vh-84px)]">
          <AgentChatDrawer
            open={chatOpen}
            onClose={() => setChatOpen(false)}
            title="轨道精剪助手"
            subtitle="独立上下文 · 多轮精准微调时间轴"
            messages={editorChatMessages}
            legacyHistory={editorHistory}
            sending={editorChatSending}
            readOnly={isReadOnly}
            contextBadge={
              activeTrackKind === 'video' && activeVideoClip
                ? `预览线 ${currentTime.toFixed(2)}s · 视频 #${activeVideoClip.vclip_id}`
                : activeClip
                  ? `预览线 ${currentTime.toFixed(2)}s · 片段 #${activeClip.clip_id}`
                  : `预览线 ${currentTime.toFixed(2)}s`
            }
            quickPrompts={[
              activeClip
                ? `把当前片段 #${activeClip.clip_id} 往后挪 0.15 秒，并检查是否和后一句重叠`
                : '检查全片有没有相邻重叠或衔接过紧的片段',
              activeClip
                ? `把片段 #${activeClip.clip_id} 音量提亮 +3.0 dB，语速调到 1.04x`
                : '把偏轻的句子稍微提亮 +3 dB',
              '检查目前所有片段的时间轴间距并汇总异常',
            ]}
            error={editorChatErr}
            onSend={handleSendEditorChat}
            onReset={handleResetEditorChat}
            onJumpTarget={(cid) => {
              const hit = clips.find((c) => c.clip_id === cid || c.seg_id === cid)
              if (hit) {
                setActiveTrackKind('audio')
                setSelectedClipId(hit.clip_id)
                setSelectedClipIds([hit.clip_id])
                onSeek(hit.placed_start, null, false)
              }
            }}
            onTriggerPreviewRange={(range) => onSeek(range[0], range, true)}
          />
        </div>
      )}

      {/* 单句/子句重抽配音实验室弹窗 */}
      <RerollStudioModal
        open={rerollClipId !== null}
        projectId={pid}
        buildName={buildName}
        clipId={rerollClipId}
        sourceVariant={edlRes?.resolved_variant ?? variant}
        readOnly={isReadOnly}
        onClose={() => setRerollClipId(null)}
        onPauseMainPlayer={onPauseMainPlayer}
        onPlayOriginalRange={(s, e) => onSeek(s, [s, e], true)}
        onTakeApplied={(nextEdl, previewFiles, msg) => {
          applyNewManualEdl(nextEdl, msg)
          onManualAudioSynced(previewFiles)
        }}
      />
    </div>
  )
}
