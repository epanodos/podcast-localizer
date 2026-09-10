import importlib.util
import json
import sys
import tempfile
import unittest
from pathlib import Path


MODULE_PATH = Path(__file__).resolve().parents[1] / "pipeline" / "full_pipeline.py"
SPEC = importlib.util.spec_from_file_location("full_pipeline", MODULE_PATH)
pipeline = importlib.util.module_from_spec(SPEC)
assert SPEC.loader is not None
sys.modules[SPEC.name] = pipeline
SPEC.loader.exec_module(pipeline)


class FakeTokenizer:
    def tokenize(self, text):
        return list(text)

    def split_segments(self, tokens, maximum):
        return [tokens] if len(tokens) <= maximum else [tokens[:maximum], tokens[maximum:]]


class FakeBackend:
    def __init__(self, identity="fake-model-v1", fail_on=None):
        self.tokenizer = FakeTokenizer()
        self.identity = identity
        self.fail_on = fail_on
        self.calls = []

    def runtime_identity(self):
        return {"fake_model": self.identity, "fake_code": "test"}

    def render(self, reference, text, destination):
        self.calls.append(text)
        if self.fail_on == len(self.calls):
            raise RuntimeError("controlled fake interruption")
        # One second, and active PCM reaches both outer edges so trimming is stable.
        pipeline.write_pcm_wav(destination, pipeline.WaveSpec(1, 2, 1000), (1000).to_bytes(2, "little", signed=True) * 1000)


def write_reference(path):
    pipeline.write_pcm_wav(path, pipeline.WaveSpec(1, 2, 1000), (200).to_bytes(2, "little", signed=True) * 100)


def write_plan(path, two_units=True):
    units = [
        {"id": "u0001", "speaker": "A", "text": "第一句。", "en_text": "First sentence.",
         "source_start": 0.0, "source_end": 1.0, "source_segment_ids": [1]},
        {"id": "u0002", "speaker": "B", "text": "第二句。", "en_text": "Second sentence.",
         "source_start": 1.0, "source_end": 2.0, "source_segment_ids": [2]},
    ]
    path.write_text(json.dumps({"schema_version": 1, "units": units if two_units else units[:1]}, ensure_ascii=False), encoding="utf-8")


class FullPipelineTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.plan = self.root / "plan.json"
        self.ref_a, self.ref_b = self.root / "a.wav", self.root / "b.wav"
        write_plan(self.plan)
        write_reference(self.ref_a); write_reference(self.ref_b)

    def tearDown(self):
        self.temp.cleanup()

    def invoke(self, backend, output, **kwargs):
        return pipeline.run_pipeline(self.plan, output, self.ref_a, self.ref_b, None, backend=backend, **kwargs)

    def test_check_only_does_not_render_or_create_output(self):
        output = self.root / "full_v1"
        backend = FakeBackend()
        result = self.invoke(backend, output, check_only=True)
        self.assertEqual(result["status"], "checked")
        self.assertEqual(backend.calls, [])
        self.assertFalse(output.exists())

    def test_cache_reuse_and_key_change_are_safe(self):
        output = self.root / "full_v1"
        first = FakeBackend("one")
        self.invoke(first, output)
        self.assertEqual(len(first.calls), 2)
        cached = FakeBackend("one")
        self.assertEqual(self.invoke(cached, output, resume=True)["status"], "already_assembled")
        self.assertEqual(cached.calls, [])
        with self.assertRaisesRegex(RuntimeError, "Cache key mismatch"):
            self.invoke(FakeBackend("two"), output, resume=True)

    def test_corrupt_wav_and_non_resume_are_not_overwritten(self):
        output = self.root / "full_v1"
        self.invoke(FakeBackend(), output, limit=1)
        with self.assertRaises(FileExistsError):
            self.invoke(FakeBackend(), output)
        (output / "units" / "u0001.wav").write_bytes(b"not a wav")
        with self.assertRaisesRegex(RuntimeError, "Cached WAV is not valid"):
            self.invoke(FakeBackend(), output, resume=True)

    def test_controlled_interruption_resumes_only_missing_unit(self):
        output = self.root / "full_v1"
        with self.assertRaisesRegex(RuntimeError, "controlled fake interruption"):
            self.invoke(FakeBackend(fail_on=2), output)
        resumed = FakeBackend()
        result = self.invoke(resumed, output, resume=True)
        self.assertEqual(result["status"], "assembled")
        self.assertEqual(resumed.calls, ["第二句。"])

    def test_timeline_gaps_and_assemble_only(self):
        output = self.root / "full_v1"
        self.invoke(FakeBackend(), output, limit=1)
        with self.assertRaisesRegex(RuntimeError, "Assembly requires all units ready"):
            self.invoke(FakeBackend(), output, resume=True, assemble_only=True)
        self.invoke(FakeBackend(), output, resume=True)
        timing = json.loads((output / "timing.json").read_text(encoding="utf-8"))
        self.assertEqual([(item["start"], item["end"], item["gap_after_ms"]) for item in timing],
                         [(0.0, 1.0, 200), (1.2, 2.2, 0)])
        self.assertTrue((output / "master.wav").is_file())

    def test_render_only_supports_later_extended_plan_and_explicit_reassembly(self):
        output = self.root / "full_v1"
        self.invoke(FakeBackend(), output, render_only=True)
        self.assertFalse((output / "master.wav").exists())
        self.invoke(FakeBackend(), output, resume=True)
        extended = json.loads(self.plan.read_text(encoding="utf-8"))
        extended["units"].append({"id": "u0003", "speaker": "A", "text": "第三句。", "en_text": "Third sentence.",
                                  "source_start": 2.0, "source_end": 3.0, "source_segment_ids": [3]})
        self.plan.write_text(json.dumps(extended, ensure_ascii=False), encoding="utf-8")
        self.invoke(FakeBackend(), output, resume=True, render_only=True)
        with self.assertRaisesRegex(FileExistsError, "different plan"):
            self.invoke(FakeBackend(), output, resume=True, assemble_only=True)
        result = self.invoke(FakeBackend(), output, resume=True, assemble_only=True,
                          reassemble=True, output_version="v2")
        self.assertEqual(result["status"], "assembled")
        self.assertTrue((output / "master_v2.wav").exists())

    def test_rejects_unknown_speaker_and_empty_text(self):
        bad = json.loads(self.plan.read_text(encoding="utf-8"))
        bad["units"][0]["speaker"] = "?"
        self.plan.write_text(json.dumps(bad, ensure_ascii=False), encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "speaker"):
            self.invoke(FakeBackend(), self.root / "out", check_only=True)
        bad["units"][0]["speaker"] = "A"; bad["units"][0]["text"] = " "
        self.plan.write_text(json.dumps(bad, ensure_ascii=False), encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "text"):
            self.invoke(FakeBackend(), self.root / "out", check_only=True)

    def test_explicit_reading_units_must_reconstruct_each_parent(self):
        plan = json.loads(self.plan.read_text(encoding="utf-8"))
        plan["reading_units"] = [
            {"id": "r1", "parent_id": "u0001", "text": "第一"},
            {"id": "r2", "parent_id": "u0001", "text": "句。"},
            {"id": "r3", "parent_id": "u0002", "text": "第二句。"},
        ]
        self.plan.write_text(json.dumps(plan, ensure_ascii=False), encoding="utf-8")
        result = self.invoke(FakeBackend(), self.root / "out", check_only=True)
        self.assertEqual(result["units"][0]["reading_units"], ["第一", "句。"])
        plan["reading_units"][1]["text"] = "错。"
        self.plan.write_text(json.dumps(plan, ensure_ascii=False), encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "reconstruct"):
            self.invoke(FakeBackend(), self.root / "out", check_only=True)

    def test_source_turn_ids_are_trace_metadata_not_audio_cache_input(self):
        output = self.root / "full_v1"
        plan = json.loads(self.plan.read_text(encoding="utf-8"))
        plan["units"][0]["source_turn_ids"] = ["turn-001", "turn-001a"]
        self.plan.write_text(json.dumps(plan, ensure_ascii=False), encoding="utf-8")
        self.invoke(FakeBackend(), output)
        manifest = json.loads((output / "manifest.json").read_text(encoding="utf-8"))
        bilingual = json.loads((output / "bilingual.json").read_text(encoding="utf-8"))
        self.assertEqual(manifest["units"][0]["source_turn_ids"], ["turn-001", "turn-001a"])
        self.assertEqual(bilingual[0]["source_turn_ids"], ["turn-001", "turn-001a"])
        changed = json.loads(self.plan.read_text(encoding="utf-8"))
        changed["units"][0]["source_turn_ids"] = ["turn-001b"]
        self.plan.write_text(json.dumps(changed, ensure_ascii=False), encoding="utf-8")
        cached = FakeBackend()
        self.assertEqual(self.invoke(cached, output, resume=True, render_only=True)["status"], "partial")
        self.assertEqual(cached.calls, [])
        with self.assertRaisesRegex(FileExistsError, "different plan"):
            self.invoke(FakeBackend(), output, resume=True, assemble_only=True)
        self.invoke(FakeBackend(), output, resume=True, assemble_only=True,
                    reassemble=True, output_version="trace-v2")
        rebuilt = json.loads((output / "manifest_trace-v2.json").read_text(encoding="utf-8"))
        self.assertEqual(rebuilt["units"][0]["source_turn_ids"], ["turn-001b"])

    def test_complete_protected_term_cannot_cross_explicit_boundary(self):
        plan = json.loads(self.plan.read_text(encoding="utf-8"))
        plan["units"][0]["text"] = "罗伯斯庇尔发言。"
        plan["reading_units"] = [
            {"id": "r1", "parent_id": "u0001", "text": "罗伯斯"},
            {"id": "r2", "parent_id": "u0001", "text": "庇尔发言。"},
            {"id": "r3", "parent_id": "u0002", "text": "第二句。"},
        ]
        self.plan.write_text(json.dumps(plan, ensure_ascii=False), encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "Protected term split: 罗伯斯庇尔"):
            self.invoke(FakeBackend(), self.root / "out", check_only=True)

    def test_local_auxiliary_paths_are_absolute_and_offline_only(self):
        runtime = self.root / "runtime"
        cache = runtime / "checkpoints" / "hf_cache"
        (cache / "w2v-bert-2.0").mkdir(parents=True)
        (cache / "w2v-bert-2.0" / "config.json").write_text("{}", encoding="utf-8")
        (cache / "bigvgan").mkdir()
        for path in (cache / "semantic_codec_model.safetensors", cache / "campplus_cn_common.bin",
                     cache / "bigvgan" / "config.json", cache / "bigvgan" / "bigvgan_generator.pt"):
            path.write_bytes(b"x")
        backend = object.__new__(pipeline.IndexTTSBackend)
        backend.runtime = runtime
        paths = backend.local_auxiliary_paths()
        self.assertTrue(all(Path(value).is_absolute() for value in paths.values()))
        (cache / "campplus_cn_common.bin").unlink()
        with self.assertRaisesRegex(FileNotFoundError, "refusing downloader path"):
            backend.local_auxiliary_paths()


if __name__ == "__main__":
    unittest.main()
