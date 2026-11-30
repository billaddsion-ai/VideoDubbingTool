import { forwardRef, useEffect, useImperativeHandle, useMemo, useRef, useState } from 'react'
import { Pause, Play, Repeat, Volume2, VolumeX, Zap } from 'lucide-react'
import type { EdlDocument } from '../../types/models'
import {
  buildLiveSubtitleCues,
  LiveEdlEngine,
  mapTimelineToVideo,
  type LiveTrackMode,
  type PreloadProgress,
  type WaveformData,
} from '../../utils/liveEdlAudio'

export interface AudioTrackOption {
  id: string
  label: string
  url: string
  liveMode?: LiveTrackMode
}

export interface SubtitleCue {
  start: number
  end: number
  text: string
}

export interface MediaPlayerHandle {
  seekTo: (sec: number, autoPlay?: boolean) => void
  togglePlay: () => void
  pause: () => void
  selectTrack: (trackId: string) => void
  setLoopWindow: (range: [number, number] | null) => void
  getCurrentTime: () => number
  previewSourceFrame: (sourceSec: number | null) => void
}

interface Props {
  projectId?: string
  videoUrl?: string | null
  sfxUrl?: string | null
  bgmUrl?: string | null
  zhUrl?: string | null
  liveEdl?: EdlDocument | null
  tracks: AudioTrackOption[]
  defaultTrackId?: string
  srtUrl?: string | null
  isPortrait?: boolean
  durationHint?: number
  disableSpaceShortcut?: boolean
  onTimeUpdate?: (sec: number) => void
  onPlayheadFrame?: (sec: number) => void
  onWaveformsReady?: (map: Map<string, WaveformData>) => void
}

function parseSrt(raw: string): SubtitleCue[] {
  const cues: SubtitleCue[] = []
  const blocks = raw.replace(/\r\n/g, '\n').trim().split(/\n\n+/)
  const toSec = (ts: string) => {
    const m = ts.trim().match(/(\d+):(\d+):(\d+)[,.](\d+)/)
    if (!m) return 0
    return Number(m[1]) * 3600 + Number(m[2]) * 60 + Number(m[3]) + Number(m[4]) / 1000
  }
  for (const block of blocks) {
    const lines = block.split('\n')
    const timeIdx = lines.findIndex((l) => l.includes('-->'))
    if (timeIdx < 0) continue
    const [s, e] = lines[timeIdx].split('-->')
    const text = lines.slice(timeIdx + 1).join('\n').trim()
    if (text) cues.push({ start: toSec(s), end: toSec(e), text })
  }
  return cues
}

export function formatTimecode(sec: number): string {
  if (!Number.isFinite(sec) || sec < 0) return '00:00.00'
  const mins = Math.floor(sec / 60)
  const rem = sec - mins * 60
  return `${String(mins).padStart(2, '0')}:${rem.toFixed(2).padStart(5, '0')}`
}

export const MediaPlayer = forwardRef<MediaPlayerHandle, Props>(function MediaPlayer(
  {
    projectId,
    videoUrl,
    sfxUrl = null,
    bgmUrl = null,
    zhUrl = null,
    liveEdl = null,
    tracks,
    defaultTrackId,
    srtUrl,
    isPortrait = true,
    durationHint = 0,
    disableSpaceShortcut = false,
    onTimeUpdate,
    onPlayheadFrame,
    onWaveformsReady,
  },
  ref,
) {
  const videoRef = useRef<HTMLVideoElement | null>(null)
  const audioRef = useRef<HTMLAudioElement | null>(null)
  const liveEngineRef = useRef<LiveEdlEngine | null>(null)
  const videoOverlayTimeRef = useRef<HTMLSpanElement | null>(null)
  const audioOnlyTimeRef = useRef<HTMLDivElement | null>(null)
  const footerTimeRef = useRef<HTMLSpanElement | null>(null)
  const rangeInputRef = useRef<HTMLInputElement | null>(null)
  const pendingVideoSeekRef = useRef<number | null>(null)
  const lastReactCommitMsRef = useRef<number>(0)

  const [selectedTrackId, setSelectedTrackId] = useState<string>(
    defaultTrackId || tracks[0]?.id || '',
  )
  const [playing, setPlaying] = useState(false)
  const playingRef = useRef(false)
  playingRef.current = playing
  const disableSpaceRef = useRef(disableSpaceShortcut)
  disableSpaceRef.current = disableSpaceShortcut

  const [muted, setMuted] = useState(false)
  const [currentTime, setCurrentTime] = useState(0)
  const currentTimeRef = useRef(0)
  const [duration, setDuration] = useState(durationHint)
  const durationRef = useRef(durationHint)
  durationRef.current = duration
  const [loopWindow, setLoopWindow] = useState<[number, number] | null>(null)
  const loopWindowRef = useRef<[number, number] | null>(null)
  loopWindowRef.current = loopWindow
  const [srtCues, setSrtCues] = useState<SubtitleCue[]>([])
  const [liveProgress, setLiveProgress] = useState<PreloadProgress>({
    loaded: 0,
    total: 0,
    ready: false,
  })
  const [videoInGap, setVideoInGap] = useState(false)
  const videoInGapRef = useRef(false)
  videoInGapRef.current = videoInGap
  const [activeVideoSpeed, setActiveVideoSpeed] = useState(1.0)
  const activeVideoSpeedRef = useRef(1.0)
  activeVideoSpeedRef.current = activeVideoSpeed
  const lastVclipIdRef = useRef<string | null>(null)
  const onTimeUpdateRef = useRef(onTimeUpdate)
  onTimeUpdateRef.current = onTimeUpdate
  const onPlayheadFrameRef = useRef(onPlayheadFrame)
  onPlayheadFrameRef.current = onPlayheadFrame

  const liveEdlRef = useRef<EdlDocument | null>(liveEdl)
  liveEdlRef.current = liveEdl

  useEffect(() => {
    if (!tracks.length) return
    const exists = tracks.some((t) => t.id === selectedTrackId)
    if (!exists) {
      setSelectedTrackId(
        defaultTrackId && tracks.some((t) => t.id === defaultTrackId)
          ? defaultTrackId
          : tracks[0].id,
      )
    }
  }, [tracks, defaultTrackId, selectedTrackId])

  const activeTrack = tracks.find((t) => t.id === selectedTrackId) ?? tracks[0] ?? null
  const isLiveTrack = Boolean(liveEdl && activeTrack?.liveMode)
  const isLiveTrackRef = useRef(isLiveTrack)
  isLiveTrackRef.current = isLiveTrack
  const isAudioOnly = !videoUrl

  const onWaveformsReadyRef = useRef(onWaveformsReady)
  onWaveformsReadyRef.current = onWaveformsReady

  // 初始化与释放 Web Audio 实时多轨引擎
  useEffect(() => {
    const engine = new LiveEdlEngine(
      (prog) => setLiveProgress(prog),
      (wf) => onWaveformsReadyRef.current?.(wf),
    )
    liveEngineRef.current = engine
    return () => {
      pendingVideoSeekRef.current = null
      engine.dispose()
      liveEngineRef.current = null
      if (videoRef.current) {
        videoRef.current.pause()
      }
      if (audioRef.current) {
        audioRef.current.pause()
      }
    }
  }, [])

  // 同步静音与实时监听模式（mix / voice / zh）
  useEffect(() => {
    liveEngineRef.current?.setMuted(muted)
  }, [muted])

  useEffect(() => {
    if (activeTrack?.liveMode) {
      liveEngineRef.current?.setLiveMode(activeTrack.liveMode)
    }
  }, [activeTrack?.liveMode])

  // 当 EDL 更新（拖拽/拆分/变速/删除/撤销/重抽）时，0ms 同步到实时 Web Audio 引擎并刷新静止视频帧
  useEffect(() => {
    const engine = liveEngineRef.current
    if (!engine || !projectId) return
    engine.syncConfig(projectId, liveEdl, sfxUrl, bgmUrl, zhUrl)
    if (liveEdl && isLiveTrackRef.current) {
      const nextDur = Math.max(0.5, liveEdl.timeline_duration || liveEdl.audio_duration || durationHint)
      setDuration(nextDur)
      if (!playingRef.current) {
        const v = videoRef.current
        const mapping = mapTimelineToVideo(currentTimeRef.current, liveEdl.video_clips_view)
        setVideoInGap(mapping.inGap)
        setActiveVideoSpeed(mapping.speed)
        if (v && !mapping.inGap && mapping.sourceTime !== null) {
          v.playbackRate = mapping.speed
          if (Math.abs((v.currentTime || 0) - mapping.sourceTime) > 0.03) {
            try {
              v.currentTime = mapping.sourceTime
            } catch {
              // video metadata not loaded yet
            }
          }
        }
      }
    }
  }, [projectId, liveEdl, sfxUrl, bgmUrl, zhUrl, durationHint])

  // 切出实时轨道时停止 Web Audio；切入实时轨道时暂停静态 <audio>
  const prevLiveRef = useRef(isLiveTrack)
  useEffect(() => {
    if (prevLiveRef.current === isLiveTrack) return
    const wasPlaying = playingRef.current
    const t = currentTimeRef.current
    prevLiveRef.current = isLiveTrack

    if (isLiveTrack) {
      audioRef.current?.pause()
      const engine = liveEngineRef.current
      if (engine) {
        engine.seek(t)
        if (wasPlaying) {
          void engine.play(t)
        }
      }
    } else {
      liveEngineRef.current?.pause()
      setVideoInGap(false)
      setActiveVideoSpeed(1.0)
      const v = videoRef.current
      const a = audioRef.current
      if (v) {
        v.playbackRate = 1.0
        try {
          v.currentTime = t
        } catch {
          // ignore
        }
        if (wasPlaying) v.play().catch(() => {})
      }
      if (a) {
        try {
          a.currentTime = t
        } catch {
          // ignore
        }
        if (wasPlaying) a.play().catch(() => {})
      }
    }
  }, [isLiveTrack])

  // 静态轨道下加载外部 SRT；实时轨道直接用内存 EDL 生成 0ms 字幕
  useEffect(() => {
    if (isLiveTrack) return
    if (!srtUrl) {
      setSrtCues([])
      return
    }
    let cancelled = false
    fetch(srtUrl)
      .then((r) => (r.ok ? r.text() : ''))
      .then((txt) => {
        if (!cancelled) setSrtCues(txt ? parseSrt(txt) : [])
      })
      .catch(() => {
        if (!cancelled) setSrtCues([])
      })
    return () => {
      cancelled = true
    }
  }, [srtUrl, isLiveTrack])

  const liveCues = useMemo(() => (isLiveTrack ? buildLiveSubtitleCues(liveEdl) : []), [isLiveTrack, liveEdl])
  const cues = isLiveTrack ? liveCues : srtCues

  // 仅在静态音轨模式下才需要热重载 <audio>
  const prevStaticUrlRef = useRef<string | null>(null)
  useEffect(() => {
    if (isLiveTrack) {
      prevStaticUrlRef.current = null
      return
    }
    const nextUrl = activeTrack?.url ?? null
    if (!nextUrl || prevStaticUrlRef.current === nextUrl) return
    const isInitial = prevStaticUrlRef.current === null
    prevStaticUrlRef.current = nextUrl
    if (isInitial) return

    const audio = audioRef.current
    if (!audio) return
    const t = videoRef.current?.currentTime ?? currentTimeRef.current
    const wasPlaying = playingRef.current

    const syncAfterLoad = () => {
      audio.removeEventListener('loadedmetadata', syncAfterLoad)
      try {
        audio.currentTime = Math.min(t, Number.isFinite(audio.duration) ? audio.duration : t)
      } catch {
        // ignore seek before ready
      }
      if (wasPlaying) {
        audio.play().catch(() => {})
      }
    }
    audio.addEventListener('loadedmetadata', syncAfterLoad)
    audio.load()
    return () => audio.removeEventListener('loadedmetadata', syncAfterLoad)
  }, [activeTrack?.url, isLiveTrack])

  const seekVideoSmooth = (v: HTMLVideoElement, targetSec: number) => {
    const clamped = Math.max(0, targetSec)
    if (v.seeking) {
      pendingVideoSeekRef.current = clamped
      return
    }
    pendingVideoSeekRef.current = null
    try {
      v.currentTime = clamped
    } catch {
      // video not ready
    }
  }

  const commitPlayhead = (sec: number, immediate: boolean) => {
    const t = Math.max(0, sec)
    currentTimeRef.current = t
    if (videoOverlayTimeRef.current) {
      videoOverlayTimeRef.current.textContent = `${t.toFixed(2)}s`
    }
    if (audioOnlyTimeRef.current) {
      audioOnlyTimeRef.current.textContent = formatTimecode(t)
    }
    if (footerTimeRef.current) {
      const total = durationRef.current || durationHint || 0
      footerTimeRef.current.textContent = `${formatTimecode(t)} / ${formatTimecode(total)}`
    }
    if (rangeInputRef.current) {
      const maxDur = Math.max(durationRef.current || durationHint || 1, 0.1)
      rangeInputRef.current.value = String(Math.min(t, maxDur))
    }
    onPlayheadFrameRef.current?.(t)

    const nowMs = performance.now()
    if (immediate || nowMs - lastReactCommitMsRef.current >= 80) {
      lastReactCommitMsRef.current = nowMs
      setCurrentTime(t)
      onTimeUpdateRef.current?.(t)
    }
  }

  const syncVideoElementToLiveTime = (timelineSec: number, shouldPlay: boolean, forceSeek = false) => {
    const v = videoRef.current
    const edl = liveEdlRef.current
    const mapping = mapTimelineToVideo(timelineSec, edl?.video_clips_view)
    if (mapping.inGap !== videoInGapRef.current) {
      videoInGapRef.current = mapping.inGap
      setVideoInGap(mapping.inGap)
    }
    if (Math.abs(mapping.speed - activeVideoSpeedRef.current) > 0.005) {
      activeVideoSpeedRef.current = mapping.speed
      setActiveVideoSpeed(mapping.speed)
    }

    if (!v) return
    if (mapping.inGap || mapping.sourceTime === null) {
      lastVclipIdRef.current = null
      pendingVideoSeekRef.current = null
      if (!v.paused) v.pause()
      return
    }

    const vclipId = mapping.activeClip?.vclip_id ?? null
    const switchedClip = vclipId !== lastVclipIdRef.current
    lastVclipIdRef.current = vclipId

    if (Math.abs(v.playbackRate - mapping.speed) > 0.005) {
      v.playbackRate = mapping.speed
    }
    const drift = Math.abs((v.currentTime || 0) - mapping.sourceTime)
    if (forceSeek || switchedClip || (!v.seeking && drift > (shouldPlay ? 0.14 : 0.02))) {
      seekVideoSmooth(v, mapping.sourceTime)
    }
    if (shouldPlay) {
      if (v.paused && v.readyState >= 2) {
        v.play().catch(() => {})
      }
    } else if (!v.paused) {
      v.pause()
    }
  }

  const syncPlay = (startSec?: number) => {
    if (isLiveTrackRef.current) {
      const engine = liveEngineRef.current
      const maxDur = engine?.getDuration() || duration || durationHint || 0
      let target = startSec !== undefined ? startSec : currentTimeRef.current
      if (maxDur > 0 && target >= maxDur - 0.05) {
        target = 0
      }
      commitPlayhead(target, true)
      playingRef.current = true
      setPlaying(true)
      void engine?.play(target)
      syncVideoElementToLiveTime(target, true, true)
      return
    }

    const v = videoRef.current
    const a = audioRef.current
    if (v) v.playbackRate = 1.0
    if (startSec !== undefined) {
      if (v) seekVideoSmooth(v, startSec)
      if (a) {
        try {
          a.currentTime = startSec
        } catch {
          // ignore
        }
      }
      commitPlayhead(startSec, true)
    }
    if (v) v.play().catch(() => {})
    if (a) a.play().catch(() => {})
    playingRef.current = true
    setPlaying(true)
  }

  const syncPause = () => {
    if (isLiveTrackRef.current) {
      liveEngineRef.current?.pause()
      videoRef.current?.pause()
      playingRef.current = false
      setPlaying(false)
      commitPlayhead(currentTimeRef.current, true)
      return
    }
    videoRef.current?.pause()
    audioRef.current?.pause()
    playingRef.current = false
    setPlaying(false)
    commitPlayhead(currentTimeRef.current, true)
  }

  const togglePlay = () => {
    if (playingRef.current) {
      syncPause()
    } else {
      syncPlay()
    }
  }

  // 全局空格键暂停/播放左侧预览视频（输入框/文本域/下拉框聚焦或弹窗打开时不拦截）
  useEffect(() => {
    const onKeyDown = (e: KeyboardEvent) => {
      if (disableSpaceRef.current) return
      if (e.code !== 'Space' && e.key !== ' ') return
      if (e.ctrlKey || e.metaKey || e.altKey || e.repeat) return
      const target = e.target as HTMLElement | null
      const tag = target?.tagName
      if (
        tag === 'INPUT' ||
        tag === 'TEXTAREA' ||
        tag === 'SELECT' ||
        target?.isContentEditable
      ) {
        return
      }
      e.preventDefault()
      if (document.activeElement instanceof HTMLButtonElement) {
        document.activeElement.blur()
      }
      togglePlay()
    }
    window.addEventListener('keydown', onKeyDown)
    return () => window.removeEventListener('keydown', onKeyDown)
  }, [])

  useImperativeHandle(ref, () => ({
    seekTo: (sec: number, autoPlay = true) => {
      const clamped = Math.max(0, sec)
      if (autoPlay) {
        syncPlay(clamped)
      } else {
        if (playingRef.current) {
          syncPause()
        }
        if (isLiveTrackRef.current) {
          liveEngineRef.current?.seek(clamped)
          syncVideoElementToLiveTime(clamped, false, true)
        } else {
          if (videoRef.current) seekVideoSmooth(videoRef.current, clamped)
          if (audioRef.current) {
            try {
              audioRef.current.currentTime = clamped
            } catch {
              // ignore
            }
          }
        }
        commitPlayhead(clamped, true)
      }
    },
    togglePlay,
    pause: syncPause,
    selectTrack: (trackId: string) => {
      setSelectedTrackId(trackId)
    },
    setLoopWindow: (range) => setLoopWindow(range),
    getCurrentTime: () => currentTimeRef.current,
    previewSourceFrame: (sourceSec: number | null) => {
      const v = videoRef.current
      if (!v) return
      if (sourceSec === null) {
        syncVideoElementToLiveTime(currentTimeRef.current, playingRef.current, true)
        return
      }
      if (playingRef.current) syncPause()
      if (videoInGapRef.current) {
        videoInGapRef.current = false
        setVideoInGap(false)
      }
      seekVideoSmooth(v, Math.max(0, sourceSec))
    },
  }))

  const handleSwitchTrack = (newId: string) => {
    setSelectedTrackId(newId)
  }

  // 主驱动循环：实时轨道以 Web Audio 硬件时钟为准；静态轨道以 <video>/<audio> 为准
  useEffect(() => {
    let raf = 0
    const tick = () => {
      if (isLiveTrackRef.current) {
        const engine = liveEngineRef.current
        if (engine) {
          const totalDur = Math.max(engine.getDuration(), durationHint || 0)
          if (totalDur > 0 && Math.abs(totalDur - durationRef.current) > 0.05) {
            durationRef.current = totalDur
            setDuration(totalDur)
          }
          if (playingRef.current && engine.isPlaying()) {
            const t = engine.getCurrentTime()
            const loop = loopWindowRef.current
            if (loop && t >= loop[1]) {
              syncPlay(loop[0])
            } else if (totalDur > 0 && t >= totalDur) {
              engine.pause()
              engine.seek(totalDur)
              videoRef.current?.pause()
              playingRef.current = false
              setPlaying(false)
              commitPlayhead(totalDur, true)
            } else {
              commitPlayhead(t, false)
              syncVideoElementToLiveTime(t, true, false)
            }
          }
        }
      } else {
        const master = isAudioOnly ? audioRef.current : videoRef.current
        if (master && master.readyState >= 1) {
          const t = master.currentTime || 0
          if (
            master.duration &&
            Number.isFinite(master.duration) &&
            Math.abs(master.duration - durationRef.current) > 0.05
          ) {
            durationRef.current = master.duration
            setDuration(master.duration)
          }
          if (!master.paused) {
            commitPlayhead(t, false)
          }

          if (!isAudioOnly && audioRef.current && !master.paused) {
            const drift = Math.abs((audioRef.current.currentTime || 0) - t)
            if (drift > 0.12) {
              audioRef.current.currentTime = t
            }
          }

          const loop = loopWindowRef.current
          if (loop && !master.paused && t >= loop[1]) {
            syncPlay(loop[0])
          }
        }
      }
      raf = requestAnimationFrame(tick)
    }
    raf = requestAnimationFrame(tick)
    return () => cancelAnimationFrame(raf)
  }, [isAudioOnly, durationHint])

  const activeSubtitle = cues.find((c) => currentTime >= c.start && currentTime <= c.end)
  const effectiveDur = Math.max(duration || durationHint || 1, 0.1)

  return (
    <div className="gz-panel gz-rule-top flex flex-col gap-3 p-3.5">
      {tracks.length > 0 && (
        <div className="space-y-1.5">
          <div className="flex items-center justify-between gap-2">
            <span className="font-mono-tc text-[11px] font-semibold uppercase tracking-widest text-[var(--text-helper)]">
              监听音轨
            </span>
            {isLiveTrack ? (
              <span
                className={`font-mono-tc inline-flex items-center gap-1 text-[11px] font-medium ${
                  liveProgress.ready ? 'text-[var(--ok)]' : 'text-[var(--accent-ink)]'
                }`}
              >
                <Zap className="h-3 w-3" />
                {liveProgress.ready
                  ? '实时 0ms'
                  : `缓存 ${liveProgress.loaded}/${liveProgress.total}`}
              </span>
            ) : (
              <span className="font-mono-tc text-[11px] text-[var(--text-helper)]">
                空格 播放/暂停
              </span>
            )}
          </div>
          <div className="flex flex-wrap gap-1">
            {tracks.map((tr) => {
              const isAct = activeTrack?.id === tr.id
              return (
                <button
                  key={tr.id}
                  onClick={() => handleSwitchTrack(tr.id)}
                  className={`border px-2 py-1 text-xs font-medium transition ${
                    isAct
                      ? 'border-[var(--accent)] bg-[var(--accent)] text-[var(--accent-on)]'
                      : 'border-[var(--line)] bg-[var(--paper)] text-[var(--text-secondary)] hover:border-[var(--ink)] hover:text-[var(--text-primary)]'
                  }`}
                  style={{ borderRadius: 'var(--radius-ctl)' }}
                >
                  {tr.label}
                </button>
              )
            })}
          </div>
        </div>
      )}

      {videoUrl ? (
        <div
          className={`relative mx-auto w-full overflow-hidden border border-[var(--line-strong)] bg-[#0b0b0b] ${
            isPortrait ? 'max-h-[54vh] max-w-[280px] aspect-[9/16]' : 'aspect-video'
          }`}
        >
          <video
            ref={videoRef}
            src={videoUrl}
            muted
            playsInline
            onSeeked={() => {
              const v = videoRef.current
              const next = pendingVideoSeekRef.current
              if (!v || next === null) return
              pendingVideoSeekRef.current = null
              if (Math.abs((v.currentTime || 0) - next) > 0.015) {
                try {
                  v.currentTime = next
                } catch {
                  // ignore
                }
              }
            }}
            onEnded={() => {
              if (!isLiveTrackRef.current) syncPause()
            }}
            onClick={() => (playing ? syncPause() : syncPlay())}
            className={`h-full w-full cursor-pointer object-contain transition-opacity duration-75 ${
              isLiveTrack && videoInGap ? 'opacity-0' : 'opacity-100'
            }`}
          />
          {isLiveTrack && videoInGap && (
            <div
              onClick={() => (playing ? syncPause() : syncPlay())}
              className="absolute inset-0 flex cursor-pointer items-center justify-center bg-black text-center"
            >
              <span className="font-mono-tc border border-white/20 bg-white/5 px-2.5 py-1 text-[11px] text-white/60">
                视频空隙（黑屏）
              </span>
            </div>
          )}
          <div className="font-mono-tc pointer-events-none absolute left-2 top-2 flex items-center gap-1.5">
            <span
              ref={videoOverlayTimeRef}
              className="bg-black/80 px-2 py-0.5 text-xs font-semibold text-white"
            >
              {currentTime.toFixed(2)}s
            </span>
            {isLiveTrack && !videoInGap && Math.abs(activeVideoSpeed - 1.0) > 0.01 && (
              <span className="bg-[var(--accent)] px-1.5 py-0.5 text-[11px] font-bold text-white">
                {activeVideoSpeed.toFixed(2)}x
              </span>
            )}
          </div>
          {activeSubtitle && (
            <div className="pointer-events-none absolute inset-x-2 bottom-2.5 flex justify-center">
              <div className="bg-black/85 px-2.5 py-1 text-center text-xs font-medium leading-snug text-white">
                {activeSubtitle.text}
              </div>
            </div>
          )}
        </div>
      ) : (
        <div className="flex flex-col items-center justify-center gap-2 border border-dashed border-[var(--line-strong)] bg-[var(--paper-2)] px-3 py-7 text-center">
          <div
            ref={audioOnlyTimeRef}
            className="font-mono-tc text-2xl font-bold text-[var(--accent-ink)]"
          >
            {formatTimecode(currentTime)}
          </div>
          <div className="text-xs text-[var(--text-secondary)]">纯音频工作模式</div>
          <div className="flex min-h-[38px] w-full items-center justify-center">
            {activeSubtitle && (
              <div className="max-w-[94%] border border-[var(--line)] bg-[var(--surface)] px-3 py-1.5 text-xs text-[var(--text-primary)]">
                {activeSubtitle.text}
              </div>
            )}
          </div>
        </div>
      )}

      {!isLiveTrack && activeTrack && activeTrack.url && (
        <audio
          ref={audioRef}
          src={activeTrack.url}
          muted={muted}
          onEnded={() => {
            if (isAudioOnly) syncPause()
          }}
        />
      )}

      <div className="space-y-2 border-t border-[var(--line-subtle)] pt-2.5">
        <input
          ref={rangeInputRef}
          type="range"
          min={0}
          max={effectiveDur}
          step={0.01}
          value={Math.min(currentTime, effectiveDur)}
          onChange={(e) => {
            const val = Number(e.target.value)
            if (isLiveTrackRef.current) {
              liveEngineRef.current?.seek(val)
              syncVideoElementToLiveTime(val, playingRef.current, true)
            } else {
              if (videoRef.current) seekVideoSmooth(videoRef.current, val)
              if (audioRef.current) {
                try {
                  audioRef.current.currentTime = val
                } catch {
                  // ignore
                }
              }
            }
            commitPlayhead(val, true)
          }}
          style={{ accentColor: 'var(--accent)' }}
          className="h-1.5 w-full cursor-pointer"
        />

        <div className="flex items-center justify-between gap-2 whitespace-nowrap">
          <div className="flex min-w-0 items-center gap-1.5">
            <button
              onClick={() => (playing ? syncPause() : syncPlay())}
              className="gz-btn gz-btn-primary h-8 w-8 shrink-0 p-0"
              title="播放 / 暂停 (空格)"
            >
              {playing ? <Pause className="h-4 w-4" /> : <Play className="h-4 w-4" />}
            </button>
            <button
              onClick={() => setMuted((m) => !m)}
              className="gz-btn gz-btn-secondary h-8 w-8 shrink-0 p-0"
              title={muted ? '取消静音' : '静音'}
            >
              {muted ? <VolumeX className="h-4 w-4" /> : <Volume2 className="h-4 w-4" />}
            </button>
            {loopWindow && (
              <button
                onClick={() => setLoopWindow(null)}
                className="inline-flex h-8 shrink-0 items-center gap-1 border border-[var(--warn-border)] bg-[var(--warn-soft)] px-1.5 text-[11px] font-medium text-[var(--warn)]"
                title="点击取消区间循环"
              >
                <Repeat className="h-3 w-3 shrink-0" />
                {loopWindow[0].toFixed(1)}–{loopWindow[1].toFixed(1)}s ×
              </button>
            )}
          </div>

          <span
            ref={footerTimeRef}
            className="font-mono-tc shrink-0 text-xs font-medium text-[var(--text-secondary)]"
          >
            {formatTimecode(currentTime)} / {formatTimecode(duration || durationHint)}
          </span>
        </div>
      </div>
    </div>
  )
})
