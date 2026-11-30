import { useState } from 'react'
import {
  CheckCircle2,
  FileAudio,
  Film,
  FolderSearch,
  Play,
  Sparkles,
  Upload,
} from 'lucide-react'
import { api } from '../../api/client'
import type { JobInfo, ProjectDetail } from '../../types/models'
import { FloatingNotice } from '../layout/FloatingNotice'

interface Props {
  detail: ProjectDetail
  onJobStarted: (job: JobInfo) => void
}

export function IngestStage({ detail, onJobStarted }: Props) {
  const pid = detail.summary.project_id
  const isReadOnly = detail.summary.protected

  const [tab, setTab] = useState<'mkv' | 'audio'>('mkv')
  const [sourceMkv, setSourceMkv] = useState<string>(detail.project?.source?.mkv || '')
  const [fromSttJson, setFromSttJson] = useState('')
  const [keytermsText, setKeytermsText] = useState('')
  const [withVideo, setWithVideo] = useState(true)
  const [force, setForce] = useState(false)
  const [probeInfo, setProbeInfo] = useState<Record<string, any> | null>(null)

  const [audioMode, setAudioMode] = useState<'source_zh' | 'final_dub'>('source_zh')
  const [audioPath, setAudioPath] = useState<string>(
    detail.project?.source?.imported_audio || '',
  )
  const [sfxPath, setSfxPath] = useState('')
  const [optVideoPath, setOptVideoPath] = useState('')
  const [audioBuildName, setAudioBuildName] = useState('imported_audio_v1')
  const [alignmentJson, setAlignmentJson] = useState('')
  const [runSttPipeline, setRunSttPipeline] = useState(true)

  const [busy, setBusy] = useState(false)
  const [msg, setMsg] = useState<string | null>(null)
  const [err, setErr] = useState<string | null>(null)

  const handleUpload = async (
    file: File | undefined,
    setter: (p: string) => void,
    label: string,
  ) => {
    if (!file) return
    setErr(null)
    setBusy(true)
    try {
      const res = await api.uploadFile(pid, file)
      setter(res.path)
      setMsg(`已上传 ${label}：${res.filename}（${(res.size / 1024 / 1024).toFixed(1)} MB）`)
    } catch (e: any) {
      setErr(e.message)
    } finally {
      setBusy(false)
    }
  }

  const handleProbe = async (targetPath: string) => {
    if (!targetPath.trim()) return
    setErr(null)
    setBusy(true)
    try {
      const res = await api.probePath(targetPath.trim())
      setProbeInfo(res.probe)
    } catch (e: any) {
      setErr(e.message)
      setProbeInfo(null)
    } finally {
      setBusy(false)
    }
  }

  const handleStartMkv = async () => {
    setErr(null)
    setMsg(null)
    setBusy(true)
    try {
      const keyterms = keytermsText
        .split(/[,，\n]/)
        .map((x) => x.trim())
        .filter(Boolean)
      const job = await api.autoIngest(pid, {
        source_mkv: sourceMkv.trim() || null,
        from_stt_json: fromSttJson.trim() || null,
        keyterms,
        with_video: withVideo,
        force,
      })
      onJobStarted(job)
    } catch (e: any) {
      setErr(e.message)
    } finally {
      setBusy(false)
    }
  }

  const handleStartAudioImport = async () => {
    if (!audioPath.trim()) {
      setErr('请先填写音频路径或上传音频文件')
      return
    }
    setErr(null)
    setMsg(null)
    setBusy(true)
    try {
      const keyterms = keytermsText
        .split(/[,，\n]/)
        .map((x) => x.trim())
        .filter(Boolean)
      const job = await api.importAudio(pid, {
        audio_path: audioPath.trim(),
        mode: audioMode,
        sfx_path: sfxPath.trim() || null,
        video_path: optVideoPath.trim() || null,
        from_stt_json: fromSttJson.trim() || null,
        keyterms,
        with_video: Boolean(optVideoPath.trim()),
        build_name: audioBuildName.trim() || 'imported_audio_v1',
        alignment_json: alignmentJson.trim() || null,
        run_stt_pipeline: runSttPipeline,
      })
      onJobStarted(job)
    } catch (e: any) {
      setErr(e.message)
    } finally {
      setBusy(false)
    }
  }

  return (
    <div className="mx-auto max-w-5xl space-y-5 py-1">
      {/* 预处理进度条 */}
      <div className="grid gap-3 sm:grid-cols-4">
        {[
          { num: '01', label: '视频拆轨 / 音频导入', ok: detail.summary.has_media },
          { num: '02', label: '语音转写 (STT)', ok: Boolean(detail.stt_ledger || detail.summary.has_segments) },
          { num: '03', label: '自然分句与声学', ok: detail.summary.has_segments },
          { num: '04', label: '导演参考素材', ok: Boolean(detail.media_files.input_audio_mp3) },
        ].map((item) => (
          <div
            key={item.num}
            className="gz-panel flex items-center justify-between px-4 py-3"
          >
            <div>
              <div className="font-mono-tc text-[11px] font-semibold text-[var(--text-helper)]">
                STEP {item.num}
              </div>
              <div className="mt-0.5 text-sm font-medium text-[var(--text-primary)]">
                {item.label}
              </div>
            </div>
            {item.ok ? (
              <CheckCircle2 className="h-4 w-4 shrink-0 text-[var(--ok)]" />
            ) : (
              <span className="font-mono-tc text-xs text-[var(--text-helper)]">待完成</span>
            )}
          </div>
        ))}
      </div>

      {/* 导入方式切换 */}
      <div className="grid grid-cols-2 border border-[var(--line)] bg-[var(--paper-2)] p-1">
        <button
          onClick={() => setTab('mkv')}
          className={`flex items-center justify-center gap-2 py-2.5 text-sm font-semibold transition ${
            tab === 'mkv'
              ? 'bg-[var(--surface)] text-[var(--accent-ink)] ring-1 ring-[var(--ink)]'
              : 'text-[var(--text-secondary)] hover:text-[var(--text-primary)]'
          }`}
        >
          <Film className="h-4 w-4" />
          标准多轨 MKV 全流程
        </button>
        <button
          onClick={() => setTab('audio')}
          className={`flex items-center justify-center gap-2 py-2.5 text-sm font-semibold transition ${
            tab === 'audio'
              ? 'bg-[var(--surface)] text-[var(--ok)] ring-1 ring-[var(--ink)]'
              : 'text-[var(--text-secondary)] hover:text-[var(--text-primary)]'
          }`}
        >
          <FileAudio className="h-4 w-4" />
          直接导入音频（跳过前置步骤）
        </button>
      </div>

      <FloatingNotice
        toast={msg}
        error={err}
        onClearToast={() => setMsg(null)}
        onClearError={() => setErr(null)}
      />

      {tab === 'mkv' ? (
        <div className="gz-panel gz-rule-top space-y-5 p-6">
          <div>
            <label className="mb-2 block text-sm font-semibold text-[var(--text-primary)]">
              源多轨视频路径（OBS 录制的 MKV，含轨 1 中文人声与轨 2/3 游戏音效）
            </label>
            <div className="flex flex-wrap gap-2">
              <input
                value={sourceMkv}
                onChange={(e) => setSourceMkv(e.target.value)}
                disabled={isReadOnly}
                placeholder="例如 D:\Videos\recording.mkv（或点击右侧直接上传视频）"
                className="gz-input font-mono-tc min-w-[280px] flex-1 px-3 py-2 text-sm"
              />
              <button
                onClick={() => handleProbe(sourceMkv)}
                disabled={busy || !sourceMkv.trim()}
                className="gz-btn gz-btn-secondary h-10 px-3.5 text-sm"
              >
                <FolderSearch className="h-4 w-4" />
                探测音轨
              </button>
              <label
                className={`gz-btn gz-btn-secondary h-10 px-3.5 text-sm ${
                  isReadOnly ? 'pointer-events-none opacity-40' : ''
                }`}
              >
                <Upload className="h-4 w-4" />
                上传视频
                <input
                  type="file"
                  accept=".mkv,.mp4,.mov"
                  className="hidden"
                  onChange={(e) => handleUpload(e.target.files?.[0], setSourceMkv, '源视频')}
                />
              </label>
            </div>
          </div>

          {probeInfo && (
            <div className="border border-[var(--accent-border)] bg-[var(--accent-soft)] p-3.5 text-sm">
              <div className="font-semibold text-[var(--accent-ink)]">
                探测成功 · 时长 {Number(probeInfo.duration || 0).toFixed(2)} 秒 · 共{' '}
                {(probeInfo.streams || []).length} 条音视频流
              </div>
              <div className="mt-2 flex flex-wrap gap-2">
                {(probeInfo.streams || []).map((s: any) => (
                  <span
                    key={s.index}
                    className="font-mono-tc border border-[var(--line)] bg-[var(--surface)] px-2.5 py-1 text-xs text-[var(--text-body)]"
                  >
                    #{s.index} {s.codec_type}（{s.codec_name}
                    {s.width ? ` ${s.width}×${s.height}` : ''}
                    {s.sample_rate ? ` ${s.sample_rate}Hz ${s.channels}ch` : ''}）
                  </span>
                ))}
              </div>
            </div>
          )}

          <div className="grid gap-5 md:grid-cols-2">
            <div>
              <label className="mb-1.5 block text-sm font-medium text-[var(--text-primary)]">
                游戏专有名词词表（选填，逗号分隔）
              </label>
              <input
                value={keytermsText}
                onChange={(e) => setKeytermsText(e.target.value)}
                disabled={isReadOnly}
                placeholder="例如 原石, 靛蓝, 大笔刷（提升转写准确率）"
                className="gz-input w-full px-3 py-2 text-sm"
              />
            </div>

            <div>
              <label className="mb-1.5 block text-sm font-medium text-[var(--text-primary)]">
                导入本地 STT JSON（选填，跳过在线转写费用）
              </label>
              <div className="flex gap-2">
                <input
                  value={fromSttJson}
                  onChange={(e) => setFromSttJson(e.target.value)}
                  disabled={isReadOnly}
                  placeholder="留空则在线调用 Scribe v3 自动转写"
                  className="gz-input flex-1 px-3 py-2 text-sm"
                />
                <label
                  className={`gz-btn gz-btn-secondary h-10 px-3 text-sm ${
                    isReadOnly ? 'pointer-events-none opacity-40' : ''
                  }`}
                >
                  <Upload className="h-4 w-4" />
                  <input
                    type="file"
                    accept=".json"
                    className="hidden"
                    onChange={(e) =>
                      handleUpload(e.target.files?.[0], setFromSttJson, 'STT 文件')
                    }
                  />
                </label>
              </div>
            </div>
          </div>

          <div className="flex flex-wrap items-center justify-between gap-4 border-t border-[var(--line-subtle)] pt-4">
            <div className="flex flex-wrap items-center gap-5 text-sm text-[var(--text-body)]">
              <label className="inline-flex cursor-pointer items-center gap-2">
                <input
                  type="checkbox"
                  checked={withVideo}
                  onChange={(e) => setWithVideo(e.target.checked)}
                  style={{ accentColor: 'var(--accent)' }}
                />
                生成低清参考画面（供 AI 导演看画面写台词）
              </label>
              <label className="inline-flex cursor-pointer items-center gap-2">
                <input
                  type="checkbox"
                  checked={force}
                  onChange={(e) => setForce(e.target.checked)}
                  style={{ accentColor: 'var(--accent)' }}
                />
                强制覆盖已有拆轨与转写缓存
              </label>
            </div>

            <div className="flex items-center gap-2.5">
              <button
                onClick={handleStartMkv}
                disabled={isReadOnly || busy}
                className="gz-btn gz-btn-primary h-10 px-5 text-sm"
              >
                <Play className="h-4 w-4" />
                一键解析与预处理
              </button>
            </div>
          </div>
        </div>
      ) : (
        <div className="gz-panel gz-rule-top space-y-5 p-6">
          <div className="grid gap-3 md:grid-cols-2">
            <button
              type="button"
              onClick={() => setAudioMode('source_zh')}
              className={`border p-4 text-left transition ${
                audioMode === 'source_zh'
                  ? 'border-[var(--ok)] bg-[var(--ok-soft)]'
                  : 'border-[var(--line)] bg-[var(--paper)] hover:border-[var(--ink)]'
              }`}
            >
              <div className="text-sm font-semibold text-[var(--text-primary)]">
                方式 A · 导入原声人声轨（跳过 MKV 拆轨）
              </div>
              <p className="mt-1.5 text-xs leading-relaxed text-[var(--text-secondary)]">
                直接导入 WAV / MP3 / M4A 中文人声，跳过第一步拆轨，继续进入语音转写、分句校对与导演台本流程。
              </p>
            </button>

            <button
              type="button"
              onClick={() => setAudioMode('final_dub')}
              className={`border p-4 text-left transition ${
                audioMode === 'final_dub'
                  ? 'border-[var(--accent)] bg-[var(--accent-soft)]'
                  : 'border-[var(--line)] bg-[var(--paper)] hover:border-[var(--ink)]'
              }`}
            >
              <div className="flex items-center gap-1.5 text-sm font-semibold text-[var(--text-primary)]">
                <Sparkles className="h-4 w-4 text-[var(--accent-ink)]" />
                方式 B · 直接导入配音成品（跳过前 4 步）
              </div>
              <p className="mt-1.5 text-xs leading-relaxed text-[var(--text-secondary)]">
                已有外部生成的英文配音音频？直接跳过拆轨、转写、编剧与 TTS，立即构建轨道并进入精剪或导出。
              </p>
            </button>
          </div>

          <div>
            <label className="mb-1.5 block text-sm font-semibold text-[var(--text-primary)]">
              {audioMode === 'source_zh' ? '中文原声人声音频' : '外部配音音频'}（支持 MP3 / WAV / M4A / FLAC）
            </label>
            <div className="flex flex-wrap gap-2">
              <input
                value={audioPath}
                onChange={(e) => setAudioPath(e.target.value)}
                disabled={isReadOnly}
                placeholder="填写本地音频路径，或点击右侧上传文件"
                className="gz-input font-mono-tc min-w-[280px] flex-1 px-3 py-2 text-sm"
              />
              <label
                className={`gz-btn gz-btn-secondary h-10 px-4 text-sm ${
                  isReadOnly ? 'pointer-events-none opacity-40' : ''
                }`}
              >
                <Upload className="h-4 w-4" />
                上传音频
                <input
                  type="file"
                  accept="audio/*,.mp3,.wav,.m4a,.flac"
                  className="hidden"
                  onChange={(e) => handleUpload(e.target.files?.[0], setAudioPath, '音频文件')}
                />
              </label>
            </div>
          </div>

          <div className="grid gap-5 md:grid-cols-2">
            <div>
              <label className="mb-1.5 block text-sm font-medium text-[var(--text-primary)]">
                背景音效轨 SFX（选填，用于自动侧链闪避混音）
              </label>
              <div className="flex gap-2">
                <input
                  value={sfxPath}
                  onChange={(e) => setSfxPath(e.target.value)}
                  disabled={isReadOnly}
                  placeholder="留空则按纯人声导出"
                  className="gz-input flex-1 px-3 py-2 text-sm"
                />
                <label
                  className={`gz-btn gz-btn-secondary h-10 px-3 text-sm ${
                    isReadOnly ? 'pointer-events-none opacity-40' : ''
                  }`}
                >
                  <Upload className="h-4 w-4" />
                  <input
                    type="file"
                    accept="audio/*,.wav,.mp3"
                    className="hidden"
                    onChange={(e) => handleUpload(e.target.files?.[0], setSfxPath, '背景音效')}
                  />
                </label>
              </div>
            </div>

            <div>
              <label className="mb-1.5 block text-sm font-medium text-[var(--text-primary)]">
                参考画面视频（选填，留空则纯音频工作模式）
              </label>
              <div className="flex gap-2">
                <input
                  value={optVideoPath}
                  onChange={(e) => setOptVideoPath(e.target.value)}
                  disabled={isReadOnly}
                  placeholder="留空则仅导出音频与字幕"
                  className="gz-input flex-1 px-3 py-2 text-sm"
                />
                <label
                  className={`gz-btn gz-btn-secondary h-10 px-3 text-sm ${
                    isReadOnly ? 'pointer-events-none opacity-40' : ''
                  }`}
                >
                  <Upload className="h-4 w-4" />
                  <input
                    type="file"
                    accept=".mp4,.mkv,.mov"
                    className="hidden"
                    onChange={(e) => handleUpload(e.target.files?.[0], setOptVideoPath, '画面视频')}
                  />
                </label>
              </div>
            </div>
          </div>

          {audioMode === 'final_dub' ? (
            <div className="grid gap-5 md:grid-cols-2">
              <div>
                <label className="mb-1.5 block text-sm font-medium text-[var(--text-primary)]">
                  配音版本名称
                </label>
                <input
                  value={audioBuildName}
                  onChange={(e) => setAudioBuildName(e.target.value)}
                  disabled={isReadOnly}
                  className="gz-input font-mono-tc w-full px-3 py-2 text-sm"
                />
              </div>
              <div>
                <label className="mb-1.5 block text-sm font-medium text-[var(--text-primary)]">
                  字符对齐文件（选填，有则自动逐句切片对轨）
                </label>
                <input
                  value={alignmentJson}
                  onChange={(e) => setAlignmentJson(e.target.value)}
                  disabled={isReadOnly}
                  placeholder="例如 raw_dialogue_response.json，留空则整段入轨"
                  className="gz-input w-full px-3 py-2 text-sm"
                />
              </div>
            </div>
          ) : (
            <div className="grid gap-5 md:grid-cols-2">
              <label className="inline-flex cursor-pointer items-center gap-2 text-sm text-[var(--text-body)]">
                <input
                  type="checkbox"
                  checked={runSttPipeline}
                  onChange={(e) => setRunSttPipeline(e.target.checked)}
                  style={{ accentColor: 'var(--ok)' }}
                />
                导入后自动连续运行语音转写、分句与素材打包
              </label>
              <div>
                <input
                  value={fromSttJson}
                  onChange={(e) => setFromSttJson(e.target.value)}
                  disabled={isReadOnly}
                  placeholder="选填：本地 STT JSON（跳过在线转写）"
                  className="gz-input w-full px-3 py-2 text-sm"
                />
              </div>
            </div>
          )}

          <div className="flex flex-wrap items-center justify-end gap-2.5 border-t border-[var(--line-subtle)] pt-4">
            <button
              onClick={handleStartAudioImport}
              disabled={isReadOnly || busy}
              className="gz-btn gz-btn-ok h-10 px-5 text-sm"
            >
              <FileAudio className="h-4 w-4" />
              {audioMode === 'final_dub'
                ? '导入配音并生成可导出版本'
                : '导入音频并跳过拆轨'}
            </button>
          </div>
        </div>
      )}
    </div>
  )
}
