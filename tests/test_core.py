from __future__ import annotations

import json
from pathlib import Path
import sys
import tempfile
import types
import unittest

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from pipeline import core
from pipeline.cli import SimpleCharTokenizer


def make_wav(path: Path, seconds: float = 0.25, rate: int = 8000) -> Path:
    frames = b"\x00\x04" * int(rate * seconds)
    core.write_pcm_wav(path, core.WaveSpec(1, 2, rate), frames)
    return path


class CoreTests(unittest.TestCase):
    def test_validate_plan_supports_arbitrary_speakers(self) -> None:
        plan = {
            "schema_version": 1,
            "units": [
                {"id": "u1", "speaker": "HostA", "text": "你好。", "en_text": "Hi.", "source_start": 0, "source_end": 1, "source_segment_ids": [1]},
                {"id": "u2", "speaker": "Guest_C", "text": "很高兴加入。", "en_text": "Glad to join.", "source_start": 1, "source_end": 2, "source_segment_ids": [2]},
            ],
        }
        entries = core.validate_plan(plan, allowed_speakers=["HostA", "Guest_C"])
        self.assertEqual([e["speaker"] for e in entries], ["HostA", "Guest_C"])
        with self.assertRaises(ValueError):
            core.validate_plan(plan, allowed_speakers=["HostA"])

    def test_semantic_dp_and_protected_terms(self) -> None:
        tok = SimpleCharTokenizer()
        text = "第一句讨论了凡尔赛宫的历史背景。" + "第二句继续补充当时欧洲宫廷政治的复杂局面。"
        parts = core.semantic_units(text, tok, max_tokens=25)
        self.assertEqual("".join(parts), text)
        self.assertEqual(len(parts), 2)
        core.check_protected_boundaries(text, parts, ["凡尔赛宫"])

        with self.assertRaises(ValueError):
            core.check_protected_boundaries("我们来到凡尔赛宫参观。", ["我们来到凡尔", "赛宫参观。"], ["凡尔赛宫"])

    def test_explicit_reading_breaks_validation(self) -> None:
        tok = SimpleCharTokenizer()
        plan = {
            "schema_version": 1,
            "units": [
                {"id": "u1", "speaker": "A", "text": "这是一句很长很长但是没有句号的演示口语文本", "en_text": "long", "source_start": 0, "source_end": 2, "source_segment_ids": [1]},
            ],
        }
        entries = core.validate_plan(plan)
        with self.assertRaises(ValueError):
            core.build_reading_units(plan, entries, tok, max_tokens=10)
        parts_by_id, readings, _ = core.build_reading_units(
            plan, entries, tok,
            explicit_breaks={"u1": ["这是一句很长很长", "但是没有句号的", "演示口语文本"]},
            max_tokens=10,
        )
        self.assertEqual(len(parts_by_id["u1"]), 3)
        self.assertEqual(len(readings), 3)

        with self.assertRaises(ValueError):
            core.build_reading_units(
                plan, entries, tok,
                explicit_breaks={"u1": ["篡改了文本"]},
                max_tokens=10,
            )

    def test_recover_uncommitted_truncates_partial_journal_and_quarantines(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp)
            make_wav(core.unit_wav_path(out, "u1"))
            make_wav(core.unit_wav_path(out, "u2"))
            journal = out / "manifest.journal.jsonl"
            valid_line = json.dumps({"event": "complete", "id": "u1", "path": str(core.unit_wav_path(out, "u1"))})
            journal.write_bytes((valid_line + "\n{\"event\":\"started\",\"id\":\"u2\"").encode("utf-8"))

            recovered = core.recover_uncommitted(out, ["u1", "u2"])
            self.assertIn("journal-tail", recovered)
            self.assertTrue(core.unit_wav_path(out, "u1").exists())
            self.assertFalse(core.unit_wav_path(out, "u2").exists())
            self.assertEqual(set(core.journal_state(journal).keys()), {"u1"})

    def test_indextts_kwargs_adapts_upstream_and_offline_builds(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            runtime = Path(tmp) / "rt"
            (runtime / "checkpoints").mkdir(parents=True)

            backend = object.__new__(core.IndexTTSBackend)
            backend.runtime = runtime
            backend.glossary = {}
            backend.offline = False

            # Simulate standard upstream IndexTTS2 (no aux_paths parameter).
            fake_mod = types.ModuleType("indextts.infer_v2")

            class UpstreamTTS:
                def __init__(self, cfg_path="", model_dir="", use_fp16=False, use_cuda_kernel=None, use_deepspeed=False):
                    pass

            fake_mod.IndexTTS2 = UpstreamTTS  # type: ignore[attr-defined]
            fake_pkg = types.ModuleType("indextts")
            fake_pkg.infer_v2 = fake_mod  # type: ignore[attr-defined]
            old_pkg, old_mod = sys.modules.get("indextts"), sys.modules.get("indextts.infer_v2")
            sys.modules["indextts"] = fake_pkg
            sys.modules["indextts.infer_v2"] = fake_mod
            try:
                kwargs = backend.build_init_kwargs({"use_accel": True})
                self.assertNotIn("aux_paths", kwargs)
                self.assertNotIn("use_accel", kwargs)
                self.assertTrue(kwargs["use_fp16"])

                # Now simulate extended offline build with aux_paths and use_accel.
                class OfflineTTS:
                    def __init__(self, cfg_path="", model_dir="", use_fp16=False, use_cuda_kernel=None, use_deepspeed=False, use_accel=False, aux_paths=None):
                        pass

                fake_mod.IndexTTS2 = OfflineTTS  # type: ignore[attr-defined]
                cache = runtime / "checkpoints" / "hf_cache"
                (cache / "w2v-bert-2.0").mkdir(parents=True)
                (cache / "w2v-bert-2.0" / "config.json").write_text("{}", encoding="utf-8")
                (cache / "semantic_codec_model.safetensors").write_bytes(b"ok")
                (cache / "campplus_cn_common.bin").write_bytes(b"ok")
                (cache / "bigvgan").mkdir(parents=True)
                (cache / "bigvgan" / "config.json").write_text("{}", encoding="utf-8")
                (cache / "bigvgan" / "bigvgan_generator.pt").write_bytes(b"ok")

                kwargs2 = backend.build_init_kwargs({"use_accel": True})
                self.assertIn("aux_paths", kwargs2)
                self.assertTrue(kwargs2["use_accel"])
            finally:
                if old_pkg is None:
                    sys.modules.pop("indextts", None)
                else:
                    sys.modules["indextts"] = old_pkg
                if old_mod is None:
                    sys.modules.pop("indextts.infer_v2", None)
                else:
                    sys.modules["indextts.infer_v2"] = old_mod


if __name__ == "__main__":
    unittest.main()
