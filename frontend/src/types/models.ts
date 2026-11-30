export type StageId =
  | 'ingest'
  | 'segments'
  | 'script'
  | 'tts'
  | 'timeline'
  | 'export'

export interface HealthInfo {
  status: string
  audio_sr: number
  defaults: {
    segment: {
      silence: number
      soft_silence: number
      min_duration: number
      max_duration: number
      target_duration: number
    }
    tts: {
      model_id: string
      stability: number
      output_format: string
      max_dialogue_chars: number
    }
    edl: {
      tempo_min: number
      tempo_max: number
    }
    gemini_director_model: string
    gemini_editor_model: string
  }
  capabilities: {
    gemini_configured: boolean
    multi_turn_agent_chat: string
  }
}

export interface ProjectSummary {
  project_id: string
  protected: boolean
  cloned_from?: string | null
  status: string
  created_at?: string | null
  updated_at?: string | null
  duration: number
  width?: number | null
  height?: number | null
  has_video: boolean
  has_sfx: boolean
  has_bgm?: boolean
  has_media: boolean
  has_segments: boolean
  has_script: boolean
  has_cue_sheet: boolean
  segment_count?: number | null
  build_count: number
  latest_build?: string | null
  has_agent_review: boolean
}

export interface BuildFiles {
  raw_dialogue_mp3?: string | null
  initial_voice_mp3?: string | null
  initial_voice_wav?: string | null
  initial_mix_mp3?: string | null
  initial_mix_wav?: string | null
  initial_sfx_path?: string | null
  initial_srt?: string | null
  initial_mp4?: string | null
  tts_report_md?: string | null
  agent_voice_mp3?: string | null
  agent_mix_mp3?: string | null
  agent_sfx_mp3?: string | null
  agent_srt?: string | null
  agent_mp4?: string | null
  qa_report_md?: string | null
  unnatural_md?: string | null
  manual_voice_mp3?: string | null
  manual_mix_mp3?: string | null
  manual_sfx_mp3?: string | null
  manual_srt?: string | null
  manual_mp4?: string | null
  edited_voice_mp3?: string | null
  edited_srt?: string | null
  edited_sfx_path?: string | null
  edited_mp4?: string | null
}

export interface BuildInfo {
  name: string
  created_at?: string | null
  script?: string | null
  mode?: string | null
  model_id?: string | null
  voice_id?: string | null
  turn_count?: number | null
  counts: Record<string, number>
  global_gain_db?: number | null
  has_initial_edl: boolean
  has_agent_review: boolean
  has_agent_refined: boolean
  has_manual_edl: boolean
  has_edited?: boolean
  edited_source?: 'manual' | 'agent' | null
  agent_edit_count: number
  unnatural_count: number
  files: BuildFiles
}

export interface DirectorRunInfo {
  name: string
  created_at?: string | null
  model?: string | null
  elapsed_sec?: number | null
  output_lines?: number | null
  warning_count: number
  has_output: boolean
  has_report: boolean
  has_history: boolean
}

export interface SegmentToken {
  speech_idx: number
  i: number
  text: string
  start: number
  end: number
  gap_before: number
}

export interface SegmentItem {
  id: number | string
  start: number
  end: number
  duration: number
  speech_start?: number
  speech_end?: number
  speech_duration?: number
  gap_after: number
  speech_gap_after?: number
  zh: string
  manual_edited?: boolean
  audio_events?: Array<{ label?: string; text?: string; start: number; end: number }>
  tokens?: SegmentToken[]
  acoustics?: {
    rms_db?: number
    rel_db?: number
    cps?: number
    hint?: string
    pitch_semitone_span?: number
  }
}

export interface SegmentsDetailResponse {
  audio_duration: number
  config: Record<string, number>
  stats: Record<string, number>
  has_tokens: boolean
  segments: SegmentItem[]
}

export interface SegmentEditPayload {
  op:
    | 'split'
    | 'merge_next'
    | 'shift_first_to_prev'
    | 'shift_last_to_next'
    | 'update'
    | 'delete'
  seg_id: number
  split_speech_idx?: number | null
  split_char_idx?: number | null
  zh?: string | null
  start?: number | null
  end?: number | null
}

export interface SegmentEditResponse {
  ok: boolean
  audit_ok: boolean
  prep_synced: boolean
  segments_report: string
  segments_data: SegmentsDetailResponse
}

export interface ProjectDetail {
  summary: ProjectSummary
  project: Record<string, any>
  media_files: {
    video_only?: string | null
    track1_zh?: string | null
    track2_3_sfx?: string | null
    track2_sfx?: string | null
    track3_bgm?: string | null
    input_audio_mp3?: string | null
    input_video_mp4?: string | null
  }
  segments_doc?: {
    audio_duration: number
    config?: Record<string, number>
    stats?: Record<string, number>
    segments: SegmentItem[]
  } | null
  stt_ledger?: Record<string, any> | null
  segment_ledger?: Record<string, any> | null
  segments_report?: string | null
  director_runs: DirectorRunInfo[]
  cue_sheet?: {
    created_at: string
    script_source: string
    script_label?: string
    audio_duration: number
    cues: Array<Record<string, any>>
  } | null
  builds: BuildInfo[]
}

export interface ScriptLine {
  id: string
  delivery_note: string
  en: string
  stability: number | null
}

export interface LlmInputSegment {
  id: number | string
  start: number
  end: number
  dur: number
  gap_after: number
  max_words: number
  zh: string
  events: string[]
  acoustic_hint: string
}

export interface AgentHistoryTurn {
  turn: number
  role: 'user' | 'assistant'
  summary: string
}

export interface ChatPatchItem {
  id: string
  before: Record<string, any>
  after: Record<string, any>
}

export interface ChatToolAction {
  op: string
  clip_id: string
  params: Record<string, any>
  reason: string
}

export interface AgentChatMessage {
  id: string
  role: 'user' | 'assistant'
  content: string
  timestamp: string
  model?: string
  active_target?: string | null
  active_clip_id?: string | null
  playhead_sec?: number | null
  patches?: ChatPatchItem[]
  cue_compiled?: boolean
  edited_clip_ids?: string[]
  suggest_preview_range?: number[] | null
  actions?: ChatToolAction[]
  usage?: Record<string, any>
}

export interface AgentChatSession {
  created_at?: string | null
  updated_at?: string | null
  messages: AgentChatMessage[]
}

export interface ScriptResponse {
  source: string
  llm_input: {
    project_id: string
    audio_duration: number
    segments: LlmInputSegment[]
  }
  lines: ScriptLine[]
  warnings: string[]
  cue_sheet_compiled: boolean
  cue_sheet_created_at?: string | null
  agent_history: AgentHistoryTurn[]
}

export interface VoiceItem {
  name: string
  voice_id: string
  category?: string
  age?: string
  accent?: string
  use_case?: string
  descriptive?: string
  description?: string
  preview_url?: string
}

export interface EdlWordScreen {
  idx: number
  word: string
  clip_rel_start: number
  clip_rel_end: number
  gap_before_source_sec?: number | null
  screen_start: number
  screen_end: number
}

export interface EdlClipView {
  clip_id: string
  seg_id: string
  wav_path: string
  wav_total_dur: number
  source_in_sec: number
  source_out_sec: number
  speech_offset_sec: number
  orig_start: number
  orig_end: number
  orig_gap_after: number
  placed_start: number
  placed_end_sec: number
  stage1_placed_start?: number
  anchor_word_idx?: number
  tempo: number
  gain_db: number
  status: string
  zh: string
  en: string
  en_rms_db?: number
  en_rel_db?: number
  gap_prev_sec: number | null
  gap_next_sec: number | null
  min_safe_tempo: number
  words_screen: EdlWordScreen[]
  stream_rel_path?: string | null
  take_id?: string | null
}

export interface RerollTakeItem {
  take_id: string
  label: string
  is_original?: boolean
  created_at?: string | null
  en: string
  zh: string
  model_id?: string | null
  voice_id?: string | null
  stability?: number | null
  seed?: number | null
  context_mode?: 'sandwich' | 'single' | string
  wav_path: string
  wav_total_dur: number
  speech_offset_sec: number
  en_rms_db?: number | null
  stream_rel_path?: string | null
}

export interface ClipTakesResponse {
  clip_id: string
  seg_id: string
  is_subclip: boolean
  sibling_clip_ids: string[]
  zh: string
  slot_start: number
  slot_end: number
  slot_dur: number
  orig_start: number
  orig_end: number
  orig_dur: number
  current_en: string
  prev_clip_id?: string | null
  prev_en?: string | null
  next_clip_id?: string | null
  next_en?: string | null
  current_take_id: string
  default_model_id: string
  default_voice_id?: string | null
  default_stability: number
  takes: RerollTakeItem[]
}

export interface EdlVideoClipView {
  vclip_id: string
  source_in_sec: number
  source_out_sec: number
  source_dur_sec: number
  placed_start: number
  placed_dur_sec: number
  placed_end_sec: number
  speed: number
  gap_prev_sec: number
  gap_next_sec: number | null
}

export interface EdlDocument {
  version: number
  created_at?: string
  build_dir: string
  audio_duration: number
  timeline_duration?: number
  global_gain_db?: number
  base_tempo: number
  tempo_bounds: [number, number]
  video_speed_bounds?: [number, number]
  has_video_edits?: boolean
  can_undo?: boolean
  overlaps: Array<Record<string, any>>
  video_overlaps?: Array<Record<string, any>>
  clips: Array<Record<string, any>>
  clips_view: EdlClipView[]
  video_clips?: Array<Record<string, any>>
  video_clips_view?: EdlVideoClipView[]
  edit_history: Array<{
    timestamp: string
    actor?: string
    op: string
    clip_id: string
    params?: Record<string, any>
    reason?: string
  }>
}

export interface EdlResponse {
  requested_variant: string
  resolved_variant: 'initial' | 'agent' | 'manual'
  available_variants: {
    initial: boolean
    agent: boolean
    manual: boolean
  }
  edl: EdlDocument
}

export interface ReviewBundle {
  has_review: boolean
  qa_report?: {
    created_at: string
    dry_run: boolean
    model: string
    elapsed_sec: number
    zoom_count: number
    edit_count: number
    stage1?: Record<string, any>
    stage2?: Record<string, any>
    result?: {
      overall_sync_verdict: string
      sync_summary: string
      audio_polish_summary: string
      problem_segments: Array<{
        seg_id: string
        time_range: string
        issue_type: string
        severity: string
        observation: string
        ledger_root_cause: string
        action_taken_or_suggested: string
      }>
      unnatural_segments: Array<{
        seg_id: string
        time_range: string
        text: string
        category: string
        reason: string
      }>
    }
  } | null
  unnatural?: {
    count: number
    re_tts_seg_ids: string[]
    unnatural_segments: Array<{
      seg_id: string
      time_range: string
      text: string
      category: string
      reason: string
    }>
  } | null
  tts_report_md?: string | null
  slice_ledger?: Record<string, any> | null
  stage1_history: AgentHistoryTurn[]
  stage2_history: AgentHistoryTurn[]
}

export interface JobInfo {
  job_id: string
  kind: string
  project_id: string
  label: string
  status: 'queued' | 'running' | 'succeeded' | 'failed'
  created_at: string
  started_at?: string | null
  finished_at?: string | null
  progress: number
  stage: string
  log_count: number
  logs: string[]
  result?: any
  error?: string | null
}

export interface DirectorExampleIndexEntry {
  example_id: string
  project_id: string
  file: string
  title: string
  game_or_topic: string
  tone_arc: string
  summary: string
  tags: string[]
  has_emotion_tags: boolean
  segment_count: number
  tagging_source?: string
  updated_at?: string | null
}

export interface DirectorExamplesIndexResponse {
  version: number
  updated_at?: string | null
  examples: DirectorExampleIndexEntry[]
}

export interface DirectorExampleSegment {
  id: string
  zh: string
  en: string
  emotion_tags: string[]
  delivery_note?: string
  stability?: number | null
}

export interface DirectorExampleDetail extends DirectorExampleIndexEntry {
  source_note?: string
  created_at?: string | null
  segments: DirectorExampleSegment[]
}

export interface SubmitDirectorExampleResponse {
  action: 'created' | 'updated'
  tagging_source: string
  example: DirectorExampleDetail
  index: DirectorExamplesIndexResponse
}
