import { mediaStreamUrl } from '../api/client'
import type { EdlDocument, EdlVideoClipView } from '../types/models'

export interface LiveSubtitleCue {
  start: number
  end: number
  text: string
}

export interface PreloadProgress {
  loaded: number
  total: number
  ready: boolean
}

export interface VideoTimelineMapping {
  activeClip: EdlVideoClipView | null
  sourceTime: number | null
  speed: number
  inGap: boolean
}

export interface WaveformData {
  peaks: Float32Array
  duration: number
  samplesPerSec: number
}

export interface SourceSegmentItem {
  seg_id: string
  orig_start: number
  orig_end: number
  zh: string
}

export interface ProjectedRefSegment {
  key: string
  seg_id: string
  vclip_id: string
  zh: string
  timeline_start: number
  timeline_end: number
  speed: number
  clipped_left: boolean
  clipped_right: boolean
}

export type LiveTrackMode = 'mix' | 'voice' | 'zh'

const VOICE_FADE_SEC = 0.012
const SFX_FADE_SEC = 0.01
const BGM_TAIL_FADE_SEC = 0.3
const DUCK_GAIN = 0.34 // 约 -9.4 dB，贴近后端 sidechaincompress 听感
const DUCK_ATTACK_SEC = 0.02
const DUCK_RELEASE_SEC = 0.25
const SCHEDULE_LOOKAHEAD_SEC = 0.015
const WAVEFORM_BUCKETS_PER_SEC = 80
const MAX_IDLE_BUFFERS = 16
const MAX_BUFFER_CACHE_BYTES = 256 * 1024 * 1024 // 256 MiB 解码音频缓存上限

/** 从当前 EDL 内存对象即时生成字幕列表（0ms 响应，无需请求后端 SRT）。 */
export function buildLiveSubtitleCues(edl: EdlDocument | null | undefined): LiveSubtitleCue[] {
  if (!edl?.clips_view?.length) return []
  const cues: LiveSubtitleCue[] = []
  const ordered = [...edl.clips_view].sort((a, b) => a.placed_start - b.placed_start)

  for (const clip of ordered) {
    const words = clip.words_screen || []
    if (words.length === 0) {
      const clean = (clip.en || '').replace(/\[[^\]]*\]/g, '').trim()
      if (clean) {
        cues.push({
          start: clip.placed_start,
          end: clip.placed_end_sec,
          text: clean,
        })
      }
      continue
    }

    let chunk: typeof words = []
    let charLen = 0
    for (const w of words) {
      const txt = String(w.word || '')
      const projected = charLen + (chunk.length ? 1 : 0) + txt.length
      if (chunk.length > 0 && (chunk.length >= 8 || projected > 44)) {
        cues.push({
          start: chunk[0].screen_start,
          end: chunk[chunk.length - 1].screen_end,
          text: chunk.map((x) => x.word).join(' '),
        })
        chunk = []
        charLen = 0
      }
      chunk.push(w)
      charLen += (chunk.length > 1 ? 1 : 0) + txt.length
    }
    if (chunk.length > 0) {
      cues.push({
        start: chunk[0].screen_start,
        end: chunk[chunk.length - 1].screen_end,
        text: chunk.map((x) => x.word).join(' '),
      })
    }
  }
  return cues
}

/** 把编辑后的时间轴秒数映射为原始无声视频的源时间与播放倍速（若在删除/移动留出的空隙内则标记 inGap）。 */
export function mapTimelineToVideo(
  timelineSec: number,
  videoClips: EdlVideoClipView[] | undefined,
): VideoTimelineMapping {
  if (!videoClips || videoClips.length === 0) {
    return { activeClip: null, sourceTime: timelineSec, speed: 1.0, inGap: false }
  }
  const t = Math.max(0, timelineSec)
  for (const vc of videoClips) {
    if (t >= vc.placed_start - 0.002 && t < vc.placed_end_sec + 0.002) {
      const speed = Math.max(0.25, Math.min(4.0, vc.speed || 1.0))
      const rel = Math.max(0, t - vc.placed_start)
      const srcT = Math.min(
        vc.source_out_sec,
        Math.max(vc.source_in_sec, vc.source_in_sec + rel * speed),
      )
      return {
        activeClip: vc,
        sourceTime: srcT,
        speed,
        inGap: false,
      }
    }
  }
  return { activeClip: null, sourceTime: null, speed: 1.0, inGap: true }
}

/**
 * 将原始中文参考句段实时投影到当前视频轨（video_clips）的时间轴上：
 * 视频截断、移动、换位、删除、加速时，中文原声参考块严丝合缝跟随视频画面同步变化。
 */
export function projectSourceSegmentsToVideoTimeline(
  segments: SourceSegmentItem[],
  videoClips: EdlVideoClipView[],
): ProjectedRefSegment[] {
  if (!segments.length) return []
  if (!videoClips.length) {
    return segments.map((s) => ({
      key: `orig-${s.seg_id}`,
      seg_id: s.seg_id,
      vclip_id: 'v1',
      zh: s.zh,
      timeline_start: s.orig_start,
      timeline_end: s.orig_end,
      speed: 1.0,
      clipped_left: false,
      clipped_right: false,
    }))
  }

  const out: ProjectedRefSegment[] = []
  for (const vc of videoClips) {
    const speed = Math.max(0.25, Math.min(4.0, vc.speed || 1.0))
    for (const seg of segments) {
      const ovStart = Math.max(seg.orig_start, vc.source_in_sec)
      const ovEnd = Math.min(seg.orig_end, vc.source_out_sec)
      if (ovEnd - ovStart < 0.02) continue
      const tStart = vc.placed_start + (ovStart - vc.source_in_sec) / speed
      const tEnd = vc.placed_start + (ovEnd - vc.source_in_sec) / speed
      out.push({
        key: `proj-${vc.vclip_id}-${seg.seg_id}-${ovStart.toFixed(2)}`,
        seg_id: seg.seg_id,
        vclip_id: vc.vclip_id,
        zh: seg.zh,
        timeline_start: tStart,
        timeline_end: tEnd,
        speed,
        clipped_left: ovStart > seg.orig_start + 0.02,
        clipped_right: ovEnd < seg.orig_end - 0.02,
      })
    }
  }
  return out
}

/** 从已解码的 AudioBuffer 提取归一化 RMS 波形包络（用于时间轴卡片可视化，零额外网络请求）。 */
function computeRmsWaveform(buf: AudioBuffer, bucketsPerSec = WAVEFORM_BUCKETS_PER_SEC): WaveformData {
  const ch0 = buf.getChannelData(0)
  const sr = buf.sampleRate
  const duration = buf.duration
  const bucketCount = Math.max(8, Math.ceil(duration * bucketsPerSec))
  const peaks = new Float32Array(bucketCount)
  const step = ch0.length / bucketCount

  let maxVal = 1e-4
  for (let i = 0; i < bucketCount; i++) {
    const s0 = Math.floor(i * step)
    const s1 = Math.min(ch0.length, Math.max(s0 + 1, Math.floor((i + 1) * step)))
    let sumSq = 0
    for (let j = s0; j < s1; j++) {
      const v = ch0[j]
      sumSq += v * v
    }
    const rms = Math.sqrt(sumSq / (s1 - s0))
    peaks[i] = rms
    if (rms > maxVal) maxVal = rms
  }

  for (let i = 0; i < bucketCount; i++) {
    // 软幂次曲线让轻声气口和主体语音都有清晰层次
    const norm = Math.min(1, peaks[i] / maxVal)
    peaks[i] = norm < 0.008 ? 0 : Math.pow(norm, 0.72)
  }

  return {
    peaks,
    duration,
    samplesPerSec: bucketCount / Math.max(0.01, duration),
  }
}

/** 合并相邻间隔小于 mergeTol 的人声区间，用于平滑的实时侧链闪避包络。 */
function mergeVoiceIntervals(edl: EdlDocument, mergeTol = 0.16): Array<[number, number]> {
  const raw = (edl.clips_view || [])
    .filter((c) => c.placed_end_sec > c.placed_start + 0.01)
    .map((c): [number, number] => [Math.max(0, c.placed_start), c.placed_end_sec])
    .sort((a, b) => a[0] - b[0])
  if (raw.length === 0) return []
  const merged: Array<[number, number]> = [raw[0]]
  for (let i = 1; i < raw.length; i++) {
    const prev = merged[merged.length - 1]
    const cur = raw[i]
    if (cur[0] <= prev[1] + mergeTol) {
      prev[1] = Math.max(prev[1], cur[1])
    } else {
      merged.push([cur[0], cur[1]])
    }
  }
  return merged
}

/**
 * 浏览器端实时多轨 Web Audio 混音引擎（类似剪映/CapCut 实时预览）：
 * - 一次性预解码每个配音切片 WAV、游戏音效（音轨 2）、独立背景音乐（音轨 3）与中文原声到内存缓存；
 * - 音轨 2 绑定视频轨随视频截断/移动/删除/加速，音轨 3 固定左端 0.00s 原速连续播放；
 * - 同步导出各切片 RMS 波形供时间轴直接渲染。
 */
export class LiveEdlEngine {
  private ctx: AudioContext | null = null
  private masterGain: GainNode | null = null
  private limiter: DynamicsCompressorNode | null = null
  private voiceBus: GainNode | null = null
  private sfxDuckBus: GainNode | null = null

  private buffers = new Map<string, AudioBuffer>()
  private bufferLastUsed = new Map<string, number>()
  private waveforms = new Map<string, WaveformData>()
  private inflight = new Map<string, Promise<AudioBuffer | null>>()
  private activeNodes: Array<{ src: AudioBufferSourceNode; gain: GainNode }> = []
  private accessTick = 0
  private abortCtrl: AbortController | null = null
  private epoch = 0
  private disposed = false
  private emittedWaveforms = false

  private projectId: string | null = null
  private sfxUrl: string | null = null
  private bgmUrl: string | null = null
  private zhUrl: string | null = null
  private edl: EdlDocument | null = null
  private liveMode: LiveTrackMode = 'mix'
  private muted = false

  private playing = false
  private anchorCtxTime = 0
  private anchorTimelineSec = 0
  private pausedTimeSec = 0

  private onProgress?: (p: PreloadProgress) => void
  private onWaveforms?: (map: Map<string, WaveformData>) => void

  constructor(
    onProgress?: (p: PreloadProgress) => void,
    onWaveforms?: (map: Map<string, WaveformData>) => void,
  ) {
    this.onProgress = onProgress
    this.onWaveforms = onWaveforms
  }

  private ensureContext(): AudioContext {
    if (!this.ctx) {
      const Ctx =
        window.AudioContext ||
        (window as unknown as { webkitAudioContext: typeof AudioContext }).webkitAudioContext
      const ctx = new Ctx()
      const masterGain = ctx.createGain()
      masterGain.gain.value = this.muted ? 0 : 1

      const limiter = ctx.createDynamicsCompressor()
      limiter.threshold.value = -2.0
      limiter.knee.value = 3.0
      limiter.ratio.value = 12.0
      limiter.attack.value = 0.003
      limiter.release.value = 0.1

      const voiceBus = ctx.createGain()
      voiceBus.gain.value = 1.0

      const sfxDuckBus = ctx.createGain()
      sfxDuckBus.gain.value = 1.0

      voiceBus.connect(limiter)
      sfxDuckBus.connect(limiter)
      limiter.connect(masterGain)
      masterGain.connect(ctx.destination)

      this.ctx = ctx
      this.masterGain = masterGain
      this.limiter = limiter
      this.voiceBus = voiceBus
      this.sfxDuckBus = sfxDuckBus
    }
    return this.ctx
  }

  private static estimateBufferBytes(buf: AudioBuffer): number {
    return buf.length * buf.numberOfChannels * 4
  }

  private touchBuffer(url: string): void {
    this.accessTick += 1
    this.bufferLastUsed.set(url, this.accessTick)
  }

  /** 自动淘汰不再被当前轨道/模式引用的冗余 AudioBuffer（防止反复重抽、切 build 或切中文原声后浏览器内存溢出）。 */
  private pruneUnusedBuffers(): void {
    const required = new Set(this.collectRequiredUrls().map((u) => u.url))
    for (const url of required) {
      if (this.buffers.has(url)) this.touchBuffer(url)
    }

    let totalBytes = 0
    const idle: Array<{ url: string; tick: number; bytes: number }> = []
    for (const [url, buf] of this.buffers.entries()) {
      const bytes = LiveEdlEngine.estimateBufferBytes(buf)
      totalBytes += bytes
      if (!required.has(url)) {
        idle.push({ url, tick: this.bufferLastUsed.get(url) ?? 0, bytes })
      }
    }
    if (idle.length === 0) return

    // 优先淘汰最久未使用的非必需缓存：超过空闲条数上限、或总内存超出 256MB 时立刻释放
    idle.sort((a, b) => a.tick - b.tick)
    let idleRemaining = idle.length
    let prunedAnyWaveform = false
    for (const item of idle) {
      const isLargeUnusedTrack = item.bytes >= 8 * 1024 * 1024
      if (
        isLargeUnusedTrack ||
        idleRemaining > MAX_IDLE_BUFFERS ||
        totalBytes > MAX_BUFFER_CACHE_BYTES
      ) {
        this.buffers.delete(item.url)
        this.bufferLastUsed.delete(item.url)
        if (this.waveforms.delete(item.url)) {
          prunedAnyWaveform = true
        }
        totalBytes -= item.bytes
        idleRemaining -= 1
      }
    }
    if (prunedAnyWaveform) {
      this.onWaveforms?.(new Map(this.waveforms))
    }
  }

  private async loadBuffer(url: string, extractWaveform: boolean): Promise<AudioBuffer | null> {
    if (this.disposed) return null
    const existing = this.buffers.get(url)
    if (existing) {
      this.touchBuffer(url)
      return existing
    }
    const pending = this.inflight.get(url)
    if (pending) return pending

    const myEpoch = this.epoch
    if (!this.abortCtrl) {
      this.abortCtrl = new AbortController()
    }
    const signal = this.abortCtrl.signal
    const ctx = this.ensureContext()
    const promise = (async () => {
      try {
        const resp = await fetch(url, { signal })
        if (!resp.ok || this.disposed || myEpoch !== this.epoch) return null
        const ab = await resp.arrayBuffer()
        if (this.disposed || myEpoch !== this.epoch) return null
        // 直接把 ArrayBuffer 移交给 decodeAudioData，避免 ab.slice(0) 导致峰值内存翻倍
        const decoded = await ctx.decodeAudioData(ab)
        if (this.disposed || myEpoch !== this.epoch) return null
        this.buffers.set(url, decoded)
        this.touchBuffer(url)
        if (extractWaveform) {
          this.waveforms.set(url, computeRmsWaveform(decoded))
        }
        return decoded
      } catch {
        return null
      } finally {
        if (myEpoch === this.epoch) {
          this.inflight.delete(url)
        }
      }
    })()

    this.inflight.set(url, promise)
    return promise
  }

  public setMuted(muted: boolean): void {
    this.muted = muted
    if (this.masterGain && this.ctx) {
      this.masterGain.gain.setTargetAtTime(muted ? 0 : 1, this.ctx.currentTime, 0.008)
    }
  }

  public setLiveMode(mode: LiveTrackMode): void {
    if (this.liveMode === mode) return
    this.liveMode = mode
    if (mode === 'zh' && this.zhUrl && !this.buffers.has(this.zhUrl)) {
      void this.preloadMissing()
    } else {
      this.pruneUnusedBuffers()
    }
    if (this.playing) {
      const nowT = this.getCurrentTime()
      this.rescheduleAt(nowT)
    }
  }

  public isPlaying(): boolean {
    return this.playing
  }

  public getCurrentTime(): number {
    if (!this.playing || !this.ctx) {
      return this.pausedTimeSec
    }
    const elapsed = this.ctx.currentTime - this.anchorCtxTime
    return Math.max(0, this.anchorTimelineSec + elapsed)
  }

  public getDuration(): number {
    if (!this.edl) return 0
    return Math.max(0.5, this.edl.timeline_duration || this.edl.audio_duration || 0)
  }

  public getProgress(): PreloadProgress {
    const urls = this.collectRequiredUrls()
    const loaded = urls.filter((u) => this.buffers.has(u.url)).length
    return {
      loaded,
      total: urls.length,
      ready: urls.length > 0 && loaded >= urls.length,
    }
  }

  private collectRequiredUrls(): Array<{ url: string; waveform: boolean }> {
    if (!this.projectId || !this.edl) {
      return []
    }
    const map = new Map<string, boolean>()
    for (const clip of this.edl.clips_view || []) {
      if (clip.stream_rel_path) {
        map.set(mediaStreamUrl(this.projectId, clip.stream_rel_path), true)
      }
    }
    if (this.sfxUrl) map.set(this.sfxUrl, false)
    if (this.bgmUrl) map.set(this.bgmUrl, false)
    if (this.liveMode === 'zh' && this.zhUrl) map.set(this.zhUrl, false)
    return Array.from(map.entries()).map(([url, waveform]) => ({ url, waveform }))
  }

  /** 更新当前 EDL（拖拽、截断、变速、删除、重排后调用）：立即 0ms 生效，播放中无缝热更新零跳音。 */
  public syncConfig(
    projectId: string,
    edl: EdlDocument | null,
    sfxUrl: string | null,
    bgmUrl: string | null = null,
    zhUrl: string | null = null,
  ): void {
    if (this.disposed) return
    const projectChanged = this.projectId !== projectId
    if (projectChanged) {
      this.epoch += 1
      this.abortCtrl?.abort()
      this.abortCtrl = new AbortController()
      this.stopSources(true)
      this.buffers.clear()
      this.bufferLastUsed.clear()
      this.waveforms.clear()
      this.inflight.clear()
      this.emittedWaveforms = false
    }
    this.projectId = projectId
    this.edl = edl
    this.sfxUrl = sfxUrl
    this.bgmUrl = bgmUrl
    this.zhUrl = zhUrl

    if (edl) {
      this.pruneUnusedBuffers()
      void this.preloadMissing()
    }

    if (this.playing && this.edl) {
      const nowT = this.getCurrentTime()
      this.rescheduleAt(nowT)
    }
  }

  private async preloadMissing(): Promise<void> {
    if (this.disposed) return
    const myEpoch = this.epoch
    const items = this.collectRequiredUrls()
    const total = items.length
    if (total === 0) {
      this.onProgress?.({ loaded: 0, total: 0, ready: true })
      return
    }
    const missing = items.filter((it) => !this.buffers.has(it.url))
    let loaded = total - missing.length
    this.onProgress?.({ loaded, total, ready: loaded >= total })
    if (missing.length === 0) {
      if (!this.emittedWaveforms && this.waveforms.size > 0) {
        this.emittedWaveforms = true
        this.onWaveforms?.(new Map(this.waveforms))
      }
      return
    }

    let anyNewLoaded = false
    let anyNewWaveform = false
    const concurrency = 6
    let cursor = 0
    const worker = async () => {
      while (cursor < missing.length && !this.disposed && myEpoch === this.epoch) {
        const it = missing[cursor++]
        const buf = await this.loadBuffer(it.url, it.waveform)
        if (buf && !this.disposed && myEpoch === this.epoch) {
          loaded += 1
          anyNewLoaded = true
          if (it.waveform) anyNewWaveform = true
          this.onProgress?.({ loaded, total, ready: loaded >= total })
        }
      }
    }
    await Promise.all(Array.from({ length: Math.min(concurrency, missing.length) }, () => worker()))
    if (this.disposed || myEpoch !== this.epoch) return
    this.pruneUnusedBuffers()
    this.onProgress?.(this.getProgress())
    if (anyNewWaveform) {
      this.emittedWaveforms = true
      this.onWaveforms?.(new Map(this.waveforms))
    }

    if (anyNewLoaded && this.playing) {
      const nowT = this.getCurrentTime()
      this.rescheduleAt(nowT)
    }
  }

  public async play(startSec?: number): Promise<void> {
    const ctx = this.ensureContext()
    if (ctx.state === 'suspended') {
      await ctx.resume()
    }
    const t = Math.max(0, startSec !== undefined ? startSec : this.pausedTimeSec)
    this.pausedTimeSec = t
    this.playing = true
    this.rescheduleAt(t)
  }

  public pause(): void {
    if (this.playing) {
      this.pausedTimeSec = this.getCurrentTime()
    }
    this.playing = false
    this.stopSources(false)
  }

  public seek(sec: number): void {
    const clamped = Math.max(0, sec)
    this.pausedTimeSec = clamped
    if (this.playing) {
      this.rescheduleAt(clamped)
    }
  }

  private trackNode(src: AudioBufferSourceNode, gain: GainNode): void {
    const entry = { src, gain }
    src.onended = () => {
      src.onended = null
      try {
        src.disconnect()
        gain.disconnect()
      } catch {
        // already disconnected
      }
      const idx = this.activeNodes.indexOf(entry)
      if (idx >= 0) this.activeNodes.splice(idx, 1)
    }
    this.activeNodes.push(entry)
  }

  private stopSources(immediate: boolean): void {
    const ctx = this.ctx
    const now = ctx ? ctx.currentTime : 0
    const oldNodes = this.activeNodes
    this.activeNodes = []

    for (const item of oldNodes) {
      try {
        if (!immediate && ctx) {
          item.gain.gain.cancelScheduledValues(now)
          item.gain.gain.setTargetAtTime(0.0001, now, 0.004)
          item.src.stop(now + 0.025)
        } else {
          item.src.onended = null
          item.src.stop()
          item.src.disconnect()
          item.gain.disconnect()
        }
      } catch {
        try {
          item.src.disconnect()
          item.gain.disconnect()
        } catch {
          // node may already have stopped
        }
      }
    }
  }

  private scheduleVideoMappedBuffer(
    buf: AudioBuffer,
    vclips: EdlVideoClipView[],
    startSec: number,
    anchorCtx: number,
    dest: AudioNode,
    gainValue = 1.0,
    fadeSec = SFX_FADE_SEC,
  ): void {
    const ctx = this.ctx
    if (!ctx) return
    for (const vc of vclips) {
      const speed = Math.max(0.25, Math.min(4.0, vc.speed || 1.0))
      const srcIn = Math.max(0, vc.source_in_sec)
      const srcOut = Math.min(buf.duration, vc.source_out_sec)
      if (srcOut <= srcIn + 0.005) continue

      const placedStart = Math.max(0, vc.placed_start)
      const placedDur = (srcOut - srcIn) / speed
      const placedEnd = placedStart + placedDur
      if (placedEnd <= startSec + 0.002) continue

      let when = anchorCtx
      let offset = srcIn
      let srcDur = srcOut - srcIn
      if (startSec <= placedStart) {
        when = anchorCtx + (placedStart - startSec)
      } else {
        const elapsed = startSec - placedStart
        offset = srcIn + elapsed * speed
        srcDur = srcOut - offset
      }
      if (srcDur <= 0.005 || offset >= buf.duration - 0.002) continue
      const playDur = srcDur / speed

      const src = ctx.createBufferSource()
      src.buffer = buf
      src.playbackRate.value = speed

      const g = ctx.createGain()
      const fadeIn = Math.min(fadeSec, playDur * 0.2)
      const fadeOut = Math.min(fadeSec, playDur * 0.2)
      g.gain.setValueAtTime(0.0001, when)
      g.gain.linearRampToValueAtTime(gainValue, when + fadeIn)
      g.gain.setValueAtTime(gainValue, when + Math.max(fadeIn, playDur - fadeOut))
      g.gain.linearRampToValueAtTime(0.0001, when + playDur)

      src.connect(g)
      g.connect(dest)
      src.start(when, offset, srcDur)
      this.trackNode(src, g)
    }
  }

  private getEffectiveVideoClips(fallbackDur: number): EdlVideoClipView[] {
    if (this.edl?.video_clips_view && this.edl.video_clips_view.length > 0) {
      return this.edl.video_clips_view
    }
    return [
      {
        vclip_id: 'v1',
        source_in_sec: 0,
        source_out_sec: fallbackDur,
        source_dur_sec: fallbackDur,
        placed_start: 0,
        placed_dur_sec: fallbackDur,
        placed_end_sec: fallbackDur,
        speed: 1.0,
        gap_prev_sec: 0,
        gap_next_sec: null,
      },
    ]
  }

  private rescheduleAt(startSec: number): void {
    const ctx = this.ensureContext()
    if (!this.voiceBus || !this.sfxDuckBus || !this.edl || !this.projectId) return

    this.stopSources(false)

    const anchorCtx = ctx.currentTime + SCHEDULE_LOOKAHEAD_SEC
    this.anchorCtxTime = anchorCtx
    this.anchorTimelineSec = startSec

    // 模式：中文原声跟随当前视频轨（方便剪辑后直接对比中文原声节奏）
    if (this.liveMode === 'zh') {
      const zhBuf = this.zhUrl ? this.buffers.get(this.zhUrl) : null
      if (zhBuf) {
        const vclips = this.getEffectiveVideoClips(zhBuf.duration)
        this.scheduleVideoMappedBuffer(zhBuf, vclips, startSec, anchorCtx, this.voiceBus, 1.0, 0.01)
      }
      return
    }

    const globalGainDb = Number.isFinite(this.edl.global_gain_db)
      ? Number(this.edl.global_gain_db)
      : 0
    const globalScalar = Math.pow(10, globalGainDb / 20)

    // 1. 调度所有英文配音片段
    for (const clip of this.edl.clips_view || []) {
      if (!clip.stream_rel_path) continue
      const url = mediaStreamUrl(this.projectId, clip.stream_rel_path)
      const buf = this.buffers.get(url)
      if (!buf) continue

      const tempo = Math.max(0.5, Math.min(2.0, clip.tempo || 1.0))
      const srcIn = Math.max(0, clip.source_in_sec)
      const srcOut = Math.min(buf.duration, clip.source_out_sec)
      if (srcOut <= srcIn + 0.005) continue

      const placedStart = Math.max(0, clip.placed_start)
      const placedDur = (srcOut - srcIn) / tempo
      const placedEnd = placedStart + placedDur
      if (placedEnd <= startSec + 0.002) continue

      let when = anchorCtx
      let offset = srcIn
      let srcDur = srcOut - srcIn
      if (startSec <= placedStart) {
        when = anchorCtx + (placedStart - startSec)
      } else {
        const elapsed = startSec - placedStart
        offset = srcIn + elapsed * tempo
        srcDur = srcOut - offset
      }
      if (srcDur <= 0.005 || offset >= buf.duration - 0.002) continue
      const playDur = srcDur / tempo

      const src = ctx.createBufferSource()
      src.buffer = buf
      src.playbackRate.value = tempo

      const g = ctx.createGain()
      const targetGain = Math.pow(10, (clip.gain_db || 0) / 20) * globalScalar
      const fadeIn = Math.min(VOICE_FADE_SEC, playDur * 0.25)
      const fadeOut = Math.min(VOICE_FADE_SEC, playDur * 0.25)

      g.gain.setValueAtTime(0.0001, when)
      g.gain.linearRampToValueAtTime(targetGain, when + fadeIn)
      const holdEnd = when + Math.max(fadeIn, playDur - fadeOut)
      g.gain.setValueAtTime(targetGain, holdEnd)
      g.gain.linearRampToValueAtTime(0.0001, when + playDur)

      src.connect(g)
      g.connect(this.voiceBus)
      src.start(when, offset, srcDur)
      this.trackNode(src, g)
    }

    // 2. 实时混音模式：调度音轨 2（绑定视频轨的游戏音效）+ 音轨 3（固定 0.00s 原速连续的 BGM）+ 实时侧链闪避
    if (this.liveMode === 'mix') {
      const duckParam = this.sfxDuckBus.gain
      duckParam.cancelScheduledValues(0)
      const intervals = mergeVoiceIntervals(this.edl)
      const inVoiceAtStart = intervals.some(([s, e]) => startSec >= s && startSec < e)
      duckParam.setValueAtTime(inVoiceAtStart ? DUCK_GAIN : 1.0, anchorCtx)

      for (const [ivStart, ivEnd] of intervals) {
        if (ivEnd <= startSec) continue
        if (ivStart > startSec) {
          const tAtk = anchorCtx + (ivStart - startSec)
          const tPre = Math.max(anchorCtx, tAtk - DUCK_ATTACK_SEC)
          duckParam.setValueAtTime(1.0, tPre)
          duckParam.linearRampToValueAtTime(DUCK_GAIN, tAtk + 0.004)
        }
        const tRel = Math.max(anchorCtx, anchorCtx + (ivEnd - startSec))
        duckParam.setValueAtTime(DUCK_GAIN, tRel)
        duckParam.linearRampToValueAtTime(1.0, tRel + DUCK_RELEASE_SEC)
      }

      // 2a. 音轨 2 游戏音效：严格跟随 video_clips 截断/移动/删除/加速
      if (this.sfxUrl) {
        const sfxBuf = this.buffers.get(this.sfxUrl)
        if (sfxBuf) {
          const vclips = this.getEffectiveVideoClips(sfxBuf.duration)
          this.scheduleVideoMappedBuffer(
            sfxBuf,
            vclips,
            startSec,
            anchorCtx,
            this.sfxDuckBus,
            1.0,
            SFX_FADE_SEC,
          )
        }
      }

      // 2b. 音轨 3 独立背景音乐 BGM：永远吸附 0.00s 左端、1.0x 原速连续播放，不随视频截断/加速跳动
      if (this.bgmUrl) {
        const bgmBuf = this.buffers.get(this.bgmUrl)
        if (bgmBuf) {
          const timelineDur = Math.min(this.getDuration(), bgmBuf.duration)
          if (timelineDur > startSec + 0.01) {
            const playDur = timelineDur - startSec
            const src = ctx.createBufferSource()
            src.buffer = bgmBuf
            src.playbackRate.value = 1.0

            const g = ctx.createGain()
            const fadeIn = Math.min(0.015, playDur * 0.2)
            const fadeOut = Math.min(BGM_TAIL_FADE_SEC, playDur * 0.3)
            g.gain.setValueAtTime(0.0001, anchorCtx)
            g.gain.linearRampToValueAtTime(1.0, anchorCtx + fadeIn)
            g.gain.setValueAtTime(1.0, anchorCtx + Math.max(fadeIn, playDur - fadeOut))
            g.gain.linearRampToValueAtTime(0.0001, anchorCtx + playDur)

            src.connect(g)
            g.connect(this.sfxDuckBus)
            src.start(anchorCtx, startSec, playDur)
            this.trackNode(src, g)
          }
        }
      }
    }
  }

  public dispose(): void {
    this.disposed = true
    this.epoch += 1
    this.abortCtrl?.abort()
    this.abortCtrl = null
    this.playing = false
    this.stopSources(true)
    this.buffers.clear()
    this.bufferLastUsed.clear()
    this.waveforms.clear()
    this.inflight.clear()
    this.masterGain = null
    this.limiter = null
    this.voiceBus = null
    this.sfxDuckBus = null
    this.onProgress = undefined
    this.onWaveforms = undefined
    if (this.ctx) {
      void this.ctx.close().catch(() => {})
      this.ctx = null
    }
  }
}
