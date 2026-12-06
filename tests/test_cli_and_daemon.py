from __future__ import annotations

import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from pipeline import cli, gpu_daemon
from pipeline.config import ProjectConfig, atomic_write_json, read_json


class CliAndDaemonTests(unittest.TestCase):
    def test_doctor_init_preflight_status_and_daemon_scan(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp) / "ws"
            fake_audio = Path(tmp) / "sample.mp3"
            fake_audio.write_bytes(b"ID3-fake-audio-for-init-test")

            # doctor runs cleanly without project.json
            doc = cli.cmd_doctor(ProjectConfig(workspace=ws), cli.build_parser().parse_args(["doctor"]))
            self.assertIn("python", doc)
            self.assertIn("next_steps", doc)

            # init creates episode scaffold
            rc = cli.main(["--workspace", str(ws), "init", "--episode", "ep001", "--audio", str(fake_audio), "--number", "001", "--title", "测试集"])
            self.assertEqual(rc, 0)
            cfg = ProjectConfig(workspace=ws)
            ep_dir = cfg.episode_dir("ep001")
            self.assertEqual(gpu_daemon.episode_stage(cfg, ep_dir), "ready_asr")

            # Dropping a translated plan advances stage to ready_preflight
            plan = read_json(ROOT / "examples" / "plan.json")
            atomic_write_json(ep_dir / "engine" / "final_plan.json", plan)
            self.assertEqual(gpu_daemon.episode_stage(cfg, ep_dir), "ready_preflight")

            # preflight --mock-tokenizer freezes render_plan.json and advances to ready_render
            rc = cli.main(["--workspace", str(ws), "preflight", "--episode", "ep001", "--mock-tokenizer"])
            self.assertEqual(rc, 0)
            self.assertEqual(gpu_daemon.episode_stage(cfg, ep_dir), "ready_render")

            # Priority ordering: deliver > asr > render > preflight
            ep2 = cfg.episode_dir("ep002")
            (ep2 / "output" / "render").mkdir(parents=True)
            for name in ("manifest.json", "master.wav", "timing.json"):
                (ep2 / "output" / "render" / name).write_text("{}", encoding="utf-8")
            jobs, issues = gpu_daemon.scan_ready_jobs(cfg)
            self.assertEqual(issues, [])
            self.assertEqual(jobs, [("deliver", "ep002"), ("render", "ep001")])

    def test_end_to_end_demo_and_cache_hit_resume(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            demo_dir = Path(tmp) / "demo"
            p1 = subprocess.run(
                [sys.executable, str(ROOT / "localizer.py"), "demo", "--output", str(demo_dir)],
                capture_output=True,
                encoding="utf-8",
                check=True,
            )
            r1 = json.loads(p1.stdout)
            self.assertEqual(r1["status"], "ok")
            self.assertEqual(r1["render"]["cache_hits"], 0)
            self.assertEqual(r1["render"]["speaker_render_order"], ["ref_A", "ref_B", "ref_C"])
            self.assertEqual(r1["qa"]["status"], "clean")

            # Second run verifies 100% cache hit
            p2 = subprocess.run(
                [sys.executable, str(ROOT / "localizer.py"), "demo", "--output", str(demo_dir)],
                capture_output=True,
                encoding="utf-8",
                check=True,
            )
            r2 = json.loads(p2.stdout)
            self.assertEqual(r2["render"]["cache_hits"], 3)
            self.assertEqual(r2["render"]["rendered_now"], [])


if __name__ == "__main__":
    unittest.main()
