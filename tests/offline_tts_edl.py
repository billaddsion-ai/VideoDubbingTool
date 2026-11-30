from __future__ import annotations

import json
import shutil
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SOURCE_PROJECT = ROOT / "projects" / "20261126_dialogue_v1"
SOURCE_BUILD = SOURCE_PROJECT / "output" / "dialogue_1shot_v1"
TEMP = ROOT / "projects" / "_tmp_tts_edl_check"

if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from videodub.cue_sheet import compile_cue_sheet
from videodub.project import atomic_write_json
from videodub.tts import build_turns_from_cue
from videodub.tts_edl import build_initial_edl, render_edl_audio
from videodub.tts_mix import build_srt_from_edl, mix_voice_with_sfx
from videodub.tts_slice import slice_dialogue_turns


def main() -> int:
    keep_temp = "--keep-temp" in sys.argv
    if not (SOURCE_PROJECT / "segments.json").is_file():
        raise SystemExit("参考项目不存在，跳过")
    if TEMP.exists():
        shutil.rmtree(TEMP)
    try:
        (TEMP / "director").mkdir(parents=True)
        (TEMP / "02_dialogue_raw").mkdir(parents=True)
        shutil.copyfile(SOURCE_PROJECT / "segments.json", TEMP / "segments.json")
        shutil.copyfile(
            SOURCE_PROJECT / "director" / "script.md",
            TEMP / "director" / "script.md",
        )
        shutil.copyfile(
            SOURCE_BUILD / "02_dialogue_raw" / "raw_dialogue.mp3",
            TEMP / "02_dialogue_raw" / "raw_dialogue.mp3",
        )
        shutil.copyfile(
            SOURCE_BUILD / "02_dialogue_raw" / "raw_dialogue_response.json",
            TEMP / "02_dialogue_raw" / "raw_dialogue_response.json",
        )

        cue = compile_cue_sheet(TEMP)
        turns = build_turns_from_cue(cue)
        meta = json.loads(
            (TEMP / "02_dialogue_raw" / "raw_dialogue_response.json").read_text(
                encoding="utf-8"
            )
        )
        out = TEMP / "output" / "offline_check"
        out.mkdir(parents=True)
        dialogue = {
            "batches": [
                {
                    "index": 1,
                    "turns": turns,
                    "mp3_path": TEMP / "02_dialogue_raw" / "raw_dialogue.mp3",
                    "meta": meta,
                }
            ]
        }
        slice_run = slice_dialogue_turns(dialogue, out)
        edl = build_initial_edl(
            slice_run["clips"],
            build_dir=str(out.relative_to(TEMP)),
            audio_duration=float(cue["audio_duration"]),
            base_tempo=1.0,
        )
        render = render_edl_audio(
            edl,
            TEMP,
            out / "04_timeline_aligned",
            build_dir=out,
        )
        mix = mix_voice_with_sfx(
            out / "05_sfx_mix",
            render["voice_calibrated_wav"],
            render["voice_calibrated_mp3"],
            sfx_path=None,
            ducking={"threshold": 0.03, "ratio": 6.0, "attack_ms": 20, "release_ms": 250},
        )
        srt = build_srt_from_edl(edl)
        (out / "06_final_mux").mkdir(exist_ok=True)
        (out / "06_final_mux" / "final.srt").write_text(srt, encoding="utf-8")
        status_counts = {}
        for clip in edl["clips"]:
            status_counts[clip["status"]] = status_counts.get(clip["status"], 0) + 1
        summary = {
            "clip_count": len(edl["clips"]),
            "first_speech_offset": edl["clips"][0]["speech_offset_sec"],
            "last_speech_offset": edl["clips"][-1]["speech_offset_sec"],
            "status_counts": status_counts,
            "audio_duration": render["audio_duration"],
            "global_gain_db": render["global_gain_db"],
            "mix_size": Path(mix["mix_mp3"]).stat().st_size,
            "srt_lines": len(srt.splitlines()),
            "artifacts": {
                "slice_ledger": "03_turn_slices/slice_ledger.json",
                "timeline_edl": "04_timeline_aligned/timeline_edl.json",
                "align_ledger": "04_timeline_aligned/align_ledger.json",
                "voice_mp3": "04_timeline_aligned/voice_timeline_calibrated.mp3",
                "mix_mp3": "05_sfx_mix/mix_voice_and_sfx.mp3",
                "srt": "06_final_mux/final.srt",
            },
        }
        path = out / "tts_edl_check.json"
        atomic_write_json(path, summary)
        print(json.dumps(summary, ensure_ascii=False, indent=2))
        print(f"[check] temp={TEMP}")
        return 0
    finally:
        if not keep_temp and TEMP.exists():
            shutil.rmtree(TEMP)


if __name__ == "__main__":
    raise SystemExit(main())