from __future__ import annotations

import json
from pathlib import Path
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from pipeline import core, tts_perf
from pipeline.cli import SimpleCharTokenizer
from pipeline.config import atomic_write_json, read_json


class RecordingBackend:
    tokenizer = SimpleCharTokenizer()

    def __init__(self) -> None:
        self.calls: list[tuple[str, str]] = []
        self.released = False

    def runtime_identity(self) -> dict[str, object]:
        return {"backend": "recording-mock"}

    def render(self, reference: Path, text: str, destination: Path) -> None:
        self.calls.append((reference.stem, text))
        core.write_pcm_wav(destination, core.WaveSpec(1, 2, 8000), b"\x00\x06" * 4000)

    def release(self) -> None:
        self.released = True


class TtsPerfTests(unittest.TestCase):
    def _fixture(self, tmp: Path) -> tuple[Path, dict[str, Path]]:
        refs: dict[str, Path] = {}
        for label in ("A", "B", "C"):
            p = tmp / f"ref_{label}.wav"
            core.write_pcm_wav(p, core.WaveSpec(1, 2, 8000), b"\x00\x05" * 1000)
            refs[label] = p
        plan = {
            "schema_version": 1,
            "units": [
                {"id": "u1", "speaker": "A", "text": "甲第一句。", "en_text": "A1", "source_start": 0, "source_end": 1, "source_segment_ids": [1]},
                {"id": "u2", "speaker": "B", "text": "乙第一句。", "en_text": "B1", "source_start": 1, "source_end": 2, "source_segment_ids": [2]},
                {"id": "u3", "speaker": "A", "text": "甲第二句。", "en_text": "A2", "source_start": 2, "source_end": 3, "source_segment_ids": [3]},
                {"id": "u4", "speaker": "C", "text": "丙插话。", "en_text": "C1", "source_start": 3, "source_end": 4, "source_segment_ids": [4]},
                {"id": "u5", "speaker": "B", "text": "乙第二句。", "en_text": "B2", "source_start": 4, "source_end": 5, "source_segment_ids": [5]},
            ],
        }
        plan_path = tmp / "render_plan.json"
        atomic_write_json(plan_path, plan)
        return plan_path, refs

    def test_grouped_render_batches_by_speaker_and_preserves_plan_order(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            plan_path, refs = self._fixture(root)
            out = root / "out"
            backend = RecordingBackend()

            res = tts_perf.grouped_render(plan_path, out, backend, refs)
            self.assertEqual(res["status"], "assembled")
            self.assertTrue(backend.released)
            # Rendered strictly grouped by speaker: A, A, B, B, C.
            self.assertEqual([sp for sp, _ in backend.calls], ["ref_A", "ref_A", "ref_B", "ref_B", "ref_C"])
            # Assembled strictly in original conversation order: u1..u5.
            timing = read_json(out / "timing.json")
            self.assertEqual([row["id"] for row in timing], ["u1", "u2", "u3", "u4", "u5"])

            # Repeat run hits 100% cache.
            backend2 = RecordingBackend()
            res2 = tts_perf.grouped_render(plan_path, out, backend2, refs)
            self.assertEqual(res2["cache_hits"], 5)
            self.assertEqual(backend2.calls, [])

            # Targeted repair (--only-id u3 --force) only re-renders u3.
            backend3 = RecordingBackend()
            res3 = tts_perf.grouped_render(plan_path, out, backend3, refs, only_ids=["u3"], force=True)
            self.assertEqual(res3["rendered"], ["u3"])
            self.assertEqual(len(backend3.calls), 1)

    def test_limit_partial_then_resume(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            plan_path, refs = self._fixture(root)
            out = root / "out"
            b1 = RecordingBackend()
            r1 = tts_perf.grouped_render(plan_path, out, b1, refs, limit=2)
            self.assertEqual(r1["status"], "partial")
            self.assertEqual(r1["completed"], 2)

            b2 = RecordingBackend()
            r2 = tts_perf.grouped_render(plan_path, out, b2, refs)
            self.assertEqual(r2["status"], "assembled")
            self.assertEqual(len(b2.calls), 3)


if __name__ == "__main__":
    unittest.main()
