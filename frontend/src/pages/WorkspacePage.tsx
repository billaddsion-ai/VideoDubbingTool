import { useCallback, useEffect, useMemo, useRef, useState } from 'react'
import { api, mediaStreamUrl } from '../api/client'
import { FloatingNotice } from '../components/layout/FloatingNotice'
import { JobDrawer } from '../components/layout/JobDrawer'
import { TopNav } from '../components/layout/TopNav'
import {
  MediaPlayer,
  type AudioTrackOption,
  type MediaPlayerHandle,
} from '../components/media/MediaPlayer'
import { ExportStage } from '../components/review/ExportStage'
import { DirectorScriptStage } from '../components/script/DirectorScriptStage'
import { IngestStage } from '../components/script/IngestStage'
import { SegmentsStage } from '../components/script/SegmentsStage'
import { TtsStage } from '../components/script/TtsStage'
import { TimelineStage } from '../components/timeline/TimelineStage'
import { useJobStream } from '../stores/useJobStream'
import type { StudioThemeId } from '../stores/useTheme'
import type { EdlDocument, JobInfo, ProjectDetail, StageId } from '../types/models'
import type { WaveformData } from '../utils/liveEdlAudio'

interface Props {
  projectId: string
  initialStage?: StageId
  theme: StudioThemeId
  onChangeTheme: (theme: StudioThemeId) => void
  onBackHome: () => void
  onSwitchProject: (newId: string) => void
}

function inferDefaultStage(detail: ProjectDetail): StageId {
  if (detail.builds.length > 0) {
    return detail.summary.has_agent_review ? 'timeline' : 'export'
  }
  if (detail.summary.has_cue_sheet || detail.summary.has_script) return 'tts'
  if (detail.summary.has_segments) return 'segments'
  return 'ingest'
}

export function WorkspacePage({
  projectId,
  initialStage,
  theme,
  onChangeTheme,
  onBackHome,
  onSwitchProject,
}: Props) {
  const [detail, setDetail] = useState<ProjectDetail | null>(null)
  const [activeStage, setActiveStage] = useState<StageId>(initialStage || 'ingest')
  const [selectedBuildName, setSelectedBuildName] = useState<string | null>(null)
  const [liveEdl, setLiveEdl] = useState<EdlDocument | null>(null)
  const [waveforms, setWaveforms] = useState<Map<string, WaveformData>>(() => new Map())
  const [currentTime, setCurrentTime] = useState(0)
  const [mediaVersion, setMediaVersion] = useState<number>(() => Date.now())
  const [syncNonce, setSyncNonce] = useState(0)
  const [modalActive, setModalActive] = useState(false)
  const [jobDrawerOpen, setJobDrawerOpen] = useState(false)
  const [cloneModalOpen, setCloneModalOpen] = useState(false)
  const [cloneName, setCloneName] = useState(`${projectId}_edit`)
  const [err, setErr] = useState<string | null>(null)

  const playerRef = useRef<MediaPlayerHandle | null>(null)
  const playheadListenerRef = useRef<((sec: number) => void) | null>(null)
  const initializedStageRef = useRef(false)

  const handlePlayheadFrame = useCallback((sec: number) => {
    playheadListenerRef.current?.(sec)
  }, [])

  const registerPlayheadListener = useCallback((fn: ((sec: number) => void) | null) => {
    playheadListenerRef.current = fn
  }, [])

  useEffect(() => {
    if (activeStage !== 'timeline') {
      setLiveEdl(null)
    }
  }, [activeStage])

  // 切入剪辑阶段且实时 EDL 就绪时，默认切到 0ms 实时混音轨
  const prevHasLiveRef = useRef(false)
  useEffect(() => {
    const hasLive = activeStage === 'timeline' && Boolean(liveEdl)
    if (hasLive && !prevHasLiveRef.current) {
      playerRef.current?.selectTrack('live_mix')
    }
    prevHasLiveRef.current = hasLive
  }, [activeStage, liveEdl])

  const refreshDetail = useCallback(async () => {
    try {
      const d = await api.getProject(projectId)
      setDetail(d)
      if (!initializedStageRef.current) {
        initializedStageRef.current = true
        if (!initialStage) {
          setActiveStage(inferDefaultStage(d))
        }
      }
      setSelectedBuildName((prev) => {
        if (prev && d.builds.some((b) => b.name === prev)) return prev
        return d.builds.length > 0 ? d.builds[d.builds.length - 1].name : null
      })
    } catch (e: any) {
      setErr(e.message)
    }
  }, [projectId, initialStage])

  useEffect(() => {
    initializedStageRef.current = false
    refreshDetail()
  }, [refreshDetail])

  const handleJobFinished = useCallback(
    (job: JobInfo) => {
      refreshDetail().then(() => {
        setMediaVersion(Date.now())
        setSyncNonce((n) => n + 1)
        if (job.status !== 'succeeded') return
        if (job.kind === 'auto_ingest' || job.kind === 'import_source_audio') {
          setActiveStage('segments')
        } else if (job.kind === 'import_dub_audio') {
          if (job.result?.build) setSelectedBuildName(job.result.build)
          setActiveStage('export')
        } else if (job.kind === 'tts') {
          if (job.result?.build) setSelectedBuildName(job.result.build)
        }
      })
    },
    [refreshDetail],
  )

  const { jobs, activeJobId, setActiveJobId, watchJob } = useJobStream(
    projectId,
    handleJobFinished,
  )

  const handleJobStarted = useCallback(
    (job: JobInfo) => {
      watchJob(job)
      setJobDrawerOpen(true)
    },
    [watchJob],
  )

  // 当单句重抽完成或导出刷新时，更新文件清单与版本号（实时剪辑模式继续保留 0ms 实时混音，不触发音频跳变）
  const handleManualAudioSynced = useCallback(
    (previewFiles?: { manual_voice_mp3?: string; manual_mix_mp3?: string; manual_srt?: string }) => {
      const nextVer = Date.now()
      if (previewFiles && selectedBuildName) {
        setDetail((prev) => {
          if (!prev) return prev
          return {
            ...prev,
            builds: prev.builds.map((b) =>
              b.name === selectedBuildName
                ? {
                    ...b,
                    has_manual_edl: true,
                    files: {
                      ...b.files,
                      ...(previewFiles.manual_voice_mp3
                        ? { manual_voice_mp3: previewFiles.manual_voice_mp3 }
                        : {}),
                      ...(previewFiles.manual_mix_mp3
                        ? { manual_mix_mp3: previewFiles.manual_mix_mp3 }
                        : {}),
                      ...(previewFiles.manual_srt ? { manual_srt: previewFiles.manual_srt } : {}),
                    },
                  }
                : b,
            ),
          }
        })
      }
      setMediaVersion(nextVer)
      refreshDetail()
    },
    [selectedBuildName, refreshDetail],
  )

  const selectedBuild = useMemo(
    () => detail?.builds.find((b) => b.name === selectedBuildName) ?? null,
    [detail, selectedBuildName],
  )

  const hasSeparatedSfx = Boolean(detail?.media_files.track2_sfx)
  const sfxUrl = detail?.media_files.track2_sfx
    ? mediaStreamUrl(projectId, detail.media_files.track2_sfx)
    : detail?.media_files.track2_3_sfx
      ? mediaStreamUrl(projectId, detail.media_files.track2_3_sfx)
      : null
  const bgmUrl =
    hasSeparatedSfx && detail?.media_files.track3_bgm
      ? mediaStreamUrl(projectId, detail.media_files.track3_bgm)
      : null
  const zhUrl = detail?.media_files.input_audio_mp3
    ? mediaStreamUrl(projectId, detail.media_files.input_audio_mp3)
    : detail?.media_files.track1_zh
      ? mediaStreamUrl(projectId, detail.media_files.track1_zh)
      : null

  const audioTracks: AudioTrackOption[] = useMemo(() => {
    if (!detail) return []
    const list: AudioTrackOption[] = []
    const f = selectedBuild?.files
    if (activeStage === 'timeline' && liveEdl) {
      list.push({
        id: 'live_mix',
        label: '实时混音',
        url: '',
        liveMode: 'mix',
      })
      list.push({
        id: 'live_voice',
        label: '实时干音',
        url: '',
        liveMode: 'voice',
      })
      if (zhUrl) {
        list.push({
          id: 'live_zh',
          label: '中文原声(跟画面)',
          url: '',
          liveMode: 'zh',
        })
      }
    }
    if (f?.manual_mix_mp3 && activeStage !== 'timeline') {
      list.push({
        id: 'manual_mix',
        label: '手修混音',
        url: `${mediaStreamUrl(projectId, f.manual_mix_mp3)}?v=${mediaVersion}`,
      })
    }
    if (f?.manual_voice_mp3 && activeStage !== 'timeline') {
      list.push({
        id: 'manual_voice',
        label: '手修干音',
        url: `${mediaStreamUrl(projectId, f.manual_voice_mp3)}?v=${mediaVersion}`,
      })
    }
    if (f?.agent_mix_mp3) {
      list.push({
        id: 'agent_mix',
        label: 'AI 精剪',
        url: mediaStreamUrl(projectId, f.agent_mix_mp3),
      })
    }
    if (f?.initial_mix_mp3) {
      list.push({
        id: 'initial_mix',
        label: '初剪混音',
        url: mediaStreamUrl(projectId, f.initial_mix_mp3),
      })
    }
    if (f?.initial_voice_mp3) {
      list.push({
        id: 'initial_voice',
        label: '初剪干音',
        url: mediaStreamUrl(projectId, f.initial_voice_mp3),
      })
    }
    if (activeStage !== 'timeline' || !liveEdl) {
      if (detail.media_files.input_audio_mp3) {
        list.push({
          id: 'zh_mp3',
          label: '中文原声',
          url: mediaStreamUrl(projectId, detail.media_files.input_audio_mp3),
        })
      } else if (detail.media_files.track1_zh) {
        list.push({
          id: 'zh_wav',
          label: '中文原声',
          url: mediaStreamUrl(projectId, detail.media_files.track1_zh),
        })
      }
    }
    if (detail.media_files.track2_3_sfx) {
      list.push({
        id: 'sfx',
        label: '纯音效',
        url: mediaStreamUrl(projectId, detail.media_files.track2_3_sfx),
      })
    }
    return list
  }, [detail, selectedBuild, projectId, mediaVersion, activeStage, liveEdl, zhUrl])

  const defaultTrackId = useMemo(() => {
    if (activeStage === 'timeline' && liveEdl) {
      return 'live_mix'
    }
    if (activeStage === 'segments' || activeStage === 'script') {
      return audioTracks.find((t) => t.id.startsWith('zh_'))?.id || audioTracks[0]?.id
    }
    return audioTracks[0]?.id
  }, [activeStage, audioTracks, liveEdl])

  const activeSrtUrl = useMemo(() => {
    const f = selectedBuild?.files
    const rel = f?.manual_srt || f?.agent_srt || f?.initial_srt
    return rel ? `${mediaStreamUrl(projectId, rel)}?v=${mediaVersion}` : null
  }, [selectedBuild, projectId, mediaVersion])

  const videoUrl = detail?.media_files.video_only
    ? mediaStreamUrl(projectId, detail.media_files.video_only)
    : null

  const isPortrait =
    detail?.summary.width && detail?.summary.height
      ? detail.summary.height >= detail.summary.width
      : true

  const handleSeek = useCallback(
    (sec: number, loop?: [number, number] | null, autoPlay = true) => {
      playerRef.current?.setLoopWindow(loop ?? null)
      playerRef.current?.seekTo(sec, autoPlay)
    },
    [],
  )

  const handlePreviewSourceFrame = useCallback((srcSec: number | null) => {
    playerRef.current?.previewSourceFrame(srcSec)
  }, [])

  const handlePauseMainPlayer = useCallback(() => {
    playerRef.current?.pause()
  }, [])

  const handleGoScript = useCallback(() => setActiveStage('script'), [])
  const handleGoTimeline = useCallback(() => setActiveStage('timeline'), [])
  const handleGoDirectExport = useCallback(() => setActiveStage('export'), [])

  const handleCloneConfirm = async () => {
    if (!cloneName.trim()) return
    try {
      const res = await api.cloneProject(projectId, cloneName.trim())
      setCloneModalOpen(false)
      onSwitchProject(res.project_id)
    } catch (e: any) {
      setErr(e.message)
    }
  }

  if (!detail) {
    return (
      <div className="flex min-h-screen items-center justify-center bg-[var(--paper)] text-sm text-[var(--text-secondary)]">
        {err ? `加载失败：${err}` : `正在打开工程 ${projectId}...`}
      </div>
    )
  }

  const runningCount = jobs.filter(
    (j) => j.status === 'running' || j.status === 'queued',
  ).length

  const showSidePlayer =
    activeStage !== 'ingest' && (Boolean(videoUrl) || audioTracks.length > 0)

  return (
    <div className="min-h-screen bg-[var(--paper)] pb-16 text-[var(--text-primary)]">
      <TopNav
        summary={detail.summary}
        builds={detail.builds}
        selectedBuild={selectedBuildName}
        onSelectBuild={setSelectedBuildName}
        activeStage={activeStage}
        onSelectStage={setActiveStage}
        onBackHome={onBackHome}
        onCloneClick={() => {
          setCloneName(`${projectId}_edit`)
          setCloneModalOpen(true)
        }}
        runningJobCount={runningCount}
        onToggleJobDrawer={() => setJobDrawerOpen((v) => !v)}
        theme={theme}
        onChangeTheme={onChangeTheme}
      />

      <main className="mx-auto max-w-[1840px] px-4 py-4">
        <FloatingNotice error={err} onClearError={() => setErr(null)} />

        <div
          className={
            showSidePlayer
              ? 'grid items-start gap-5 lg:grid-cols-[310px_1fr] 2xl:grid-cols-[336px_1fr]'
              : 'block'
          }
        >
          {showSidePlayer && (
            <div className="lg:sticky lg:top-[68px]">
              <MediaPlayer
                ref={playerRef}
                projectId={projectId}
                videoUrl={videoUrl}
                sfxUrl={sfxUrl}
                bgmUrl={bgmUrl}
                zhUrl={zhUrl}
                liveEdl={activeStage === 'timeline' ? liveEdl : null}
                tracks={audioTracks}
                defaultTrackId={defaultTrackId}
                srtUrl={activeSrtUrl}
                isPortrait={isPortrait}
                durationHint={liveEdl?.timeline_duration || detail.summary.duration}
                disableSpaceShortcut={modalActive || cloneModalOpen}
                onTimeUpdate={setCurrentTime}
                onPlayheadFrame={handlePlayheadFrame}
                onWaveformsReady={setWaveforms}
              />
            </div>
          )}

          <div className="min-w-0">
            {activeStage === 'ingest' && (
              <IngestStage detail={detail} onJobStarted={handleJobStarted} />
            )}
            {activeStage === 'segments' && (
              <SegmentsStage
                detail={detail}
                currentTime={currentTime}
                syncNonce={syncNonce}
                onSeek={handleSeek}
                onJobStarted={handleJobStarted}
                onRefreshProject={refreshDetail}
              />
            )}
            {activeStage === 'script' && (
              <DirectorScriptStage
                detail={detail}
                currentTime={currentTime}
                syncNonce={syncNonce}
                onSeek={handleSeek}
                onJobStarted={handleJobStarted}
                onRefreshProject={refreshDetail}
              />
            )}
            {activeStage === 'tts' && (
              <TtsStage
                detail={detail}
                selectedBuild={selectedBuild}
                onJobStarted={handleJobStarted}
                onGoTimeline={handleGoTimeline}
                onGoDirectExport={handleGoDirectExport}
              />
            )}
            {activeStage === 'timeline' && (
              <TimelineStage
                detail={detail}
                selectedBuild={selectedBuild}
                currentTime={currentTime}
                syncNonce={syncNonce}
                waveforms={waveforms}
                registerPlayheadListener={registerPlayheadListener}
                onSeek={handleSeek}
                onPreviewSourceFrame={handlePreviewSourceFrame}
                onPauseMainPlayer={handlePauseMainPlayer}
                onModalActiveChange={setModalActive}
                onLiveEdlChange={setLiveEdl}
                onManualAudioSynced={handleManualAudioSynced}
                onJobStarted={handleJobStarted}
                onGoScript={handleGoScript}
              />
            )}
            {activeStage === 'export' && (
              <ExportStage
                detail={detail}
                selectedBuild={selectedBuild}
                onJobStarted={handleJobStarted}
              />
            )}
          </div>
        </div>
      </main>

      <JobDrawer
        open={jobDrawerOpen}
        onClose={() => setJobDrawerOpen(false)}
        jobs={jobs}
        activeJobId={activeJobId}
        onSelectJob={setActiveJobId}
      />

      {cloneModalOpen && (
        <div className="fixed inset-0 z-50 flex items-center justify-center bg-black/50 p-4 backdrop-blur-[2px]">
          <div className="gz-panel gz-rule-top w-full max-w-md space-y-4 p-6 shadow-2xl">
            <h3 className="text-base font-semibold text-[var(--text-primary)]">
              克隆只读基准工程 {projectId}
            </h3>
            <p className="text-sm text-[var(--text-secondary)]">
              输入新工程名称，克隆后自动切换至可写工作区。
            </p>
            <input
              value={cloneName}
              onChange={(e) => setCloneName(e.target.value)}
              className="gz-input font-mono-tc w-full px-3 py-2 text-sm"
            />
            <div className="flex justify-end gap-2">
              <button
                onClick={() => setCloneModalOpen(false)}
                className="gz-btn gz-btn-secondary h-9 px-4 text-sm"
              >
                取消
              </button>
              <button
                onClick={handleCloneConfirm}
                className="gz-btn gz-btn-primary h-9 px-4 text-sm"
              >
                确认克隆并切换
              </button>
            </div>
          </div>
        </div>
      )}
    </div>
  )
}
