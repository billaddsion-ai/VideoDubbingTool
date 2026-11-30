from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from videodub.cue_sheet import CueSheetError, compile_cue_sheet, ensure_cue_sheet
from videodub.segment import SegConfig, build_segments
from videodub.stt import normalize_raw
from videodub.tts import build_turns_from_cue

ROOT = Path(__file__).resolve().parents[1]
REFERENCE_TOKENS = ROOT / "projects" / "20261126_dialogue_v1" / "stt" / "stt_tokens.json"

OLD_CUTS = [
    0.62,
    3.8,
    12.24,
    15.86,
    24.94,
    28.66,
    32.16,
    34.72,
    41.46,
    47.6,
    51.42,
    59.52,
    65.96,
    70.84,
    73.86,
    76.48,
    85.16,
    92.28,
    101.1,
    103.72,
    113.86,
    119.52,
    125.24,
    128.86,
]


class SttOverlapTest(unittest.TestCase):
    def test_overlap_is_fixed_before_segment(self) -> None:
        raw = {
            "language_code": "zho",
            "words": [
                {"text": "a", "start": 0.0, "end": 1.0},
                {"text": "b", "start": 0.5, "end": 0.7},
                {"text": "c", "start": 0.7, "end": 1.2},
            ],
        }
        doc = normalize_raw(raw, "scribe_words_v1", {})
        self.assertEqual(len(doc["overlap_fixes"]), 2)
        tokens = doc["tokens"]
        self.assertEqual(tokens[1]["start"], 1.0)
        self.assertEqual(tokens[1]["end"], 1.0)
        self.assertEqual(tokens[2]["start"], 1.0)
        self.assertEqual(tokens[2]["end"], 1.2)
        self.assertEqual([token["i"] for token in tokens], [0, 1, 2])

    def test_glued_split_and_clamped_tail_details(self) -> None:
        raw = {
            "language_code": "zho",
            "words": [
                {"text": "。1", "start": 0.0, "end": 1.0},
                {"text": "，", "start": 1.0, "end": 2.0},
            ],
        }
        doc = normalize_raw(raw, "scribe_words_v1", {})
        self.assertEqual(len(doc["glued_split_details"]), 1)
        glued = doc["glued_split_details"][0]
        self.assertEqual(glued["raw_text"], "。1")
        self.assertEqual(glued["punct_token"]["text"], "。")
        self.assertEqual(glued["rest_token"]["text"], "1")
        self.assertAlmostEqual(glued["released_gap_sec"], 0.74, places=2)

        self.assertEqual(len(doc["clamped_punct_tails"]), 1)
        clamped = doc["clamped_punct_tails"][0]
        self.assertEqual(clamped["token_i"], 2)
        self.assertEqual(clamped["text"], "，")
        self.assertAlmostEqual(clamped["released_silence_sec"], 0.96, places=2)


@unittest.skipUnless(REFERENCE_TOKENS.is_file(), "参考项目数据不存在")
class SegmentBoundaryTest(unittest.TestCase):
    def test_long_soft_pause_is_cut_without_moving_old_cuts(self) -> None:
        doc = json.loads(REFERENCE_TOKENS.read_text(encoding="utf-8"))
        result, ledger = build_segments(
            doc, SegConfig(), float(doc["audio_duration"])
        )
        cuts = [round(float(seg["speech_start"]), 2) for seg in result["segments"]]
        self.assertEqual(cuts, OLD_CUTS + [132.58])
        self.assertEqual(len(result["segments"]), 25)

        last = result["segments"][-1]
        self.assertEqual(last["speech_start"], 132.58)
        self.assertEqual(last["speech_end"], 138.46)
        self.assertAlmostEqual(last["speech_duration"], 5.88, places=2)

        eighth = result["segments"][7]
        self.assertGreater(eighth["speech_gap_after"], 2.0)
        self.assertLess(eighth["gap_after"], 0.1)
        self.assertAlmostEqual(eighth["speech_gap_after"], 2.26, places=2)

        cut_ledger = [
            item
            for item in ledger
            if item["decision"] == "cut" and item["time_boundary"] == 132.58
        ]
        self.assertEqual(len(cut_ledger), 1)
        self.assertEqual(cut_ledger[0]["gap_sec"], 0.82)
        merged_1402 = [
            item
            for item in ledger
            if item["time_boundary"] == 14.02 and item["decision"] == "merged"
        ]
        self.assertEqual(len(merged_1402), 1)


class CueSheetTest(unittest.TestCase):
    def _make_project(self, root: Path) -> Path:
        project = root / "demo"
        (project / "director").mkdir(parents=True)
        segments = {
            "audio_duration": 10.0,
            "segments": [
                {
                    "id": 1,
                    "start": 0.5,
                    "end": 3.0,
                    "duration": 2.5,
                    "speech_start": 0.6,
                    "speech_end": 2.8,
                    "speech_duration": 2.2,
                    "gap_after": 0.4,
                    "speech_gap_after": 0.7,
                    "zh": "第一句",
                    "acoustics": {
                        "rms_db": -20.0,
                        "rel_db": 1.2,
                        "cps": 3.4,
                        "hint": "音量平稳",
                        "speech_duration": 2.2,
                    },
                },
                {
                    "id": 2,
                    "start": 3.4,
                    "end": 6.0,
                    "duration": 2.6,
                    "speech_start": 3.5,
                    "speech_end": 5.8,
                    "speech_duration": 2.3,
                    "gap_after": 4.0,
                    "speech_gap_after": 4.2,
                    "zh": "第二句",
                    "acoustics": {
                        "rms_db": -22.0,
                        "rel_db": -0.8,
                        "cps": 4.1,
                        "hint": "音量偏轻",
                        "speech_duration": 2.3,
                    },
                },
            ],
        }
        (project / "segments.json").write_text(
            json.dumps(segments, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
        (project / "director" / "script.md").write_text(
            "\n".join(
                [
                    "# Demo",
                    "",
                    "### Line 1（id: 1 / stability: 0.30）",
                    "- 表演备注：测试一",
                    "- 英文：Hello.",
                    "",
                    "### Line 2（id: 2 / stability: 0.40）",
                    "- 表演备注：测试二",
                    "- 英文：World.",
                    "",
                ]
            ),
            encoding="utf-8",
        )
        return project

    def test_compile_uses_speech_fields_and_compact_acoustics(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            project = self._make_project(Path(tmp))
            cue = compile_cue_sheet(project)
            self.assertEqual(cue["script_source"], "script")
            self.assertEqual(len(cue["cues"]), 2)
            first = cue["cues"][0]
            self.assertEqual(first["start"], 0.5)
            self.assertEqual(first["speech_start"], 0.6)
            self.assertEqual(first["speech_end"], 2.8)
            self.assertEqual(first["speech_duration"], 2.2)
            self.assertEqual(first["gap_after"], 0.4)
            self.assertEqual(first["speech_gap_after"], 0.7)
            self.assertEqual(first["acoustics"]["cps"], 3.4)
            self.assertNotIn("speech_duration", first["acoustics"])
            self.assertTrue((project / "director" / "cue_sheet.json").is_file())
            self.assertFalse((project / "director" / "script.json").is_file())

            turns = build_turns_from_cue(cue)
            self.assertEqual(turns[0]["start"], 0.6)
            self.assertEqual(turns[0]["end"], 2.8)
            self.assertEqual(turns[0]["duration"], 2.2)
            self.assertEqual(turns[0]["gap_after"], 0.7)
            self.assertEqual(turns[0]["en"], "Hello.")
            self.assertEqual(turns[0]["line_stability"], 0.30)

    def test_id_mismatch_is_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            project = self._make_project(Path(tmp))
            script = project / "director" / "script.md"
            script.write_text(
                script.read_text(encoding="utf-8").replace("id: 2", "id: 3"),
                encoding="utf-8",
            )
            with self.assertRaises(CueSheetError):
                compile_cue_sheet(project)

    def test_existing_cue_is_loaded_without_segments(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            project = self._make_project(Path(tmp))
            compile_cue_sheet(project)
            (project / "segments.json").unlink()
            cue = ensure_cue_sheet(project)
            self.assertEqual(len(cue["cues"]), 2)
            turns = build_turns_from_cue(cue)
            self.assertEqual(turns[0]["start"], 0.6)
            self.assertEqual(turns[0]["gap_after"], 0.7)


class CouplingSourceTest(unittest.TestCase):
    def test_director_does_not_read_tokens_or_write_segments(self) -> None:
        text = (ROOT / "videodub" / "director.py").read_text(encoding="utf-8")
        self.assertNotIn("stt_tokens", text)
        self.assertNotIn("atomic_write_json(segments_path", text)

    def test_tts_does_not_read_segments_or_script_lines(self) -> None:
        text = (ROOT / "videodub" / "tts.py").read_text(encoding="utf-8")
        self.assertNotIn("segments.json", text)
        self.assertNotIn("stt_tokens", text)
        self.assertNotIn("load_script_lines", text)
        self.assertIn("ensure_cue_sheet", text)

    def test_segment_no_longer_mutates_word_starts(self) -> None:
        text = (ROOT / "videodub" / "segment.py").read_text(encoding="utf-8")
        self.assertNotIn("current.start = previous.end", text)

    def test_downstream_modules_respect_unidirectional_dataflow(self) -> None:
        import re

        downstream = (
            "tts_dialogue.py",
            "tts_slice.py",
            "tts_edl.py",
            "tts_mix.py",
            "tts_reroll.py",
            "editor_agent.py",
        )
        for name in downstream:
            text = (ROOT / "videodub" / name).read_text(encoding="utf-8")
            self.assertIsNone(
                re.search(r"(?<![A-Za-z0-9_])segments\.json", text),
                f"{name} 不得跨级读取 segments.json",
            )
            self.assertNotIn("stt_tokens", text, f"{name} 不得跨级读取 stt_tokens.json")

        slice_src = (ROOT / "videodub" / "tts_slice.py").read_text(encoding="utf-8")
        self.assertNotIn("effects.trim(", slice_src)

        tts_src = (ROOT / "videodub" / "tts.py").read_text(encoding="utf-8")
        editor_src = (ROOT / "videodub" / "editor_agent.py").read_text(encoding="utf-8")
        self.assertIn("render_edl_deliverables", tts_src)
        self.assertIn("render_edl_deliverables", editor_src)

    def test_all_text_io_explicitly_uses_utf8(self) -> None:
        import ast

        py_files = sorted((ROOT / "videodub").rglob("*.py")) + sorted(
            (ROOT / "webapi").rglob("*.py")
        )
        for py_file in py_files:
            if "__pycache__" in py_file.parts:
                continue
            tree = ast.parse(py_file.read_text(encoding="utf-8"), filename=str(py_file))
            for node in ast.walk(tree):
                if not isinstance(node, ast.Call):
                    continue
                if isinstance(node.func, ast.Attribute) and node.func.attr in {
                    "read_text",
                    "write_text",
                }:
                    enc_kw = [kw for kw in node.keywords if kw.arg == "encoding"]
                    self.assertTrue(
                        enc_kw
                        and isinstance(enc_kw[0].value, ast.Constant)
                        and enc_kw[0].value.value == "utf-8",
                        f"{py_file.relative_to(ROOT)}:{node.lineno} 必须显式指定 encoding='utf-8'",
                    )
                is_open_call = (
                    isinstance(node.func, ast.Name) and node.func.id == "open"
                ) or (
                    isinstance(node.func, ast.Attribute) and node.func.attr == "open"
                )
                if is_open_call:
                    mode_val = "r"
                    if isinstance(node.func, ast.Name) and len(node.args) >= 2 and isinstance(node.args[1], ast.Constant):
                        mode_val = str(node.args[1].value)
                    elif isinstance(node.func, ast.Attribute) and len(node.args) >= 1 and isinstance(node.args[0], ast.Constant):
                        mode_val = str(node.args[0].value)
                    for kw in node.keywords:
                        if kw.arg == "mode" and isinstance(kw.value, ast.Constant):
                            mode_val = str(kw.value.value)
                    if "b" not in mode_val:
                        enc_kw = [kw for kw in node.keywords if kw.arg == "encoding"]
                        self.assertTrue(
                            enc_kw
                            and isinstance(enc_kw[0].value, ast.Constant)
                            and enc_kw[0].value.value == "utf-8",
                            f"{py_file.relative_to(ROOT)}:{node.lineno} 文本模式 open() 必须显式指定 encoding='utf-8'",
                        )

    def test_videodub_ast_has_zero_web_framework_imports(self) -> None:
        import ast

        forbidden = {"fastapi", "starlette", "uvicorn", "webapi"}
        for py_file in sorted((ROOT / "videodub").rglob("*.py")):
            if "__pycache__" in py_file.parts:
                continue
            tree = ast.parse(py_file.read_text(encoding="utf-8"), filename=str(py_file))
            for node in ast.walk(tree):
                if isinstance(node, ast.Import):
                    for alias in node.names:
                        top = alias.name.split(".")[0]
                        self.assertNotIn(top, forbidden, f"{py_file.name} 严禁导入 {top}")
                elif isinstance(node, ast.ImportFrom) and node.module:
                    top = node.module.split(".")[0]
                    self.assertNotIn(top, forbidden, f"{py_file.name} 严禁导入 {top}")

    def test_open_source_gitignore_and_zero_hardcoded_secrets(self) -> None:
        import re

        gitignore = ROOT / ".gitignore"
        env_example = ROOT / ".env.example"
        self.assertTrue(gitignore.is_file(), "开源仓库根目录必须包含 .gitignore")
        self.assertTrue(env_example.is_file(), "开源仓库根目录必须包含 .env.example")

        gi_text = gitignore.read_text(encoding="utf-8")
        for rule in (".env", ".env.*", "projects/*", "misc/"):
            self.assertIn(rule, gi_text, f".gitignore 必须忽略 {rule}")

        secret_res = (
            re.compile(r"AIza[0-9A-Za-z_\-]{20,}"),
            re.compile(r"\bsk[_-][0-9A-Za-z_\-]{20,}\b"),
            re.compile(r"\b(?:ghp|gho|ghu|ghs|ghr)_[0-9A-Za-z]{20,}\b"),
            re.compile(r"\bAKIA[0-9A-Z]{16}\b"),
        )
        tracked_targets = [
            ROOT / ".env.example",
            ROOT / "README.md",
            ROOT / "AGENTS.md",
            ROOT / "requirements.txt",
            *sorted((ROOT / "videodub").rglob("*.py")),
            *sorted((ROOT / "webapi").rglob("*.py")),
            *sorted((ROOT / "frontend" / "src").rglob("*")),
            *sorted((ROOT / "prompts").rglob("*.md")),
            *sorted((ROOT / "tests").rglob("*.py")),
        ]
        for fp in tracked_targets:
            if not fp.is_file() or "__pycache__" in fp.parts:
                continue
            content = fp.read_text(encoding="utf-8")
            for pat in secret_res:
                self.assertIsNone(
                    pat.search(content),
                    f"{fp.relative_to(ROOT)} 检测到疑似明文密钥模式: {pat.pattern}",
                )


if __name__ == "__main__":
    unittest.main()