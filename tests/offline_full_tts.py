from __future__ import annotations

import json
import shutil
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SOURCE_PROJECT = ROOT / "projects" / "20261126_dialogue_v1"
SOURCE_CACHE = SOURCE_PROJECT / "cache" / "tts_dialogue"
TEMP = ROOT / "projects" / "_tmp_full_tts_check"

if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from videodub import tts_dialogue
from videodub.project import atomic_write_json
from videodub.tts import run_tts_pipeline


def _forbid_network(*_args, **_kwargs):
    raise RuntimeError("offline_full_tts 禁止发起真实网络请求（未命中本地缓存）")


tts_dialogue.synthesize_dialogue_batch = _forbid_network


def main() -> int:
    keep_temp = "--keep-temp" in sys.argv
    if not (SOURCE_PROJECT / "segments.json").is_file():
        raise SystemExit("参考项目不存在，跳过")
    if not SOURCE_CACHE.is_dir():
        raise SystemExit("参考 TTS 缓存不存在，跳过")
    if TEMP.exists():
        shutil.rmtree(TEMP)
    try:
        (TEMP / "director").mkdir(parents=True)
        shutil.copyfile(SOURCE_PROJECT / "segments.json", TEMP / "segments.json")
        shutil.copyfile(
            SOURCE_PROJECT / "director" / "script.md",
            TEMP / "director" / "script.md",
        )
        cache = TEMP / "cache" / "tts_dialogue"
        cache.mkdir(parents=True)
        for path in SOURCE_CACHE.glob("*"):
            shutil.copyfile(path, cache / path.name)

        manifest = run_tts_pipeline(
            TEMP,
            build_name="offline_full",
            export_mp4=False,
            force=False,
        )
        build = TEMP / "output" / "offline_full"
        required = {
            "timeline_edl": build / "04_timeline_aligned" / "timeline_edl.json",
            "align_ledger": build / "04_timeline_aligned" / "align_ledger.json",
            "voice_mp3": build
            / "04_timeline_aligned"
            / "voice_timeline_calibrated.mp3",
            "mix_mp3": build / "05_sfx_mix" / "mix_voice_and_sfx.mp3",
            "srt": build / "06_final_mux" / "final.srt",
            "report": build / "tts_report.md",
            "manifest": build / "tts_manifest.json",
        }
        summary = {
            "build": manifest["build"],
            "turn_count": manifest["turn_count"],
            "batch_count": manifest["batch_count"],
            "api_calls": manifest["api_calls"],
            "cache_hits": manifest["cache_hits"],
            "counts": manifest["counts"],
            "artifacts": {
                name: {"path": str(path), "exists": path.is_file()}
                for name, path in required.items()
            },
        }
        out = TEMP / "reports"
        atomic_write_json(out / "full_tts_check.json", summary)
        print(json.dumps(summary, ensure_ascii=False, indent=2))
        return 0 if all(item["exists"] for item in summary["artifacts"].values()) else 1
    finally:
        if not keep_temp and TEMP.exists():
            shutil.rmtree(TEMP)


if __name__ == "__main__":
    raise SystemExit(main())