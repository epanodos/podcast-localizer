"""Temporary-fixture regression tests for the wrapper; no episode files change."""
import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock
from pathlib import Path

import localizer_run as runner


class LocalizerRunTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name).resolve()
        self.input = self.root / "input.txt"; self.input.write_text("first", encoding="utf-8")
        self.output = self.root / "out.txt"; self.counter = self.root / "count.txt"; self.failure_flag = self.root / "fail.flag"
        self.script = self.root / "worker.py"
        self.script.write_text('''import sys, time
from pathlib import Path
source, output, counter, failure, delay = map(Path, sys.argv[1:6])
if failure.exists():
    print("requested failure", file=sys.stderr); raise SystemExit(9)
time.sleep(float(delay.read_text(encoding="utf-8")))
counter.write_text(str(int(counter.read_text() if counter.exists() else "0") + 1), encoding="utf-8")
output.write_text(source.read_text(encoding="utf-8"), encoding="utf-8")
''', encoding="utf-8")
        self.delay = self.root / "delay.txt"; self.delay.write_text("0", encoding="utf-8")
        self.config_path = self.root / "run.json"
        self.write_config()

    def write_config(self, uses_gpu=False):
        config = {"schema_version": 1, "episode_root": str(self.root), "state_path": ".localizer/state.json",
                  "steps": {"build": {"interpreter": sys.executable, "script": str(self.script),
                  "args": [str(self.input), str(self.output), str(self.counter), str(self.failure_flag), str(self.delay)],
                  "cwd": str(self.root), "uses_gpu": uses_gpu, "inputs": ["input.txt"], "outputs": ["out.txt"], "dependencies": []}}}
        self.config_path.write_text(json.dumps(config), encoding="utf-8")

    def test_absolute_paths_foreign_cwd_and_verified_cache(self):
        old = Path.cwd(); other = Path(tempfile.gettempdir())
        try:
            os.chdir(other)
            self.assertEqual(runner.run(self.config_path, "build")[0], 0)
            self.assertEqual(runner.run(self.config_path, "build")[1]["status"], "skipped")
        finally:
            os.chdir(old)
        self.assertEqual(self.counter.read_text(encoding="utf-8"), "1")

    def test_interpreter_alias_is_not_resolved_to_native_unicode_prefix(self):
        executable = Path(sys.executable)
        original_resolve = Path.resolve
        unicode_target = self.root / "中文运行库" / "python.exe"
        def resolve_with_alias(path, *args, **kwargs):
            return unicode_target if path == executable else original_resolve(path, *args, **kwargs)
        with mock.patch.object(Path, "resolve", autospec=True, side_effect=resolve_with_alias):
            _, _, _, steps = runner.load_config(self.config_path)
        self.assertEqual(steps["build"]["interpreter"], executable.absolute())
        self.assertNotEqual(steps["build"]["interpreter"], unicode_target)

    def test_bad_output_input_and_reference_change_invalidate_cache(self):
        runner.run(self.config_path, "build")
        self.output.write_text("corrupt", encoding="utf-8")
        runner.run(self.config_path, "build")
        self.input.write_text("changed reference", encoding="utf-8")
        runner.run(self.config_path, "build")
        self.assertEqual(self.counter.read_text(encoding="utf-8"), "3")
        self.assertEqual(self.output.read_text(encoding="utf-8"), "changed reference")

    def test_failure_is_recorded_then_recoverable(self):
        self.failure_flag.touch()
        code, result = runner.run(self.config_path, "build")
        self.assertEqual((code, result["status"]), (1, "failed"))
        self.failure_flag.unlink()
        self.assertEqual(runner.run(self.config_path, "build")[1]["status"], "passed")
        state = json.loads((self.root / ".localizer/state.json").read_text(encoding="utf-8"))
        self.assertEqual(state["steps"]["build"]["status"], "passed")

    def test_dependency_change_invalidates_downstream_and_cycle_is_rejected(self):
        middle = self.root / "middle.txt"
        config = json.loads(self.config_path.read_text(encoding="utf-8")); base = config["steps"]["build"]
        config["steps"] = {"prepare": {**base, "args": [str(self.input), str(middle), str(self.counter), str(self.failure_flag), str(self.delay)], "outputs": ["middle.txt"], "dependencies": []}, "build": {**base, "args": [str(middle), str(self.output), str(self.counter), str(self.failure_flag), str(self.delay)], "inputs": ["middle.txt"], "dependencies": ["prepare"]}}
        self.config_path.write_text(json.dumps(config), encoding="utf-8")
        self.assertEqual(runner.run(self.config_path, "prepare")[0], 0); self.assertEqual(runner.run(self.config_path, "build")[0], 0)
        self.input.write_text("upstream changed", encoding="utf-8")
        self.assertEqual(runner.run(self.config_path, "build")[1]["status"], "blocked")
        config["steps"]["prepare"]["dependencies"] = ["build"]
        self.config_path.write_text(json.dumps(config), encoding="utf-8")
        with self.assertRaises(runner.ConfigError): runner.load_config(self.config_path)

    def test_absolute_read_only_reference_and_live_exited_child_query(self):
        outside = tempfile.TemporaryDirectory(); self.addCleanup(outside.cleanup)
        reference = Path(outside.name) / "voice.wav"; reference.write_text("voice-one", encoding="utf-8")
        config = json.loads(self.config_path.read_text(encoding="utf-8")); config["steps"]["build"]["inputs"].append(str(reference)); self.config_path.write_text(json.dumps(config), encoding="utf-8")
        self.assertEqual(runner.run(self.config_path, "build")[0], 0)
        reference.write_text("voice-two", encoding="utf-8")
        self.assertEqual(runner.run(self.config_path, "build")[1]["status"], "passed")
        live = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(1)"])
        try:
            self.assertTrue(runner._process_alive(live.pid))
            state_path = self.root / ".localizer/state.json"; state_path.parent.mkdir(parents=True, exist_ok=True)
            state_path.write_text(json.dumps({"schema_version": 1, "steps": {"build": {"status": "running", "child_pid": live.pid}}}), encoding="utf-8")
            self.assertEqual(runner.status(self.config_path)["status"], "busy")
        finally:
            live.wait(timeout=5)
        self.assertFalse(runner._process_alive(live.pid))

    def test_explicit_environment_changes_invalidate_cache(self):
        config = json.loads(self.config_path.read_text(encoding="utf-8"))
        config["steps"]["build"]["env"] = {"LOCALIZER_TEST_PROFILE": "one"}
        self.config_path.write_text(json.dumps(config), encoding="utf-8")
        self.assertEqual(runner.run(self.config_path, "build")[0], 0)
        config["steps"]["build"]["env"]["LOCALIZER_TEST_PROFILE"] = "two"
        self.config_path.write_text(json.dumps(config), encoding="utf-8")
        self.assertEqual(runner.run(self.config_path, "build")[1]["status"], "passed")
        self.assertEqual(self.counter.read_text(), "2")

    def test_missing_or_bad_state_is_controlled_error(self):
        state = self.root / ".localizer/state.json"; state.parent.mkdir(); state.write_text("not json", encoding="utf-8")
        with self.assertRaises(runner.ConfigError): runner.status(self.config_path)

    def test_gpu_cross_episode_busy_then_releases(self):
        self.delay.write_text("1.0", encoding="utf-8"); self.write_config(uses_gpu=True)
        # Test the real cross-process lock without requiring a physical GPU.
        child_code = "import sys; sys.path.insert(0,sys.argv[1]); import localizer_run as r; r._gpu_status=lambda:('idle',[]); raise SystemExit(r.run(sys.argv[2],'build')[0])"
        child = subprocess.Popen([sys.executable, '-c', child_code, str(Path(runner.__file__).parent), str(self.config_path)], stdout=subprocess.PIPE, text=True)
        second = LocalizerRunTests(methodName="runTest"); second.setUp(); self.addCleanup(second.doCleanups)
        try:
            state_path = self.root / ".localizer/state.json"
            deadline = time.monotonic() + 8
            while time.monotonic() < deadline:
                if state_path.is_file() and json.loads(state_path.read_text(encoding="utf-8"))["steps"].get("build", {}).get("status") == "running": break
                time.sleep(.05)
            self.assertTrue(state_path.is_file() and json.loads(state_path.read_text(encoding="utf-8"))["steps"].get("build", {}).get("status") == "running")
            second.write_config(uses_gpu=True)
            with mock.patch.object(runner, '_gpu_status', return_value=('idle', [])):
                code, result = runner.run(second.config_path, "build")
            self.assertEqual((code, result["status"]), (runner.BUSY, "busy"))
            self.assertEqual(child.wait(timeout=10), 0)
            with mock.patch.object(runner, '_gpu_status', return_value=('idle', [])):
                self.assertEqual(runner.run(second.config_path, "build")[0], 0)
        finally:
            if child.poll() is None: child.kill(); child.wait(timeout=5)
            child.stdout.close()

    def tearDown(self):
        # setUp-owned TemporaryDirectory is intentionally released by cleanup.
        pass


if __name__ == "__main__":
    unittest.main(verbosity=2)
