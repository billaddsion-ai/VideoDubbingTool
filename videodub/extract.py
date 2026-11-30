from __future__ import annotations

from pathlib import Path
from typing import Any

from .media import (
    MediaError,
    decode_check,
    format_size,
    probe,
    probe_duration,
    probe_summary,
    resolve_tool,
    run,
)
from .project import ensure_project, now_iso, rel_path, save_project


def extract_project(
    project_dir: Path,
    *,
    source: Path | None = None,
    force: bool = False,
) -> dict[str, Any]:
    project_dir = project_dir.resolve()
    project = ensure_project(project_dir, source)
    source_value = project.get("source", {}).get("mkv")
    if not source_value:
        raise MediaError("项目没有记录源视频，请用 --source 指定 .mkv")
    source_path = Path(source_value)
    if not source_path.is_file():
        raise MediaError(f"源视频不存在: {source_path}")

    media_dir = project_dir / "media"
    outputs = {
        "video_only": media_dir / "video_only.mp4",
        "track1_zh": media_dir / "track1_zh.wav",
        "track2_3_sfx": media_dir / "track2_3_sfx.wav",
    }
    if (
        not force
        and project.get("media")
        and all(path.is_file() for path in outputs.values())
    ):
        print("[extract] 拆轨产物已存在，跳过（--force 可重新拆）")
        return project

    source_probe = probe(source_path)
    streams = source_probe.get("streams") or []
    video_streams = [s for s in streams if s.get("codec_type") == "video"]
    audio_streams = [s for s in streams if s.get("codec_type") == "audio"]
    if not video_streams:
        raise MediaError("源文件没有视频流")
    if len(audio_streams) < 2:
        raise MediaError(
            f"源文件只有 {len(audio_streams)} 条音轨；本阶段要求至少 2 条（人声 + 游戏声）"
        )

    ffmpeg = resolve_tool("ffmpeg")
    version = run([ffmpeg, "-version"], timeout=30).stdout.splitlines()[0]

    cmd: list[str] = [
        ffmpeg,
        "-y",
        "-hide_banner",
        "-nostdin",
        "-i",
        str(source_path),
        "-map",
        "0:v:0",
        "-c:v",
        "copy",
        "-an",
        "-movflags",
        "+faststart",
        str(outputs["video_only"]),
        "-map",
        "0:a:0",
        "-ac",
        "1",
        "-ar",
        "16000",
        "-c:a",
        "pcm_s16le",
        str(outputs["track1_zh"]),
    ]

    sfx_positions = list(range(1, len(audio_streams)))
    has_separate_bgm = len(sfx_positions) >= 2
    if has_separate_bgm:
        outputs["track2_sfx"] = media_dir / "track2_sfx.wav"
        outputs["track3_bgm"] = media_dir / "track3_bgm.wav"

    sfx_mix = "direct"
    if len(sfx_positions) == 1:
        cmd += [
            "-map",
            f"0:a:{sfx_positions[0]}",
            "-ac",
            "2",
            "-ar",
            "48000",
            "-c:a",
            "pcm_s16le",
            str(outputs["track2_3_sfx"]),
        ]
    else:
        sfx_mix = f"amix inputs={len(sfx_positions)} normalize=0"
        labels = "".join(f"[0:a:{pos}]" for pos in sfx_positions)
        bgm_positions = sfx_positions[1:]
        if len(bgm_positions) == 1:
            graph = (
                f"{labels}amix=inputs={len(sfx_positions)}:"
                "duration=longest:normalize=0[sfx]"
            )
            bgm_map = f"0:a:{bgm_positions[0]}"
        else:
            bgm_labels = "".join(f"[0:a:{pos}]" for pos in bgm_positions)
            graph = (
                f"{labels}amix=inputs={len(sfx_positions)}:"
                "duration=longest:normalize=0[sfx];"
                f"{bgm_labels}amix=inputs={len(bgm_positions)}:"
                "duration=longest:normalize=0[bgm]"
            )
            bgm_map = "[bgm]"
        cmd += [
            "-filter_complex",
            graph,
            "-map",
            "[sfx]",
            "-ac",
            "2",
            "-ar",
            "48000",
            "-c:a",
            "pcm_s16le",
            str(outputs["track2_3_sfx"]),
            "-map",
            f"0:a:{sfx_positions[0]}",
            "-ac",
            "2",
            "-ar",
            "48000",
            "-c:a",
            "pcm_s16le",
            str(outputs["track2_sfx"]),
            "-map",
            bgm_map,
            "-ac",
            "2",
            "-ar",
            "48000",
            "-c:a",
            "pcm_s16le",
            str(outputs["track3_bgm"]),
        ]

    print(f"[extract] 源视频: {source_path}")
    print(
        "[extract] 视频流: "
        f"{video_streams[0].get('codec_name')} "
        f"{video_streams[0].get('width')}x{video_streams[0].get('height')}"
    )
    print(
        "[extract] 音轨映射: "
        f"a:0 -> 人声, {len(sfx_positions)} 条 -> 游戏声 ({sfx_mix})"
    )
    run(
        cmd,
        log_path=project_dir / "reports" / "extract_ffmpeg.log",
        timeout=900,
    )

    media_info: dict[str, Any] = {}
    expected = {
        "video_only": {"video": 1, "audio": 0, "codec": "h264"},
        "track1_zh": {
            "video": 0,
            "audio": 1,
            "codec": "pcm_s16le",
            "sample_rate": 16000,
            "channels": 1,
        },
        "track2_3_sfx": {
            "video": 0,
            "audio": 1,
            "codec": "pcm_s16le",
            "sample_rate": 48000,
            "channels": 2,
        },
        "track2_sfx": {
            "video": 0,
            "audio": 1,
            "codec": "pcm_s16le",
            "sample_rate": 48000,
            "channels": 2,
        },
        "track3_bgm": {
            "video": 0,
            "audio": 1,
            "codec": "pcm_s16le",
            "sample_rate": 48000,
            "channels": 2,
        },
    }

    for key, path in outputs.items():
        if not path.is_file():
            raise MediaError(f"FFmpeg 没有生成 {path}")
        summary = probe_summary(probe(path))
        duration = summary["duration"]
        out_streams = summary["streams"]
        video_count = sum(1 for s in out_streams if s.get("codec_type") == "video")
        audio_count = sum(1 for s in out_streams if s.get("codec_type") == "audio")
        expect = expected[key]
        if video_count != expect["video"] or audio_count != expect["audio"]:
            raise MediaError(
                f"{path.name} 流数量异常: video={video_count}, audio={audio_count}"
            )
        target_stream = next(
            s for s in out_streams if s.get("codec_type") in ("video", "audio")
        )
        if target_stream.get("codec_name") != expect["codec"]:
            raise MediaError(
                f"{path.name} 编码异常: {target_stream.get('codec_name')} "
                f"!= {expect['codec']}"
            )
        if "sample_rate" in expect and target_stream.get("sample_rate") != expect["sample_rate"]:
            raise MediaError(f"{path.name} 采样率异常")
        if "channels" in expect and target_stream.get("channels") != expect["channels"]:
            raise MediaError(f"{path.name} 声道数异常")

        ok, decode_message = decode_check(path)
        if not ok:
            raise MediaError(f"{path.name} 解码失败: {decode_message}")
        if decode_message:
            print(f"[extract] 警告: {path.name} 解码时有输出: {decode_message[:300]}")

        size = path.stat().st_size
        media_info[key] = {
            "path": rel_path(project_dir, path),
            "size": size,
            "duration": duration,
            "decode_ok": True,
            "decode_message": decode_message,
            "probe": summary,
        }
        print(
            f"[extract] {path.name}: {duration:.3f}s, "
            f"{video_count} video / {audio_count} audio, "
            f"{format_size(size)}, decode=OK"
        )

    source_duration = probe_duration(source_probe)
    for key, info in media_info.items():
        if abs(info["duration"] - source_duration) > 0.3:
            raise MediaError(
                f"{key} 时长 {info['duration']:.3f}s 与源视频 "
                f"{source_duration:.3f}s 偏差超过 0.3s"
            )

    project["status"] = "extracted"
    project["extract"] = {
        "created_at": now_iso(),
        "ffmpeg_version": version,
        "source_probe": probe_summary(source_probe),
        "voice_audio_position": 0,
        "sfx_audio_positions": sfx_positions,
        "game_sfx_position": sfx_positions[0] if has_separate_bgm else None,
        "bgm_audio_positions": sfx_positions[1:] if has_separate_bgm else [],
        "sfx_mix": sfx_mix,
    }
    project["media"] = media_info
    save_project(project_dir, project)
    print("[extract] 完成")
    return project


def ensure_separated_sfx_bgm(project_dir: Path) -> bool:
    """为既有可写工程按需补拆独立音轨 2（游戏音效）与音轨 3（背景音乐），不动既有拆轨/STT/TTS 产物。"""
    project_dir = project_dir.resolve()
    project = ensure_project(project_dir)
    media = project.setdefault("media", {})
    media_dir = project_dir / "media"
    t2 = media_dir / "track2_sfx.wav"
    t3 = media_dir / "track3_bgm.wav"

    if t2.is_file() and t3.is_file() and media.get("track2_sfx") and media.get("track3_bgm"):
        return False

    source_value = (project.get("source") or {}).get("mkv")
    if not source_value:
        return False
    source_path = Path(source_value)
    if not source_path.is_file():
        return False

    source_probe = probe(source_path)
    audio_streams = [
        s for s in (source_probe.get("streams") or []) if s.get("codec_type") == "audio"
    ]
    if len(audio_streams) < 3:
        return False

    media_dir.mkdir(parents=True, exist_ok=True)
    ffmpeg = resolve_tool("ffmpeg")
    bgm_positions = list(range(2, len(audio_streams)))
    cmd: list[str] = [
        ffmpeg,
        "-y",
        "-hide_banner",
        "-nostdin",
        "-i",
        str(source_path),
        "-map",
        "0:a:1",
        "-ac",
        "2",
        "-ar",
        "48000",
        "-c:a",
        "pcm_s16le",
        str(t2),
    ]
    if len(bgm_positions) == 1:
        cmd += [
            "-map",
            f"0:a:{bgm_positions[0]}",
            "-ac",
            "2",
            "-ar",
            "48000",
            "-c:a",
            "pcm_s16le",
            str(t3),
        ]
    else:
        bgm_labels = "".join(f"[0:a:{pos}]" for pos in bgm_positions)
        cmd += [
            "-filter_complex",
            f"{bgm_labels}amix=inputs={len(bgm_positions)}:duration=longest:normalize=0[bgm]",
            "-map",
            "[bgm]",
            "-ac",
            "2",
            "-ar",
            "48000",
            "-c:a",
            "pcm_s16le",
            str(t3),
        ]

    run(cmd, timeout=300)
    for key, path in (("track2_sfx", t2), ("track3_bgm", t3)):
        if not path.is_file():
            raise MediaError(f"补拆音轨失败，未生成 {path}")
        summary = probe_summary(probe(path))
        media[key] = {
            "path": rel_path(project_dir, path),
            "size": path.stat().st_size,
            "duration": summary["duration"],
            "decode_ok": True,
            "decode_message": "",
            "probe": summary,
        }
    extract_meta = project.setdefault("extract", {})
    extract_meta["game_sfx_position"] = 1
    extract_meta["bgm_audio_positions"] = bgm_positions
    save_project(project_dir, project)
    return True
