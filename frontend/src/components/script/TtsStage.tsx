import { useEffect, useRef, useState } from 'react'
import {
  ArrowRight,
  Download,
  FileAudio,
  Mic,
  RefreshCw,
  Scissors,
  Upload,
  Volume2,
} from 'lucide-react'
import { api } from '../../api/client'
import type { BuildInfo, JobInfo, ProjectDetail, VoiceItem } from '../../types/models'
import { FloatingNotice } from '../layout/FloatingNotice'

interface Props {
  detail: ProjectDetail
  selectedBuild: BuildInfo | null
  onJobStarted: (job: JobInfo) => void
  onGoTimeline: () => void
  onGoDirectExport: () => void
}

export function TtsStage({
  detail,
  selectedBuild,
  onJobStarted,
  onGoTimeline,
  onGoDirectExport,
}: Props) {
  const pid = detail.summary.project_id
  const isReadOnly = detail.summary.protected

  const [mode, setMode] = useState<'api' | 'import'>('api')

  const [buildName, setBuildName] = useState(`build_${detail.builds.length + 1}`)
  const [voiceId, setVoiceId] = useState<string>(detail.project?.config?.voice_id || '')
  const [modelId, setModelId] = useState('eleven_v4')
  const [stability, setStability] = useState('')
  const [seed, setSeed] = useState('')
  const [baseTempo, setBaseTempo] = useState('1.0')
  const [exportMp4, setExportMp4] = useState(detail.summary.has_video)
  const [force, setForce] = useState(false)
  const [autoAgentEdit, setAutoAgentEdit] = useState(false)

  const [voices, setVoices] = useState<VoiceItem[]>([])
  const [loadingVoices, setLoadingVoices] = useState(false)

  const [dubAudioPath, setDubAudioPath] = useState('')
  const [dubBuildName, setDubBuildName] = useState(`imported_dub_${detail.builds.length + 1}`)
  const [dubAlignJson, setDubAlignJson] = useState('')

  const [err, setErr] = useState<string | null>(null)
  const [msg, setMsg] = useState<string | null>(null)
  const previewAudioRef = useRef<HTMLAudioElement | null>(null)

  useEffect(() => {
    return () => {
      if (previewAudioRef.current) {
        previewAudioRef.current.pause()
        previewAudioRef.current.src = ''
        previewAudioRef.current = null
      }
    }
  }, [])

  const playVoiceSample = (url: string) => {
    if (previewAudioRef.current) {
      previewAudioRef.current.pause()
      previewAudioRef.current.src = ''
    }
    const audio = new Audio(url)
    previewAudioRef.current = audio
    audio.play().catch(() => {})
  }

  const handleFetchVoices = async () => {
    setErr(null)
    setLoadingVoices(true)
    try {
      const res = await api.listVoices(false)
      setVoices(res.voices)
    } catch (e: any) {
      setErr(e.message)
    } finally {
      setLoadingVoices(false)
    }
  }

  const handleRunTts = async () => {
    setErr(null)
    setMsg(null)
    try {
      const job = await api.runTts(pid, {
        build_name: buildName.trim() || null,
        voice_id: voiceId.trim() || null,
        model_id: modelId,
        stability: stability.trim() ? Number(stability) : null,
        seed: seed.trim() ? Number(seed) : null,
        base_tempo: Number(baseTempo) || 1.0,
        export_mp4: exportMp4,
        force,
        agent_edit: autoAgentEdit,
      })
      onJobStarted(job)
    } catch (e: any) {
      setErr(e.message)
    }
  }

  const handleUploadDub = async (file: File | undefined, setter: (v: string) => void) => {
    if (!file) return
    setErr(null)
    try {
      const res = await api.uploadFile(pid, file)
      setter(res.path)
      setMsg(`已上传：${res.filename}`)
    } catch (e: any) {
      setErr(e.message)
    }
  }

  const handleImportDub = async () => {
    if (!dubAudioPath.trim()) {
      setErr('请上传或填写外部配音音频路径')
      return
    }
    setErr(null)
    try {
      const job = await api.importDubAudio(pid, {
        audio_path: dubAudioPath.trim(),
        build_name: dubBuildName.trim() || 'imported_dub',
        alignment_json: dubAlignJson.trim() || null,
        export_mp4: exportMp4,
      })
      onJobStarted(job)
    } catch (e: any) {
      setErr(e.message)
    }
  }

  return (
    <div className="space-y-5">
      {/* 模式切换 */}
      <div className="grid grid-cols-2 border border-[var(--line)] bg-[var(--paper-2)] p-1">
        <button
          onClick={() => setMode('api')}
          className={`flex items-center justify-center gap-2 py-2.5 text-sm font-semibold transition ${
            mode === 'api'
              ? 'bg-[var(--surface)] text-[var(--accent-ink)] ring-1 ring-[var(--ink)]'
              : 'text-[var(--text-secondary)] hover:text-[var(--text-primary)]'
          }`}
        >
          <Mic className="h-4 w-4" />
          ElevenLabs 一镜到底合成
        </button>
        <button
          onClick={() => setMode('import')}
          className={`flex items-center justify-center gap-2 py-2.5 text-sm font-semibold transition ${
            mode === 'import'
              ? 'bg-[var(--surface)] text-[var(--ok)] ring-1 ring-[var(--ink)]'
              : 'text-[var(--text-secondary)] hover:text-[var(--text-primary)]'
          }`}
        >
          <FileAudio className="h-4 w-4" />
          导入外部配音音频（跳过 TTS）
        </button>
      </div>

      <FloatingNotice
        toast={msg}
        error={err}
        onClearToast={() => setMsg(null)}
        onClearError={() => setErr(null)}
      />

      {mode === 'api' ? (
        <div className="gz-panel gz-rule-top space-y-5 p-6">
          <div className="grid gap-4 md:grid-cols-3">
            <div>
              <label className="mb-1.5 block text-sm font-medium text-[var(--text-primary)]">
                版本名称
              </label>
              <input
                value={buildName}
                onChange={(e) => setBuildName(e.target.value)}
                disabled={isReadOnly}
                className="gz-input font-mono-tc w-full px-3 py-2 text-sm"
              />
            </div>

            <div>
              <label className="mb-1.5 block text-sm font-medium text-[var(--text-primary)]">
                合成模型
              </label>
              <select
                value={modelId}
                onChange={(e) => setModelId(e.target.value)}
                disabled={isReadOnly}
                className="gz-input w-full px-3 py-2 text-sm"
              >
                <option value="eleven_v4">eleven_v4（一镜到底 · 推荐）</option>
                <option value="eleven_multilingual_v2">eleven_multilingual_v2（逐句拼接）</option>
              </select>
            </div>

            <div>
              <label className="mb-1.5 block text-sm font-medium text-[var(--text-primary)]">
                音色编号（Voice ID）
              </label>
              <div className="flex gap-2">
                <input
                  value={voiceId}
                  onChange={(e) => setVoiceId(e.target.value)}
                  disabled={isReadOnly}
                  placeholder="留空使用默认音色"
                  className="gz-input font-mono-tc flex-1 px-3 py-2 text-sm"
                />
                <button
                  onClick={handleFetchVoices}
                  disabled={loadingVoices}
                  className="gz-btn gz-btn-secondary h-10 shrink-0 px-3 text-xs"
                  title="拉取账号可用音色"
                >
                  <RefreshCw className={`h-3.5 w-3.5 ${loadingVoices ? 'animate-spin' : ''}`} />
                  选音色
                </button>
              </div>
            </div>
          </div>

          {voices.length > 0 && (
            <div className="grid max-h-52 gap-2 overflow-y-auto border border-[var(--line)] bg-[var(--paper-2)] p-3 sm:grid-cols-2">
              {voices.map((v) => (
                <div
                  key={v.voice_id}
                  className={`flex items-center justify-between border px-3 py-2 text-sm transition ${
                    voiceId === v.voice_id
                      ? 'border-[var(--accent)] bg-[var(--accent-soft)] text-[var(--accent-ink)]'
                      : 'border-[var(--line)] bg-[var(--surface)] text-[var(--text-primary)]'
                  }`}
                >
                  <button
                    type="button"
                    onClick={() => setVoiceId(v.voice_id)}
                    className="flex-1 text-left"
                  >
                    <div className="font-medium">{v.name}</div>
                    <div className="font-mono-tc text-xs text-[var(--text-helper)]">
                      {v.accent || 'en'} · {v.descriptive || v.use_case || v.voice_id.slice(0, 8)}
                    </div>
                  </button>
                  {v.preview_url && (
                    <button
                      type="button"
                      onClick={() => playVoiceSample(v.preview_url!)}
                      className="gz-btn gz-btn-secondary h-7 w-7 p-0"
                      title="试听音色"
                    >
                      <Volume2 className="h-3.5 w-3.5" />
                    </button>
                  )}
                </div>
              ))}
            </div>
          )}

          <div className="grid gap-4 sm:grid-cols-3">
            <div>
              <label className="mb-1.5 block text-sm font-medium text-[var(--text-primary)]">
                整场稳定度覆盖（留空取台本中位数）
              </label>
              <input
                value={stability}
                onChange={(e) => setStability(e.target.value)}
                disabled={isReadOnly}
                placeholder="例如 0.42"
                className="gz-input font-mono-tc w-full px-3 py-2 text-sm"
              />
            </div>
            <div>
              <label className="mb-1.5 block text-sm font-medium text-[var(--text-primary)]">
                随机种子 Seed（选填）
              </label>
              <input
                value={seed}
                onChange={(e) => setSeed(e.target.value)}
                disabled={isReadOnly}
                placeholder="留空则随机生成"
                className="gz-input font-mono-tc w-full px-3 py-2 text-sm"
              />
            </div>
            <div>
              <label className="mb-1.5 block text-sm font-medium text-[var(--text-primary)]">
                基准语速倍率
              </label>
              <input
                value={baseTempo}
                onChange={(e) => setBaseTempo(e.target.value)}
                disabled={isReadOnly}
                className="gz-input font-mono-tc w-full px-3 py-2 text-sm"
              />
            </div>
          </div>

          <div className="flex flex-wrap items-center justify-between gap-4 border-t border-[var(--line-subtle)] pt-4">
            <div className="flex flex-wrap items-center gap-5 text-sm text-[var(--text-body)]">
              <label className="inline-flex cursor-pointer items-center gap-2">
                <input
                  type="checkbox"
                  checked={exportMp4}
                  onChange={(e) => setExportMp4(e.target.checked)}
                  style={{ accentColor: 'var(--accent)' }}
                />
                封装初剪 MP4 视频
              </label>
              <label className="inline-flex cursor-pointer items-center gap-2">
                <input
                  type="checkbox"
                  checked={autoAgentEdit}
                  onChange={(e) => setAutoAgentEdit(e.target.checked)}
                  style={{ accentColor: 'var(--accent)' }}
                />
                合成后自动执行 AI 剪辑精修（默认关闭）
              </label>
              <label className="inline-flex cursor-pointer items-center gap-2">
                <input
                  type="checkbox"
                  checked={force}
                  onChange={(e) => setForce(e.target.checked)}
                  style={{ accentColor: 'var(--accent)' }}
                />
                忽略缓存重新合成
              </label>
            </div>

            <button
              onClick={handleRunTts}
              disabled={isReadOnly}
              className="gz-btn gz-btn-primary h-10 px-5 text-sm"
            >
              <Mic className="h-4 w-4" />
              开始配音合成
            </button>
          </div>
        </div>
      ) : (
        <div className="gz-panel gz-rule-top space-y-5 p-6">
          <div className="grid gap-4 md:grid-cols-2">
            <div>
              <label className="mb-1.5 block text-sm font-medium text-[var(--text-primary)]">
                外部配音音频路径（MP3 / WAV）
              </label>
              <div className="flex gap-2">
                <input
                  value={dubAudioPath}
                  onChange={(e) => setDubAudioPath(e.target.value)}
                  disabled={isReadOnly}
                  placeholder="填写音频绝对路径或点击右侧上传"
                  className="gz-input font-mono-tc flex-1 px-3 py-2 text-sm"
                />
                <label
                  className={`gz-btn gz-btn-secondary h-10 px-3.5 text-sm ${
                    isReadOnly ? 'pointer-events-none opacity-40' : ''
                  }`}
                >
                  <Upload className="h-4 w-4" />
                  上传
                  <input
                    type="file"
                    accept="audio/*,.mp3,.wav"
                    className="hidden"
                    onChange={(e) => handleUploadDub(e.target.files?.[0], setDubAudioPath)}
                  />
                </label>
              </div>
            </div>

            <div>
              <label className="mb-1.5 block text-sm font-medium text-[var(--text-primary)]">
                生成版本名称
              </label>
              <input
                value={dubBuildName}
                onChange={(e) => setDubBuildName(e.target.value)}
                disabled={isReadOnly}
                className="gz-input font-mono-tc w-full px-3 py-2 text-sm"
              />
            </div>
          </div>

          <div>
            <label className="mb-1.5 block text-sm font-medium text-[var(--text-primary)]">
              字符对齐文件（选填；提供时自动逐句切片对轨，留空则整段入轨）
            </label>
            <input
              value={dubAlignJson}
              onChange={(e) => setDubAlignJson(e.target.value)}
              disabled={isReadOnly}
              placeholder="例如 raw_dialogue_response.json"
              className="gz-input font-mono-tc w-full px-3 py-2 text-sm"
            />
          </div>

          <div className="flex justify-end border-t border-[var(--line-subtle)] pt-4">
            <button
              onClick={handleImportDub}
              disabled={isReadOnly}
              className="gz-btn gz-btn-ok h-10 px-5 text-sm"
            >
              <FileAudio className="h-4 w-4" />
              导入配音并生成初剪
            </button>
          </div>
        </div>
      )}

      {/* 初剪完成后分流：跳过剪辑直接导出 OR 进入精剪轨道 */}
      {selectedBuild && (
        <div className="gz-panel border-l-4 border-l-[var(--accent)] p-5">
          <div className="flex flex-wrap items-center justify-between gap-4">
            <div>
              <div className="text-sm font-semibold text-[var(--text-primary)]">
                当前配音版本：<span className="font-mono-tc text-[var(--accent-ink)]">{selectedBuild.name}</span>
                <span className="ml-2 font-mono-tc text-xs font-normal text-[var(--text-secondary)]">
                  {selectedBuild.turn_count ?? '?'} 句 · {selectedBuild.model_id || selectedBuild.mode || 'edl'}
                </span>
              </div>
              <div className="font-mono-tc mt-1.5 flex flex-wrap gap-4 text-xs text-[var(--text-secondary)]">
                <span>原速命中：{selectedBuild.counts?.raw_1x ?? 0}</span>
                <span>微移对齐：{selectedBuild.counts?.nudged_1x ?? 0}</span>
                <span>全局音量增益：{selectedBuild.global_gain_db ?? 0} dB</span>
              </div>
            </div>

            <div className="flex flex-wrap items-center gap-2.5">
              <button onClick={onGoDirectExport} className="gz-btn gz-btn-ok h-10 px-4 text-sm">
                <Download className="h-4 w-4" />
                跳过 AI 精剪，直接导出配音
              </button>
              <button onClick={onGoTimeline} className="gz-btn gz-btn-primary h-10 px-4 text-sm">
                <Scissors className="h-4 w-4" />
                进入轨道精剪
                <ArrowRight className="h-4 w-4" />
              </button>
            </div>
          </div>
        </div>
      )}
    </div>
  )
}
