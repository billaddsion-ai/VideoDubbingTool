from __future__ import annotations

"""受控扰动基准评测脚本：
从 misc/实验视频.mkv 提取真实主播人声（48kHz）与词级时间戳，按自然分句切片后，
对指定片段注入已知 Ground-Truth 扰动（3 处关键帧错位 + 2 处语速异常 + 2 处音量失衡），
送入渐进式两阶段剪辑 Agent（gemini-4-neon）实测其自主定位与恢复能力。
"""

import json
import shutil
import sys
import time
from pathlib import Path
from typing import Any

import numpy as np
import soundfile as sf

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from videodub.editor_agent import run_editor_agent
from videodub.extract import extract_project
from videodub.media import resolve_tool, run
from videodub.project import atomic_write_json, load_json, now_iso
from videodub.segment import segment_project
from videodub.stt import run_stt
from videodub.tts_edl import SR, edl_inspect_clip, find_edl_overlaps, render_edl_audio
from videodub.tts_mix import (
    build_srt_from_edl,
    mix_voice_with_sfx,
    mux_final_mp4,
    resolve_ducking_config,
)
from videodub.tts_slice import apply_cosine_fade, find_valley_zero_crossing

PUNCT_CHARS = set("，。？！、；：“”‘’（）—…,.?!;:")


def _group_zh_words(tokens: list[dict[str, Any]], clip_start_sec: float) -> list[dict[str, Any]]:
    """将单字级 Scribe token 聚合成自然短词块，保留精确起止秒数供关键实词锚点对齐。"""
    words: list[dict[str, Any]] = []
    cur_text = ""
    cur_s = 0.0
    cur_e = 0.0

    for tok in tokens:
        if tok.get("type") != "word":
            continue
        txt = str(tok.get("text") or "")
        if not txt:
            continue
        ts = max(0.0, float(tok["start"]) - clip_start_sec)
        te = max(ts + 0.01, float(tok["end"]) - clip_start_sec)

        if all(ch in PUNCT_CHARS for ch in txt):
            if cur_text:
                cur_text += txt
                cur_e = max(cur_e, te)
                words.append(
                    {
                        "idx": len(words),
                        "word": cur_text,
                        "clip_rel_start": round(cur_s, 3),
                        "clip_rel_end": round(cur_e, 3),
                    }
                )
                cur_text = ""
            elif words:
                words[-1]["word"] += txt
            continue

        if not cur_text:
            cur_text = txt
            cur_s = ts
            cur_e = te
        elif (ts - cur_e) <= 0.08 and len(cur_text) < 4:
            cur_text += txt
            cur_e = te
        else:
            words.append(
                {
                    "idx": len(words),
                    "word": cur_text,
                    "clip_rel_start": round(cur_s, 3),
                    "clip_rel_end": round(cur_e, 3),
                }
            )
            cur_text = txt
            cur_s = ts
            cur_e = te

    if cur_text:
        words.append(
            {
                "idx": len(words),
                "word": cur_text,
                "clip_rel_start": round(cur_s, 3),
                "clip_rel_end": round(cur_e, 3),
            }
        )
    return words


def _bake_atempo(samples: np.ndarray, factor: float, tmp_dir: Path, tag: str) -> np.ndarray:
    src = tmp_dir / f"_in_{tag}.wav"
    dst = tmp_dir / f"_out_{tag}.wav"
    try:
        sf.write(str(src), samples, SR, subtype="PCM_16")
        ffmpeg = resolve_tool("ffmpeg")
        run(
            [
                ffmpeg,
                "-y",
                "-hide_banner",
                "-nostdin",
                "-i",
                str(src),
                "-filter:a",
                f"atempo={factor:.4f}",
                "-ar",
                str(SR),
                "-ac",
                "1",
                "-c:a",
                "pcm_s16le",
                str(dst),
            ],
            timeout=60,
        )
        out, _ = sf.read(str(dst), dtype="float32")
        return out.astype(np.float32, copy=False)
    finally:
        src.unlink(missing_ok=True)
        dst.unlink(missing_ok=True)


_PROTECTED_PROJECTS = {
    "20261124_gem_exp01",
    "20261126_dialogue_v1",
    "20261126_full_v2",
    "20261127_perturb_eval",
}


def prepare_perturbed_project(project_dir: Path, build_name: str = "perturb_v1") -> dict[str, Any]:
    if project_dir.resolve().name in _PROTECTED_PROJECTS:
        raise RuntimeError(f"禁止写入受保护工程目录: {project_dir}")
    mkv_path = ROOT / "misc" / "实验视频.mkv"
    stt_example = ROOT / "misc" / "STT输出示例.json"
    ref_proj = ROOT / "projects" / "20261126_full_v2"

    project_dir.mkdir(parents=True, exist_ok=True)
    # 若 20261126_full_v2 已有无损拆轨产物，直接硬链接/复用省去重复拆 100MB 视频，否则正常调 extract_project
    if (ref_proj / "media" / "video_only.mp4").is_file() and (ref_proj / "segments.json").is_file():
        media_dst = project_dir / "media"
        stt_dst = project_dir / "stt"
        media_dst.mkdir(parents=True, exist_ok=True)
        stt_dst.mkdir(parents=True, exist_ok=True)
        for fname in ("video_only.mp4", "track1_zh.wav", "track2_3_sfx.wav"):
            dst_f = media_dst / fname
            src_f = ref_proj / "media" / fname
            if not dst_f.is_file():
                try:
                    dst_f.hardlink_to(src_f)
                except OSError:
                    shutil.copy2(src_f, dst_f)
        for fname in ("stt_raw.json", "stt_tokens.json", "stt_ledger.json"):
            src_f = ref_proj / "stt" / fname
            dst_f = stt_dst / fname
            if src_f.is_file() and not dst_f.is_file():
                shutil.copy2(src_f, dst_f)
        if not (project_dir / "segments.json").is_file():
            shutil.copy2(ref_proj / "segments.json", project_dir / "segments.json")
        if not (project_dir / "project.json").is_file():
            pdoc = load_json(ref_proj / "project.json")
            pdoc["project_id"] = project_dir.name
            pdoc["tts_builds"] = {}
            atomic_write_json(project_dir / "project.json", pdoc)
    else:
        extract_project(project_dir, source=mkv_path)
        run_stt(project_dir, from_json=stt_example)
        segment_project(project_dir)

    # 从原始 MKV 轨 1 直接提取高质量 48kHz 单声道人声用于切片（比 16kHz STT 轨更保真）
    voice_48k_path = project_dir / "media" / "track1_zh_48k.wav"
    if not voice_48k_path.is_file():
        ffmpeg = resolve_tool("ffmpeg")
        run(
            [
                ffmpeg,
                "-y",
                "-hide_banner",
                "-nostdin",
                "-i",
                str(mkv_path),
                "-map",
                "0:a:0",
                "-ac",
                "1",
                "-ar",
                str(SR),
                "-c:a",
                "pcm_s16le",
                str(voice_48k_path),
            ],
            timeout=180,
        )

    full_voice, sr = sf.read(str(voice_48k_path), dtype="float32")
    assert sr == SR
    if full_voice.ndim > 1:
        full_voice = full_voice.mean(axis=1)
    audio_duration = round(len(full_voice) / SR, 3)

    segments_doc = load_json(project_dir / "segments.json")
    tokens_doc = load_json(project_dir / "stt" / "stt_tokens.json")
    token_by_i = {int(t["i"]): t for t in tokens_doc["tokens"]}

    build_dir = project_dir / "output" / build_name
    slices_dir = build_dir / "03_turn_slices"
    stage4_dir = build_dir / "04_timeline_aligned"
    stage5_dir = build_dir / "05_sfx_mix"
    stage6_dir = build_dir / "06_final_mux"
    for d in (slices_dir, stage4_dir, stage5_dir, stage6_dir):
        d.mkdir(parents=True, exist_ok=True)

    # 已知 Ground-Truth 扰动配置表
    # 1) 关键帧位置偏移扰动（秒）：
    position_shifts = {
        "6": +1.25,    # "4538，买。" -> 弹窗在 ~28.6s，故意推迟 1.25s 晚词
        "17": -2.30,   # "1万4，不卖..." -> 弹窗在 ~85.1s，故意提前 2.30s 抢报
        "24": +1.35,   # "哎，哎，我，哎，不是" -> 石头在 129.50s 炸裂变红，故意推迟 1.35s 滞后惊呼
        "25": +1.60,   # 顺延末尾腾开空间保持初始零重叠
    }
    # 2) 烘焙进源 WAV 的倍速扰动（EDL 表面仍标 tempo=1.0，测试阶段二能否听出过慢/过快并反向调回）：
    baked_tempos = {
        "10": 0.84,    # 故意放慢 16% 变拖沓 -> 期望阶段二调高 tempo > 1.0 (如 1.05~1.10)
        "18": 1.18,    # 故意加快 18% 变赶拍 -> 期望阶段二调低 tempo < 1.0 (如 0.90~0.95)
    }
    # 3) 烘焙进源 WAV 的音量扰动（EDL 表面仍标 gain_db=0.0，测试阶段二能否听出过轻/炸耳并反向补偿）：
    baked_gains_db = {
        "7": -12.0,    # 故意压低 12dB 被 BGM 淹没 -> 期望阶段二抬高 gain_db > +3dB
        "15": +8.0,    # 故意拉高 8dB 突兀跳出 -> 期望阶段二压低 gain_db < -2dB
    }

    segs_list = segments_doc["segments"]
    edl_clips: list[dict[str, Any]] = []
    gt_records: list[dict[str, Any]] = []

    for s_idx, seg in enumerate(segs_list):
        sid = str(seg["id"])
        w_start_idx, w_end_idx = seg["word_range"]
        seg_tokens = [
            token_by_i[i]
            for i in range(int(w_start_idx), int(w_end_idx) + 1)
            if i in token_by_i and token_by_i[i].get("type") == "word"
        ]

        prev_end = float(segs_list[s_idx - 1]["speech_end"]) if s_idx > 0 else 0.0
        next_start = (
            float(segs_list[s_idx + 1]["speech_start"])
            if s_idx + 1 < len(segs_list)
            else audio_duration
        )
        sp_s = float(seg["speech_start"])
        sp_e = float(seg["speech_end"])
        raw_s = (
            find_valley_zero_crossing(
                full_voice, SR, max(prev_end, sp_s - 0.30), sp_s
            )
            if sp_s > prev_end + 0.02
            else max(0.0, sp_s - 0.02)
        )
        raw_e = (
            find_valley_zero_crossing(
                full_voice, SR, sp_e, min(next_start, sp_e + 0.35)
            )
            if next_start > sp_e + 0.02
            else min(audio_duration, sp_e + 0.04)
        )
        piece = apply_cosine_fade(
            full_voice[int(round(raw_s * SR)) : int(round(raw_e * SR))],
            sr=SR,
        )
        words = _group_zh_words(seg_tokens, raw_s)

        # 烘焙语速扰动并同步缩放词级时间戳（保证阶段一看到的词表时间戳与实际音频 100% 一致）
        b_tempo = baked_tempos.get(sid, 1.0)
        if abs(b_tempo - 1.0) > 1e-4:
            piece = _bake_atempo(piece, b_tempo, slices_dir, sid)
            for w in words:
                w["clip_rel_start"] = round(float(w["clip_rel_start"]) / b_tempo, 3)
                w["clip_rel_end"] = round(float(w["clip_rel_end"]) / b_tempo, 3)

        # 烘焙音量扰动
        b_gain_db = baked_gains_db.get(sid, 0.0)
        if abs(b_gain_db) > 1e-4:
            scalar = 10.0 ** (b_gain_db / 20.0)
            piece = np.tanh(piece * scalar * 1.05) / 1.05 if b_gain_db > 0 else (piece * scalar)
            piece = piece.astype(np.float32, copy=False)

        wav_rel = f"03_turn_slices/turn_{int(sid):02d}_seg{sid}.wav"
        wav_abs = build_dir / wav_rel
        sf.write(str(wav_abs), piece, SR, subtype="PCM_16")
        wav_dur = round(len(piece) / SR, 3)

        gt_placed_start = round(raw_s, 3)
        shift = position_shifts.get(sid, 0.0)
        perturbed_start = round(max(0.0, gt_placed_start + shift), 3)
        speech_offset = words[0]["clip_rel_start"] if words else 0.04

        edl_clips.append(
            {
                "clip_id": sid,
                "seg_id": sid,
                "wav_path": wav_rel,
                "wav_total_dur": wav_dur,
                "source_in_sec": 0.0,
                "source_out_sec": wav_dur,
                "speech_offset_sec": round(speech_offset, 3),
                "orig_start": round(float(seg["speech_start"]), 3),
                "orig_end": round(float(seg["speech_end"]), 3),
                "orig_gap_after": round(float(seg.get("speech_gap_after") or seg.get("gap_after") or 0.0), 3),
                "placed_start": perturbed_start,
                "stage1_placed_start": perturbed_start,
                "anchor_word_idx": 0,
                "tempo": 1.0,
                "gain_db": 0.0,
                "status": "raw_1x",
                "zh": seg["zh"],
                "en": seg["zh"],
                "words": words,
            }
        )

        if shift != 0.0 or b_tempo != 1.0 or b_gain_db != 0.0:
            gt_records.append(
                {
                    "seg_id": sid,
                    "text": seg["zh"],
                    "gt_placed_start": gt_placed_start,
                    "gt_first_word_sec": round(float(seg["speech_start"]), 3),
                    "perturbed_placed_start": perturbed_start,
                    "injected_shift_sec": shift,
                    "injected_baked_tempo": b_tempo,
                    "injected_baked_gain_db": b_gain_db,
                }
            )

    edl = {
        "version": 2,
        "created_at": now_iso(),
        "build_dir": f"output/{build_name}",
        "audio_duration": audio_duration,
        "base_tempo": 1.0,
        "clips": edl_clips,
        "edit_history": [],
    }
    overlaps = find_edl_overlaps(edl)
    if overlaps:
        raise RuntimeError(f"注入扰动后意外产生初始重叠，请调整测试偏移量: {overlaps}")

    render = render_edl_audio(edl, project_dir, stage4_dir, build_dir=build_dir)
    sfx_path = project_dir / "media" / "track2_3_sfx.wav"
    duck_cfg = resolve_ducking_config(load_json(project_dir / "project.json"))
    mix = mix_voice_with_sfx(
        stage5_dir,
        render["voice_calibrated_wav"],
        render["voice_calibrated_mp3"],
        sfx_path=sfx_path,
        ducking=duck_cfg,
    )
    (stage6_dir / "final.srt").write_text(build_srt_from_edl(edl), encoding="utf-8")
    mux_final_mp4(
        project_dir / "media" / "video_only.mp4",
        mix["mix_wav"],
        stage6_dir / "final.mp4",
    )

    gt_manifest = {
        "created_at": now_iso(),
        "project_dir": str(project_dir),
        "build": build_name,
        "perturbations": gt_records,
    }
    gt_path = build_dir / "perturbation_ground_truth.json"
    atomic_write_json(gt_path, gt_manifest)
    return gt_manifest


def evaluate_results(project_dir: Path, build_name: str, gt_manifest: dict[str, Any]) -> str:
    review_dir = project_dir / "output" / build_name / "07_agent_review"
    qa = load_json(review_dir / "qa_report.json")
    refined_path = review_dir / "timeline_edl_refined.json"
    final_edl = (
        load_json(refined_path)
        if refined_path.is_file()
        else load_json(project_dir / "output" / build_name / "04_timeline_aligned" / "timeline_edl.json")
    )

    lines = [
        f"# 受控扰动实测对账报告 ({qa.get('model')})",
        "",
        f"- 总耗时：**`{qa.get('elapsed_sec')}s`**（阶段一视觉对轨 `{qa['stage1']['elapsed_sec']}s` | 阶段二听觉精调 `{qa['stage2']['elapsed_sec']}s`）",
        f"- 10fps 展开次数：`{qa.get('zoom_count')}` 次 -> `{qa.get('zoom_windows')}`",
        f"- 剪辑动作总数：`{qa.get('edit_count')}` 步（阶段一 `{qa['stage1']['edit_count']}` 步 + 阶段二 `{qa['stage2']['edit_count']}` 步）",
        f"- Tokens：阶段一 `{qa['stage1']['usage']}` | 阶段二 `{qa['stage2']['usage']}`",
        "",
        "## Ground-Truth 注入扰动 vs Agent 实际恢复对照表",
        "",
        "| 片段 ID | 台词摘录 | 注入扰动 | 原片真值参考 | Agent 精修后状态 | 恢复评估 |",
        "| :-: | :--- | :--- | :--- | :--- | :--- |",
    ]

    for item in gt_manifest["perturbations"]:
        sid = item["seg_id"]
        # 支持片段被拆分的情况（取同 seg_id 下的所有子片段）
        matched = [c for c in final_edl["clips"] if str(c.get("seg_id")) == sid]
        if not matched:
            continue
        c0 = matched[0]
        insp0 = edl_inspect_clip(final_edl, str(c0["clip_id"]))
        w0_sec = insp0["words"][0]["screen_start"] if insp0["words"] else c0["placed_start"]

        inj_desc = []
        gt_desc = []
        after_desc = []
        verdict = []

        if item["injected_shift_sec"] != 0.0:
            inj_desc.append(f"位置偏移 `{item['injected_shift_sec']:+.2f}s` (首词 `{round(item['gt_first_word_sec'] + item['injected_shift_sec'], 2)}s`)")
            gt_desc.append(f"原声首词 `{item['gt_first_word_sec']:.2f}s`")
            after_desc.append(f"首词 `{w0_sec:.2f}s` (`placed={c0['placed_start']:.2f}s`)")
            err = abs(w0_sec - item["gt_first_word_sec"])
            verdict.append(f"位置误差 `{err:.2f}s` ({'命中拉回' if err < abs(item['injected_shift_sec']) * 0.5 else '未充分拉回'})")

        if item["injected_baked_tempo"] != 1.0:
            inj_desc.append(f"烘焙倍速 `{item['injected_baked_tempo']:.2f}x`")
            gt_desc.append("自然语速 `1.00x`")
            after_desc.append(f"EDL tempo=`{c0['tempo']:.2f}x`")
            if item["injected_baked_tempo"] < 1.0 and c0["tempo"] > 1.01:
                verdict.append("准确识别过慢并提速")
            elif item["injected_baked_tempo"] > 1.0 and c0["tempo"] < 0.99:
                verdict.append("准确识别过快并减速")
            else:
                verdict.append("未调倍速或方向相反")

        if item["injected_baked_gain_db"] != 0.0:
            inj_desc.append(f"烘焙增益 `{item['injected_baked_gain_db']:+.1f}dB`")
            gt_desc.append("正常混音响度")
            after_desc.append(f"EDL gain=`{c0['gain_db']:+.1f}dB`")
            if item["injected_baked_gain_db"] < 0 and c0["gain_db"] > 1.5:
                verdict.append(f"准确识别过轻并抬升 `{c0['gain_db']:+.1f}dB`")
            elif item["injected_baked_gain_db"] > 0 and c0["gain_db"] < -1.5:
                verdict.append(f"准确识别过响并压低 `{c0['gain_db']:+.1f}dB`")
            else:
                verdict.append("未调增益或方向相反")

        short_txt = item["text"][:16] + ("…" if len(item["text"]) > 16 else "")
        lines.append(
            f"| `{sid}` | {short_txt} | {'；'.join(inj_desc)} | {'；'.join(gt_desc)} | "
            f"{'；'.join(after_desc)} | {'；'.join(verdict)} |"
        )

    report_md = "\n".join(lines) + "\n"
    eval_path = review_dir / "perturbation_eval_report.md"
    eval_path.write_text(report_md, encoding="utf-8")
    return report_md


def main() -> int:
    proj = ROOT / "projects" / "_tmp_perturb_eval"
    build = "perturb_v1"
    if proj.exists():
        shutil.rmtree(proj, ignore_errors=True)
    try:
        print(f"[eval] 1/2 构造受控扰动测试集: {proj} (build={build})...", flush=True)
        t0 = time.time()
        gt = prepare_perturbed_project(proj, build_name=build)
        print(
            f"[eval] 扰动素材就绪 ({time.time() - t0:.1f}s)，共注入 {len(gt['perturbations'])} 处受控扰动。",
            flush=True,
        )
        print("[eval] 2/2 启动 gemini-4-neon 渐进式两阶段剪辑 Agent 实测...", flush=True)
        res = run_editor_agent(proj, build_name=build, dry_run=False, force=True)
        print(f"[eval] Agent 完成: edits={res['edit_count']} | qa={res['qa_report_md']}", flush=True)
        scorecard = evaluate_results(proj, build, gt)
        print("\n" + scorecard, flush=True)
        return 0
    finally:
        if proj.exists():
            shutil.rmtree(proj, ignore_errors=True)


if __name__ == "__main__":
    raise SystemExit(main())
