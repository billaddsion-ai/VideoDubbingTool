import type {
  AgentChatMessage,
  AgentChatSession,
  ClipTakesResponse,
  DirectorExampleDetail,
  DirectorExamplesIndexResponse,
  EdlResponse,
  HealthInfo,
  JobInfo,
  ProjectDetail,
  ProjectSummary,
  ReviewBundle,
  RerollTakeItem,
  ScriptLine,
  ScriptResponse,
  SegmentEditPayload,
  SegmentEditResponse,
  SegmentsDetailResponse,
  SubmitDirectorExampleResponse,
  VoiceItem,
} from '../types/models'

async function req<T>(url: string, init?: RequestInit): Promise<T> {
  const res = await fetch(url, {
    headers: {
      ...(init?.body instanceof FormData ? {} : { 'Content-Type': 'application/json' }),
      ...(init?.headers ?? {}),
    },
    ...init,
  })
  if (!res.ok) {
    let detail = `HTTP ${res.status}`
    try {
      const data = await res.json()
      if (data?.detail) {
        detail = typeof data.detail === 'string' ? data.detail : JSON.stringify(data.detail)
      }
    } catch {
      const txt = await res.text().catch(() => '')
      if (txt) detail = txt.slice(0, 300)
    }
    throw new Error(detail)
  }
  return (await res.json()) as T
}

export function mediaStreamUrl(projectId: string, relPath: string): string {
  const encoded = relPath
    .split('/')
    .map((part) => encodeURIComponent(part))
    .join('/')
  return `/api/projects/${encodeURIComponent(projectId)}/media/stream/${encoded}`
}

export function mediaDownloadUrl(projectId: string, relPath: string): string {
  const encoded = relPath
    .split('/')
    .map((part) => encodeURIComponent(part))
    .join('/')
  return `/api/projects/${encodeURIComponent(projectId)}/media/download/${encoded}`
}

export const api = {
  health: () => req<HealthInfo>('/api/health'),

  listProjects: () => req<{ projects: ProjectSummary[] }>('/api/projects'),

  createProject: (project_id: string, source_mkv?: string) =>
    req<ProjectSummary>('/api/projects', {
      method: 'POST',
      body: JSON.stringify({ project_id, source_mkv: source_mkv || null }),
    }),

  cloneProject: (sourceId: string, new_project_id: string) =>
    req<{ project_id: string; summary: ProjectSummary }>(
      `/api/projects/${encodeURIComponent(sourceId)}/clone`,
      {
        method: 'POST',
        body: JSON.stringify({ new_project_id }),
      },
    ),

  probePath: (path: string) =>
    req<{ path: string; name: string; probe: Record<string, any> }>('/api/projects/probe-path', {
      method: 'POST',
      body: JSON.stringify({ path }),
    }),

  getProject: (projectId: string) =>
    req<ProjectDetail>(`/api/projects/${encodeURIComponent(projectId)}`),

  uploadFile: async (projectId: string, file: File) => {
    const fd = new FormData()
    fd.append('file', file)
    return req<{ filename: string; path: string; rel_path: string; size: number }>(
      `/api/projects/${encodeURIComponent(projectId)}/media/upload`,
      { method: 'POST', body: fd },
    )
  },

  autoIngest: (
    projectId: string,
    payload: {
      source_mkv?: string | null
      from_stt_json?: string | null
      keyterms?: string[]
      with_video?: boolean
      force?: boolean
    },
  ) =>
    req<JobInfo>(`/api/projects/${encodeURIComponent(projectId)}/pipeline/auto-ingest`, {
      method: 'POST',
      body: JSON.stringify(payload),
    }),

  importAudio: (
    projectId: string,
    payload: {
      audio_path: string
      mode: 'source_zh' | 'final_dub'
      sfx_path?: string | null
      video_path?: string | null
      from_stt_json?: string | null
      keyterms?: string[]
      with_video?: boolean
      build_name?: string
      alignment_json?: string | null
      run_stt_pipeline?: boolean
    },
  ) =>
    req<JobInfo>(`/api/projects/${encodeURIComponent(projectId)}/pipeline/import-audio`, {
      method: 'POST',
      body: JSON.stringify(payload),
    }),

  resegment: (
    projectId: string,
    payload: {
      silence?: number
      soft_silence?: number
      min_duration?: number
      max_duration?: number
      target_duration?: number
      refresh_prep?: boolean
      with_video?: boolean
    },
  ) =>
    req<JobInfo>(`/api/projects/${encodeURIComponent(projectId)}/pipeline/segment`, {
      method: 'POST',
      body: JSON.stringify(payload),
    }),

  getSegments: (projectId: string) =>
    req<SegmentsDetailResponse>(`/api/projects/${encodeURIComponent(projectId)}/segments`),

  editSegment: (projectId: string, payload: SegmentEditPayload) =>
    req<SegmentEditResponse>(`/api/projects/${encodeURIComponent(projectId)}/segments/edit`, {
      method: 'POST',
      body: JSON.stringify(payload),
    }),

  runDirectApi: (
    projectId: string,
    payload: { run_name: string; with_video?: boolean; force?: boolean; adopt_to_script?: boolean },
  ) =>
    req<JobInfo>(`/api/projects/${encodeURIComponent(projectId)}/pipeline/direct-api`, {
      method: 'POST',
      body: JSON.stringify(payload),
    }),

  getScript: (projectId: string, runName?: string) => {
    const q = runName ? `?run_name=${encodeURIComponent(runName)}` : ''
    return req<ScriptResponse>(`/api/projects/${encodeURIComponent(projectId)}/script${q}`)
  },

  saveScript: (projectId: string, lines: ScriptLine[], compile_cue = true) =>
    req<{ saved: boolean; compiled: boolean; cue_count: number; warnings: string[] }>(
      `/api/projects/${encodeURIComponent(projectId)}/script/save`,
      {
        method: 'POST',
        body: JSON.stringify({ lines, compile_cue }),
      },
    ),

  adoptRun: (projectId: string, runName: string) =>
    req<{ adopted: string; cue_count: number }>(
      `/api/projects/${encodeURIComponent(projectId)}/script/adopt-run/${encodeURIComponent(runName)}`,
      { method: 'POST' },
    ),

  listVoices: (allMale = false) =>
    req<{ voices: VoiceItem[] }>(`/api/voices?all_male=${allMale ? 'true' : 'false'}`),

  runTts: (
    projectId: string,
    payload: {
      build_name?: string | null
      run_name?: string | null
      voice_id?: string | null
      model_id?: string | null
      seed?: number | null
      stability?: number | null
      tts_speed?: number
      base_tempo?: number
      export_mp4?: boolean
      force?: boolean
      agent_edit?: boolean
    },
  ) =>
    req<JobInfo>(`/api/projects/${encodeURIComponent(projectId)}/pipeline/tts`, {
      method: 'POST',
      body: JSON.stringify(payload),
    }),

  importDubAudio: (
    projectId: string,
    payload: {
      audio_path: string
      build_name: string
      alignment_json?: string | null
      export_mp4?: boolean
    },
  ) =>
    req<JobInfo>(`/api/projects/${encodeURIComponent(projectId)}/pipeline/import-dub-audio`, {
      method: 'POST',
      body: JSON.stringify(payload),
    }),

  runEditReview: (
    projectId: string,
    payload: { build_name: string; dry_run?: boolean; force?: boolean },
  ) =>
    req<JobInfo>(`/api/projects/${encodeURIComponent(projectId)}/pipeline/edit-review`, {
      method: 'POST',
      body: JSON.stringify(payload),
    }),

  getEdl: (projectId: string, buildName: string, variant = 'manual') =>
    req<EdlResponse>(
      `/api/projects/${encodeURIComponent(projectId)}/builds/${encodeURIComponent(buildName)}/edl?variant=${encodeURIComponent(variant)}`,
    ),

  getReview: (projectId: string, buildName: string) =>
    req<ReviewBundle>(
      `/api/projects/${encodeURIComponent(projectId)}/builds/${encodeURIComponent(buildName)}/review`,
    ),

  applyEdlOp: (projectId: string, buildName: string, payload: Record<string, any>) =>
    req<{ saved_variant: string; op_result: any; edl: EdlResponse['edl'] }>(
      `/api/projects/${encodeURIComponent(projectId)}/builds/${encodeURIComponent(buildName)}/edl/op`,
      { method: 'POST', body: JSON.stringify(payload) },
    ),

  getClipTakes: (projectId: string, buildName: string, clipId: string, variant = 'manual') =>
    req<ClipTakesResponse>(
      `/api/projects/${encodeURIComponent(projectId)}/builds/${encodeURIComponent(buildName)}/clips/${encodeURIComponent(clipId)}/takes?variant=${encodeURIComponent(variant)}`,
    ),

  rerollClip: (
    projectId: string,
    buildName: string,
    clipId: string,
    payload: {
      en: string
      stability?: number | null
      seed?: number | null
      voice_id?: string | null
      model_id?: string | null
      context_mode?: 'sandwich' | 'single'
      source_variant?: string
      auto_apply?: boolean
      sync_script?: boolean
    },
  ) =>
    req<{
      take: RerollTakeItem
      takes: RerollTakeItem[]
      applied: boolean
      script_synced: boolean
      edl: EdlResponse['edl']
    }>(
      `/api/projects/${encodeURIComponent(projectId)}/builds/${encodeURIComponent(buildName)}/clips/${encodeURIComponent(clipId)}/reroll`,
      { method: 'POST', body: JSON.stringify(payload) },
    ),

  applyClipTake: (
    projectId: string,
    buildName: string,
    clipId: string,
    payload: {
      take_id: string
      source_variant?: string
      preserve_anchor_screen?: boolean
      sync_script?: boolean
    },
  ) =>
    req<{
      saved_variant: string
      applied_take: RerollTakeItem
      audio_synced: boolean
      preview_files?: { manual_voice_mp3?: string; manual_mix_mp3?: string; manual_srt?: string }
      script_synced: boolean
      edl: EdlResponse['edl']
    }>(
      `/api/projects/${encodeURIComponent(projectId)}/builds/${encodeURIComponent(buildName)}/clips/${encodeURIComponent(clipId)}/apply-take`,
      { method: 'POST', body: JSON.stringify(payload) },
    ),

  deleteClipTake: (
    projectId: string,
    buildName: string,
    clipId: string,
    takeId: string,
    sourceVariant: 'initial' | 'agent' | 'manual' = 'manual',
  ) =>
    req<{
      deleted_take_id: string
      clip_id: string
      remaining_takes: number
      takes: RerollTakeItem[]
    }>(
      `/api/projects/${encodeURIComponent(projectId)}/builds/${encodeURIComponent(buildName)}/clips/${encodeURIComponent(clipId)}/takes/${encodeURIComponent(takeId)}?source_variant=${encodeURIComponent(sourceVariant)}`,
      { method: 'DELETE' },
    ),

  syncEdlAudio: (projectId: string, buildName: string, source_variant = 'manual') =>
    req<{
      audio_synced: boolean
      preview_files: { manual_voice_mp3?: string; manual_mix_mp3?: string; manual_srt?: string }
    }>(
      `/api/projects/${encodeURIComponent(projectId)}/builds/${encodeURIComponent(buildName)}/edl/sync-audio`,
      { method: 'POST', body: JSON.stringify({ source_variant, export_mp4: false }) },
    ),

  renderManual: (
    projectId: string,
    buildName: string,
    payload: { source_variant: string; export_mp4: boolean },
  ) =>
    req<JobInfo>(
      `/api/projects/${encodeURIComponent(projectId)}/builds/${encodeURIComponent(buildName)}/edl/render`,
      { method: 'POST', body: JSON.stringify(payload) },
    ),

  listJobs: (projectId?: string) =>
    req<{ jobs: JobInfo[] }>(
      projectId ? `/api/jobs?project_id=${encodeURIComponent(projectId)}` : '/api/jobs',
    ),

  getDirectorChat: (projectId: string) =>
    req<AgentChatSession>(`/api/projects/${encodeURIComponent(projectId)}/chat/director`),

  sendDirectorChat: (
    projectId: string,
    payload: { message: string; active_line_id?: string | null; apply_changes?: boolean },
  ) =>
    req<{
      message: AgentChatMessage
      messages: AgentChatMessage[]
      applied_patches: Array<{ id: string; before: Record<string, any>; after: Record<string, any> }>
      lines: ScriptLine[]
      warnings: string[]
      cue_compiled: boolean
    }>(`/api/projects/${encodeURIComponent(projectId)}/chat/director`, {
      method: 'POST',
      body: JSON.stringify(payload),
    }),

  resetDirectorChat: (projectId: string) =>
    req<{ reset: boolean; messages: AgentChatMessage[] }>(
      `/api/projects/${encodeURIComponent(projectId)}/chat/director/reset`,
      { method: 'POST' },
    ),

  getEditorChat: (projectId: string, buildName: string) =>
    req<AgentChatSession>(
      `/api/projects/${encodeURIComponent(projectId)}/builds/${encodeURIComponent(buildName)}/chat/editor`,
    ),

  sendEditorChat: (
    projectId: string,
    buildName: string,
    payload: {
      message: string
      source_variant: string
      active_clip_id?: string | null
      playhead_sec?: number | null
    },
  ) =>
    req<{
      message: AgentChatMessage
      messages: AgentChatMessage[]
      edit_count: number
      saved_manual: boolean
      edl: EdlResponse['edl']
    }>(
      `/api/projects/${encodeURIComponent(projectId)}/builds/${encodeURIComponent(buildName)}/chat/editor`,
      { method: 'POST', body: JSON.stringify(payload) },
    ),

  resetEditorChat: (projectId: string, buildName: string) =>
    req<{ reset: boolean; messages: AgentChatMessage[] }>(
      `/api/projects/${encodeURIComponent(projectId)}/builds/${encodeURIComponent(buildName)}/chat/editor/reset`,
      { method: 'POST' },
    ),

  listDirectorExamples: () => req<DirectorExamplesIndexResponse>('/api/director-examples'),

  getDirectorExample: (exampleId: string) =>
    req<DirectorExampleDetail>(`/api/director-examples/${encodeURIComponent(exampleId)}`),

  submitDirectorExample: (
    projectId: string,
    payload?: {
      title?: string | null
      source_note?: string
      auto_tag?: boolean
      lines?: ScriptLine[] | null
    },
  ) =>
    req<SubmitDirectorExampleResponse>(
      `/api/projects/${encodeURIComponent(projectId)}/script/submit-example`,
      {
        method: 'POST',
        body: JSON.stringify(payload ?? {}),
      },
    ),
}
