from __future__ import annotations

import shutil
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient
from pydantic_ai.messages import ModelMessage, ModelResponse, ToolCallPart
from pydantic_ai.models.function import AgentInfo, FunctionModel

from videodub.config import DIRECTOR_EXAMPLES_DIR, ROOT
from videodub.director_api import run_direct_api
from videodub.director_examples import (
    fetch_examples_for_agent,
    load_example,
    load_examples_index,
    render_examples_index_for_prompt,
    submit_project_as_example,
    upsert_example,
)
from videodub.project import atomic_write_json, atomic_write_text, ensure_project
from videodub.text import extract_emotion_tags
from webapi.app import create_app
from webapi.services.agent_chat import run_director_chat_turn


class DirectorExamplesCoreTest(unittest.TestCase):
    def test_extract_emotion_tags_ignores_non_cjk_markers(self) -> None:
        self.assertEqual(
            extract_emotion_tags("[自然轻快] Hey boys, [微微升调] look at this [beep] rock."),
            ["[自然轻快]", "[微微升调]"],
        )
        self.assertEqual(extract_emotion_tags("Holy crap, [beep] no way."), [])

    def test_seeded_first_example_exists_and_is_indexed(self) -> None:
        idx = load_examples_index(DIRECTOR_EXAMPLES_DIR)
        ids = [e["example_id"] for e in idx["examples"]]
        self.assertIn("gem_grinder_01", ids)
        doc = load_example("gem_grinder_01", DIRECTOR_EXAMPLES_DIR)
        self.assertEqual(len(doc["segments"]), 14)
        self.assertFalse(doc["has_emotion_tags"])
        self.assertTrue(len(doc["tags"]) >= 4)

    def test_upsert_create_update_ai_tagging_and_index_isolation(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ex_dir = Path(tmp) / "examples"

            def _mock_tagger(_messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
                out_tool = info.output_tools[0].name
                return ModelResponse(
                    parts=[
                        ToolCallPart(
                            tool_name=out_tool,
                            args={
                                "title": "宝石开箱连涨反转范例",
                                "game_or_topic": "宝石切割模拟",
                                "tone_arc": "轻松开局 -> 惊喜连涨 -> 翻车破防",
                                "summary": "示范口语节奏与情绪反转衔接，适合短平快单人实况。",
                                "tags": ["宝石切割", "高能反转", "单人主播", "情绪递进"],
                            },
                        )
                    ]
                )

            tag_model = FunctionModel(_mock_tagger)
            seg_v1 = [
                {
                    "id": "1",
                    "zh": "兄弟们今天开个蓝色大石头。",
                    "en": "[自然轻快] All right boys, cracking open this blue rock.",
                }
            ]
            created = upsert_example(
                "proj_alpha",
                seg_v1,
                project_id="proj_alpha",
                auto_tag=True,
                model=tag_model,
                examples_dir=ex_dir,
            )
            self.assertEqual(created["action"], "created")
            self.assertTrue((ex_dir / "proj_alpha.md").is_file())
            self.assertTrue((ex_dir / "index.md").is_file())
            self.assertFalse((ex_dir / "proj_alpha.json").exists())
            self.assertFalse((ex_dir / "index.json").exists())
            self.assertTrue(created["example"]["has_emotion_tags"])
            self.assertEqual(created["example"]["segments"][0]["emotion_tags"], ["[自然轻快]"])
            first_created_at = created["example"]["created_at"]

            # 索引表绝不泄露范例正文
            prompt_index = render_examples_index_for_prompt(ex_dir)
            self.assertIn("proj_alpha", prompt_index)
            self.assertIn("宝石切割", prompt_index)
            self.assertNotIn("cracking open this blue rock", prompt_index)
            self.assertNotIn("兄弟们今天开个蓝色大石头", prompt_index)

            # 同 project_id 再次提交应走更新，且 index.json 不重复
            seg_v2 = [
                {
                    "id": "1",
                    "zh": "兄弟们今天开个蓝色大石头。",
                    "en": "[平调放松] Let's crack open this deep blue rock, boys.",
                },
                {
                    "id": "2",
                    "zh": "完了刮炸了！",
                    "en": "[突然提高音调] Oh damn, I scraped right through it!",
                },
            ]
            updated = upsert_example(
                "proj_alpha",
                seg_v2,
                project_id="proj_alpha",
                auto_tag=True,
                model=tag_model,
                examples_dir=ex_dir,
            )
            self.assertEqual(updated["action"], "updated")
            self.assertEqual(updated["example"]["created_at"], first_created_at)
            self.assertEqual(updated["example"]["segment_count"], 2)
            idx_doc = load_examples_index(ex_dir)
            self.assertEqual(len(idx_doc["examples"]), 1)

            # 按需拉取返回完整中英对照和情绪标签
            fetched_text, found_ids = fetch_examples_for_agent(
                ["proj_alpha", "nonexistent_id"], examples_dir=ex_dir
            )
            self.assertEqual(found_ids, ["proj_alpha"])
            self.assertIn("Let's crack open this deep blue rock, boys.", fetched_text)
            self.assertIn("[突然提高音调]", fetched_text)
            self.assertIn("nonexistent_id", fetched_text)

    def test_director_agent_on_demand_example_fetch(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            ex_dir = root / "examples"
            upsert_example(
                "ref_gem",
                [
                    {
                        "id": "1",
                        "zh": "卧槽全绿的！",
                        "en": "[微微惊讶] Holy crap, it's solid green.",
                    }
                ],
                project_id="ref_gem",
                auto_tag=False,
                examples_dir=ex_dir,
            )

            proj = root / "proj_demo"
            ensure_project(proj)
            (proj / "director").mkdir(parents=True, exist_ok=True)
            (proj / "director" / "input_audio.mp3").write_bytes(b"ID3dummy")
            atomic_write_json(
                proj / "director" / "llm_input.json",
                {
                    "project_id": "proj_demo",
                    "audio_duration": 5.0,
                    "segments": [
                        {
                            "id": "1",
                            "start": 0.0,
                            "end": 3.0,
                            "dur": 3.0,
                            "gap_after": 0.5,
                            "max_words": 12,
                            "zh": "兄弟们开这块石头。",
                            "events": [],
                            "acoustic_hint": "音量平稳",
                        }
                    ],
                },
            )

            state = {"step": 0, "saw_index_only": False, "saw_fetched_body": False}

            def _mock_director(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
                state["step"] += 1
                instructions_text = str(getattr(info, "instructions", "") or "")
                if state["step"] == 1:
                    # 首轮指令里只有标签表，没有范例正文
                    state["saw_index_only"] = (
                        "ref_gem" in instructions_text
                        and "Holy crap, it's solid green." not in instructions_text
                    )
                    return ModelResponse(
                        parts=[
                            ToolCallPart(
                                tool_name="fetch_director_examples",
                                args={"example_ids": ["ref_gem"]},
                            )
                        ]
                    )
                # 第二轮应已收到工具返回的范例正文
                all_msg_str = str(messages)
                state["saw_fetched_body"] = "Holy crap, it's solid green." in all_msg_str
                out_tool = info.output_tools[0].name
                return ModelResponse(
                    parts=[
                        ToolCallPart(
                            tool_name=out_tool,
                            args={
                                "seg_1": {
                                    "note": "轻松开场",
                                    "en": "[自然轻快] All right boys, let's crack this rock.",
                                    "stability": 0.42,
                                }
                            },
                        )
                    ]
                )

            meta = run_direct_api(
                proj,
                run_name="v_test",
                with_video=False,
                force=True,
                model=FunctionModel(_mock_director),
                examples_dir=ex_dir,
            )
            self.assertTrue(state["saw_index_only"])
            self.assertTrue(state["saw_fetched_body"])
            self.assertEqual(meta["fetched_examples"], ["ref_gem"])
            report_text = (proj / "director" / "runs" / "v_test" / "report.md").read_text(
                encoding="utf-8"
            )
            self.assertIn("`ref_gem`", report_text)

            # 同步验证多轮文案对话也支持按需调取范例
            atomic_write_text(proj / "director" / "script.md", report_text)
            chat_state = {"step": 0}

            def _mock_chat(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
                chat_state["step"] += 1
                if chat_state["step"] == 1:
                    return ModelResponse(
                        parts=[
                            ToolCallPart(
                                tool_name="fetch_director_examples",
                                args={"example_ids": ["ref_gem"]},
                            )
                        ]
                    )
                out_tool = info.output_tools[0].name
                return ModelResponse(
                    parts=[
                        ToolCallPart(
                            tool_name=out_tool,
                            args={"reply": "已参考范例节奏确认无误。", "updates": []},
                        )
                    ]
                )

            chat_res = run_director_chat_turn(
                proj,
                user_message="对照一下宝石范例的开场节奏",
                model=FunctionModel(_mock_chat),
                examples_dir=ex_dir,
            )
            self.assertEqual(chat_res["fetched_examples"], ["ref_gem"])

    def test_webapi_examples_list_detail_and_submit_upsert(self) -> None:
        client = TestClient(create_app())

        # 真实种子范例可被 Web API 正常检索
        idx_res = client.get("/api/director-examples")
        self.assertEqual(idx_res.status_code, 200)
        ids = [e["example_id"] for e in idx_res.json()["examples"]]
        self.assertIn("gem_grinder_01", ids)

        detail_res = client.get("/api/director-examples/gem_grinder_01")
        self.assertEqual(detail_res.status_code, 200)
        self.assertEqual(len(detail_res.json()["segments"]), 14)

        # 在隔离临时工程与临时范例目录验证网页端提交范例（新建 -> 更新）
        tmp_pid = "_tmp_submit_example_test"
        tmp_proj = ROOT / "projects" / tmp_pid
        try:
            ensure_project(tmp_proj)
            (tmp_proj / "director").mkdir(parents=True, exist_ok=True)
            atomic_write_json(
                tmp_proj / "director" / "llm_input.json",
                {
                    "project_id": tmp_pid,
                    "audio_duration": 4.0,
                    "segments": [
                        {"id": "1", "start": 0.0, "end": 2.0, "zh": "第一句中文"},
                        {"id": "2", "start": 2.2, "end": 4.0, "zh": "第二句中文"},
                    ],
                },
            )
            atomic_write_text(
                tmp_proj / "director" / "script.md",
                "\n".join(
                    [
                        f"# Director Script: {tmp_pid}",
                        "",
                        "### Line 1（id: 1 / stability: 0.42）",
                        "- 表演备注：平调开场",
                        "- 英文：[自然平调] First line here.",
                        "",
                        "### Line 2（id: 2 / stability: 0.36）",
                        "- 表演备注：收尾破防",
                        "- 英文：[微微恼怒] Oh damn, missed it.",
                        "",
                    ]
                ),
            )

            with tempfile.TemporaryDirectory() as tmp_ex_root:
                ex_dir = Path(tmp_ex_root)
                with patch(
                    "webapi.routers.script.submit_project_as_example",
                    side_effect=lambda p, **kw: submit_project_as_example(
                        p, **{**kw, "auto_tag": False, "examples_dir": ex_dir}
                    ),
                ), patch(
                    "webapi.routers.script.upsert_example",
                    side_effect=lambda eid, segs, **kw: upsert_example(
                        eid, segs, **{**kw, "auto_tag": False, "examples_dir": ex_dir}
                    ),
                ):
                    r1 = client.post(
                        f"/api/projects/{tmp_pid}/script/submit-example",
                        json={"auto_tag": False},
                    )
                    self.assertEqual(r1.status_code, 200, r1.text)
                    d1 = r1.json()
                    self.assertEqual(d1["action"], "created")
                    self.assertEqual(d1["example"]["example_id"], tmp_pid)
                    self.assertEqual(
                        d1["example"]["segments"][0]["emotion_tags"], ["[自然平调]"]
                    )
                    self.assertEqual(d1["example"]["segments"][0]["zh"], "第一句中文")

                    r2 = client.post(
                        f"/api/projects/{tmp_pid}/script/submit-example",
                        json={
                            "auto_tag": False,
                            "lines": [
                                {
                                    "id": "1",
                                    "delivery_note": "轻快版",
                                    "en": "[自然轻快] Updated first line.",
                                    "stability": 0.43,
                                }
                            ],
                        },
                    )
                    self.assertEqual(r2.status_code, 200, r2.text)
                    d2 = r2.json()
                    self.assertEqual(d2["action"], "updated")
                    self.assertEqual(d2["example"]["segment_count"], 1)
                    self.assertEqual(
                        d2["example"]["segments"][0]["emotion_tags"], ["[自然轻快]"]
                    )
        finally:
            if tmp_proj.exists():
                shutil.rmtree(tmp_proj)


if __name__ == "__main__":
    unittest.main()
