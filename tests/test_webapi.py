from __future__ import annotations

import math
import shutil
import tempfile
import time
import unittest
from pathlib import Path
from typing import Any

import numpy as np
import soundfile as sf
from fastapi.testclient import TestClient

from videodub.config import AUDIO_SR, ROOT
from webapi.app import create_app


class WebApiIntegrationTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.client = TestClient(create_app())

    def test_health_never_exposes_api_keys(self) -> None:
        resp = self.client.get("/api/health")
        self.assertEqual(resp.status_code, 200)
        body = resp.json()
        self.assertEqual(body["status"], "ok")
        self.assertEqual(body["audio_sr"], AUDIO_SR)
        text = resp.text.lower()
        self.assertNotIn("sk_", text)
        self.assertNotIn("aiza", text)

    def test_protected_projects_are_readonly_and_streamable(self) -> None:
        # 写保护拦截：即使在无本地数据的干净克隆环境中，也必须 403 拦截受保护工程 ID
        save_resp = self.client.post(
            "/api/projects/20261124_gem_exp01/script/save",
            json={"lines": [{"id": "1", "en": "blocked"}], "compile_cue": False},
        )
        self.assertEqual(save_resp.status_code, 403)

        op_resp = self.client.post(
            "/api/projects/20261124_gem_exp01/builds/manual_zh_tags_best/edl/op",
            json={"op": "set_gain", "clip_id": "1", "gain_db": 1.0},
        )
        self.assertEqual(op_resp.status_code, 403)

        if not (ROOT / "projects" / "20261124_gem_exp01").is_dir():
            return

        resp = self.client.get("/api/projects")
        self.assertEqual(resp.status_code, 200)
        projects = {p["project_id"]: p for p in resp.json()["projects"]}
        self.assertIn("20261124_gem_exp01", projects)
        self.assertTrue(projects["20261124_gem_exp01"]["protected"])

        # 只读浏览详情、EDL、审片报告及 HTTP 206 Range 媒体流
        detail = self.client.get("/api/projects/20261124_gem_exp01")
        self.assertEqual(detail.status_code, 200)
        djson = detail.json()
        self.assertTrue(any(b["name"] == "manual_zh_tags_best" for b in djson["builds"]))

        edl = self.client.get(
            "/api/projects/20261124_gem_exp01/builds/manual_zh_tags_best/edl?variant=agent"
        )
        self.assertEqual(edl.status_code, 200)
        self.assertGreater(len(edl.json()["edl"]["clips_view"]), 0)

        stream = self.client.get(
            "/api/projects/20261124_gem_exp01/media/stream/output/manual_zh_tags_best/05_sfx_mix/mix_voice_and_sfx.mp3",
            headers={"Range": "bytes=0-1023"},
        )
        self.assertEqual(stream.status_code, 206)
        self.assertEqual(len(stream.content), 1024)
        self.assertTrue(stream.headers["content-range"].startswith("bytes 0-1023/"))

    def test_direct_audio_import_skip_steps_direct_export_and_isolated_manual_edl(self) -> None:
        tmp_pid = "_tmp_webapi_audio_flow"
        tmp_project_dir = ROOT / "projects" / tmp_pid
        if tmp_project_dir.exists():
            shutil.rmtree(tmp_project_dir)

        try:
            with tempfile.TemporaryDirectory() as ext_tmp:
                wav_path = Path(ext_tmp) / "demo_dub.wav"
                tone = 0.25 * np.sin(
                    2 * math.pi * 240 * np.arange(int(2.0 * AUDIO_SR)) / AUDIO_SR
                ).astype(np.float32)
                sf.write(str(wav_path), tone, AUDIO_SR, subtype="PCM_16")

                # 1. 创建独立临时工程
                c_resp = self.client.post("/api/projects", json={"project_id": tmp_pid})
                self.assertEqual(c_resp.status_code, 200)

                # 2. 直接导入外部配音音频，跳过拆轨 / STT / 分句 / 导演 / TTS 全部前置步骤
                j_resp = self.client.post(
                    f"/api/projects/{tmp_pid}/pipeline/import-audio",
                    json={
                        "audio_path": str(wav_path),
                        "mode": "final_dub",
                        "build_name": "direct_audio_v1",
                    },
                )
                self.assertEqual(j_resp.status_code, 200)
                job_id = j_resp.json()["job_id"]

                # 等待后台任务完成
                final_job = None
                for _ in range(100):
                    poll = self.client.get(f"/api/jobs/{job_id}").json()
                    if poll["status"] in {"succeeded", "failed"}:
                        final_job = poll
                        break
                    time.sleep(0.1)
                self.assertIsNotNone(final_job)
                self.assertEqual(final_job["status"], "succeeded", final_job.get("error"))

                # 3. 无需经过剪辑 Agent，直接从初剪产物下载配音音频
                detail = self.client.get(f"/api/projects/{tmp_pid}").json()
                self.assertEqual(len(detail["builds"]), 1)
                build = detail["builds"][0]
                self.assertEqual(build["name"], "direct_audio_v1")
                self.assertFalse(build["has_agent_review"])
                self.assertIsNotNone(build["files"]["initial_mix_mp3"])
                self.assertIsNotNone(build["files"]["initial_voice_mp3"])

                dl = self.client.get(
                    f"/api/projects/{tmp_pid}/media/download/{build['files']['initial_mix_mp3']}"
                )
                self.assertEqual(dl.status_code, 200)
                self.assertGreater(len(dl.content), 1000)

                # 4. 执行手动 EDL 原子操作，验证独立落盘到 08_manual_edit/ 而不覆盖 04_timeline_aligned/
                init_edl_path = (
                    tmp_project_dir
                    / "output"
                    / "direct_audio_v1"
                    / "04_timeline_aligned"
                    / "timeline_edl.json"
                )
                before_init = init_edl_path.read_text(encoding="utf-8")

                op = self.client.post(
                    f"/api/projects/{tmp_pid}/builds/direct_audio_v1/edl/op",
                    json={
                        "source_variant": "initial",
                        "op": "set_gain",
                        "clip_id": "1",
                        "gain_db": 2.5,
                        "reason": "test gain",
                    },
                )
                self.assertEqual(op.status_code, 200)
                self.assertEqual(op.json()["edl"]["clips_view"][0]["gain_db"], 2.5)
                self.assertEqual(init_edl_path.read_text(encoding="utf-8"), before_init)
                self.assertTrue(
                    (
                        tmp_project_dir
                        / "output"
                        / "direct_audio_v1"
                        / "08_manual_edit"
                        / "timeline_edl.json"
                    ).is_file()
                )
        finally:
            if tmp_project_dir.exists():
                shutil.rmtree(tmp_project_dir)

    def test_videodub_core_has_zero_web_framework_coupling(self) -> None:
        for py_file in sorted((ROOT / "videodub").glob("*.py")):
            src = py_file.read_text(encoding="utf-8")
            self.assertNotIn("fastapi", src, f"{py_file.name} 严禁引入 fastapi")
            self.assertNotIn("uvicorn", src, f"{py_file.name} 严禁引入 uvicorn")
            self.assertNotIn("webapi", src, f"{py_file.name} 严禁反向引用 webapi")

    def test_multi_turn_director_and_editor_agent_chat_offline(self) -> None:
        from pydantic_ai.messages import ModelMessage, ModelResponse, ToolCallPart
        from pydantic_ai.models.function import AgentInfo, FunctionModel

        from videodub.project import atomic_write_json, atomic_write_text
        from webapi.services.agent_chat import (
            load_director_chat_session,
            load_editor_chat_session,
            run_director_chat_turn,
            run_editor_chat_turn,
        )

        # 受保护项目必须拦截多轮对话写入
        resp_block = self.client.post(
            "/api/projects/20261124_gem_exp01/chat/director",
            json={"message": "尝试修改只读项目"},
        )
        self.assertEqual(resp_block.status_code, 403)
        resp_block_ed = self.client.post(
            "/api/projects/20261124_gem_exp01/builds/manual_zh_tags_best/chat/editor",
            json={"message": "尝试移动只读项目"},
        )
        self.assertEqual(resp_block_ed.status_code, 403)

        # 独立临时工程验证两类 Agent 多轮续接与落盘隔离
        tmp_pid = "_tmp_webapi_chat_test"
        tmp_dir = ROOT / "projects" / tmp_pid
        if tmp_dir.exists():
            shutil.rmtree(tmp_dir)
        try:
            (tmp_dir / "director").mkdir(parents=True)
            build_dir = tmp_dir / "output" / "demo"
            (build_dir / "04_timeline_aligned").mkdir(parents=True)

            atomic_write_json(
                tmp_dir / "segments.json",
                {
                    "audio_duration": 6.0,
                    "segments": [
                        {
                            "id": 1,
                            "start": 0.5,
                            "end": 2.5,
                            "duration": 2.0,
                            "speech_start": 0.5,
                            "speech_end": 2.5,
                            "speech_duration": 2.0,
                            "gap_after": 0.5,
                            "speech_gap_after": 0.5,
                            "zh": "来演示一下",
                            "acoustics": {"rms_db": -22.0, "rel_db": 0.0, "cps": 3.0, "hint": "平稳"},
                        }
                    ],
                },
            )
            atomic_write_text(
                tmp_dir / "director" / "script.md",
                "# Demo\n\n### Line 1（id: 1 / stability: 0.42）\n- 表演备注：原开场\n- 英文：[自然平调] Let me show you!\n",
            )

            # 1) 文案 Agent 多轮对话：Turn 1 改词并重编 cue_sheet，Turn 2 续接 message_history
            director_calls = {"n": 0, "history_lens": []}

            def _mock_director(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
                director_calls["n"] += 1
                director_calls["history_lens"].append(len(messages))
                out_tool = info.output_tools[0].name
                if director_calls["n"] == 1:
                    return ModelResponse(
                        parts=[
                            ToolCallPart(
                                tool_name=out_tool,
                                args={
                                    "reply": "已把第 1 句改成更松弛的平调口语并去掉感叹号。",
                                    "updates": [
                                        {
                                            "id": "1",
                                            "en": "[自然平调] Watch me do this.",
                                            "delivery_note": "松弛开场",
                                            "stability": 0.44,
                                        }
                                    ],
                                },
                            )
                        ]
                    )
                return ModelResponse(
                    parts=[
                        ToolCallPart(
                            tool_name=out_tool,
                            args={
                                "reply": "第 1 句目前词数和语气都很自然，无需再改。",
                                "updates": [],
                            },
                        )
                    ]
                )

            d_model = FunctionModel(_mock_director)
            r1 = run_director_chat_turn(
                tmp_dir, user_message="把第1句改松弛一点去感叹号", active_line_id="1", model=d_model
            )
            self.assertEqual(len(r1["applied_patches"]), 1)
            self.assertTrue(r1["cue_compiled"])
            self.assertEqual(r1["lines"][0]["en"], "[自然平调] Watch me do this.")

            r2 = run_director_chat_turn(
                tmp_dir, user_message="现在听起来怎么样？", model=d_model
            )
            self.assertEqual(len(r2["messages"]), 4)
            self.assertGreater(director_calls["history_lens"][1], director_calls["history_lens"][0])
            self.assertEqual(len(load_director_chat_session(tmp_dir)["messages"]), 4)

            # 2) 剪辑 Agent 多轮对话（完全独立上下文）：Turn 1 调 set_clip_gain，Turn 2 续接调 move_clip
            init_edl_path = build_dir / "04_timeline_aligned" / "timeline_edl.json"
            init_edl = {
                "version": 2,
                "build_dir": "output/demo",
                "audio_duration": 8.0,
                "base_tempo": 1.0,
                "clips": [
                    {
                        "clip_id": "1",
                        "seg_id": "1",
                        "wav_path": "03_turn_slices/sliced/1.wav",
                        "wav_total_dur": 2.0,
                        "source_in_sec": 0.0,
                        "source_out_sec": 2.0,
                        "speech_offset_sec": 0.1,
                        "orig_start": 0.5,
                        "orig_end": 2.5,
                        "orig_gap_after": 1.0,
                        "placed_start": 0.5,
                        "stage1_placed_start": 0.5,
                        "anchor_word_idx": 0,
                        "tempo": 1.0,
                        "gain_db": 0.0,
                        "status": "raw_1x",
                        "zh": "来演示一下",
                        "en": "Watch me do this.",
                        "words": [
                            {"idx": 0, "word": "Watch", "clip_rel_start": 0.1, "clip_rel_end": 0.6},
                            {"idx": 1, "word": "this.", "clip_rel_start": 0.8, "clip_rel_end": 1.4},
                        ],
                    }
                ],
                "edit_history": [],
            }
            atomic_write_json(init_edl_path, init_edl)
            before_init_text = init_edl_path.read_text(encoding="utf-8")

            ed_step = {"turn": 0, "sub": 0, "history_lens": []}

            def _mock_editor(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
                ed_step["sub"] += 1
                out_tool = info.output_tools[0].name
                if ed_step["turn"] == 1:
                    if ed_step["sub"] == 1:
                        ed_step["history_lens"].append(len(messages))
                        return ModelResponse(
                            parts=[
                                ToolCallPart(
                                    tool_name="set_clip_gain",
                                    args={"clip_id": "1", "gain_db": 3.5, "reason": "按用户要求提亮"},
                                )
                            ]
                        )
                    return ModelResponse(
                        parts=[
                            ToolCallPart(
                                tool_name=out_tool,
                                args={
                                    "reply": "已将 Clip #1 音量抬高 +3.5dB。",
                                    "edited_clip_ids": ["1"],
                                    "suggest_preview_range": [0.2, 3.0],
                                },
                            )
                        ]
                    )
                if ed_step["sub"] == 1:
                    ed_step["history_lens"].append(len(messages))
                    return ModelResponse(
                        parts=[
                            ToolCallPart(
                                tool_name="move_clip",
                                args={
                                    "clip_id": "1",
                                    "new_placed_start": 0.85,
                                    "anchor_word_idx": 0,
                                    "reason": "按用户要求右移",
                                },
                            )
                        ]
                    )
                return ModelResponse(
                    parts=[
                        ToolCallPart(
                            tool_name=out_tool,
                            args={
                                "reply": "已将 Clip #1 移至 0.85s。",
                                "edited_clip_ids": ["1"],
                                "suggest_preview_range": [0.4, 3.2],
                            },
                        )
                    ]
                )

            e_model = FunctionModel(_mock_editor)
            ed_step["turn"] = 1
            ed_step["sub"] = 0
            e1 = run_editor_chat_turn(
                tmp_dir,
                build_name="demo",
                user_message="把当前片段音量提亮 +3.5dB",
                base_edl_path=init_edl_path,
                active_clip_id="1",
                playhead_sec=0.8,
                model=e_model,
            )
            self.assertEqual(e1["edit_count"], 1)
            self.assertTrue(e1["saved_manual"])
            self.assertEqual(e1["edl"]["clips"][0]["gain_db"], 3.5)
            # 初剪目录绝不能被篡改！
            self.assertEqual(init_edl_path.read_text(encoding="utf-8"), before_init_text)

            manual_edl_path = build_dir / "08_manual_edit" / "timeline_edl.json"
            self.assertTrue(manual_edl_path.is_file())

            ed_step["turn"] = 2
            ed_step["sub"] = 0
            e2 = run_editor_chat_turn(
                tmp_dir,
                build_name="demo",
                user_message="再往右移到 0.85 秒",
                base_edl_path=manual_edl_path,
                active_clip_id="1",
                playhead_sec=0.8,
                model=e_model,
            )
            self.assertEqual(e2["edl"]["clips"][0]["gain_db"], 3.5)
            self.assertEqual(e2["edl"]["clips"][0]["placed_start"], 0.85)
            self.assertGreater(ed_step["history_lens"][1], ed_step["history_lens"][0])
            self.assertEqual(len(load_editor_chat_session(build_dir)["messages"]), 4)
        finally:
            if tmp_dir.exists():
                shutil.rmtree(tmp_dir)

    def test_manual_segment_editing_and_protection(self) -> None:
        from videodub.project import atomic_write_json, ensure_project
        from videodub.segment import segment_project

        # 只读基准工程必须拦截手动分句修改
        blocked = self.client.post(
            "/api/projects/20261124_gem_exp01/segments/edit",
            json={"op": "merge_next", "seg_id": 1},
        )
        self.assertEqual(blocked.status_code, 403)

        # 受保护项目支持只读查询逐词分句视图（若本地存在该基准工程）
        if (ROOT / "projects" / "20261124_gem_exp01" / "segments.json").is_file():
            ro_view = self.client.get("/api/projects/20261124_gem_exp01/segments")
            self.assertEqual(ro_view.status_code, 200)
            self.assertTrue(ro_view.json()["has_tokens"])
            self.assertGreater(len(ro_view.json()["segments"][0]["tokens"]), 0)

        # 在独立临时工程完整验证：拆句 -> 词界左挪/右挪 -> 改文本与起止时间 -> 合并 -> 删除
        tmp_pid = "_tmp_webapi_seg_edit"
        tmp_dir = ROOT / "projects" / tmp_pid
        if tmp_dir.exists():
            shutil.rmtree(tmp_dir)
        try:
            (tmp_dir / "stt").mkdir(parents=True)
            (tmp_dir / "director").mkdir(parents=True)
            ensure_project(tmp_dir)
            atomic_write_json(
                tmp_dir / "stt" / "stt_tokens.json",
                {
                    "audio_duration": 8.0,
                    "tokens": [
                        {"i": 0, "text": "兄弟们", "start": 0.2, "end": 0.8, "type": "word"},
                        {"i": 1, "text": "看好了，", "start": 0.85, "end": 1.6, "type": "word"},
                        {"i": 2, "text": "这一步", "start": 2.1, "end": 2.8, "type": "word"},
                        {"i": 3, "text": "直接", "start": 2.9, "end": 3.4, "type": "word"},
                        {"i": 4, "text": "起飞。", "start": 3.5, "end": 4.2, "type": "word"},
                        {"i": 5, "text": "哇塞", "start": 5.2, "end": 5.8, "type": "word"},
                        {"i": 6, "text": "真帅！", "start": 5.9, "end": 6.7, "type": "word"},
                    ],
                },
            )
            segment_project(tmp_dir)
            # 模拟已有 llm_input.json，确认改分句后自动同步
            atomic_write_json(tmp_dir / "director" / "llm_input.json", {"segments": []})

            init_res = self.client.get(f"/api/projects/{tmp_pid}/segments")
            self.assertEqual(init_res.status_code, 200)
            init_segs = init_res.json()["segments"]
            self.assertGreaterEqual(len(init_segs), 1)

            # 1) 如果当前只有 1 句或第 1 句多于 2 词，在词界处拆分
            first = init_segs[0]
            split_idx = first["tokens"][1]["speech_idx"]
            r_split = self.client.post(
                f"/api/projects/{tmp_pid}/segments/edit",
                json={"op": "split", "seg_id": 1, "split_speech_idx": split_idx},
            )
            self.assertEqual(r_split.status_code, 200, r_split.text)
            body_split = r_split.json()
            self.assertTrue(body_split["prep_synced"])
            self.assertEqual(len(body_split["segments_data"]["segments"]), len(init_segs) + 1)
            self.assertEqual(body_split["segments_data"]["segments"][0]["zh"], "兄弟们")

            # 2) 把第 2 句首词移入第 1 句 (shift_first_to_prev)
            r_shift = self.client.post(
                f"/api/projects/{tmp_pid}/segments/edit",
                json={"op": "shift_first_to_prev", "seg_id": 2},
            )
            self.assertEqual(r_shift.status_code, 200, r_shift.text)
            self.assertEqual(
                r_shift.json()["segments_data"]["segments"][0]["zh"], "兄弟们看好了，"
            )

            # 3) 把第 1 句尾词移回第 2 句 (shift_last_to_next)
            r_shift_r = self.client.post(
                f"/api/projects/{tmp_pid}/segments/edit",
                json={"op": "shift_last_to_next", "seg_id": 1},
            )
            self.assertEqual(r_shift_r.status_code, 200, r_shift_r.text)
            self.assertEqual(r_shift_r.json()["segments_data"]["segments"][0]["zh"], "兄弟们")

            # 4) 手动修改第 1 句中文纠错文本与结束时间
            r_upd = self.client.post(
                f"/api/projects/{tmp_pid}/segments/edit",
                json={"op": "update", "seg_id": 1, "zh": "哥们儿", "start": 0.18, "end": 0.82},
            )
            self.assertEqual(r_upd.status_code, 200, r_upd.text)
            s1 = r_upd.json()["segments_data"]["segments"][0]
            self.assertEqual(s1["zh"], "哥们儿")
            self.assertAlmostEqual(s1["start"], 0.18, places=3)
            self.assertAlmostEqual(s1["end"], 0.82, places=3)

            # 5) 重叠时间必须被确定性拒绝 (400)
            r_bad = self.client.post(
                f"/api/projects/{tmp_pid}/segments/edit",
                json={"op": "update", "seg_id": 1, "end": 3.0},
            )
            self.assertEqual(r_bad.status_code, 400)

            # 6) 合并第 1 句与第 2 句
            before_count = len(r_upd.json()["segments_data"]["segments"])
            r_merge = self.client.post(
                f"/api/projects/{tmp_pid}/segments/edit",
                json={"op": "merge_next", "seg_id": 1},
            )
            self.assertEqual(r_merge.status_code, 200, r_merge.text)
            self.assertEqual(len(r_merge.json()["segments_data"]["segments"]), before_count - 1)
            self.assertTrue(
                r_merge.json()["segments_data"]["segments"][0]["zh"].startswith("哥们儿")
            )
        finally:
            if tmp_dir.exists():
                shutil.rmtree(tmp_dir)

    def test_manual_edl_split_at_time_undo_and_single_line_reroll_offline(self) -> None:
        import io
        from unittest.mock import patch

        from videodub.project import atomic_write_json, atomic_write_text, ensure_project
        from videodub.tts_reroll import reroll_clip_audio

        # 受保护项目禁止片段重抽和采用 Take
        b1 = self.client.post(
            "/api/projects/20261124_gem_exp01/builds/manual_zh_tags_best/clips/1/reroll",
            json={"en": "[自然平调] Blocked"},
        )
        self.assertEqual(b1.status_code, 403)
        b2 = self.client.post(
            "/api/projects/20261124_gem_exp01/builds/manual_zh_tags_best/clips/1/apply-take",
            json={"take_id": "original"},
        )
        self.assertEqual(b2.status_code, 403)

        # 受保护项目支持只读查看 takes（至少含 original）
        ro_takes = self.client.get(
            "/api/projects/20261124_gem_exp01/builds/manual_zh_tags_best/clips/1/takes"
        )
        self.assertEqual(ro_takes.status_code, 200)
        self.assertTrue(any(t["take_id"] == "original" for t in ro_takes.json()["takes"]))

        tmp_pid = "_tmp_webapi_reroll_undo"
        tmp_dir = ROOT / "projects" / tmp_pid
        if tmp_dir.exists():
            shutil.rmtree(tmp_dir)
        try:
            ensure_project(tmp_dir)
            (tmp_dir / "director").mkdir(parents=True, exist_ok=True)
            build_dir = tmp_dir / "output" / "demo_b1"
            (build_dir / "03_turn_slices" / "sliced").mkdir(parents=True)
            (build_dir / "04_timeline_aligned").mkdir(parents=True)

            t_arr = np.arange(int(2.0 * AUDIO_SR)) / AUDIO_SR
            wav1 = (0.25 * np.sin(2 * math.pi * 220 * t_arr)).astype(np.float32)
            wav1[int(0.85 * AUDIO_SR) : int(1.15 * AUDIO_SR)] = 0.0
            sf.write(
                str(build_dir / "03_turn_slices" / "sliced" / "turn_01_seg1.wav"),
                wav1,
                AUDIO_SR,
                subtype="PCM_16",
            )
            sf.write(
                str(build_dir / "03_turn_slices" / "sliced" / "turn_02_seg2.wav"),
                wav1,
                AUDIO_SR,
                subtype="PCM_16",
            )

            init_edl = {
                "version": 2,
                "created_at": "2026-11-29T12:00:00",
                "build_dir": "output/demo_b1",
                "audio_duration": 8.0,
                "base_tempo": 1.0,
                "clips": [
                    {
                        "clip_id": "1",
                        "seg_id": "1",
                        "wav_path": "03_turn_slices/sliced/turn_01_seg1.wav",
                        "wav_total_dur": 2.0,
                        "source_in_sec": 0.0,
                        "source_out_sec": 2.0,
                        "speech_offset_sec": 0.1,
                        "orig_start": 0.5,
                        "orig_end": 2.5,
                        "orig_gap_after": 1.0,
                        "placed_start": 0.4,
                        "stage1_placed_start": 0.4,
                        "anchor_word_idx": 0,
                        "tempo": 1.0,
                        "gain_db": 0.0,
                        "status": "raw_1x",
                        "zh": "第一句原声",
                        "en": "Watch this.",
                        "words": [
                            {"idx": 0, "word": "Watch", "clip_rel_start": 0.1, "clip_rel_end": 0.8},
                            {"idx": 1, "word": "this.", "clip_rel_start": 1.2, "clip_rel_end": 1.8},
                        ],
                    },
                    {
                        "clip_id": "2",
                        "seg_id": "2",
                        "wav_path": "03_turn_slices/sliced/turn_02_seg2.wav",
                        "wav_total_dur": 2.0,
                        "source_in_sec": 0.0,
                        "source_out_sec": 2.0,
                        "speech_offset_sec": 0.1,
                        "orig_start": 3.5,
                        "orig_end": 5.5,
                        "orig_gap_after": 2.0,
                        "placed_start": 3.4,
                        "stage1_placed_start": 3.4,
                        "anchor_word_idx": 0,
                        "tempo": 1.0,
                        "gain_db": 0.0,
                        "status": "raw_1x",
                        "zh": "第二句原声",
                        "en": "So clean.",
                        "words": [
                            {"idx": 0, "word": "So", "clip_rel_start": 0.1, "clip_rel_end": 0.7},
                            {"idx": 1, "word": "clean.", "clip_rel_start": 1.2, "clip_rel_end": 1.8},
                        ],
                    },
                ],
                "edit_history": [{"op": "build_initial", "clip_id": "-", "before": None}],
            }
            init_edl_path = build_dir / "04_timeline_aligned" / "timeline_edl.json"
            atomic_write_json(init_edl_path, init_edl)
            before_init_raw = init_edl_path.read_text(encoding="utf-8")

            atomic_write_json(
                build_dir / "tts_manifest.json",
                {
                    "build": "demo_b1",
                    "model_id": "eleven_v4",
                    "voice_id": "voice_demo_123",
                    "session_stability": 0.42,
                },
            )
            atomic_write_json(
                tmp_dir / "segments.json",
                {
                    "audio_duration": 8.0,
                    "segments": [
                        {"id": 1, "start": 0.5, "end": 2.5, "duration": 2.0, "speech_start": 0.5, "speech_end": 2.5, "speech_duration": 2.0, "gap_after": 1.0, "speech_gap_after": 1.0, "zh": "第一句原声"},
                        {"id": 2, "start": 3.5, "end": 5.5, "duration": 2.0, "speech_start": 3.5, "speech_end": 5.5, "speech_duration": 2.0, "gap_after": 2.5, "speech_gap_after": 2.5, "zh": "第二句原声"},
                    ],
                },
            )
            atomic_write_text(
                tmp_dir / "director" / "script.md",
                "# Demo\n\n### Line 1（id: 1 / stability: 0.42）\n- 表演备注：轻松\n- 英文：Watch this.\n\n### Line 2（id: 2 / stability: 0.42）\n- 表演备注：淡定\n- 英文：So clean.\n",
            )

            # 1) 在预览线 1.4s 处拆分 clip #1 -> 1a ("Watch") / 1b ("this.")，验证可撤销，再重新拆开
            r_split = self.client.post(
                f"/api/projects/{tmp_pid}/builds/demo_b1/edl/op",
                json={"source_variant": "initial", "op": "split_at_time", "clip_id": "1", "screen_sec": 1.4},
            )
            self.assertEqual(r_split.status_code, 200, r_split.text)
            self.assertEqual(len(r_split.json()["edl"]["clips_view"]), 3)
            self.assertTrue(r_split.json()["edl"]["can_undo"])

            r_undo = self.client.post(
                f"/api/projects/{tmp_pid}/builds/demo_b1/edl/op",
                json={"source_variant": "manual", "op": "undo"},
            )
            self.assertEqual(r_undo.status_code, 200, r_undo.text)
            self.assertEqual(len(r_undo.json()["edl"]["clips_view"]), 2)

            r_split2 = self.client.post(
                f"/api/projects/{tmp_pid}/builds/demo_b1/edl/op",
                json={"source_variant": "manual", "op": "split_at_time", "clip_id": "1", "screen_sec": 1.4},
            )
            self.assertEqual(r_split2.status_code, 200, r_split2.text)
            clip_1a_before = r_split2.json()["edl"]["clips_view"][0]
            self.assertEqual(clip_1a_before["clip_id"], "1a")
            self.assertEqual(clip_1a_before["en"], "Watch")

            # 查询拆分子句 1b 的 takes：确认只包含子句内容并标注 is_subclip=True 且自动生成子句原版 WAV
            t_1b = self.client.get(
                f"/api/projects/{tmp_pid}/builds/demo_b1/clips/1b/takes"
            )
            self.assertEqual(t_1b.status_code, 200, t_1b.text)
            t_1b_json = t_1b.json()
            self.assertTrue(t_1b_json["is_subclip"])
            self.assertEqual(t_1b_json["sibling_clip_ids"], ["1a"])
            self.assertEqual(t_1b_json["current_en"], "this.")
            self.assertEqual(t_1b_json["prev_clip_id"], "1a")
            self.assertEqual(t_1b_json["prev_en"], "Watch")
            self.assertEqual(t_1b_json["next_clip_id"], "2")

            # 2) 离线模拟单独重抽拆分子句 #1b（夹心上下文自动带入前段 1a "Watch" 和后段 2 "So clean."）
            seen_ctx: dict[str, Any] = {}

            def _fake_synth(**kwargs):
                seen_ctx.update(kwargs)
                buf = io.BytesIO()
                y = np.zeros(int(3.6 * AUDIO_SR), dtype=np.float32)
                n_seg = int(round(0.8 * AUDIO_SR))
                t_seg = np.arange(n_seg) / AUDIO_SR
                for st_s, freq in ((0.15, 200), (1.35, 280), (2.55, 180)):
                    i0 = int(round(st_s * AUDIO_SR))
                    y[i0 : i0 + n_seg] = (0.25 * np.sin(2 * math.pi * freq * t_seg)).astype(np.float32)
                sf.write(buf, y, AUDIO_SR, format="WAV", subtype="PCM_16")

                t0, t1, t2 = "Watch", "[自然平调] that thing!", "So clean."
                chars: list[str] = []
                c_starts: list[float] = []
                c_ends: list[float] = []
                vsegs: list[dict[str, Any]] = []
                for idx_in, (txt, st, ed) in enumerate(((t0, 0.15, 0.95), (t1, 1.35, 2.15), (t2, 2.55, 3.35))):
                    if idx_in > 0:
                        chars.append(" ")
                        c_starts.append(round(st - 0.35, 4))
                        c_ends.append(round(st - 0.05, 4))
                    cs = len(chars)
                    n_c = len(txt)
                    for k_c, ch in enumerate(txt):
                        s = st + ((ed - st) * k_c / n_c)
                        chars.append(ch)
                        c_starts.append(round(s, 4))
                        c_ends.append(round(s + (ed - st) / n_c, 4))
                    vsegs.append(
                        {
                            "dialogue_input_index": idx_in,
                            "start_time_seconds": st,
                            "end_time_seconds": ed,
                            "character_start_index": cs,
                            "character_end_index": len(chars),
                        }
                    )
                meta = {
                    "request_id": "req_fake_subclip_001",
                    "voice_segments": vsegs,
                    "alignment": {
                        "characters": chars,
                        "character_start_times_seconds": c_starts,
                        "character_end_times_seconds": c_ends,
                    },
                }
                return buf.getvalue(), meta, 1

            with patch(
                "webapi.routers.edl.reroll_clip_audio",
                side_effect=lambda *a, **kw: reroll_clip_audio(*a, synthesizer=_fake_synth, **kw),
            ):
                r_rr = self.client.post(
                    f"/api/projects/{tmp_pid}/builds/demo_b1/clips/1b/reroll",
                    json={
                        "en": "[自然平调] that thing!",
                        "stability": 0.45,
                        "context_mode": "sandwich",
                        "source_variant": "manual",
                        "auto_apply": False,
                        "sync_script": True,
                    },
                )
            self.assertEqual(r_rr.status_code, 200, r_rr.text)
            self.assertEqual(seen_ctx["prev_en"], "Watch")
            self.assertEqual(seen_ctx["next_en"], "So clean.")
            rr_body = r_rr.json()
            self.assertEqual(rr_body["take"]["take_id"], "take_01")
            self.assertEqual(len(rr_body["takes"]), 2)  # 拆分子句原版 + take_01
            self.assertTrue(rr_body["script_synced"])
            self.assertTrue(
                (build_dir / "08_manual_edit" / "rerolls" / "clip_1b" / "take_01.wav").is_file()
            )
            # 台本 script.md 自动拼合 1a + 新 1b，绝不丢掉兄弟子句 "Watch"！
            script_text = (tmp_dir / "director" / "script.md").read_text(encoding="utf-8")
            self.assertIn("Watch [自然平调] that thing!", script_text)

            # 3) 采用 take_01 到子句 #1b：确认 #1a 完好无损，仅 #1b 替换为新音频并刷新左侧监视器混音！
            r_apply = self.client.post(
                f"/api/projects/{tmp_pid}/builds/demo_b1/clips/1b/apply-take",
                json={"take_id": "take_01", "source_variant": "manual"},
            )
            self.assertEqual(r_apply.status_code, 200, r_apply.text)
            apply_body = r_apply.json()
            self.assertTrue(apply_body["audio_synced"])
            clips_after = apply_body["edl"]["clips_view"]
            self.assertEqual(len(clips_after), 3)
            # #1a 必须 100% 保持原样！
            self.assertEqual(clips_after[0]["clip_id"], "1a")
            self.assertEqual(clips_after[0]["en"], "Watch")
            self.assertEqual(clips_after[0]["wav_path"], clip_1a_before["wav_path"])
            self.assertEqual(clips_after[0]["placed_start"], clip_1a_before["placed_start"])
            # 仅 #1b 切换为 take_01！
            self.assertEqual(clips_after[1]["clip_id"], "1b")
            self.assertEqual(clips_after[1]["take_id"], "take_01")
            self.assertIn("clip_1b/take_01.wav", clips_after[1]["wav_path"])
            self.assertEqual(clips_after[1]["en"], "[自然平调] that thing!")
            self.assertTrue(
                (build_dir / "08_manual_edit" / "mix" / "mix_voice_and_sfx.mp3").is_file()
            )
            self.assertTrue((build_dir / "08_manual_edit" / "final.srt").is_file())
            self.assertEqual(init_edl_path.read_text(encoding="utf-8"), before_init_raw)

            # 验证 sync-audio 独立接口及受保护工程 403 拦截
            r_sync_block = self.client.post(
                "/api/projects/20261124_gem_exp01/builds/manual_zh_tags_best/edl/sync-audio",
                json={"source_variant": "manual", "export_mp4": False},
            )
            self.assertEqual(r_sync_block.status_code, 403)
            r_sync_ok = self.client.post(
                f"/api/projects/{tmp_pid}/builds/demo_b1/edl/sync-audio",
                json={"source_variant": "manual", "export_mp4": False},
            )
            self.assertEqual(r_sync_ok.status_code, 200, r_sync_ok.text)
            self.assertTrue(r_sync_ok.json()["audio_synced"])

            # 4) 仅将子句 #1b 切回子句原版 original：#1a 依然不动，#1b 恢复为 original_subclip.wav ("this.")
            r_orig = self.client.post(
                f"/api/projects/{tmp_pid}/builds/demo_b1/clips/1b/apply-take",
                json={"take_id": "original", "source_variant": "manual"},
            )
            self.assertEqual(r_orig.status_code, 200, r_orig.text)
            clips_restored = r_orig.json()["edl"]["clips_view"]
            self.assertEqual(len(clips_restored), 3)
            self.assertEqual(clips_restored[0]["clip_id"], "1a")
            self.assertEqual(clips_restored[1]["clip_id"], "1b")
            self.assertEqual(clips_restored[1]["take_id"], "original")
            self.assertEqual(clips_restored[1]["en"], "this.")
            self.assertIn("clip_1b/original_subclip.wav", clips_restored[1]["wav_path"])

            # 5) Ctrl+Z 撤销：#1b 立即退回 take_01，#1a 仍不受影响
            r_undo2 = self.client.post(
                f"/api/projects/{tmp_pid}/builds/demo_b1/edl/op",
                json={"source_variant": "manual", "op": "undo"},
            )
            self.assertEqual(r_undo2.status_code, 200, r_undo2.text)
            self.assertEqual(r_undo2.json()["edl"]["clips_view"][1]["take_id"], "take_01")

            # 6) 视频轨编辑 API（截断 / 加速 / 移动 / 删除 / 撤销）及受保护项目 403 拦截
            r_vblock = self.client.post(
                "/api/projects/20261124_gem_exp01/builds/manual_zh_tags_best/edl/op",
                json={"source_variant": "manual", "op": "video_split", "screen_sec": 2.0},
            )
            self.assertEqual(r_vblock.status_code, 403)

            r_vsplit = self.client.post(
                f"/api/projects/{tmp_pid}/builds/demo_b1/edl/op",
                json={"source_variant": "manual", "op": "video_split", "screen_sec": 3.0},
            )
            self.assertEqual(r_vsplit.status_code, 200, r_vsplit.text)
            v_view = r_vsplit.json()["edl"]["video_clips_view"]
            self.assertEqual(len(v_view), 2)
            self.assertEqual([v["vclip_id"] for v in v_view], ["v1a", "v1b"])

            r_vspd = self.client.post(
                f"/api/projects/{tmp_pid}/builds/demo_b1/edl/op",
                json={
                    "source_variant": "manual",
                    "op": "video_set_speed",
                    "vclip_id": "v1a",
                    "speed": 1.5,
                    "ripple": True,
                },
            )
            self.assertEqual(r_vspd.status_code, 200, r_vspd.text)
            v_after_spd = r_vspd.json()["edl"]["video_clips_view"]
            self.assertAlmostEqual(v_after_spd[0]["speed"], 1.5, places=2)
            self.assertAlmostEqual(v_after_spd[1]["placed_start"], 2.0, places=2)

            r_vdel = self.client.post(
                f"/api/projects/{tmp_pid}/builds/demo_b1/edl/op",
                json={
                    "source_variant": "manual",
                    "op": "video_delete",
                    "vclip_id": "v1b",
                    "ripple": True,
                },
            )
            self.assertEqual(r_vdel.status_code, 200, r_vdel.text)
            self.assertEqual(len(r_vdel.json()["edl"]["video_clips_view"]), 1)

            r_vundo = self.client.post(
                f"/api/projects/{tmp_pid}/builds/demo_b1/edl/op",
                json={"source_variant": "manual", "op": "undo"},
            )
            self.assertEqual(r_vundo.status_code, 200, r_vundo.text)
            self.assertEqual(len(r_vundo.json()["edl"]["video_clips_view"]), 2)

            # 7) 视频换位（含联动配音）+ 批量平移配音 API
            r_vreo = self.client.post(
                f"/api/projects/{tmp_pid}/builds/demo_b1/edl/op",
                json={
                    "source_variant": "manual",
                    "op": "video_reorder",
                    "vclip_id": "v1b",
                    "target_index": 0,
                    "link_audio": True,
                },
            )
            self.assertEqual(r_vreo.status_code, 200, r_vreo.text)
            self.assertEqual(
                [v["vclip_id"] for v in r_vreo.json()["edl"]["video_clips_view"]],
                ["v1b", "v1a"],
            )

            r_batch = self.client.post(
                f"/api/projects/{tmp_pid}/builds/demo_b1/edl/op",
                json={
                    "source_variant": "manual",
                    "op": "batch_move_clips",
                    "clip_ids": ["1a", "1b"],
                    "delta_sec": 0.25,
                },
            )
            self.assertEqual(r_batch.status_code, 200, r_batch.text)
            self.assertEqual(r_batch.json()["op_result"]["moved_count"], 2)

            # 8) 前面 video_reorder 已把含 #2 的视频段换到最前，删除拆分子句 #1b 后，#2 的下句自动同步为 #1a ("Watch")！
            r_del_audio = self.client.post(
                f"/api/projects/{tmp_pid}/builds/demo_b1/edl/op",
                json={
                    "source_variant": "manual",
                    "op": "delete_clips",
                    "clip_ids": ["1b"],
                },
            )
            self.assertEqual(r_del_audio.status_code, 200, r_del_audio.text)
            self.assertEqual(len(r_del_audio.json()["edl"]["clips_view"]), 2)

            t_2_after = self.client.get(
                f"/api/projects/{tmp_pid}/builds/demo_b1/clips/2/takes?variant=manual"
            )
            self.assertEqual(t_2_after.status_code, 200, t_2_after.text)
            self.assertIsNone(t_2_after.json()["prev_clip_id"])
            self.assertEqual(t_2_after.json()["next_clip_id"], "1a")
            self.assertEqual(t_2_after.json()["next_en"], "Watch")

            t_1a_after = self.client.get(
                f"/api/projects/{tmp_pid}/builds/demo_b1/clips/1a/takes?variant=manual"
            )
            self.assertEqual(t_1a_after.status_code, 200, t_1a_after.text)
            self.assertEqual(t_1a_after.json()["prev_clip_id"], "2")
            self.assertEqual(t_1a_after.json()["prev_en"], "So clean.")
            self.assertIsNone(t_1a_after.json()["next_clip_id"])

            # 撤销删除 -> #1b 恢复，#2 的 prev_clip_id 回到 1b
            r_undo_del = self.client.post(
                f"/api/projects/{tmp_pid}/builds/demo_b1/edl/op",
                json={"source_variant": "manual", "op": "undo"},
            )
            self.assertEqual(r_undo_del.status_code, 200, r_undo_del.text)
            self.assertEqual(len(r_undo_del.json()["edl"]["clips_view"]), 3)

            # 9) 验证删除重抽记录：原版不可删、正在使用中的 take_01 不可删、切回原版后删除 take_01 并彻底清理磁盘音频
            r_del_orig = self.client.delete(
                f"/api/projects/{tmp_pid}/builds/demo_b1/clips/1b/takes/original?source_variant=manual"
            )
            self.assertEqual(r_del_orig.status_code, 400)

            r_del_active = self.client.delete(
                f"/api/projects/{tmp_pid}/builds/demo_b1/clips/1b/takes/take_01?source_variant=manual"
            )
            self.assertEqual(r_del_active.status_code, 400)

            r_back_orig = self.client.post(
                f"/api/projects/{tmp_pid}/builds/demo_b1/clips/1b/apply-take",
                json={"take_id": "original", "source_variant": "manual", "sync_script": False},
            )
            self.assertEqual(r_back_orig.status_code, 200, r_back_orig.text)

            take_wav = build_dir / "08_manual_edit" / "rerolls" / "clip_1b" / "take_01.wav"
            take_raw = build_dir / "08_manual_edit" / "rerolls" / "clip_1b" / "take_01_raw.mp3"
            self.assertTrue(take_wav.is_file())
            self.assertTrue(take_raw.is_file())

            r_del_ok = self.client.delete(
                f"/api/projects/{tmp_pid}/builds/demo_b1/clips/1b/takes/take_01?source_variant=manual"
            )
            self.assertEqual(r_del_ok.status_code, 200, r_del_ok.text)
            self.assertEqual(r_del_ok.json()["deleted_take_id"], "take_01")
            self.assertEqual([t["take_id"] for t in r_del_ok.json()["takes"]], ["original"])
            self.assertFalse(take_wav.exists())
            self.assertFalse(take_raw.exists())

            # 10) 验证统一剪辑版出口与纯游戏音效（不含 BGM）导出及临时 WAV 自动清理
            proj_detail = self.client.get(f"/api/projects/{tmp_pid}").json()
            demo_b = next(b for b in proj_detail["builds"] if b["name"] == "demo_b1")
            self.assertTrue(demo_b["has_edited"])
            self.assertEqual(demo_b["edited_source"], "manual")
            self.assertTrue(bool(demo_b["files"]["edited_voice_mp3"]))
            self.assertTrue(bool(demo_b["files"]["edited_srt"]))
            self.assertFalse((build_dir / "08_manual_edit" / "mix" / "sfx_edited.wav").exists())
        finally:
            if tmp_dir.exists():
                shutil.rmtree(tmp_dir)

    def test_edl_history_cap_and_job_manager_pruning(self) -> None:
        from videodub.tts_edl import MAX_EDIT_HISTORY, edl_set_gain, edl_undo
        from webapi.services.jobs import JobManager, JobRecord

        edl: dict[str, Any] = {
            "version": 2,
            "audio_duration": 5.0,
            "clips": [
                {
                    "clip_id": "1",
                    "seg_id": "1",
                    "wav_path": "03_turn_slices/sliced/1.wav",
                    "wav_total_dur": 1.0,
                    "source_in_sec": 0.0,
                    "source_out_sec": 1.0,
                    "speech_offset_sec": 0.0,
                    "placed_start": 0.5,
                    "tempo": 1.0,
                    "gain_db": 0.0,
                    "words": [],
                }
            ],
            "edit_history": [
                {
                    "timestamp": "2026-01-01T00:00:00+08:00",
                    "actor": "system",
                    "op": "build_initial",
                    "clip_id": "*",
                    "params": {},
                    "before": None,
                    "after": None,
                    "reason": "initial",
                }
            ],
        }
        for i in range(MAX_EDIT_HISTORY + 15):
            gain = float((i % 10) - 5)
            edl_set_gain(edl, "1", gain, reason=f"step {i}")
        self.assertLessEqual(len(edl["edit_history"]), MAX_EDIT_HISTORY)
        self.assertEqual(edl["edit_history"][0]["op"], "build_initial")
        edl_undo(edl)
        self.assertEqual(len(edl["edit_history"]), MAX_EDIT_HISTORY - 1)

        jm = JobManager(max_workers=1)
        for i in range(jm.MAX_RETAINED_JOBS + 20):
            rec = JobRecord(
                job_id=f"j_{i:03d}",
                kind="test",
                project_id="demo",
                label=f"job {i}",
                status="succeeded",
                finished_at=f"2026-01-01T00:00:{i:02d}",
                logs=[f"line {k}" for k in range(500)],
            )
            with jm._lock:
                jm._jobs[rec.job_id] = rec
                jm._prune_old_jobs_locked()
        self.assertLessEqual(len(jm._jobs), jm.MAX_RETAINED_JOBS)
        for rec in jm._jobs.values():
            self.assertLessEqual(len(rec.logs), jm.COMPLETED_LOG_TAIL)
        jm._executor.shutdown(wait=False)

    def test_editor_chat_after_40_steps_and_slim_edl_response(self) -> None:
        from unittest.mock import patch

        from pydantic_ai.messages import ModelMessage, ModelResponse, ToolCallPart
        from pydantic_ai.models.function import AgentInfo, FunctionModel

        from videodub.project import atomic_write_json, load_json
        from videodub.tts_edl import MAX_EDIT_HISTORY, edl_set_gain
        from webapi.services.agent_chat import run_editor_chat_turn as real_run_editor_chat

        tmp_pid = "_tmp_webapi_hist40"
        tmp_dir = ROOT / "projects" / tmp_pid
        if tmp_dir.exists():
            shutil.rmtree(tmp_dir)
        try:
            build_dir = tmp_dir / "output" / "b1"
            slice_wav = build_dir / "03_turn_slices" / "sliced" / "1.wav"
            slice_wav.parent.mkdir(parents=True)
            (build_dir / "04_timeline_aligned").mkdir(parents=True)
            tone = np.zeros(int(1.0 * AUDIO_SR), dtype=np.float32)
            sf.write(str(slice_wav), tone, AUDIO_SR, subtype="PCM_16")

            edl: dict[str, Any] = {
                "version": 2,
                "build_dir": "output/b1",
                "audio_duration": 4.0,
                "base_tempo": 1.0,
                "clips": [
                    {
                        "clip_id": "1",
                        "seg_id": "1",
                        "wav_path": "03_turn_slices/sliced/1.wav",
                        "wav_total_dur": 1.0,
                        "source_in_sec": 0.0,
                        "source_out_sec": 1.0,
                        "speech_offset_sec": 0.0,
                        "orig_start": 0.5,
                        "orig_end": 1.5,
                        "orig_gap_after": 1.0,
                        "placed_start": 0.5,
                        "stage1_placed_start": 0.5,
                        "anchor_word_idx": 0,
                        "tempo": 1.0,
                        "gain_db": 0.0,
                        "status": "raw_1x",
                        "zh": "测试",
                        "en": "Test.",
                        "words": [{"idx": 0, "word": "Test.", "clip_rel_start": 0.0, "clip_rel_end": 0.8}],
                    }
                ],
                "edit_history": [],
            }
            for step_i in range(MAX_EDIT_HISTORY + 5):
                edl_set_gain(edl, "1", float(step_i % 4), reason=f"fill {step_i}")

            init_edl_path = build_dir / "04_timeline_aligned" / "timeline_edl.json"
            atomic_write_json(init_edl_path, edl)
            manual_edl_path = build_dir / "08_manual_edit" / "timeline_edl.json"
            atomic_write_json(manual_edl_path, edl)

            # 1) HTTP GET /edl 响应应剥离 before/after 快照，但磁盘仍保留支持 undo
            get_resp = self.client.get(f"/api/projects/{tmp_pid}/builds/b1/edl?variant=manual")
            self.assertEqual(get_resp.status_code, 200)
            resp_edl = get_resp.json()["edl"]
            self.assertTrue(resp_edl["can_undo"])
            self.assertTrue(all("before" not in h and "after" not in h for h in resp_edl["edit_history"]))
            self.assertIsNotNone(resp_edl["clips_view"][0]["stream_rel_path"])

            undo_resp = self.client.post(
                f"/api/projects/{tmp_pid}/builds/b1/edl/op",
                json={"source_variant": "manual", "op": "undo"},
            )
            self.assertEqual(undo_resp.status_code, 200)

            # 再补满到 MAX_EDIT_HISTORY 条
            edl_set_gain(edl, "1", 1.0, reason="refill")
            atomic_write_json(manual_edl_path, edl)
            self.assertEqual(len(load_json(manual_edl_path)["edit_history"]), MAX_EDIT_HISTORY)

            # 2) 在历史已满 40 条后通过路由调用 post_editor_chat：验证修改不丢失且返回有效 stream_rel_path
            sub = {"i": 0}

            def _mock_ed(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
                sub["i"] += 1
                out_tool = info.output_tools[0].name
                if sub["i"] == 1:
                    return ModelResponse(
                        parts=[
                            ToolCallPart(
                                tool_name="move_clip",
                                args={
                                    "clip_id": "1",
                                    "new_placed_start": 1.25,
                                    "anchor_word_idx": 0,
                                    "reason": "chat move after 40",
                                },
                            )
                        ]
                    )
                return ModelResponse(
                    parts=[
                        ToolCallPart(
                            tool_name=out_tool,
                            args={
                                "reply": "已移至 1.25s",
                                "edited_clip_ids": ["1"],
                                "suggest_preview_range": [1.0, 2.5],
                            },
                        )
                    ]
                )

            mock_model = FunctionModel(_mock_ed)
            with patch(
                "webapi.routers.chat.run_editor_chat_turn",
                side_effect=lambda *a, **kw: real_run_editor_chat(*a, **kw, model=mock_model),
            ):
                chat_resp = self.client.post(
                    f"/api/projects/{tmp_pid}/builds/b1/chat/editor",
                    json={"message": "移到 1.25 秒", "source_variant": "manual"},
                )
            self.assertEqual(chat_resp.status_code, 200, chat_resp.text)
            cbody = chat_resp.json()
            self.assertEqual(cbody["edit_count"], 1)
            self.assertTrue(cbody["saved_manual"])
            self.assertEqual(cbody["edl"]["clips_view"][0]["placed_start"], 1.25)
            self.assertEqual(
                cbody["edl"]["clips_view"][0]["stream_rel_path"],
                "output/b1/03_turn_slices/sliced/1.wav",
            )
            disk_edl = load_json(manual_edl_path)
            self.assertEqual(disk_edl["clips"][0]["placed_start"], 1.25)
        finally:
            if tmp_dir.exists():
                shutil.rmtree(tmp_dir)

    def test_thread_local_job_streams_env_guard_partial_wav_and_video_reorder(self) -> None:
        import contextlib
        import io
        import threading
        from unittest.mock import patch

        from videodub.config import ENV_PATH
        from videodub.media import probe, resolve_tool, run
        from videodub.segment import SR as SEG_SR, _annotate_segments_incremental
        from videodub.stt import SttError, run_stt
        from videodub.tts_mix import render_edited_video_mp4
        from webapi.services.jobs import JobManager

        # 1) 双任务并发日志隔离 + 主线程 stdout 不被劫持
        jm = JobManager(max_workers=2)
        barrier = threading.Barrier(2)
        main_buf = io.StringIO()
        try:
            def _job_a(_set_stage: Any, _log: Any) -> str:
                print("alpha-1")
                barrier.wait(timeout=5.0)
                print("alpha-2")
                return "A"

            def _job_b(_set_stage: Any, _log: Any) -> str:
                print("beta-1")
                barrier.wait(timeout=5.0)
                print("beta-2")
                return "B"

            with contextlib.redirect_stdout(main_buf):
                ja = jm.submit(kind="t", project_id="p", label="a", fn=_job_a)
                jb = jm.submit(kind="t", project_id="p", label="b", fn=_job_b)
                print("main-thread-line")
                for _ in range(80):
                    ra = jm.get_job(ja["job_id"])
                    rb = jm.get_job(jb["job_id"])
                    if ra and rb and ra["status"] == "succeeded" and rb["status"] == "succeeded":
                        break
                    time.sleep(0.05)

            ra = jm.get_job(ja["job_id"])
            rb = jm.get_job(jb["job_id"])
            assert ra is not None and rb is not None
            self.assertEqual(ra["logs"], ["alpha-1", "alpha-2"])
            self.assertEqual(rb["logs"], ["beta-1", "beta-2"])
            self.assertIn("main-thread-line", main_buf.getvalue())
            self.assertNotIn("alpha-1", main_buf.getvalue())
            self.assertNotIn("beta-1", main_buf.getvalue())
        finally:
            jm._executor.shutdown(wait=True)

        # 2) .env 外部路径防护
        r_probe = self.client.post("/api/projects/probe-path", json={"path": str(ENV_PATH)})
        self.assertEqual(r_probe.status_code, 403)

        tmp_pid = "_tmp_webapi_guard"
        tmp_dir = ROOT / "projects" / tmp_pid
        if tmp_dir.exists():
            shutil.rmtree(tmp_dir)
        try:
            self.client.post("/api/projects", json={"project_id": tmp_pid})
            r_imp = self.client.post(
                f"/api/projects/{tmp_pid}/pipeline/import-audio",
                json={"audio_path": str(ENV_PATH), "mode": "source_zh"},
            )
            self.assertEqual(r_imp.status_code, 403)
            with self.assertRaises(SttError):
                run_stt(tmp_dir, from_json=ENV_PATH)
            self.assertFalse((tmp_dir / "stt" / "stt_raw.json").exists())
        finally:
            if tmp_dir.exists():
                shutil.rmtree(tmp_dir)

        # 3) _annotate_segments_incremental 按需局部读取（不触发整轨 load_audio）+ 视频换位重排渲染
        with tempfile.TemporaryDirectory() as td:
            p = Path(td)
            wav_16k = p / "zh16k.wav"
            t_arr = np.arange(SEG_SR * 4, dtype=np.float32) / SEG_SR
            sig = (0.2 * np.sin(2 * math.pi * 220 * t_arr)).astype(np.float32)
            sf.write(str(wav_16k), sig, SEG_SR, subtype="PCM_16")
            segs = [
                {
                    "id": 1,
                    "start": 1.0,
                    "end": 2.5,
                    "duration": 1.5,
                    "speech_duration": 1.5,
                    "zh": "局部读取测试",
                }
            ]
            with patch(
                "videodub.segment.load_audio",
                side_effect=AssertionError("16kHz WAV 不应回退整轨 load_audio"),
            ):
                _annotate_segments_incremental(segs, wav_16k, {})
            self.assertIn("rms_db", segs[0]["acoustics"])

            ffmpeg = resolve_tool("ffmpeg")
            src_vid = p / "src.mp4"
            src_aud = p / "aud.wav"
            out_mp4 = p / "reordered.mp4"
            run(
                [
                    ffmpeg,
                    "-y",
                    "-hide_banner",
                    "-nostdin",
                    "-f",
                    "lavfi",
                    "-i",
                    "testsrc=size=320x240:rate=30:duration=3",
                    "-c:v",
                    "libx264",
                    "-pix_fmt",
                    "yuv420p",
                    str(src_vid),
                ]
            )
            sf.write(str(src_aud), np.zeros((AUDIO_SR * 2, 2), dtype=np.float32), AUDIO_SR, subtype="PCM_16")
            reorder_edl = {
                "video_clips": [
                    {"vclip_id": "v2", "source_in_sec": 2.0, "source_out_sec": 3.0, "placed_start": 0.0, "speed": 1.0},
                    {"vclip_id": "v1", "source_in_sec": 0.0, "source_out_sec": 1.0, "placed_start": 1.0, "speed": 1.0},
                ]
            }
            render_edited_video_mp4(src_vid, src_aud, out_mp4, reorder_edl, target_duration=2.0)
            self.assertTrue(out_mp4.is_file())
            out_dur = float(probe(out_mp4)["format"]["duration"])
            self.assertAlmostEqual(out_dur, 2.0, delta=0.15)

    def test_secret_redaction_and_hidden_cache_blocking(self) -> None:
        from videodub.config import redact_secrets
        from videodub.project import atomic_write_json
        from webapi.services.jobs import JobManager

        fake_google = "AIza" + "B" * 35
        fake_sk = "sk_" + "c" * 32
        raw_err = (
            f"GET https://example.com/v1?key={fake_google} "
            f"Bearer {fake_sk} proxy=http://alice:s3cr3t@127.0.0.1:7890"
        )
        sanitized = redact_secrets(raw_err)
        self.assertNotIn(fake_google, sanitized)
        self.assertNotIn(fake_sk, sanitized)
        self.assertNotIn("alice:s3cr3t", sanitized)

        jm = JobManager(max_workers=1)
        try:
            def _boom(_s: Any, _l: Any) -> None:
                print(f"connecting with {fake_sk}")
                raise RuntimeError(f"failed url?api_key={fake_google}")

            job = jm.submit(kind="sec", project_id="p", label="sec", fn=_boom)
            for _ in range(50):
                rec = jm.get_job(job["job_id"])
                if rec and rec["status"] == "failed":
                    break
                time.sleep(0.05)
            rec = jm.get_job(job["job_id"])
            assert rec is not None
            joined = "\n".join(rec["logs"]) + "\n" + str(rec["error"])
            self.assertNotIn(fake_google, joined)
            self.assertNotIn(fake_sk, joined)
        finally:
            jm._executor.shutdown(wait=True)

        tmp_pid = "_tmp_webapi_cache_block"
        tmp_dir = ROOT / "projects" / tmp_pid
        if tmp_dir.exists():
            shutil.rmtree(tmp_dir)
        try:
            self.client.post("/api/projects", json={"project_id": tmp_pid})
            atomic_write_json(
                tmp_dir / ".gemini_files_cache.json",
                {"files": {"x": {"uri": "https://generativelanguage.googleapis.com/v1beta/files/secret123"}}},
            )
            (tmp_dir / "stage1_messages.bytes.json").write_bytes(b"[]")

            s1 = self.client.get(f"/api/projects/{tmp_pid}/media/stream/.gemini_files_cache.json")
            self.assertEqual(s1.status_code, 400)
            s2 = self.client.get(f"/api/projects/{tmp_pid}/media/download/stage1_messages.bytes.json")
            self.assertEqual(s2.status_code, 400)
            up = self.client.post(
                f"/api/projects/{tmp_pid}/media/upload",
                files={"file": (".env.local", b"SECRET=1", "text/plain")},
            )
            self.assertEqual(up.status_code, 400)
        finally:
            if tmp_dir.exists():
                shutil.rmtree(tmp_dir)


if __name__ == "__main__":
    unittest.main()
