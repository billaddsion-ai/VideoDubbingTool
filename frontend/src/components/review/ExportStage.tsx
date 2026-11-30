import { useState } from 'react'
import { CheckCircle2, Download, FileAudio, FileText, Film, Sparkles } from 'lucide-react'
import { api, mediaDownloadUrl } from '../../api/client'
import type { BuildInfo, JobInfo, ProjectDetail } from '../../types/models'
import { FloatingNotice } from '../layout/FloatingNotice'

interface Props {
  detail: ProjectDetail
  selectedBuild: BuildInfo | null
  onJobStarted: (job: JobInfo) => void
}

interface DownloadItem {
  label: string
  sub: string
  relPath?: string | null
  kind: 'video' | 'audio' | 'doc'
}

export function ExportStage({ detail, selectedBuild, onJobStarted }: Props) {
  const pid = detail.summary.project_id
  const isReadOnly = detail.summary.protected
  const [rendering, setRendering] = useState(false)
  const [err, setErr] = useState<string | null>(null)

  if (!selectedBuild) {
    return (
      <div className="gz-panel p-10 text-center text-sm text-[var(--text-secondary)]">
        尚未生成可导出的配音版本。你可以在「01 导入素材」直接导入配音音频，或在「04 配音合成」生成初剪后直接来此导出。
      </div>
    )
  }

  const f = selectedBuild.files
  const hasEdited = Boolean(
    selectedBuild.has_edited || selectedBuild.has_manual_edl || selectedBuild.has_agent_refined,
  )
  const editedBadge = selectedBuild.has_manual_edl
    ? selectedBuild.has_agent_refined
      ? 'AI + 手工精修'
      : '手工精修'
    : selectedBuild.has_agent_refined
      ? `AI 精修 (${selectedBuild.agent_edit_count} 步)`
      : '尚未剪辑'

  const editedVoice = f.edited_voice_mp3 || f.manual_voice_mp3 || f.agent_voice_mp3
  const editedSrt = f.edited_srt || f.manual_srt || f.agent_srt
  const editedSfx = f.edited_sfx_path || f.manual_sfx_mp3 || f.agent_sfx_mp3
  const editedMp4 = f.edited_mp4 || f.manual_mp4 || f.agent_mp4

  const groups: Array<{
    id: string
    num: string
    title: string
    badge: string
    tone: 'ok' | 'accent' | 'neutral'
    desc: string
    items: DownloadItem[]
    canRenderEdited?: boolean
  }> = [
    {
      id: 'initial',
      num: 'A',
      title: '初剪版（自动流水线基线）',
      badge: '随时直出',
      tone: 'ok',
      desc: '保留核心初剪交付件：原始 TTS 配音、同步字幕、纯游戏音效（不含背景音乐）、成品视频与诊断报告。',
      items: [
        {
          label: '原始 TTS 配音 (MP3)',
          sub: f.initial_voice_mp3 ? '04_timeline_aligned/voice_timeline_calibrated.mp3' : '02_dialogue_raw/raw_dialogue.mp3',
          relPath: f.initial_voice_mp3 || f.raw_dialogue_mp3,
          kind: 'audio',
        },
        {
          label: '原始同步字幕 (SRT)',
          sub: '06_final_mux/final.srt',
          relPath: f.initial_srt,
          kind: 'doc',
        },
        {
          label: '初剪成品视频 (MP4)',
          sub: '06_final_mux/final.mp4',
          relPath: f.initial_mp4,
          kind: 'video',
        },
        {
          label: '初剪成品音效（不含背景音乐）',
          sub: f.initial_sfx_path || '05_sfx_mix/sfx_only.mp3',
          relPath: f.initial_sfx_path,
          kind: 'audio',
        },
        {
          label: '诊断报告 (MD)',
          sub: 'tts_report.md',
          relPath: f.tts_report_md,
          kind: 'doc',
        },
      ],
    },
    {
      id: 'edited',
      num: 'B',
      title: '剪辑版（AI 精修 / 手工精修整合）',
      badge: editedBadge,
      tone: hasEdited ? 'accent' : 'neutral',
      desc: '统一整合 AI 精修与手工轨道精修结果（优先最新手工轨道），导出同步后的配音、字幕、纯游戏音效（不含背景音乐）与成品视频。',
      canRenderEdited: hasEdited && !isReadOnly,
      items: [
        {
          label: '剪辑版配音 (MP3)',
          sub: editedVoice || 'voice_timeline_calibrated.mp3',
          relPath: editedVoice,
          kind: 'audio',
        },
        {
          label: '剪辑版字幕 (SRT)',
          sub: editedSrt || 'final.srt',
          relPath: editedSrt,
          kind: 'doc',
        },
        {
          label: '剪辑版音效（不含背景音乐）',
          sub: editedSfx || 'mix/sfx_only.mp3',
          relPath: editedSfx,
          kind: 'audio',
        },
        {
          label: '剪辑版视频 (MP4)',
          sub: editedMp4 || 'final.mp4',
          relPath: editedMp4,
          kind: 'video',
        },
      ],
    },
  ]

  const handleRenderEdited = async () => {
    setErr(null)
    setRendering(true)
    try {
      const job = await api.renderManual(pid, selectedBuild.name, {
        source_variant: 'manual',
        export_mp4: detail.summary.has_video,
      })
      onJobStarted(job)
    } catch (e: any) {
      setErr(e.message)
    } finally {
      setRendering(false)
    }
  }

  return (
    <div className="space-y-5">
      <FloatingNotice error={err} onClearError={() => setErr(null)} />
      <div className="gz-panel gz-rule-top flex flex-wrap items-center justify-between gap-2 px-4 py-3.5">
        <div className="flex items-center gap-2.5 text-sm text-[var(--text-primary)]">
          <CheckCircle2 className="h-4 w-4 shrink-0 text-[var(--ok)]" />
          <span>
            当前导出版本：
            <strong className="font-mono-tc text-[var(--accent-ink)]">{selectedBuild.name}</strong>
            <span className="ml-2 text-xs text-[var(--text-secondary)]">
              已精简为关键交付产物，纯音效导出自动排除背景音乐
            </span>
          </span>
        </div>
      </div>

      {groups.map((g) => {
        const availableItems = g.items.filter((x) => Boolean(x.relPath))
        const badgeStyle =
          g.tone === 'ok'
            ? {
                borderColor: 'var(--ok-border)',
                backgroundColor: 'var(--ok-soft)',
                color: 'var(--ok)',
              }
            : g.tone === 'accent'
              ? {
                  borderColor: 'var(--accent-border)',
                  backgroundColor: 'var(--accent-soft)',
                  color: 'var(--accent-ink)',
                }
              : {
                  borderColor: 'var(--line)',
                  backgroundColor: 'var(--paper-2)',
                  color: 'var(--text-helper)',
                }

        return (
          <section key={g.id} className="gz-panel space-y-4 p-5">
            <div className="flex flex-wrap items-start justify-between gap-3">
              <div>
                <div className="flex flex-wrap items-center gap-2.5">
                  <span className="font-mono-tc bg-[var(--ink)] px-2 py-0.5 text-xs font-bold text-[var(--paper)]">
                    {g.num}
                  </span>
                  <h3 className="text-base font-semibold text-[var(--text-primary)]">{g.title}</h3>
                  <span className="border px-2 py-0.5 text-xs font-medium" style={badgeStyle}>
                    {g.badge}
                  </span>
                </div>
                <p className="mt-1.5 text-sm text-[var(--text-secondary)]">{g.desc}</p>
              </div>
              {g.canRenderEdited && (
                <button
                  onClick={handleRenderEdited}
                  disabled={rendering}
                  className="gz-btn gz-btn-primary h-9 px-4 text-xs"
                >
                  <Sparkles className="h-3.5 w-3.5" />
                  {rendering ? '提交中...' : '重新渲染剪辑版'}
                </button>
              )}
            </div>

            {availableItems.length === 0 ? (
              <div className="border border-dashed border-[var(--line)] bg-[var(--paper)] px-4 py-5 text-sm text-[var(--text-helper)]">
                {g.id === 'edited'
                  ? hasEdited
                    ? '已有最新剪辑轨道，点击右上角「重新渲染剪辑版」即可生成配音、字幕、音效与成品视频。'
                    : '尚未在「05 轨道精剪」执行 AI 精修或手工精修。'
                  : '该版本尚未生成可下载文件。'}
              </div>
            ) : (
              <div className="grid gap-3 sm:grid-cols-2">
                {availableItems.map((item) => {
                  const Icon =
                    item.kind === 'video' ? Film : item.kind === 'audio' ? FileAudio : FileText
                  return (
                    <a
                      key={item.label}
                      href={mediaDownloadUrl(pid, item.relPath!)}
                      download
                      className="group flex items-center justify-between border border-[var(--line)] bg-[var(--paper)] px-4 py-3 transition hover:border-[var(--accent)] hover:bg-[var(--accent-soft)]"
                    >
                      <div className="flex min-w-0 items-center gap-3">
                        <div className="flex h-9 w-9 shrink-0 items-center justify-center border border-[var(--line)] bg-[var(--surface)] text-[var(--accent-ink)]">
                          <Icon className="h-4 w-4" />
                        </div>
                        <div className="min-w-0">
                          <div className="truncate text-sm font-medium text-[var(--text-primary)] group-hover:text-[var(--accent-ink)]">
                            {item.label}
                          </div>
                          <div className="font-mono-tc truncate text-xs text-[var(--text-helper)]">
                            {item.sub}
                          </div>
                        </div>
                      </div>
                      <Download className="h-4 w-4 shrink-0 text-[var(--text-helper)] group-hover:text-[var(--accent-ink)]" />
                    </a>
                  )
                })}
              </div>
            )}
          </section>
        )
      })}
    </div>
  )
}
