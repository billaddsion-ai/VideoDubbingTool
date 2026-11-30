import { memo, useEffect, useRef } from 'react'
import type { WaveformData } from '../../utils/liveEdlAudio'

interface Props {
  waveform?: WaveformData | null
  sourceIn: number
  sourceOut: number
  widthPx: number
  heightPx?: number
  active?: boolean
}

/** 轻量 Canvas RMS 波形条：直接消费 LiveEdlEngine 内存峰值，精准切片 [sourceIn, sourceOut]。 */
export const ClipWaveform = memo(function ClipWaveform({
  waveform,
  sourceIn,
  sourceOut,
  widthPx,
  heightPx = 22,
  active = false,
}: Props) {
  const canvasRef = useRef<HTMLCanvasElement | null>(null)
  const cssW = Math.max(16, Math.round(widthPx))

  useEffect(() => {
    const canvas = canvasRef.current
    if (!canvas || !waveform || waveform.peaks.length === 0) return

    const dpr = Math.min(2, window.devicePixelRatio || 1)
    const bitmapW = Math.min(4096, Math.round(cssW * dpr))
    const bitmapH = Math.round(heightPx * dpr)
    canvas.width = bitmapW
    canvas.height = bitmapH
    const ctx = canvas.getContext('2d')
    if (!ctx) return

    const scaleX = bitmapW / cssW
    ctx.setTransform(scaleX, 0, 0, dpr, 0, 0)
    ctx.clearRect(0, 0, cssW, heightPx)

    const { peaks, samplesPerSec } = waveform
    const startIdx = Math.max(0, Math.floor(sourceIn * samplesPerSec))
    const endIdx = Math.min(peaks.length, Math.max(startIdx + 1, Math.ceil(sourceOut * samplesPerSec)))
    const span = endIdx - startIdx
    if (span <= 0) return

    const barStep = 3
    const barW = 2
    const drawW = Math.min(cssW, 2400)
    const drawScale = cssW / drawW
    const barCount = Math.max(1, Math.floor(drawW / barStep))
    const midY = heightPx / 2

    const style = getComputedStyle(canvas)
    const accentColor = style.getPropertyValue('--accent').trim() || '#002fa7'
    const mutedColor = style.getPropertyValue('--line-strong').trim() || '#8f8f8c'
    ctx.fillStyle = active ? accentColor : mutedColor
    ctx.globalAlpha = active ? 0.65 : 0.42

    for (let i = 0; i < barCount; i++) {
      const b0 = startIdx + Math.floor((i * span) / barCount)
      const b1 = Math.max(b0 + 1, startIdx + Math.floor(((i + 1) * span) / barCount))
      let peak = 0
      for (let j = b0; j < b1 && j < endIdx; j++) {
        if (peaks[j] > peak) peak = peaks[j]
      }
      const h = Math.max(1.5, peak * (heightPx - 3))
      ctx.fillRect(i * barStep * drawScale, midY - h / 2, barW * drawScale, h)
    }
  }, [waveform, sourceIn, sourceOut, cssW, heightPx, active])

  if (!waveform) return null

  return (
    <canvas
      ref={canvasRef}
      style={{ width: `${cssW}px`, height: `${heightPx}px` }}
      className="pointer-events-none block max-w-full"
    />
  )
})
