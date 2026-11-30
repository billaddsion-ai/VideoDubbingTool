from __future__ import annotations

import json
import shutil
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PROJECT = ROOT / "projects" / "_tmp_coupling_check"
SOURCE = ROOT / "misc" / "实验视频.mkv"
STT_JSON = ROOT / "misc" / "STT输出示例.json"

if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from videodub.audit import report_project
from videodub.cue_sheet import compile_cue_sheet
from videodub.director import prep_project
from videodub.extract import extract_project
from videodub.project import atomic_write_json, sha256_file
from videodub.segment import segment_project
from videodub.stt import run_stt
from videodub.tts import build_turns_from_cue


def write_demo_script(project_dir: Path, segments: list[dict]) -> Path:
    lines = ["# Coupling Check Script", ""]
    for segment in segments:
        lines.extend(
            [
                f"### Line {segment['id']}（id: {segment['id']} / stability: 0.34）",
                "- 表演备注：离线验证用",
                f"- 英文：Line {segment['id']} check.",
                "",
            ]
        )
    path = project_dir / "director" / "script.md"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(lines), encoding="utf-8")
    return path


def main() -> int:
    keep_temp = "--keep-temp" in sys.argv
    if PROJECT.exists():
        shutil.rmtree(PROJECT)
    print(f"[check] project={PROJECT}")

    try:
        extract_project(PROJECT, source=SOURCE)
        run_stt(PROJECT, from_json=STT_JSON)
        segment_project(PROJECT)

        report, ok = report_project(PROJECT)
        if not ok:
            print(report)
            raise SystemExit("audit failed")

        segments_path = PROJECT / "segments.json"
        segments_doc = json.loads(segments_path.read_text(encoding="utf-8"))
        segments = segments_doc.get("segments") or []
        before_hash = sha256_file(segments_path)
        write_demo_script(PROJECT, segments)
        prep_project(PROJECT, with_video=False)
        after_hash = sha256_file(segments_path)
        if before_hash != after_hash:
            raise SystemExit("prep modified segments.json")

        cue = compile_cue_sheet(PROJECT)
        turns = build_turns_from_cue(cue)

        segment_ledger = json.loads(
            (PROJECT / "reports" / "segment_ledger.json").read_text(encoding="utf-8")
        )
        stt_ledger_path = PROJECT / "stt" / "stt_ledger.json"
        stt_ledger = (
            json.loads(stt_ledger_path.read_text(encoding="utf-8"))
            if stt_ledger_path.is_file()
            else {}
        )
        cut_132 = [
            item
            for item in segment_ledger["boundaries"]
            if item["decision"] == "cut" and item["time_boundary"] == 132.58
        ]

        summary = {
            "project": str(PROJECT),
            "segment_count": len(segments),
            "audit_ok": ok,
            "stt_ledger": {
                "exists": stt_ledger_path.is_file(),
                "overlap_fixes": len(stt_ledger.get("overlap_fixes", [])),
                "glued_splits": len(stt_ledger.get("glued_splits", [])),
                "clamped_punct_tails": len(
                    stt_ledger.get("clamped_punct_tails", [])
                ),
            },
            "segment_ledger": {
                "exists": (PROJECT / "reports" / "segment_ledger.json").is_file(),
                "cut_132_58": len(cut_132),
            },
            "first_segment": segments[0],
            "last_segment": segments[-1],
            "prep_segments_hash_unchanged": before_hash == after_hash,
            "cue_count": len(cue["cues"]),
            "turn_count": len(turns),
            "turn_start_matches_speech": turns[0]["start"]
            == cue["cues"][0]["speech_start"],
            "speech_gap_mismatch_fixed": turns[7]["gap_after"] > 2.0
            and segments[7]["gap_after"] < 0.1,
            "turn8_gap_after": turns[7]["gap_after"],
            "cue_first": cue["cues"][0],
            "artifacts": {
                "stt_tokens": "stt/stt_tokens.json",
                "stt_ledger": "stt/stt_ledger.json",
                "segments": "segments.json",
                "segment_ledger": "reports/segment_ledger.json",
                "segments_report": "reports/segments_report.txt",
                "llm_input": "director/llm_input.json",
                "cue_sheet": "director/cue_sheet.json",
            },
        }
        out = PROJECT / "reports" / "coupling_check.json"
        atomic_write_json(out, summary)
        print(f"[check] summary -> {out}")
        print(json.dumps(
            {
                "segment_count": summary["segment_count"],
                "audit_ok": summary["audit_ok"],
                "stt_ledger": summary["stt_ledger"],
                "segment_ledger": summary["segment_ledger"],
                "last_segment_start": summary["last_segment"]["start"],
                "cue_count": summary["cue_count"],
                "turn_count": summary["turn_count"],
                "turn8_gap_after": summary["turn8_gap_after"],
                "speech_gap_mismatch_fixed": summary["speech_gap_mismatch_fixed"],
                "prep_hash_unchanged": summary["prep_segments_hash_unchanged"],
            },
            ensure_ascii=False,
            indent=2,
        ))
        return 0
    finally:
        if not keep_temp and PROJECT.exists():
            shutil.rmtree(PROJECT)


if __name__ == "__main__":
    raise SystemExit(main())