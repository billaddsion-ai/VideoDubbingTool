from __future__ import annotations

import argparse
import os
import sys
import traceback
from pathlib import Path

from .audit import report_project
from .cue_sheet import compile_cue_sheet
from .director import prep_project
from .director_api import run_direct_api
from .extract import extract_project
from .segment import segment_project
from .stt import run_stt
from .tts import list_english_young_male_voices, run_tts_pipeline


def main(argv: list[str] | None = None) -> int:
    _configure_stdout()
    parser = argparse.ArgumentParser(prog="videodub")
    subparsers = parser.add_subparsers(dest="command", required=True)

    extract_parser = subparsers.add_parser("extract", help="FFmpeg 无损拆轨")
    extract_parser.add_argument("--project-dir", type=Path, required=True)
    extract_parser.add_argument("--source", type=Path)
    extract_parser.add_argument("--force", action="store_true")

    stt_parser = subparsers.add_parser("stt", help="Scribe v3 转写或导入本地 JSON")
    stt_parser.add_argument("--project-dir", type=Path, required=True)
    stt_parser.add_argument("--from-json", type=Path)
    stt_parser.add_argument("--force", action="store_true")
    stt_parser.add_argument("--keyterms", action="append", default=[])
    stt_parser.add_argument("--model-id")
    stt_parser.add_argument("--language-code")

    segment_parser = subparsers.add_parser("segment", help="按静音和标点分句")
    segment_parser.add_argument("--project-dir", type=Path, required=True)
    segment_parser.add_argument("--silence", type=float)
    segment_parser.add_argument("--soft-silence", type=float)
    segment_parser.add_argument("--min", dest="min_duration", type=float)
    segment_parser.add_argument("--max", dest="max_duration", type=float)
    segment_parser.add_argument("--target", dest="target_duration", type=float)

    report_parser = subparsers.add_parser("report", help="输出覆盖率与分句报告")
    report_parser.add_argument("--project-dir", type=Path, required=True)

    prep_parser = subparsers.add_parser("prep", help="纯只读分句打包导演层多模态输入")
    prep_parser.add_argument("--project-dir", type=Path, required=True)
    prep_parser.add_argument("--with-video", action="store_true")

    direct_parser = subparsers.add_parser("direct-api", help="pydantic-ai 直连 Gemini")
    direct_parser.add_argument("--project-dir", type=Path, required=True)
    direct_parser.add_argument("--run", required=True)
    direct_parser.add_argument("--with-video", action="store_true")
    direct_parser.add_argument("--force", action="store_true")

    compile_parser = subparsers.add_parser(
        "compile-script", help="把台本与分句合并为自包含 director/cue_sheet.json"
    )
    compile_parser.add_argument("--project-dir", type=Path, required=True)
    compile_parser.add_argument("--from-md", type=Path)
    compile_parser.add_argument("--run")

    tts_parser = subparsers.add_parser(
        "tts", help="ElevenLabs v4 text-to-dialogue 一镜到底合成 + 分步对轨混音导出"
    )
    tts_parser.add_argument("--project-dir", type=Path, required=True)
    tts_parser.add_argument("--run", help="使用 director/runs/<run>/output.json")
    tts_parser.add_argument("--from-md", type=Path, help="直接读取指定 Markdown 台本")
    tts_parser.add_argument("--voice-id", help="覆盖默认 VOICE_ID")
    tts_parser.add_argument(
        "--tts-model",
        help="覆盖 TTS 模型（默认 eleven_v4；传 eleven_multilingual_v2 则走标准 style=0 锁原干音拼接模式）",
    )
    tts_parser.add_argument("--build", help="输出子目录名（默认 <script>_<voice前6位>）")
    tts_parser.add_argument("--seed", type=int, help="随机种子（用于固定或重抽表现）")
    tts_parser.add_argument(
        "--stability",
        type=float,
        help="覆盖整场 stability（默认取台本中位数，约 0.42）",
    )
    tts_parser.add_argument(
        "--tts-speed",
        type=float,
        default=1.05,
        help="标准 TTS 接口的原生语速参数 speed（默认 1.05，仅非 dialogue 模型生效）",
    )
    tts_parser.add_argument(
        "--base-tempo",
        type=float,
        default=1.0,
        help="基准语速倍率（默认 1.0 纯原速平移，不主动加速）",
    )
    tts_parser.add_argument(
        "--no-mp4", action="store_true", help="仅生成分步音频与字幕，不封装 MP4"
    )
    tts_parser.add_argument("--force", action="store_true", help="忽略本地 TTS 缓存强制重新请求")
    tts_parser.add_argument(
        "--agent-edit",
        action="store_true",
        help="初剪完成后启动剪辑/审核 Agent（会调用 Gemini 并写 07_agent_review/）",
    )

    edit_parser = subparsers.add_parser(
        "edit-review", help="对已完成的 build 启动剪辑/审核 Agent"
    )
    edit_parser.add_argument("--project-dir", type=Path, required=True)
    edit_parser.add_argument("--build", required=True)
    edit_parser.add_argument(
        "--dry-run",
        action="store_true",
        help="只审片查账出报告，不修改 EDL、不重渲染（仍会调用 Gemini）",
    )
    edit_parser.add_argument("--force", action="store_true", help="忽略已有 QA 报告重跑")

    voices_parser = subparsers.add_parser("voices", help="列出账号下可用的英文青年男声")
    voices_parser.add_argument("--all-male", action="store_true", help="包含全年龄段英文男声")

    args = parser.parse_args(argv)
    try:
        if args.command == "extract":
            extract_project(args.project_dir, source=args.source, force=args.force)
        elif args.command == "stt":
            run_stt(
                args.project_dir,
                from_json=args.from_json,
                force=args.force,
                keyterms=parse_keyterms(args.keyterms) if args.keyterms else None,
                model_id=args.model_id,
                language_code=args.language_code,
            )
        elif args.command == "segment":
            segment_project(
                args.project_dir,
                overrides={
                    "silence": args.silence,
                    "soft_silence": args.soft_silence,
                    "min_duration": args.min_duration,
                    "max_duration": args.max_duration,
                    "target_duration": args.target_duration,
                },
            )
            report, ok = report_project(args.project_dir)
            print()
            print(report)
            return 0 if ok else 1
        elif args.command == "report":
            report, ok = report_project(args.project_dir)
            print(report)
            return 0 if ok else 1
        elif args.command == "prep":
            prep_project(args.project_dir, with_video=args.with_video)
        elif args.command == "direct-api":
            run_direct_api(
                args.project_dir,
                run_name=args.run,
                with_video=args.with_video,
                force=args.force,
            )
        elif args.command == "compile-script":
            cue = compile_cue_sheet(
                args.project_dir,
                run_name=args.run,
                from_md=args.from_md,
            )
            cue_path = args.project_dir.resolve() / "director" / "cue_sheet.json"
            print(
                f"[compile-script] {len(cue['cues'])} cues "
                f"| source={cue['script_source']} -> {cue_path}"
            )
        elif args.command == "tts":
            run_tts_pipeline(
                args.project_dir,
                run_name=args.run,
                from_md=args.from_md,
                voice_id=args.voice_id,
                model_id_override=args.tts_model,
                build_name=args.build,
                seed=args.seed,
                stability_override=args.stability,
                tts_speed=args.tts_speed,
                base_tempo=args.base_tempo,
                export_mp4=not args.no_mp4,
                force=args.force,
                agent_edit=args.agent_edit,
            )
        elif args.command == "edit-review":
            from .editor_agent import run_editor_agent

            result = run_editor_agent(
                args.project_dir,
                build_name=args.build,
                dry_run=args.dry_run,
                force=args.force,
            )
            print(
                f"[edit-review] edits={result.get('edit_count', 0)} "
                f"| dry_run={result.get('dry_run')} "
                f"| qa={result.get('qa_report_md', '—')}"
            )
        elif args.command == "voices":
            for v in list_english_young_male_voices(include_all_male=args.all_male):
                print(
                    f"{v['name']} ({v['voice_id']}) | cat={v['category']} "
                    f"| accent={v['accent']} | age={v['age']} "
                    f"| use={v['use_case']} | style={v['descriptive']}"
                )
    except Exception as exc:
        print(f"错误: {exc}", file=sys.stderr)
        if os.getenv("VIDEODUB_DEBUG"):
            traceback.print_exc()
        return 1
    return 0


def parse_keyterms(values: list[str]) -> list[str]:
    terms: list[str] = []
    for value in values:
        for part in value.replace("，", ",").split(","):
            term = part.strip()
            if term:
                terms.append(term)
    return terms


def _configure_stdout() -> None:
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8", errors="replace")


if __name__ == "__main__":
    raise SystemExit(main())
