from __future__ import annotations

import copy
import json
import math
import tempfile
import unittest
from pathlib import Path

import numpy as np
import soundfile as sf

from videodub.director_schema import DirectorLine, soft_warnings
from videodub.gemini_files import make_uploaded_part
from videodub.media import resolve_tool, run
from videodub.project import atomic_write_json, ensure_project
from videodub.tts_edl import (
    TEMPO_MAX,
    TEMPO_MIN,
    EdlError,
    build_initial_edl,
    clip_placed_end,
    compute_min_safe_tempo,
    edl_close_video_gap,
    edl_delete_clips,
    edl_delete_video_clip,
    edl_inspect_clip,
    edl_move_clip,
    edl_move_clips_batch,
    edl_move_video_clip,
    edl_reorder_video_clip,
    edl_reset_audio_params,
    edl_reset_segment,
    edl_reset_video_track,
    edl_set_gain,
    edl_set_tempo,
    edl_set_video_speed,
    edl_split_at_time,
    edl_split_clip,
    edl_split_video_at_time,
    edl_trim_clip,
    edl_trim_video_clip,
    edl_undo,
    find_edl_overlaps,
    has_custom_video_edits,
    render_edl_audio,
    video_clip_placed_end,
)
from videodub.tts_mix import (
    build_srt_from_edl,
    render_edl_deliverables,
    render_edl_sfx_wav,
    render_preview_window,
)
from videodub.tts_slice import slice_dialogue_turns

SR = 48000


def _clip(clip_id: str, start: float = 0.0) -> dict:
    return {
        "clip_id": clip_id,
        "seg_id": clip_id,
        "wav_path": f"{clip_id}.wav",
        "wav_total_dur": 2.0,
        "source_in_sec": 0.0,
        "source_out_sec": 2.0,
        "speech_offset_sec": 0.2,
        "orig_start": start,
        "orig_end": start + 2.0,
        "orig_gap_after": 0.85,
        "placed_start": start,
        "stage1_placed_start": start,
        "anchor_word_idx": 0,
        "tempo": 1.0,
        "gain_db": 0.0,
        "status": "raw_1x",
        "zh": "测试原声",
        "en": "Hello world.",
        "zh_cps": 3.0,
        "zh_rel_db": 1.0,
        "en_rms_db": -20.0,
        "en_rel_db": 0.0,
        "words": [
            {"idx": 0, "word": "Hello", "clip_rel_start": 0.2, "clip_rel_end": 0.6},
            {"idx": 1, "word": "world.", "clip_rel_start": 1.1, "clip_rel_end": 1.6},
        ],
    }


class SliceTest(unittest.TestCase):
    def test_absolute_slice_keeps_lead_and_tail(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            audio = np.zeros(SR * 2, dtype=np.float32)
            tone = 0.25 * np.sin(
                2 * math.pi * 220 * np.arange(int(0.85 * SR)) / SR
            )
            audio[int(0.25 * SR) : int(0.25 * SR) + len(tone)] = tone
            wav = root / "dialogue.wav"
            sf.write(str(wav), audio, SR, subtype="PCM_16")

            dialogue = {
                "batches": [
                    {
                        "index": 1,
                        "turns": [
                            {
                                "turn_index": 0,
                                "id": "1",
                                "start": 0.25,
                                "end": 1.1,
                                "gap_after": 0.4,
                                "zh": "测试",
                                "en": "Hi",
                                "zh_cps": 2.0,
                                "zh_rel_db": 0.0,
                                "note": "",
                            }
                        ],
                        "mp3_path": wav,
                        "meta": {
                            "alignment": {
                                "characters": ["H", " ", "i"],
                                "character_start_times_seconds": [0.25, 0.4, 0.4],
                                "character_end_times_seconds": [0.4, 0.4, 1.1],
                            },
                            "voice_segments": [
                                {
                                    "dialogue_input_index": 0,
                                    "start_time_seconds": 0.0,
                                    "end_time_seconds": 2.0,
                                    "character_start_index": 0,
                                    "character_end_index": 3,
                                }
                            ],
                        },
                    }
                ]
            }
            out = root / "out"
            result = slice_dialogue_turns(dialogue, out)
            self.assertEqual(len(result["clips"]), 1)
            clip = result["clips"][0]
            self.assertGreaterEqual(clip["speech_offset_sec"], 0.05)
            self.assertGreater(clip["wav_total_dur"], 0.9)
            self.assertTrue((out / clip["wav_path"]).is_file())

    def test_valley_zero_crossing_prevents_next_turn_bleed(self) -> None:
        """当 ElevenLabs vs_end 偏晚切进下一句辅音起音、且句末标点带长尾巴时，寻谷算法应切在真实静音谷底。"""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            audio = np.zeros(SR * 4, dtype=np.float32)
            # Turn 1 真实发声 0.20~1.00s，静音谷 1.00~1.35s，Turn 2 真实发声提前在 1.35s 开始，但官方 vs 边界标在 1.45s！
            t1 = 0.3 * np.sin(2 * math.pi * 220 * np.arange(int(0.80 * SR)) / SR)
            t2 = 0.3 * np.sin(2 * math.pi * 330 * np.arange(int(0.80 * SR)) / SR)
            audio[int(0.20 * SR) : int(1.00 * SR)] = t1
            audio[int(1.35 * SR) : int(2.15 * SR)] = t2
            wav = root / "bleed.wav"
            sf.write(str(wav), audio, SR, subtype="PCM_16")

            dialogue = {
                "batches": [
                    {
                        "index": 1,
                        "turns": [
                            {"turn_index": 0, "id": "1", "start": 0.2, "end": 1.0, "gap_after": 0.4, "zh": "一", "en": "Crack.", "zh_cps": 2.0, "zh_rel_db": 0.0, "note": ""},
                            {"turn_index": 1, "id": "2", "start": 1.4, "end": 2.2, "gap_after": 0.4, "zh": "二", "en": "This", "zh_cps": 2.0, "zh_rel_db": 0.0, "note": ""},
                        ],
                        "mp3_path": wav,
                        "meta": {
                            "alignment": {
                                # 注意 '.' 被标到了 1.45s（膨胀越过了 Turn 2 的 1.35s 真实起音！）
                                "characters": list("Crack.This"),
                                "character_start_times_seconds": [0.20, 0.35, 0.50, 0.65, 0.80, 1.00, 1.45, 1.55, 1.75, 1.95],
                                "character_end_times_seconds":   [0.35, 0.50, 0.65, 0.80, 1.00, 1.45, 1.55, 1.75, 1.95, 2.15],
                            },
                            "voice_segments": [
                                {"dialogue_input_index": 0, "start_time_seconds": 0.0, "end_time_seconds": 1.45, "character_start_index": 0, "character_end_index": 6},
                                {"dialogue_input_index": 1, "start_time_seconds": 1.45, "end_time_seconds": 2.50, "character_start_index": 6, "character_end_index": 10},
                            ],
                        },
                    }
                ]
            }
            out = root / "out"
            res = slice_dialogue_turns(dialogue, out)
            w1, _ = sf.read(str(out / res["clips"][0]["wav_path"]), dtype="float32")
            w2, _ = sf.read(str(out / res["clips"][1]["wav_path"]), dtype="float32")
            # Turn 1 末尾 30ms 必须是纯静音（无 Turn 2 串音），且 Turn 2 完整保住了 0.80s 正弦能量！
            tail1_rms = float(np.sqrt(np.mean(np.square(w1[-int(0.03 * SR) :]))))
            self.assertLess(tail1_rms, 1e-4)
            active2_sec = np.count_nonzero(np.abs(w2) > 0.02) / SR
            self.assertGreater(active2_sec, 0.75)


class EdlOpsTest(unittest.TestCase):
    def _edl(self) -> dict:
        clips = [_clip("1", 1.0), _clip("2", 4.0)]
        return {
            "version": 2,
            "build_dir": "output/demo",
            "audio_duration": 10.0,
            "base_tempo": 1.0,
            "clips": clips,
            "edit_history": [],
        }

    def test_initial_edl_never_auto_stretches_tempo(self) -> None:
        # Clip 1 is 3.5s long inside a 1.5s original slot -> must stay 1.0x and nudge Clip 2!
        seed1 = _clip("1", 1.0)
        seed1["wav_total_dur"] = 3.5
        seed1["orig_end"] = 2.5
        seed2 = _clip("2", 2.6)
        edl = build_initial_edl(
            [seed1, seed2], build_dir="output/demo", audio_duration=10.0
        )
        self.assertEqual(edl["clips"][0]["tempo"], 1.0)
        self.assertEqual(edl["clips"][1]["tempo"], 1.0)
        self.assertEqual(find_edl_overlaps(edl), [])

    def test_inspect_split_move_anchor_tempo_bounds_and_overlap_guard(self) -> None:
        self.assertEqual((TEMPO_MIN, TEMPO_MAX), (0.90, 1.10))
        edl = self._edl()
        initial = copy.deepcopy(edl)

        # Anchor word idx=1 ("world." at clip_rel_start=1.1) -> align to screen 2.50s => placed_start = 1.40s
        moved = edl_move_clip(
            edl, "1", 1.40, anchor_word_idx=1, reason="align world to 2.50s"
        )
        self.assertEqual(moved["anchor_word_screen_sec"], 2.50)

        # Tempo bounds strictly locked to 0.90..1.10
        with self.assertRaises(EdlError):
            edl_set_tempo(edl, "1", 1.15)
        with self.assertRaises(EdlError):
            edl_set_tempo(edl, "1", 0.88)

        # Preserving anchor keeps word #1 pinned at 2.50s even after tempo=1.08x!
        edl_set_tempo(edl, "1", 1.08, preserve_anchor=True, prevent_overlap=True)
        after_words = edl_inspect_clip(edl, "1")["words"]
        self.assertAlmostEqual(after_words[1]["screen_start"], 2.50, places=2)

        # Reset audio params restores tempo=1.0 and stage1_placed_start=1.40
        edl_reset_audio_params(edl, "1", reason="undo tempo")
        self.assertEqual(edl["clips"][0]["tempo"], 1.0)
        self.assertEqual(edl["clips"][0]["placed_start"], 1.40)

        # Move clip 2 tightly to 3.45s (only 0.05s gap after clip 1 ending at 3.40s)
        edl_move_clip(edl, "2", 3.45, reason="tight neighbor")
        min_safe = compute_min_safe_tempo(edl, "1", preserve_anchor=True)
        self.assertGreater(min_safe, 0.90)
        with self.assertRaises(EdlError):
            edl_set_tempo(
                edl, "1", 0.90, preserve_anchor=True, prevent_overlap=True
            )

        # Split & reset segment
        left, right = edl_split_clip(edl, "1", 1, reason="split")
        self.assertEqual((left, right), ("1a", "1b"))
        edl_reset_segment(edl, initial, "1", reason="rollback")
        self.assertEqual(len(edl["clips"]), 2)

    def test_render_srt_and_clean_preview_window(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            project = root / "proj"
            build = project / "output" / "demo"
            media_dir = project / "media"
            build.mkdir(parents=True)
            media_dir.mkdir(parents=True)

            for name in ("1.wav", "2.wav"):
                audio = 0.2 * np.sin(
                    2 * math.pi * 220 * np.arange(SR * 2) / SR
                )
                sf.write(str(build / name), audio.astype(np.float32), SR, subtype="PCM_16")

            sfx = 0.05 * np.sin(2 * math.pi * 110 * np.arange(SR * 8) / SR)
            sfx_stereo = np.column_stack([sfx, sfx]).astype(np.float32)
            sf.write(str(media_dir / "sfx.wav"), sfx_stereo, SR, subtype="PCM_16")

            video_path = media_dir / "video_only.mp4"
            ffmpeg = resolve_tool("ffmpeg")
            run(
                [
                    ffmpeg,
                    "-y",
                    "-hide_banner",
                    "-nostdin",
                    "-f",
                    "lavfi",
                    "-i",
                    "color=c=black:s=320x240:r=10:d=8",
                    "-c:v",
                    "libx264",
                    "-pix_fmt",
                    "yuv420p",
                    str(video_path),
                ],
                timeout=60,
            )
            proj_doc = ensure_project(project)
            proj_doc["media"] = {
                "video_only": {"path": "media/video_only.mp4", "duration": 8.0},
                "track2_3_sfx": {"path": "media/sfx.wav", "duration": 8.0},
            }
            atomic_write_json(project / "project.json", proj_doc)

            edl = self._edl()
            edl["audio_duration"] = 8.0
            edl_set_tempo(edl, "2", 1.08, reason="check stretch cleanup")
            stage4 = build / "04_timeline_aligned"
            rendered = render_edl_audio(edl, project, stage4, build_dir=build)
            self.assertTrue(rendered["voice_calibrated_wav"].is_file())
            stretch_files = [p.name for p in (stage4 / "stretched_turns").glob("*.wav")]
            self.assertEqual(stretch_files, ["2_1.08x.wav"])

            srt = build_srt_from_edl(edl)
            self.assertIn("Hello world.", srt)

            preview_dir = build / "07_agent_review" / "previews"
            out_preview = preview_dir / "win.mp4"
            render_preview_window(
                project, edl, 0.8, 3.2, out_preview, fps=5, build_dir=build
            )
            self.assertTrue(out_preview.is_file())
            self.assertFalse((preview_dir / "_preview_render").exists())

    def test_split_auto_trims_ultra_low_silence_and_preserves_quiet_breath(self) -> None:
        """截断音频后仅自动抹除极低静音区（<-56dBFS），轻声尾气（-42dBFS）绝不被误切，且右段屏幕时间不变以便拉近停顿。"""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            n = int(2.2 * SR)
            t = np.arange(n) / SR
            wav = np.zeros(n, dtype=np.float32)
            # Word 1 主发声 0.15~0.65s (-12 dBFS)
            s1, e1 = int(0.15 * SR), int(0.65 * SR)
            wav[s1:e1] = (0.25 * np.sin(2 * math.pi * 220 * t[s1:e1])).astype(np.float32)
            # 轻声尾气/辅音衰减 0.65~0.78s (约 -42 dBFS -> linear ~0.008，必须完整保留！)
            s2, e2 = int(0.65 * SR), int(0.78 * SR)
            wav[s2:e2] = (0.008 * np.sin(2 * math.pi * 600 * t[s2:e2])).astype(np.float32)
            # 0.78~1.35s 极低静音（约 -74 dBFS 底噪 -> 应被自动抹除！）
            s3, e3 = int(0.78 * SR), int(1.35 * SR)
            wav[s3:e3] = (0.0002 * np.sin(2 * math.pi * 100 * t[s3:e3])).astype(np.float32)
            # Word 2 主发声 1.35~1.85s
            s4, e4 = int(1.35 * SR), int(1.85 * SR)
            wav[s4:e4] = (0.25 * np.sin(2 * math.pi * 330 * t[s4:e4])).astype(np.float32)
            sf.write(str(root / "c1.wav"), wav, SR, subtype="PCM_16")

            clip = _clip("1", 1.0)
            clip["wav_path"] = "c1.wav"
            clip["wav_total_dur"] = 2.2
            clip["source_out_sec"] = 2.2
            clip["words"] = [
                {"idx": 0, "word": "Hello", "clip_rel_start": 0.15, "clip_rel_end": 0.65},
                {"idx": 1, "word": "world.", "clip_rel_start": 1.35, "clip_rel_end": 1.85},
            ]
            edl = {
                "version": 2,
                "build_dir": "output/demo",
                "audio_duration": 6.0,
                "base_tempo": 1.0,
                "clips": [clip],
                "edit_history": [],
            }
            orig_w2_screen = edl_inspect_clip(edl, "1")["words"][1]["screen_start"]

            left_id, right_id = edl_split_at_time(edl, "1", 2.05, wav_root=root)
            self.assertEqual((left_id, right_id), ("1a", "1b"))
            left_c, right_c = edl["clips"][0], edl["clips"][1]

            # 1. 左尾保留了 0.65~0.78s 的 -42dBFS 轻声气口 + 保护余量，同时抹除了 0.81s 之后的极低静音
            self.assertGreaterEqual(left_c["source_out_sec"], 0.78)
            self.assertLess(left_c["source_out_sec"], 0.90)
            # 2. 右头抹除了 1.32s 之前的极低静音，并保留了起音保护余量
            self.assertGreater(right_c["source_in_sec"], 1.20)
            self.assertLessEqual(right_c["source_in_sec"], 1.35)
            # 3. 拆分后右段实词屏幕时间完全保持原样，且两段之间自动出现可收紧的空白间距！
            new_w2_screen = edl_inspect_clip(edl, "1b")["words"][0]["screen_start"]
            self.assertAlmostEqual(new_w2_screen, orig_w2_screen, places=2)
            self.assertGreater(right_c["placed_start"] - clip_placed_end(left_c), 0.30)

            # 4. 撤销完整恢复
            edl_undo(edl)
            self.assertEqual(len(edl["clips"]), 1)
            self.assertEqual(edl["clips"][0]["clip_id"], "1")

    def test_video_track_ops_bound_sfx_and_ffmpeg_render(self) -> None:
        """验证视频轨截断/移动/删除/加速（含波纹与消除空隙）+ 自动绑定游戏音效 + 统一渲染成片。"""
        from videodub.media import probe, probe_duration

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            project = root / "proj"
            build = project / "output" / "demo"
            media_dir = project / "media"
            build.mkdir(parents=True)
            media_dir.mkdir(parents=True)

            # 制作 6 秒测试视频、双声道游戏音效及 1 条英文配音切片
            tone = (0.2 * np.sin(2 * math.pi * 220 * np.arange(SR * 2) / SR)).astype(np.float32)
            sf.write(str(build / "1.wav"), tone, SR, subtype="PCM_16")

            sfx = (0.08 * np.sin(2 * math.pi * 140 * np.arange(SR * 6) / SR)).astype(np.float32)
            sf.write(str(media_dir / "sfx.wav"), np.column_stack([sfx, sfx]), SR, subtype="PCM_16")

            ffmpeg = resolve_tool("ffmpeg")
            video_path = media_dir / "video_only.mp4"
            run(
                [
                    ffmpeg,
                    "-y",
                    "-hide_banner",
                    "-nostdin",
                    "-f",
                    "lavfi",
                    "-i",
                    "color=c=blue:s=320x240:r=15:d=6",
                    "-c:v",
                    "libx264",
                    "-pix_fmt",
                    "yuv420p",
                    str(video_path),
                ],
                timeout=60,
            )
            proj_doc = ensure_project(project)
            proj_doc["media"] = {
                "video_only": {"path": "media/video_only.mp4", "duration": 6.0},
                "track2_3_sfx": {"path": "media/sfx.wav", "duration": 6.0},
            }
            atomic_write_json(project / "project.json", proj_doc)

            edl = {
                "version": 2,
                "build_dir": "output/demo",
                "audio_duration": 6.0,
                "base_tempo": 1.0,
                "clips": [_clip("1", 0.5)],
                "edit_history": [],
            }
            self.assertFalse(has_custom_video_edits(edl))

            # 1. 在 2.0s 和 4.0s 截断为 3 段：v1a [0..2], v1ba [2..4], v1bb [4..6]
            l1, r1 = edl_split_video_at_time(edl, 2.0, source_duration=6.0)
            self.assertEqual((l1, r1), ("v1a", "v1b"))
            l2, r2 = edl_split_video_at_time(edl, 4.0, vclip_id="v1b", source_duration=6.0)
            self.assertEqual((l2, r2), ("v1ba", "v1bb"))
            self.assertTrue(has_custom_video_edits(edl))

            # 2. 删除中间段 v1ba（不波纹 -> 留下 2s 空隙），再点击消除空隙
            edl_delete_video_clip(edl, "v1ba", ripple=False, source_duration=6.0)
            self.assertEqual([v["vclip_id"] for v in edl["video_clips"]], ["v1a", "v1bb"])
            self.assertAlmostEqual(edl["video_clips"][1]["placed_start"], 4.0, places=2)
            edl_close_video_gap(edl, "v1bb", ripple=True, source_duration=6.0)
            self.assertAlmostEqual(edl["video_clips"][1]["placed_start"], 2.0, places=2)

            # 3. 将 v1a 加速 2.0x 并波纹前移 v1bb（总视频长度从 4.0s 变为 1.0 + 2.0 = 3.0s）
            edl_set_video_speed(edl, "v1a", 2.0, ripple=True, source_duration=6.0)
            self.assertAlmostEqual(video_clip_placed_end(edl["video_clips"][0]), 1.0, places=2)
            self.assertAlmostEqual(edl["video_clips"][1]["placed_start"], 1.0, places=2)
            self.assertAlmostEqual(video_clip_placed_end(edl["video_clips"][1]), 3.0, places=2)

            # 4. 移动与裁切后可连续撤销回退
            edl_move_video_clip(edl, "v1bb", 1.2, prevent_overlap=True, source_duration=6.0)
            self.assertAlmostEqual(edl["video_clips"][1]["placed_start"], 1.2, places=2)
            edl_trim_video_clip(edl, "v1bb", new_source_out=5.8, source_duration=6.0)
            edl_undo(edl)  # 撤销 trim
            edl_undo(edl)  # 撤销 move
            self.assertAlmostEqual(edl["video_clips"][1]["placed_start"], 1.0, places=2)

            # 5. 通过全项目唯一渲染入口 render_edl_deliverables 渲染编辑后的视频 + 同步绑定变速的 SFX + 闪避混音
            out_dir = build / "08_manual_edit"
            delivered = render_edl_deliverables(
                project,
                edl,
                build_dir=build,
                voice_dir=out_dir,
                mix_dir=out_dir / "mix",
                srt_path=out_dir / "final.srt",
                final_mp4=out_dir / "final.mp4",
                export_mp4=True,
            )
            self.assertTrue(delivered["video_edited"])
            self.assertIsNotNone(delivered["sfx_only_mp3"])
            self.assertTrue((out_dir / "mix" / "sfx_only.mp3").is_file())
            self.assertFalse((out_dir / "mix" / "sfx_edited.wav").exists())
            self.assertTrue(delivered["final_mp4"].is_file())
            mp4_dur = probe_duration(probe(delivered["final_mp4"]))
            self.assertGreater(mp4_dur, 2.7)
            self.assertLess(mp4_dur, 3.4)

            # 6. 重置视频轨恢复原长
            edl_reset_video_track(edl, source_duration=6.0)
            self.assertFalse(has_custom_video_edits(edl, source_duration=6.0))

    def test_magnetic_delete_reorder_trim_link_audio_and_batch_move(self) -> None:
        """验证磁性删开头/换位/裁头联动配音轨、批量平移配音及单步全轨撤销。"""
        edl = {
            "version": 2,
            "build_dir": "output/demo",
            "audio_duration": 10.0,
            "base_tempo": 1.0,
            "clips": [_clip("1", 2.5), _clip("2", 6.5)],
            "edit_history": [],
        }
        # 切分成 3 段视频：[0..2] v1a, [2..6] v1ba, [6..10] v1bb
        edl_split_video_at_time(edl, 2.0, source_duration=10.0)
        edl_split_video_at_time(edl, 6.0, vclip_id="v1b", source_duration=10.0)

        # 1. 删除开头 v1a [0..2] 且开启磁性联动：视频整体左吸回 0.00s，两条配音同步左移 2.0s！
        res_del = edl_delete_video_clip(
            edl, "v1a", ripple=True, link_audio=True, source_duration=10.0
        )
        self.assertEqual(res_del["linked_audio_moved"], 2)
        self.assertAlmostEqual(edl["video_clips"][0]["placed_start"], 0.0, places=2)
        self.assertAlmostEqual(edl["clips"][0]["placed_start"], 0.5, places=2)
        self.assertAlmostEqual(edl["clips"][1]["placed_start"], 4.5, places=2)

        # 2. 一次撤销同时恢复视频与配音两条轨！
        edl_undo(edl)
        self.assertEqual(len(edl["video_clips"]), 3)
        self.assertAlmostEqual(edl["clips"][0]["placed_start"], 2.5, places=2)
        self.assertAlmostEqual(edl["clips"][1]["placed_start"], 6.5, places=2)

        # 3. 视频换位：把最后一段 v1bb [6..10] 拖到第 0 位，原本落在其内的 clip #2 (6.5s) 同步跟到 0.5s！
        res_reo = edl_reorder_video_clip(edl, "v1bb", 0, link_audio=True, source_duration=10.0)
        self.assertEqual(res_reo["order"], ["v1bb", "v1a", "v1ba"])
        self.assertEqual(edl["clips"][0]["clip_id"], "2")
        self.assertAlmostEqual(edl["clips"][0]["placed_start"], 0.5, places=2)
        edl_undo(edl)
        self.assertEqual([v["vclip_id"] for v in edl["video_clips"]], ["v1a", "v1ba", "v1bb"])
        self.assertEqual(edl["clips"][0]["clip_id"], "1")

        # 4. 磁性裁切片头：裁掉 v1a 前 1.0s，视频保持 0.00s，两条配音同步前移 1.0s
        edl_trim_video_clip(
            edl, "v1a", new_source_in=1.0, ripple=True, link_audio=True, source_duration=10.0
        )
        self.assertAlmostEqual(edl["video_clips"][0]["placed_start"], 0.0, places=2)
        self.assertAlmostEqual(edl["clips"][0]["placed_start"], 1.5, places=2)
        self.assertAlmostEqual(edl["clips"][1]["placed_start"], 5.5, places=2)

        # 5. 批量平移多条配音 + 单步撤销
        res_b = edl_move_clips_batch(edl, ["1", "2"], 0.5)
        self.assertEqual(res_b["moved_count"], 2)
        self.assertAlmostEqual(edl["clips"][0]["placed_start"], 2.0, places=2)
        self.assertAlmostEqual(edl["clips"][1]["placed_start"], 6.0, places=2)
        edl_undo(edl)
        self.assertAlmostEqual(edl["clips"][0]["placed_start"], 1.5, places=2)

    def test_delete_audio_clips_syncs_reroll_context_and_supports_undo(self) -> None:
        """删除配音片段（及移动改序）后，重抽夹心上下文自动按最新时间轴邻接片段同步，且支持单步撤销。"""
        from videodub.tts_reroll import neighbor_context_for_clip

        c1 = _clip("1", 0.5)
        c1["en"] = "First line."
        c2 = _clip("2", 3.0)
        c2["en"] = "Middle deleted."
        c3 = _clip("3", 6.0)
        c3["en"] = "Third line."
        edl = {
            "version": 2,
            "build_dir": "output/demo",
            "audio_duration": 10.0,
            "base_tempo": 1.0,
            "clips": [c1, c2, c3],
            "edit_history": [],
        }

        # 删除中间的 #2 -> #3 的重抽前文必须自动变成 #1 ("First line.")，#1 的后文自动变成 #3 ("Third line.")
        res = edl_delete_clips(edl, ["2"])
        self.assertEqual(res["deleted_clip_ids"], ["2"])
        self.assertEqual(len(edl["clips"]), 2)
        prev3, next3, _, p3_c, _ = neighbor_context_for_clip(edl, "3")
        self.assertEqual(prev3, "First line.")
        self.assertEqual(p3_c["clip_id"], "1")
        self.assertIsNone(next3)
        prev1, next1, _, _, n1_c = neighbor_context_for_clip(edl, "1")
        self.assertIsNone(prev1)
        self.assertEqual(next1, "Third line.")
        self.assertEqual(n1_c["clip_id"], "3")

        # 拖动 #3 到 #1 前面 -> 重抽上下文按 placed_start 顺序同步切换
        edl_move_clip(edl, "3", 0.1)
        prev1_re, next1_re, _, p1_c, _ = neighbor_context_for_clip(edl, "1")
        self.assertEqual(prev1_re, "Third line.")
        self.assertEqual(p1_c["clip_id"], "3")
        self.assertIsNone(next1_re)

        # 连续撤销两次（先撤销移动，再撤销删除）-> 完整恢复 3 条片段
        edl_undo(edl)
        edl_undo(edl)
        self.assertEqual([c["clip_id"] for c in edl["clips"]], ["1", "2", "3"])
        prev3_back, _, _, _, _ = neighbor_context_for_clip(edl, "3")
        self.assertEqual(prev3_back, "Middle deleted.")

    def test_separated_track2_sfx_and_independent_track3_bgm_render(self) -> None:
        """验证音轨 2（游戏音效）绑定视频轨，音轨 3（BGM）独立左对齐 0.00s 连续不跳变。"""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            n = int(4.0 * SR)
            t = np.arange(n) / SR
            # 音轨 2 SFX 仅在 [2..4s] 有声音
            sfx = np.zeros((n, 2), dtype=np.float32)
            sfx[int(2.0 * SR) :, 0] = 0.25 * np.sin(2 * math.pi * 800 * t[int(2.0 * SR) :])
            sfx[int(2.0 * SR) :, 1] = sfx[int(2.0 * SR) :, 0]
            # 音轨 3 BGM 仅在 [0..2s] 有声音（用于验证即使删了视频前 2 秒，BGM 依然从 0.00s 正常播放！）
            bgm = np.zeros((n, 2), dtype=np.float32)
            bgm[: int(2.0 * SR), 0] = 0.20 * np.sin(2 * math.pi * 120 * t[: int(2.0 * SR)])
            bgm[: int(2.0 * SR), 1] = bgm[: int(2.0 * SR), 0]

            sfx_p = root / "track2_sfx.wav"
            bgm_p = root / "track3_bgm.wav"
            out_p = root / "sfx_edited.wav"
            sf.write(str(sfx_p), sfx, SR, subtype="PCM_16")
            sf.write(str(bgm_p), bgm, SR, subtype="PCM_16")

            edl = {
                "version": 2,
                "build_dir": "output/demo",
                "audio_duration": 4.0,
                "clips": [],
                "video_clips": [
                    {"vclip_id": "v1b", "source_in_sec": 2.0, "source_out_sec": 4.0, "placed_start": 0.0, "speed": 1.0}
                ],
                "edit_history": [],
            }
            render_edl_sfx_wav(edl, sfx_p, out_p, target_duration=2.0, bgm_path=bgm_p)
            mixed, _ = sf.read(str(out_p), dtype="float32")
            # 0.5~1.5s 内应同时包含移过来的 SFX(800Hz) 与左对齐原位 BGM(120Hz) 的叠加能量！
            win = mixed[int(0.5 * SR) : int(1.5 * SR), 0]
            rms = float(np.sqrt(np.mean(np.square(win))))
            self.assertGreater(rms, 0.20)


class ProgressiveTwoStageAgentTest(unittest.TestCase):
    def test_progressive_tool_isolation_zoom_uri_and_full_pipeline(self) -> None:
        from pydantic_ai import RunContext, UploadedFile
        from pydantic_ai.exceptions import UnexpectedModelBehavior
        from pydantic_ai.messages import ModelMessage, ModelResponse, ToolCallPart
        from pydantic_ai.models.function import AgentInfo, FunctionModel
        from pydantic_ai.models.test import TestModel
        from pydantic_ai.usage import RunUsage

        from videodub.editor_agent import (
            EditorDeps,
            build_stage1_visual_ledger,
            build_stage2_audio_ledger,
            create_audio_polish_agent,
            create_visual_sync_agent,
            run_editor_agent,
        )

        with tempfile.TemporaryDirectory() as tmp:
            project = Path(tmp) / "proj"
            build = project / "output" / "demo"
            stage4 = build / "04_timeline_aligned"
            media_dir = project / "media"
            review = build / "07_agent_review"
            for d in (stage4, media_dir, review):
                d.mkdir(parents=True, exist_ok=True)

            edl = {
                "version": 2,
                "build_dir": "output/demo",
                "audio_duration": 8.0,
                "clips": [_clip("1", 1.0), _clip("2", 4.5)],
                "edit_history": [],
            }
            # 1. Verify Stage 1 upfront ledger includes full word-level timestamps & clip_offset
            s1_ledger = build_stage1_visual_ledger(edl)
            self.assertEqual(len(s1_ledger["clips"][0]["words"]), 2)
            self.assertIn("clip_offset", s1_ledger["clips"][0]["words"][1])
            self.assertEqual(s1_ledger["clips"][0]["words"][1]["screen"], [2.1, 2.6])

            # 2. Verify progressive tool isolation between Stage 1 and Stage 2!
            s1_agent = create_visual_sync_agent(TestModel(), guide="stage1")
            s2_agent = create_audio_polish_agent(TestModel(), guide="stage2")
            self.assertEqual(
                set(s1_agent._function_toolset.tools),
                {
                    "zoom_video_10fps",
                    "move_clip",
                    "split_clip_at_word",
                    "trim_clip",
                    "inspect_clip",
                    "reset_segment",
                },
            )
            self.assertEqual(
                set(s2_agent._function_toolset.tools),
                {
                    "set_clip_tempo",
                    "set_clip_gain",
                    "reset_audio_params",
                },
            )

            # 3. Verify UploadedFile URI + 1fps initial vs 10fps zoom_video_10fps metadata
            fake_uri = "https://generativelanguage.googleapis.com/v1beta/files/vid123"
            p_init = make_uploaded_part(
                fake_uri, media_type="video/mp4", vendor_metadata={"fps": 1}
            )
            self.assertIsInstance(p_init, UploadedFile)
            self.assertEqual(p_init.vendor_metadata, {"fps": 1})

            deps_uri = EditorDeps(
                project_dir=project,
                build_dir=build,
                review_dir=review,
                edl=copy.deepcopy(edl),
                video_file_uri=fake_uri,
            )
            ctx_uri = RunContext(deps=deps_uri, model=TestModel(), usage=RunUsage())
            zoom_ret = s1_agent._function_toolset.tools["zoom_video_10fps"].function(
                ctx_uri, 1.0, 4.0
            )
            zoom_part = zoom_ret.content[1]
            self.assertIsInstance(zoom_part, UploadedFile)
            self.assertEqual(
                zoom_part.vendor_metadata,
                {"start_offset": "1.00s", "end_offset": "4.00s", "fps": 10},
            )

            # 4. Verify Stage 1 output_validator blocks negative-gap overlaps
            deps_bad = EditorDeps(
                project_dir=project,
                build_dir=build,
                review_dir=review,
                edl=copy.deepcopy(edl),
                dry_run=False,
            )
            edl_move_clip(deps_bad.edl, "1", 4.0, reason="force overlap with 2")
            no_tool_s1 = create_visual_sync_agent(
                TestModel(call_tools=[]), guide="stage1"
            )
            with self.assertRaises(UnexpectedModelBehavior):
                no_tool_s1.run_sync("视觉对轨", deps=deps_bad)

            # 5. End-to-end 2-stage pipeline execution (10fps timecode video + Stage 1 move + Stage 2 tempo/gain + final MP4/SRT)
            for name in ("1.wav", "2.wav"):
                tone = 0.2 * np.sin(2 * math.pi * 220 * np.arange(SR * 2) / SR)
                sf.write(str(build / name), tone.astype(np.float32), SR, subtype="PCM_16")
            atomic_write_json(stage4 / "timeline_edl.json", edl)

            ffmpeg = resolve_tool("ffmpeg")
            run(
                [
                    ffmpeg,
                    "-y",
                    "-hide_banner",
                    "-nostdin",
                    "-f",
                    "lavfi",
                    "-i",
                    "color=c=navy:s=270x480:r=15:d=8",
                    "-c:v",
                    "libx264",
                    "-pix_fmt",
                    "yuv420p",
                    str(media_dir / "video_only.mp4"),
                ],
                timeout=60,
            )
            proj_doc = ensure_project(project)
            proj_doc["media"] = {
                "video_only": {"path": "media/video_only.mp4", "duration": 8.0},
            }
            atomic_write_json(project / "project.json", proj_doc)

            s2_ledger = build_stage2_audio_ledger(edl, {})
            self.assertIn("min_safe_tempo", s2_ledger["clips"][0])

            s1_step = {"n": 0}
            s2_step = {"n": 0}

            def _mock_s1(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
                s1_step["n"] += 1
                if s1_step["n"] == 1:
                    return ModelResponse(
                        parts=[
                            ToolCallPart(
                                tool_name="zoom_video_10fps",
                                args={"start_sec": 0.8, "end_sec": 3.2},
                            ),
                            ToolCallPart(
                                tool_name="move_clip",
                                args={
                                    "clip_id": "1",
                                    "new_placed_start": 1.15,
                                    "anchor_word_idx": 1,
                                    "reason": "关键实词 world 对齐 2.25s 关键帧",
                                },
                            ),
                        ]
                    )
                out_tool = info.output_tools[0].name
                return ModelResponse(
                    parts=[
                        ToolCallPart(
                            tool_name=out_tool,
                            args={
                                "overall_sync_verdict": "tight",
                                "sync_summary": "片段 #1 关键实词已对齐 2.25s",
                                "sync_issues": [
                                    {
                                        "seg_id": "1",
                                        "time_range": "1.15-3.15s",
                                        "severity": "minor",
                                        "observation": "world 偏早 0.15s",
                                        "ledger_root_cause": "orig 2.10s vs frame 2.25s",
                                        "action_taken_or_suggested": "move_clip(1, 1.15, anchor_word_idx=1)",
                                    }
                                ],
                            },
                        )
                    ]
                )

            def _mock_s2(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
                s2_step["n"] += 1
                if s2_step["n"] == 1:
                    return ModelResponse(
                        parts=[
                            ToolCallPart(
                                tool_name="set_clip_tempo",
                                args={
                                    "clip_id": "1",
                                    "tempo": 1.05,
                                    "reason": "稍微收紧拖沓尾音",
                                },
                            ),
                            ToolCallPart(
                                tool_name="set_clip_gain",
                                args={
                                    "clip_id": "2",
                                    "gain_db": 3.0,
                                    "reason": "轻声句抬高 +3dB",
                                },
                            ),
                        ]
                    )
                out_tool = info.output_tools[0].name
                return ModelResponse(
                    parts=[
                        ToolCallPart(
                            tool_name=out_tool,
                            args={
                                "audio_polish_summary": "听感松弛自然",
                                "polished_segments": [
                                    {
                                        "seg_id": "2",
                                        "time_range": "4.50-6.50s",
                                        "issue_type": "volume",
                                        "severity": "minor",
                                        "observation": "听感偏轻",
                                        "ledger_root_cause": "rel_db 偏低",
                                        "action_taken_or_suggested": "set_clip_gain(2, +3.0dB)",
                                    }
                                ],
                                "unnatural_segments": [
                                    {
                                        "seg_id": "99",
                                        "time_range": "7.00-7.80s",
                                        "text": "Sample unnatural line",
                                        "category": "fake_hype",
                                        "reason": "情绪假嗨，不做语速音量硬修，建议重抽 TTS",
                                    }
                                ],
                            },
                        )
                    ]
                )

            res = run_editor_agent(
                project,
                build_name="demo",
                dry_run=False,
                force=True,
                stage1_model=FunctionModel(_mock_s1),
                stage2_model=FunctionModel(_mock_s2),
            )
            self.assertEqual(res["zoom_count"], 1)
            self.assertEqual(res["edit_count"], 3)
            self.assertTrue(Path(res["visual_timecode_mp4"]).is_file())
            self.assertTrue(Path(res["unnatural_segments_md"]).is_file())
            self.assertTrue(Path(res["unnatural_segments_json"]).is_file())
            self.assertTrue(Path(res["artifacts"]["stage1_mix_mp3"]).is_file())
            self.assertTrue(Path(res["artifacts"]["refined_mp4"]).is_file())
            self.assertTrue(Path(res["artifacts"]["refined_srt"]).is_file())

            refined_edl = json.loads(
                Path(res["artifacts"]["timeline_edl_refined"]).read_text(encoding="utf-8")
            )
            # Anchor word #1 ("world.") must STILL sit at 2.25s after Stage 2 tempo=1.05x!
            w1_screen = edl_inspect_clip(refined_edl, "1")["words"][1]["screen_start"]
            self.assertAlmostEqual(w1_screen, 2.25, places=2)


class DirectorTagAuditTest(unittest.TestCase):
    def test_chinese_tag_rules_and_negative_prompt_warnings(self) -> None:
        lines = [
            DirectorLine(id="1", en="[耳语] Hello there!", stability=0.42),
            DirectorLine(id="2", en="[excited] Let's go!", stability=0.42),
            DirectorLine(id="3", en="[不要用力，平调] Pure gems!", stability=0.42),
            DirectorLine(id="4", en="[自然平调] All good!", stability=0.42),
        ]
        llm_input = {
            "segments": [
                {"id": 1, "max_words": 10},
                {"id": 2, "max_words": 10},
                {"id": 3, "max_words": 10},
                {"id": 4, "max_words": 10},
            ]
        }
        warns = "\n".join(soft_warnings(lines, llm_input))
        self.assertIn("耳语级标签", warns)
        self.assertIn("检测到英文情绪标签", warns)
        self.assertIn("检测到否定/反向提示词标签", warns)
        self.assertIn("含感叹号 '!' 的句子过多", warns)


if __name__ == "__main__":
    unittest.main()
