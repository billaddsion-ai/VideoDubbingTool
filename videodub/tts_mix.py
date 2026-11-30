from __future__ import annotations

import shutil
import tempfile
from pathlib import Path
from typing import Any

import numpy as np
import soundfile as sf

from .config import AUDIO_SR, DEFAULT_DUCKING
from .media import encode_wav_to_mp3, format_size, probe, resolve_tool, run
from .project import (
    abs_path,
    atomic_write_json,
    atomic_write_text,
    ensure_project,
    now_iso,
)
from .text import strip_bracket_tags
from .tts_edl import (
    EdlError,
    SR,
    VIDEO_SPEED_MIN,
    assemble_edl_timeline,
    build_atempo_filter,
    clip_placed_end,
    clip_screen_time,
    edl_timeline_duration,
    get_video_clips,
    has_custom_video_edits,
    render_edl_audio,
    video_clip_placed_end,
)
from .tts_slice import apply_cosine_fade

MIX_SR = AUDIO_SR


class MixError(RuntimeError):
    pass


def build_sidechain_mix_filter(
    voice_in: str,
    sfx_in: str,
    ducking: dict[str, Any],
    *,
    mix_out: str,
    bg_save_out: str | None = None,
    post_mix_filter: str | None = None,
) -> str:
    """构造全项目唯一的侧链闪避混音滤镜图（正式混音与局部预览同源共用）。"""
    bg_branch = (
        f",asplit=2[{bg_save_out}][bg_mix];" if bg_save_out else "[bg_mix];"
    )
    post = f",{post_mix_filter}" if post_mix_filter else ""
    return (
        f"[{voice_in}]aformat=sample_rates={MIX_SR}:channel_layouts=stereo,"
        "asplit=2[v][sc];"
        f"[{sfx_in}]aformat=sample_rates={MIX_SR}:channel_layouts=stereo[sfx];"
        f"[sfx][sc]sidechaincompress=threshold={ducking['threshold']}:"
        f"ratio={ducking['ratio']}:attack={ducking['attack_ms']}:"
        f"release={ducking['release_ms']}:makeup=1{bg_branch}"
        "[v][bg_mix]amix=inputs=2:duration=first:normalize=0:"
        f"dropout_transition=0,alimiter=limit=0.92:level=disabled{post}[{mix_out}]"
    )


def resolve_ducking_config(
    project: dict[str, Any], override: dict[str, Any] | None = None
) -> dict[str, Any]:
    cfg = dict(DEFAULT_DUCKING)
    cfg.update((project.get("config") or {}).get("ducking") or {})
    if override:
        cfg.update(override)
    return cfg


def mix_voice_with_sfx(
    out_dir: Path,
    voice_wav: Path,
    voice_mp3: Path,
    *,
    sfx_path: Path | None,
    ducking: dict[str, Any],
) -> dict[str, Any]:
    """一次 FFmpeg 滤镜图同时导出闪避背景轨和混音主轨。"""
    out_dir.mkdir(parents=True, exist_ok=True)
    sfx_ducked_wav = out_dir / "sfx_ducked_only.wav"
    mix_wav = out_dir / "mix_voice_and_sfx.wav"
    mix_mp3 = out_dir / "mix_voice_and_sfx.mp3"
    ffmpeg = resolve_tool("ffmpeg")

    if sfx_path and sfx_path.is_file():
        graph = (
            build_sidechain_mix_filter(
                "0:a",
                "1:a",
                ducking,
                mix_out="mix_base",
                bg_save_out="bg_save",
            )
            + ";[mix_base]asplit=2[mix_w][mix_m]"
        )
        run(
            [
                ffmpeg,
                "-y",
                "-hide_banner",
                "-nostdin",
                "-i",
                str(voice_wav),
                "-i",
                str(sfx_path),
                "-filter_complex",
                graph,
                "-map",
                "[bg_save]",
                "-c:a",
                "pcm_s16le",
                str(sfx_ducked_wav),
                "-map",
                "[mix_w]",
                "-c:a",
                "pcm_s16le",
                str(mix_wav),
                "-map",
                "[mix_m]",
                "-c:a",
                "libmp3lame",
                "-b:a",
                "192k",
                str(mix_mp3),
            ],
            timeout=300,
        )
    else:
        shutil.copyfile(voice_wav, mix_wav)
        shutil.copyfile(voice_mp3, mix_mp3)

    ledger = {
        "created_at": now_iso(),
        "has_sfx": bool(sfx_path and sfx_path.is_file()),
        "sfx_source": str(sfx_path) if sfx_path else None,
        "ducking": ducking,
        "sfx_ducked_wav": (
            str(sfx_ducked_wav) if sfx_ducked_wav.is_file() else None
        ),
        "mix_wav": str(mix_wav),
        "mix_mp3": str(mix_mp3),
        "mix_size": format_size(mix_mp3.stat().st_size) if mix_mp3.is_file() else "0 B",
    }
    atomic_write_json(out_dir / "mix_ledger.json", ledger)
    return {
        "has_sfx": ledger["has_sfx"],
        "sfx_ducked_wav": sfx_ducked_wav if sfx_ducked_wav.is_file() else None,
        "mix_wav": mix_wav,
        "mix_mp3": mix_mp3,
        "ledger": ledger,
    }


def format_srt_time(seconds: float) -> str:
    ms_total = max(0, int(round(seconds * 1000)))
    hours, rem = divmod(ms_total, 3600_000)
    minutes, rem = divmod(rem, 60_000)
    secs, ms = divmod(rem, 1000)
    return f"{hours:02d}:{minutes:02d}:{secs:02d},{ms:03d}"


def build_srt_from_edl(edl: dict[str, Any]) -> str:
    """直接用 EDL 的词表生成 SRT，不再回头读 alignment。"""
    entries: list[tuple[float, float, str]] = []
    ordered_clips = sorted(
        edl.get("clips") or [],
        key=lambda c: (float(c["placed_start"]), str(c["clip_id"])),
    )
    for clip in ordered_clips:
        words = clip.get("words") or []
        if not words:
            clean = strip_bracket_tags(clip.get("en", ""))
            if clean:
                entries.append(
                    (
                        float(clip["placed_start"]),
                        clip_placed_end(clip),
                        clean,
                    )
                )
            continue
        chunk: list[dict[str, Any]] = []
        char_len = 0
        for word in words:
            text = str(word["word"])
            projected = char_len + (1 if chunk else 0) + len(text)
            if chunk and (len(chunk) >= 8 or projected > 44):
                entries.append(
                    (
                        round(clip_screen_time(clip, chunk[0]["clip_rel_start"]), 3),
                        round(clip_screen_time(clip, chunk[-1]["clip_rel_end"]), 3),
                        " ".join(str(item["word"]) for item in chunk),
                    )
                )
                chunk = []
                char_len = 0
            chunk.append(word)
            char_len += (1 if len(chunk) > 1 else 0) + len(text)
        if chunk:
            entries.append(
                (
                    round(clip_screen_time(clip, chunk[0]["clip_rel_start"]), 3),
                    round(clip_screen_time(clip, chunk[-1]["clip_rel_end"]), 3),
                    " ".join(str(item["word"]) for item in chunk),
                )
            )

    lines: list[str] = []
    for index, (start, end, content) in enumerate(entries, start=1):
        if index < len(entries) and end > entries[index][0] - 0.02:
            end = max(start + 0.08, entries[index][0] - 0.02)
        lines.extend(
            [
                str(index),
                f"{format_srt_time(start)} --> {format_srt_time(end)}",
                content,
                "",
            ]
        )
    return "\n".join(lines)


def _stretch_stereo_audio(samples: np.ndarray, speed: float, sr: int = SR) -> np.ndarray:
    """用 FFmpeg atempo 对单/双声道游戏音效与 BGM 做无变调变速。"""
    if abs(speed - 1.0) <= 0.005:
        return samples
    ffmpeg = resolve_tool("ffmpeg")
    channels = 1 if samples.ndim == 1 else samples.shape[1]
    with tempfile.TemporaryDirectory() as tmp:
        tmp_dir = Path(tmp)
        src_wav = tmp_dir / "sfx_in.wav"
        dst_wav = tmp_dir / "sfx_out.wav"
        sf.write(str(src_wav), samples, sr, subtype="PCM_16")
        run(
            [
                ffmpeg,
                "-y",
                "-hide_banner",
                "-nostdin",
                "-i",
                str(src_wav),
                "-filter:a",
                build_atempo_filter(speed),
                "-ar",
                str(sr),
                "-ac",
                str(channels),
                "-c:a",
                "pcm_s16le",
                str(dst_wav),
            ],
            timeout=180,
        )
        stretched, _ = sf.read(str(dst_wav), dtype="float32")
        if channels > 1 and stretched.ndim == 1:
            stretched = np.column_stack([stretched, stretched])
        return stretched.astype(np.float32, copy=False)


def _load_stereo_48k(path: Path) -> np.ndarray:
    samples, sr = sf.read(str(path), dtype="float32")
    if sr != SR:
        ffmpeg = resolve_tool("ffmpeg")
        with tempfile.TemporaryDirectory() as tmp:
            resamp = Path(tmp) / "audio_48k.wav"
            run(
                [
                    ffmpeg,
                    "-y",
                    "-hide_banner",
                    "-nostdin",
                    "-i",
                    str(path),
                    "-ar",
                    str(SR),
                    "-ac",
                    "2",
                    "-c:a",
                    "pcm_s16le",
                    str(resamp),
                ],
                timeout=180,
            )
            samples, _ = sf.read(str(resamp), dtype="float32")
    if samples.ndim == 1:
        samples = np.column_stack([samples, samples]).astype(np.float32)
    return samples.astype(np.float32, copy=False)


def render_edl_sfx_wav(
    edl: dict[str, Any],
    sfx_path: Path | None,
    out_wav: Path,
    *,
    target_duration: float,
    bgm_path: Path | None = None,
) -> Path:
    """按视频轨 video_clips 拼装绑定游戏音效（音轨 2），并叠加固定 0.00s 左对齐原速连续的背景音乐（音轨 3）。"""
    vclips = sorted(
        get_video_clips(edl),
        key=lambda v: (float(v["placed_start"]), str(v["vclip_id"])),
    )
    max_vend = max((video_clip_placed_end(v) for v in vclips), default=0.0)
    eff_dur = max(0.5, float(target_duration), max_vend)
    target_samples = max(1, int(round(eff_dur * SR)))
    out_buf = np.zeros((target_samples, 2), dtype=np.float32)

    if sfx_path and sfx_path.is_file():
        sfx_samples = _load_stereo_48k(sfx_path)
        for vc in vclips:
            src_in = max(0.0, float(vc["source_in_sec"]))
            src_out = max(src_in, float(vc["source_out_sec"]))
            speed = max(VIDEO_SPEED_MIN, float(vc.get("speed") or 1.0))
            s0 = max(0, min(len(sfx_samples), int(round(src_in * SR))))
            s1 = max(s0, min(len(sfx_samples), int(round(src_out * SR))))
            if s1 <= s0:
                continue
            piece = sfx_samples[s0:s1].astype(np.float32, copy=True)
            piece = _stretch_stereo_audio(piece, speed, sr=SR)
            for ch in range(min(2, piece.shape[1])):
                piece[:, ch] = apply_cosine_fade(piece[:, ch], sr=SR, fade_sec=0.010)
            offset = max(0, int(round(float(vc["placed_start"]) * SR)))
            if offset >= target_samples:
                continue
            end_pos = min(target_samples, offset + len(piece))
            out_buf[offset:end_pos] += piece[: end_pos - offset, :2]
        del sfx_samples

    # 独立背景音乐轨（音轨 3）：始终吸附 0.00s 最左端、1.0x 原速连续播放，不随视频截断/变速/删减跳动
    if bgm_path and bgm_path.is_file():
        bgm_samples = _load_stereo_48k(bgm_path)
        n_copy = min(target_samples, len(bgm_samples))
        if n_copy > 0:
            fade_len = min(int(round(0.30 * SR)), n_copy // 4)
            body_end = n_copy - fade_len if fade_len > 1 else n_copy
            if body_end > 0:
                out_buf[:body_end] += bgm_samples[:body_end, :2]
            if fade_len > 1:
                tail = bgm_samples[body_end:n_copy, :2].astype(np.float32, copy=True)
                t_ramp = np.linspace(0.0, np.pi, fade_len, dtype=np.float32)
                ramp_out = 0.5 * (1.0 + np.cos(t_ramp))
                tail[:, 0] *= ramp_out
                tail[:, 1] *= ramp_out
                out_buf[body_end:n_copy] += tail
        del bgm_samples

    np.clip(out_buf, -0.99, 0.99, out=out_buf)
    out_wav.parent.mkdir(parents=True, exist_ok=True)
    sf.write(str(out_wav), out_buf, SR, subtype="PCM_16")
    return out_wav


def _parse_fps(rate_str: str | None) -> float:
    if not rate_str or rate_str in {"0/0", "0"}:
        return 30.0
    if "/" in rate_str:
        num_s, _, den_s = rate_str.partition("/")
        try:
            num, den = float(num_s), float(den_s)
            if den > 0 and num > 0:
                return max(10.0, min(60.0, num / den))
        except ValueError:
            return 30.0
    try:
        return max(10.0, min(60.0, float(rate_str)))
    except ValueError:
        return 30.0


def render_edited_video_mp4(
    video_path: Path,
    audio_wav: Path,
    out_mp4: Path,
    edl: dict[str, Any],
    *,
    target_duration: float,
) -> None:
    """按 EDL 的 video_clips（截断/移动/删除/加速）重编拼接视频，并与混音音频封装为最终 MP4。"""
    info = probe(video_path)
    vstream = next(
        (s for s in (info.get("streams") or []) if s.get("codec_type") == "video"),
        {},
    )
    width = int(vstream.get("width") or 1080)
    height = int(vstream.get("height") or 1920)
    fps = _parse_fps(vstream.get("avg_frame_rate") or vstream.get("r_frame_rate"))

    vclips = sorted(
        get_video_clips(edl),
        key=lambda v: (float(v["placed_start"]), str(v["vclip_id"])),
    )
    input_args: list[str] = []
    parts: list[str] = []
    labels: list[str] = []
    cursor = 0.0
    seg_idx = 0
    in_idx = 0

    for vc in vclips:
        p_start = max(cursor, float(vc["placed_start"]))
        gap = p_start - cursor
        if gap >= 0.015:
            lbl = f"g{seg_idx}"
            parts.append(
                f"color=c=black:s={width}x{height}:r={fps:.3f}:d={gap:.4f},setsar=1,format=yuv420p[{lbl}]"
            )
            labels.append(f"[{lbl}]")
            seg_idx += 1

        src_in = max(0.0, float(vc["source_in_sec"]))
        src_out = max(src_in + 0.02, float(vc["source_out_sec"]))
        src_dur = src_out - src_in
        speed = max(VIDEO_SPEED_MIN, float(vc.get("speed") or 1.0))
        input_args.extend(
            ["-ss", f"{src_in:.4f}", "-t", f"{src_dur:.4f}", "-i", str(video_path)]
        )
        lbl = f"v{seg_idx}"
        parts.append(
            f"[{in_idx}:v:0]setpts=(PTS-STARTPTS)/{speed:.5f},fps={fps:.3f},setsar=1,format=yuv420p[{lbl}]"
        )
        labels.append(f"[{lbl}]")
        seg_idx += 1
        in_idx += 1
        cursor = p_start + src_dur / speed

    if target_duration - cursor >= 0.02 or not labels:
        pad_dur = max(0.1, target_duration - cursor)
        lbl = f"g{seg_idx}"
        parts.append(
            f"color=c=black:s={width}x{height}:r={fps:.3f}:d={pad_dur:.4f},setsar=1,format=yuv420p[{lbl}]"
        )
        labels.append(f"[{lbl}]")

    if len(labels) == 1:
        parts.append(f"{labels[0]}null[vout]")
    else:
        parts.append(f"{''.join(labels)}concat=n={len(labels)}:v=1:a=0[vout]")

    audio_in_idx = in_idx
    input_args.extend(["-i", str(audio_wav)])

    ffmpeg = resolve_tool("ffmpeg")
    out_mp4.parent.mkdir(parents=True, exist_ok=True)
    run(
        [
            ffmpeg,
            "-y",
            "-hide_banner",
            "-nostdin",
            *input_args,
            "-filter_complex",
            ";".join(parts),
            "-map",
            "[vout]",
            "-map",
            f"{audio_in_idx}:a:0",
            "-c:v",
            "libx264",
            "-preset",
            "fast",
            "-crf",
            "18",
            "-pix_fmt",
            "yuv420p",
            "-c:a",
            "aac",
            "-b:a",
            "192k",
            "-shortest",
            "-movflags",
            "+faststart",
            str(out_mp4),
        ],
        timeout=900,
    )


def mux_final_mp4(video_path: Path, audio_wav: Path, out_mp4: Path) -> None:
    """视频流直拷，只重新编码 AAC 音频，避免二次压缩画面。"""
    ffmpeg = resolve_tool("ffmpeg")
    out_mp4.parent.mkdir(parents=True, exist_ok=True)
    run(
        [
            ffmpeg,
            "-y",
            "-hide_banner",
            "-nostdin",
            "-i",
            str(video_path),
            "-i",
            str(audio_wav),
            "-map",
            "0:v:0",
            "-map",
            "1:a:0",
            "-c:v",
            "copy",
            "-c:a",
            "aac",
            "-b:a",
            "192k",
            "-shortest",
            "-movflags",
            "+faststart",
            str(out_mp4),
        ],
        timeout=600,
    )


def render_edl_deliverables(
    project_dir: Path,
    edl: dict[str, Any],
    *,
    build_dir: Path,
    voice_dir: Path,
    mix_dir: Path,
    srt_path: Path,
    final_mp4: Path | None = None,
    export_mp4: bool = True,
    ducking: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """全项目唯一 EDL 成片渲染入口（初剪、Agent 精剪与手动视频/音频精修共用）：
    render_edl_audio -> (绑定视频轨的 SFX 重整) -> mix_voice_with_sfx -> build_srt_from_edl -> mux/render MP4。
    """
    project_dir = project_dir.resolve()
    project = ensure_project(project_dir)
    media = project.get("media") or {}
    duck_cfg = resolve_ducking_config(project, ducking)

    render = render_edl_audio(
        edl,
        project_dir,
        voice_dir,
        build_dir=build_dir,
    )
    video_info = media.get("video_only") or {}
    src_dur_hint = video_info.get("duration") or edl.get("audio_duration")
    video_edited = has_custom_video_edits(edl, source_duration=src_dur_hint)
    target_dur = edl_timeline_duration(edl, source_duration=src_dur_hint)

    track2_info = media.get("track2_sfx")
    track3_info = media.get("track3_bgm")
    combined_sfx_info = media.get("track2_3_sfx")
    track2_path = abs_path(project_dir, track2_info["path"]) if track2_info else None
    track3_path = abs_path(project_dir, track3_info["path"]) if track3_info else None
    combined_sfx_path = (
        abs_path(project_dir, combined_sfx_info["path"]) if combined_sfx_info else None
    )

    has_sep = bool(track2_path and track2_path.is_file())
    bound_sfx_path = track2_path if has_sep else combined_sfx_path
    indep_bgm_path = track3_path if (has_sep and track3_path and track3_path.is_file()) else None

    effective_sfx_path = combined_sfx_path or bound_sfx_path
    temp_sfx_edited: Path | None = None
    if video_edited and ((bound_sfx_path and bound_sfx_path.is_file()) or indep_bgm_path):
        temp_sfx_edited = mix_dir / "sfx_edited.wav"
        effective_sfx_path = render_edl_sfx_wav(
            edl,
            bound_sfx_path,
            temp_sfx_edited,
            target_duration=target_dur,
            bgm_path=indep_bgm_path,
        )

    # 独立导出成品纯游戏音效轨（不含背景音乐 BGM），严格跟随视频轨截断/移动/变速
    sfx_only_mp3: Path | None = None
    if bound_sfx_path and bound_sfx_path.is_file():
        mix_dir.mkdir(parents=True, exist_ok=True)
        sfx_only_target = mix_dir / "sfx_only.mp3"
        if video_edited:
            tmp_sfx_only_wav = mix_dir / "_sfx_only_tmp.wav"
            try:
                render_edl_sfx_wav(
                    edl,
                    bound_sfx_path,
                    tmp_sfx_only_wav,
                    target_duration=target_dur,
                    bgm_path=None,
                )
                encode_wav_to_mp3(tmp_sfx_only_wav, sfx_only_target, bitrate="192k", timeout=180)
            finally:
                tmp_sfx_only_wav.unlink(missing_ok=True)
        else:
            encode_wav_to_mp3(bound_sfx_path, sfx_only_target, bitrate="192k", timeout=180)
        if sfx_only_target.is_file():
            sfx_only_mp3 = sfx_only_target

    try:
        mix = mix_voice_with_sfx(
            mix_dir,
            render["voice_calibrated_wav"],
            render["voice_calibrated_mp3"],
            sfx_path=effective_sfx_path,
            ducking=duck_cfg,
        )
    finally:
        # 混音完成后清理大体积中间临时 WAV，避免磁盘缓存堆积
        if temp_sfx_edited is not None:
            temp_sfx_edited.unlink(missing_ok=True)
    atomic_write_text(srt_path, build_srt_from_edl(edl))

    muxed_mp4: Path | None = None
    if export_mp4 and final_mp4 is not None and video_info:
        video_abs = abs_path(project_dir, video_info["path"])
        if video_edited:
            render_edited_video_mp4(
                video_abs,
                mix["mix_wav"],
                final_mp4,
                edl,
                target_duration=target_dur,
            )
        else:
            mux_final_mp4(
                video_abs,
                mix["mix_wav"],
                final_mp4,
            )
        if final_mp4.is_file():
            muxed_mp4 = final_mp4

    return {
        "render": render,
        "mix": mix,
        "sfx_only_mp3": sfx_only_mp3,
        "srt_path": srt_path,
        "final_mp4": muxed_mp4,
        "video_edited": video_edited,
    }


def render_preview_window(
    project_dir: Path,
    edl: dict[str, Any],
    start_sec: float,
    end_sec: float,
    out_mp4: Path,
    *,
    fps: int = 5,
    build_dir: Path | None = None,
    ducking: dict[str, Any] | None = None,
) -> Path:
    """仅截取目标时间窗口快速渲染高帧率混音小样，不落盘全片冗余临时文件。"""
    audio_duration = float(edl.get("audio_duration") or 0.0)
    start = max(0.0, float(start_sec))
    end = min(audio_duration, float(end_sec))
    duration = end - start
    if not (1.5 <= duration <= 12.5):
        raise EdlError("preview_window 单次窗口时长必须在 1.5~12.0 秒以内（聚焦关键动作前后即可）")
    fps_val = max(1, min(10, int(fps)))

    project = ensure_project(project_dir)
    duck_cfg = resolve_ducking_config(project, ducking)
    media = project.get("media") or {}
    sfx_info = media.get("track2_3_sfx") or media.get("track2_sfx")
    sfx_path = abs_path(project_dir, sfx_info["path"]) if sfx_info else None
    video_info = media.get("video_only") or {}
    if not video_info:
        raise MixError("project.json 缺少 media.video_only，无法生成预览画面")
    video_path = abs_path(project_dir, video_info["path"])
    if not video_path.is_file():
        raise MixError(f"无声视频不存在: {video_path}")

    assembled = assemble_edl_timeline(edl, project_dir, build_dir=build_dir)
    cal_full = assembled["timeline_calibrated"]

    # 往前多取最多 0.5s 预热侧链压缩器包络，再精确裁剪回 [start, end]
    pre_start = max(0.0, start - 0.50)
    trim_lead = start - pre_start
    pre_dur = end - pre_start
    s0 = max(0, int(round(pre_start * SR)))
    s1 = min(len(cal_full), int(round(end * SR)))
    voice_slice = cal_full[s0:s1]
    expected_len = max(1, int(round(pre_dur * SR)))
    if len(voice_slice) < expected_len:
        voice_slice = np.pad(voice_slice, (0, expected_len - len(voice_slice)))

    ffmpeg = resolve_tool("ffmpeg")
    out_mp4.parent.mkdir(parents=True, exist_ok=True)
    trim_expr = f"atrim=start={trim_lead:.4f}:duration={duration:.4f},asetpts=PTS-STARTPTS"
    with tempfile.TemporaryDirectory() as tmp:
        voice_win_wav = Path(tmp) / "voice_win.wav"
        sf.write(str(voice_win_wav), voice_slice, SR, subtype="PCM_16")

        inputs = [
            "-ss",
            f"{start:.3f}",
            "-t",
            f"{duration:.3f}",
            "-i",
            str(video_path),
            "-i",
            str(voice_win_wav),
        ]
        if sfx_path and sfx_path.is_file():
            inputs.extend(
                [
                    "-ss",
                    f"{pre_start:.3f}",
                    "-t",
                    f"{pre_dur:.3f}",
                    "-i",
                    str(sfx_path),
                ]
            )
            audio_graph = build_sidechain_mix_filter(
                "1:a",
                "2:a",
                duck_cfg,
                mix_out="aout",
                post_mix_filter=trim_expr,
            )
        else:
            audio_graph = f"[1:a]{trim_expr}[aout]"

        filter_complex = f"[0:v]scale=-2:360,fps={fps_val}[vout];{audio_graph}"
        cmd = [
            ffmpeg,
            "-y",
            "-hide_banner",
            "-nostdin",
            *inputs,
            "-filter_complex",
            filter_complex,
            "-map",
            "[vout]",
            "-map",
            "[aout]",
            "-c:v",
            "libx264",
            "-preset",
            "veryfast",
            "-crf",
            "30",
            "-pix_fmt",
            "yuv420p",
            "-c:a",
            "aac",
            "-b:a",
            "96k",
            "-shortest",
            "-movflags",
            "+faststart",
            str(out_mp4),
        ]
        run(cmd, timeout=180)
    return out_mp4


def render_tts_report(manifest: dict[str, Any], edl: dict[str, Any]) -> str:
    """生成可读的 TTS 诊断报告，包含 6 步产物、EDL 历史和对轨对比。"""
    counts = manifest.get("counts") or {}
    steps = manifest.get("steps") or {}
    lines = [
        f"# TTS 全步骤产物与对轨诊断报告: {manifest.get('build', '')}",
        "",
        f"- 台本来源：`{manifest.get('script', '')}`（{manifest.get('turn_count', 0)} 句 / {manifest.get('batch_count', 0)} 次请求）",
        f"- 语音模型：`{manifest.get('model_id', '')}` | `voice_id={manifest.get('voice_id', '')}` | `stability={manifest.get('session_stability', '')}`",
        f"- 时间轴：`{len(edl.get('clips') or [])}` clips | 全局峰值校准 `{manifest.get('global_gain_db', 0):+.2f} dB`",
        f"- 对轨统计：raw_1x `{counts.get('raw_1x', 0)}` | nudged `{counts.get('nudged_1x', 0)}` | stretched `{counts.get('stretched', 0)}` | overflow `{counts.get('overflow', 0)}`",
        "",
        "## 一、分步产物",
        "",
        f"1. 请求载荷：`{steps.get('step1_request_json', '')}`",
        f"2. 原始一镜到底音频：`{steps.get('step2_raw_dir', '')}`",
        f"3. 字符级切片：`{steps.get('step3_slices_dir', '')}`",
        f"4. EDL 与人声时间轴：`{steps.get('step4_edl', '')}` / `{steps.get('step4_voice_calibrated_mp3', '')}`",
        f"5. 侧链混音：`{steps.get('step5_mix_mp3', '')}`",
        f"6. 字幕与封装：`{steps.get('step6_final_srt', '')}` / `{steps.get('step6_final_mp4', '')}`",
        "",
        "## 二、EDL 逐句对轨与响度对照",
        "",
        "| # | ID | 原声窗口 | 片段落点 | 首实词落点(偏差) | 倍速 | 状态 | 响度(原zh→英en) | 句后间距 | 英文 |",
        "| :-: | :-: | :--- | :--- | :--- | :-: | :--- | :-: | :-: | :--- |",
    ]
    clips = edl.get("clips") or []
    for index, clip in enumerate(clips):
        first_word = (clip.get("words") or [None])[0]
        first_screen = (
            round(clip_screen_time(clip, first_word["clip_rel_start"]), 2)
            if first_word
            else None
        )
        drift_str = ""
        if first_screen is not None and clip.get("orig_start") is not None:
            drift = first_screen - float(clip["orig_start"])
            drift_str = f" ({drift:+.2f}s)"
        gap_next = None
        if index + 1 < len(clips):
            gap_next = round(
                float(clips[index + 1]["placed_start"]) - clip_placed_end(clip),
                2,
            )
        zh_rel = (
            f"{float(clip['zh_rel_db']):+.1f}dB"
            if clip.get("zh_rel_db") is not None
            else "—"
        )
        en_rel = (
            f"{float(clip['en_rel_db']):+.1f}dB"
            if clip.get("en_rel_db") is not None
            else "—"
        )
        lines.append(
            f"| {index + 1} | {clip.get('clip_id')} | "
            f"{clip.get('orig_start')}→{clip.get('orig_end')}s | "
            f"{clip.get('placed_start')}s | "
            f"{f'{first_screen:.2f}s{drift_str}' if first_screen is not None else '—'} | "
            f"{clip.get('tempo')}x | {clip.get('status')} | "
            f"{zh_rel} → {en_rel} | "
            f"{f'{gap_next:.2f}s' if gap_next is not None else '—'} | {clip.get('en', '')} |"
        )
    lines.extend(["", "## 三、编辑历史", ""])
    for item in edl.get("edit_history") or []:
        lines.append(
            f"- `{item.get('timestamp')}` [{item.get('actor', 'system')}] `{item.get('op')}` `{item.get('clip_id')}`：{item.get('reason') or '—'}"
        )
    lines.append("")
    return "\n".join(lines)
