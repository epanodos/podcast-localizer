from __future__ import annotations

import array
import math
from pathlib import Path
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from pipeline import audio_qa, core
from pipeline.config import atomic_write_json


def _write_samples(path: Path, samples: list[int], rate: int = 8000) -> Path:
    arr = array.array("h", samples)
    if sys.byteorder != "little":
        arr.byteswap()
    core.write_pcm_wav(path, core.WaveSpec(1, 2, rate), arr.tobytes())
    return path


class AudioQaTests(unittest.TestCase):
    def test_detects_silence_hole_clipping_and_abrupt_cutoff(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            rate = 8000
            tone_1s = [int(round(6000 * math.sin(2 * math.pi * 300 * i / rate))) for i in range(rate)]
            silence_02s = [0] * int(rate * 0.2)
            silence_15s = [0] * int(rate * 1.5)

            clean_wav = _write_samples(root / "clean.wav", silence_02s + tone_1s + silence_02s, rate)
            hole_wav = _write_samples(root / "hole.wav", silence_02s + tone_1s[:4000] + silence_15s + tone_1s[:4000] + silence_02s, rate)
            clip_wav = _write_samples(root / "clip.wav", silence_02s + [32767] * 30 + tone_1s[:4000] + silence_02s, rate)
            cutoff_wav = _write_samples(root / "cutoff.wav", silence_02s + [int(round(20000 * math.sin(2 * math.pi * 300 * i / rate))) for i in range(rate)], rate)

            manifest = root / "manifest.json"
            atomic_write_json(
                manifest,
                {
                    "units": [
                        {"id": "u_clean", "speaker": "A", "text": "正常语速测试句子。", "path": str(clean_wav)},
                        {"id": "u_hole", "speaker": "A", "text": "中间出现静音洞。", "path": str(hole_wav)},
                        {"id": "u_clip", "speaker": "A", "text": "发生削波爆音。", "path": str(clip_wav)},
                        {"id": "u_cut", "speaker": "A", "text": "尾音突然截断。", "path": str(cutoff_wav)},
                    ]
                },
            )
            report = audio_qa.inspect_episode(manifest, report_path=root / "qa.json")
            self.assertEqual(report["status"], "flagged")
            by_id = {u["id"]: u["flags"] for u in report["units"]}
            self.assertEqual(by_id["u_clean"], [])
            self.assertIn("inner_silence_hole", by_id["u_hole"])
            self.assertIn("clipping", by_id["u_clip"])
            self.assertIn("abrupt_tail_cutoff", by_id["u_cut"])

    def test_spoken_number_chinese_expansion(self) -> None:
        year = "".join(ch for ch, _ in audio_qa.spoken_number("1789", 0, digitwise=True))
        self.assertEqual(year, "一七八九")
        cardinal = "".join(ch for ch, _ in audio_qa.spoken_number("2050", 0, digitwise=False))
        self.assertEqual(cardinal, "两千零五十")


if __name__ == "__main__":
    unittest.main()
