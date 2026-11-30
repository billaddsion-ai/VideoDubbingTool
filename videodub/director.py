from __future__ import annotations

from pathlib import Path
from typing import Any

from .acoustics import annotate_segments, load_audio
from .config import DEFAULT_WORDS_PER_SEC_BUDGET
from .media import format_size, resolve_tool, run
from .project import (
    abs_path,
    atomic_write_json,
    ensure_project,
    load_json,
    now_iso,
    rel_path,
    save_project,
    sha256_file,
)

FINAL_CONSTRAINTS = """## 填表前最后自检
1. 按 Thinking 三步流程完成审校后填入 seg_1 ~ seg_N；单人自称优先用 I / my；常规句用句号收尾少打感叹号 !，用破折号 — 串联顺口分句。
2. 情绪与气口标签统一使用 `[中文标签]`（支持中文逗号组合如 `[故作高手，微微升调]`、`[平调快速]`、`[自然平调]`、`[恢复平常语调]`、`[憋笑]`），严禁使用英文标签、否定式提示词（如 `[不要用力]`）或 SSML。
3. 严控词数：去标签后词数控制在 max_words 以内（弱读小词至多超出 1–2 词），超长只删冗余修饰，不删主语变电报体。
4. 选词朴素自然（rock / stone / gems / crack），不写 pure swagger / Boom, fearless 等尬词；严禁 shit / fuck / bullshit / bitch（翻车用 Oh damn / Argh damn / Holy crap）。"""


def prep_project(
    project_dir: Path,
    *,
    with_video: bool = False,
) -> dict[str, Any]:
    project_dir = project_dir.resolve()
    project = ensure_project(project_dir)
    segments_path = project_dir / "segments.json"
    if not segments_path.is_file():
        raise RuntimeError("找不到 segments.json，请先运行 segment")
    segments_doc = load_json(segments_path)
    segments = segments_doc.get("segments") or []
    if not segments:
        raise RuntimeError("segments.json 里没有分句")

    media = project.get("media", {}).get("track1_zh") or {}
    if not media:
        raise RuntimeError("project.json 缺少 media.track1_zh，请先运行 extract")
    audio_path = abs_path(project_dir, media["path"])
    if not audio_path.is_file():
        raise RuntimeError(f"人声轨不存在: {audio_path}")

    audio_duration = float(
        segments_doc.get("audio_duration") or media.get("duration") or 0.0
    )
    if any(not segment.get("acoustics") for segment in segments):
        y, sr = load_audio(audio_path)
        annotate_segments(segments, y, sr)
        if not audio_duration:
            audio_duration = len(y) / sr
        print("[director:prep] acoustics 缺失，仅内存补算，不写回 segments.json")

    director_dir = project_dir / "director"
    director_dir.mkdir(parents=True, exist_ok=True)

    audio_mp3 = director_dir / "input_audio.mp3"
    convert_audio(audio_path, audio_mp3)
    print(f"[director:prep] input_audio.mp3: {format_size(audio_mp3.stat().st_size)}")

    video_mp4: Path | None = None
    if with_video:
        video_info = project.get("media", {}).get("video_only") or {}
        if not video_info:
            raise RuntimeError("project.json 缺少 media.video_only，无法附加画面")
        video_path = abs_path(project_dir, video_info["path"])
        if not video_path.is_file():
            raise RuntimeError(f"无声视频不存在: {video_path}")
        video_mp4 = director_dir / "input_video.mp4"
        convert_video(video_path, audio_path, video_mp4)
        print(f"[director:prep] input_video.mp4: {format_size(video_mp4.stat().st_size)}")

    budget = float(
        project.get("config", {}).get(
            "words_per_sec_budget", DEFAULT_WORDS_PER_SEC_BUDGET
        )
    )
    llm_input = build_llm_input(project_dir, segments, budget, audio_duration)
    llm_input_path = director_dir / "llm_input.json"
    atomic_write_json(llm_input_path, llm_input)
    print(f"[director:prep] llm_input: {rel_path(project_dir, llm_input_path)}")

    project["status"] = "director_prep"
    project["config"]["words_per_sec_budget"] = budget
    director = project.setdefault("director", {})
    director["prep"] = {
        "created_at": now_iso(),
        "with_video": with_video,
        "audio_mp3": rel_path(project_dir, audio_mp3),
        "video_mp4": rel_path(project_dir, video_mp4) if video_mp4 else None,
        "llm_input": rel_path(project_dir, llm_input_path),
        "segment_count": len(segments),
        "segments_sha256": sha256_file(segments_path),
    }
    save_project(project_dir, project)
    return project


def event_labels(segment: dict[str, Any]) -> list[str]:
    labels: list[str] = []
    for event in segment.get("audio_events") or []:
        label = str(event.get("label") or event.get("text") or "").strip()
        if label and label not in labels:
            labels.append(label)
    return labels


def estimate_max_words(
    duration: float,
    gap_after: float,
    cps: float,
    budget: float,
) -> int:
    borrow = min(max(gap_after - 0.10, 0.0), 0.50)
    if cps >= 5.8:
        rate = budget * 1.18
        starter_bonus = 1 if duration < 3.5 else 0
    elif cps >= 4.8:
        rate = budget * 1.08
        starter_bonus = 0
    elif cps > 0 and cps <= 2.6:
        rate = budget * 0.88
        starter_bonus = 0
    else:
        rate = budget
        starter_bonus = 0
    return max(2, round((duration + borrow) * rate) + starter_bonus)


def build_llm_input(
    project_dir: Path,
    segments: list[dict[str, Any]],
    budget: float,
    audio_duration: float,
) -> dict[str, Any]:
    items: list[dict[str, Any]] = []
    for segment in segments:
        acoustics = segment.get("acoustics") or {}
        start = round(float(segment["start"]), 3)
        end = round(float(segment["end"]), 3)
        duration = round(end - start, 3)
        speech_duration = round(
            float(segment.get("speech_duration") or duration), 3
        )
        gap_after = round(float(segment["gap_after"]), 3)
        cps = float(acoustics.get("cps", 0.0))
        items.append(
            {
                "id": int(segment["id"]),
                "start": start,
                "end": end,
                "dur": duration,
                "gap_after": gap_after,
                "max_words": estimate_max_words(
                    speech_duration, gap_after, cps, budget
                ),
                "zh": str(segment.get("zh", "")),
                "events": event_labels(segment),
                "acoustic_hint": str(acoustics.get("hint", "")),
            }
        )
    return {
        "project_id": project_dir.name,
        "audio_duration": round(audio_duration, 3),
        "words_per_sec_budget": budget,
        "segments": items,
    }


def convert_audio(source: Path, target: Path) -> None:
    ffmpeg = resolve_tool("ffmpeg")
    run(
        [
            ffmpeg,
            "-y",
            "-hide_banner",
            "-nostdin",
            "-i",
            str(source),
            "-ac",
            "1",
            "-ar",
            "16000",
            "-b:a",
            "64k",
            str(target),
        ],
        timeout=300,
    )


def convert_video(video: Path, audio: Path, target: Path) -> None:
    ffmpeg = resolve_tool("ffmpeg")
    run(
        [
            ffmpeg,
            "-y",
            "-hide_banner",
            "-nostdin",
            "-i",
            str(video),
            "-i",
            str(audio),
            "-map",
            "0:v:0",
            "-map",
            "1:a:0",
            "-vf",
            "scale=-2:360,fps=1",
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
            "64k",
            "-shortest",
            "-movflags",
            "+faststart",
            str(target),
        ],
        timeout=600,
    )
