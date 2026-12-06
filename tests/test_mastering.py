from __future__ import annotations

import array
import math
from pathlib import Path
import shutil
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from pipeline import core, delivery, mastering
from pipeline.config import atomic_write_json, file_sha256, read_json


def _tone(path: Path, freq: float = 300.0, seconds: float = 1.0, rate: int = 16000) -> Path:
    n = int(rate * seconds)
    samples = array.array("h", (int(round(32767 * 0.25 * math.sin(2 * math.pi * freq * i / rate))) for i in range(n)))
    if sys.byteorder != "little":
        samples.byteswap()
    core.write_pcm_wav(path, core.WaveSpec(1, 2, rate), samples.tobytes())
    return path


class MasteringAndDeliveryTests(unittest.TestCase):
    def test_boundary_gap_rules(self) -> None:
        u1 = {"id": "u1", "speaker": "A", "text": "正常陈述。"}
        u2 = {"id": "u2", "speaker": "A", "text": "继续补充。"}
        u3 = {"id": "u3", "speaker": "B", "text": "换人发言。"}
        u4 = {"id": "u4", "speaker": "B", "text": "“引用一段原话。”"}
        u5 = {"id": "u5", "speaker": "A", "text": "新章节开始。"}

        self.assertEqual(mastering.boundary_gap_ms(u1, u2, set()), (125, "same_speaker"))
        self.assertEqual(mastering.boundary_gap_ms(u2, u3, set()), (235, "speaker_change"))
        self.assertEqual(mastering.boundary_gap_ms(u3, u4, set()), (330, "quotation"))
        self.assertEqual(mastering.boundary_gap_ms(u4, u5, {"u5"}), (650, "chapter"))

    def test_edit_mix_fades_and_master_episode(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            w1 = _tone(root / "u1.wav", 260.0, 1.0)
            w2 = _tone(root / "u2.wav", 340.0, 1.0)
            units = [
                {"id": "u1", "speaker": "A", "text": "第一段。", "en_text": "One.", "source_start": 0, "source_end": 1, "source_segment_ids": [1], "path": str(w1), "sha256": file_sha256(w1)},
                {"id": "u2", "speaker": "B", "text": "第二段。", "en_text": "Two.", "source_start": 1, "source_end": 2, "source_segment_ids": [2], "path": str(w2), "sha256": file_sha256(w2)},
            ]
            manifest = root / "render" / "manifest.json"
            atomic_write_json(manifest, {"schema_version": 1, "units": units})
            chapters = [{"unit_id": "u1", "title": "开场", "summary": "测试。"}, {"unit_id": "u2", "title": "第二章", "summary": "继续。"}]

            out_pcm = root / "mastered_pcm"
            res = mastering.master_episode(manifest, out_pcm, chapters=chapters, skip_loudnorm=True)
            self.assertEqual(res["status"], "mastered")
            rows = read_json(out_pcm / "timing.json")
            self.assertEqual(rows[0]["boundary"], "chapter")
            self.assertGreaterEqual(rows[0]["gap_after_ms"], 640.0)
            # Verify fade-in smoothed first sample to 0.
            master_wav = core.read_pcm_wav(out_pcm / "master.wav")
            first_sample = int.from_bytes(master_wav.frames[:2], "little", signed=True)
            self.assertEqual(first_sample, 0)

            # If FFmpeg is installed, also verify two-pass EBU R128 mastering.
            if shutil.which("ffmpeg") and shutil.which("ffprobe"):
                out_ff = root / "mastered_ff"
                res_ff = mastering.master_episode(manifest, out_ff, chapters=chapters, skip_loudnorm=False)
                self.assertEqual(res_ff["status"], "mastered")
                ebur = res_ff["mastering"]["ebur128_mp3"]
                self.assertLessEqual(abs(ebur["lufs"] - (-16.0)), 0.35)
                self.assertLessEqual(ebur["dbtp"], -1.1)

    def test_build_sidecars(self) -> None:
        metadata = {
            "number": "001",
            "podcast": "Example Show",
            "original_episode": "12",
            "original_title": "Original Ep",
            "chinese_title": "示例中文期",
            "hosts": [{"name_zh": "甲", "name_original": "Alice"}],
        }
        rows = [
            {"id": "u1", "speaker": "A", "text": "你好世界。", "en_text": "Hello world.", "start": 0.0, "end": 2.5},
        ]
        chapters = [{"unit_id": "u1", "title": "开场", "summary": "开场介绍。"}]
        prose = {"summary": "本期测试简介。", "host_roles": "单人主讲。"}
        files = delivery.build_sidecars(metadata, rows, chapters, prose)
        self.assertIn("EP.001｜示例中文期", files["节目简介.md"])
        self.assertIn("Example Show", files["节目简介.md"])
        self.assertIn("00:00:00,000 --> 00:00:02,500", files["chinese.srt"])


if __name__ == "__main__":
    unittest.main()
