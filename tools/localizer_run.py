"""Safe, resumable wrapper for an existing local episode CLI.

Config schema v1 (JSON): ``episode_root`` is an existing absolute directory;
``state_path`` is a relative path inside it; and ``steps`` maps names to
``{interpreter, script, args, cwd, uses_gpu, inputs, outputs, dependencies}``.
``interpreter``, ``script`` and ``cwd`` are absolute paths. Relative inputs and
all outputs stay in ``episode_root``; absolute inputs may be shared read-only
references. Optional ``env`` is a string mapping of explicit overrides. Commands
are always executed as ``[interpreter, script, *args]`` with ``shell=False``.

This tool invokes no model, translator, network service, or legacy episode
script by itself.  GPU exclusion applies only to GPU work started through this
wrapper; direct legacy commands are necessarily outside its lock.
"""
import argparse
import ctypes
from ctypes import wintypes
import hashlib
import json
import msvcrt
import os
import subprocess
import sys
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path

BUSY = 75


class ConfigError(ValueError):
    """An invalid config is a controlled failure, never a partial run."""


def _now():
    return datetime.now(timezone.utc).isoformat()


def sha256(path):
    """Return the SHA-256 digest of a regular file."""
    with Path(path).open("rb") as handle:
        return hashlib.file_digest(handle, "sha256").hexdigest()


def _atomic_json(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_name(path.name + ".tmp-" + str(os.getpid()))
    temp.write_text(json.dumps(value, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    os.replace(temp, path)


def _inside(root, value, label, absolute_required=False):
    path = Path(value)
    if absolute_required and not path.is_absolute():
        raise ConfigError(label + " must be an absolute path")
    path = path if path.is_absolute() else root / path
    try:
        path = path.resolve(strict=False)
        path.relative_to(root)
    except ValueError as exc:
        raise ConfigError(label + " must stay inside episode_root") from exc
    return path


def _input_path(root, value):
    """Resolve a read-only input; absolute voice references may be cross-episode."""
    if not isinstance(value, str):
        raise ConfigError("input must be a path string")
    return Path(value).resolve(strict=False) if Path(value).is_absolute() else _inside(root, value, "input")


class FileLock:
    """Non-blocking one-byte Windows advisory lock; metadata is not authority."""
    def __init__(self, path):
        self.path = Path(path)
        self.handle = None
        self.acquired = False

    def acquire(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.handle = self.path.open("a+b")
        try:
            # Do not read a locked byte: Windows may deny even that read.  The
            # first opener initializes it; all later contenders only lock it.
            if os.fstat(self.handle.fileno()).st_size == 0:
                self.handle.write(b"0")
                self.handle.flush()
            self.handle.seek(0)
            msvcrt.locking(self.handle.fileno(), msvcrt.LK_NBLCK, 1)
            self.acquired = True
            return True
        except OSError:
            self.handle.close()
            self.handle = None
            return False

    def release(self):
        if self.handle is not None:
            self.handle.seek(0)
            try:
                if self.acquired:
                    msvcrt.locking(self.handle.fileno(), msvcrt.LK_UNLCK, 1)
            finally:
                self.handle.close()
                self.handle = None
                self.acquired = False


def load_config(config_path):
    """Load and validate schema v1, returning resolved paths for each step."""
    try:
        raw = json.loads(Path(config_path).read_text(encoding="utf-8-sig"))
    except (OSError, ValueError, json.JSONDecodeError) as exc:
        raise ConfigError("cannot read JSON config: " + str(exc)) from exc
    if not isinstance(raw, dict) or raw.get("schema_version") != 1:
        raise ConfigError("config schema_version must be 1")
    root_value = raw.get("episode_root")
    if not isinstance(root_value, str) or not Path(root_value).is_absolute():
        raise ConfigError("episode_root must be an absolute path")
    root = Path(root_value).resolve()
    if not root.is_dir():
        raise ConfigError("episode_root does not exist: " + str(root))
    state_value = raw.get("state_path")
    if not isinstance(state_value, str) or Path(state_value).is_absolute():
        raise ConfigError("state_path must be relative to episode_root")
    state = _inside(root, state_value, "state_path")
    steps = raw.get("steps")
    if not isinstance(steps, dict) or not steps:
        raise ConfigError("steps must be a non-empty object")
    prepared = {}
    for name, item in steps.items():
        if not isinstance(name, str) or not name or not isinstance(item, dict):
            raise ConfigError("each step needs a non-empty name and object")
        required = ("interpreter", "script", "args", "cwd", "uses_gpu", "inputs", "outputs", "dependencies")
        if any(key not in item for key in required):
            raise ConfigError("step " + name + " is missing required fields")
        if not isinstance(item["args"], list) or not all(isinstance(arg, str) for arg in item["args"]):
            raise ConfigError("step " + name + " args must be a string array")
        if not isinstance(item["uses_gpu"], bool) or any(not isinstance(item[key], list) for key in ("inputs", "outputs", "dependencies")):
            raise ConfigError("step " + name + " has invalid booleans or arrays")
        if not all(isinstance(x, str) for key in ("inputs", "outputs", "dependencies") for x in item[key]):
            raise ConfigError("step " + name + " path/dependency arrays must contain strings")
        env = item.get("env", {})
        if not isinstance(env, dict) or any(not isinstance(k, str) or not isinstance(v, str) for k, v in env.items()):
            raise ConfigError("step env must be a string mapping")
        interpreter = Path(item["interpreter"])
        script = Path(item["script"])
        cwd = Path(item["cwd"])
        if not all(path.is_absolute() for path in (interpreter, script, cwd)):
            raise ConfigError("step " + name + " interpreter, script and cwd must be absolute")
        if not interpreter.is_file() or not script.is_file() or not cwd.is_dir():
            raise ConfigError("step " + name + " references a missing interpreter, script, or cwd")
        # Preserve a validated ASCII Junction for Python's executable/prefix.
        # Resolving it can expose a Chinese site-packages path to native FST
        # loaders, even while the explicit runtime argument stays ASCII.
        prepared[name] = dict(item, env=env, interpreter=interpreter.absolute(), script=script.resolve(), cwd=cwd.resolve(),
                              inputs=[_input_path(root, x) for x in item["inputs"]],
                              outputs=[_inside(root, x, "output") for x in item["outputs"]])
    for name, item in prepared.items():
        if name in item["dependencies"] or any(dep not in prepared for dep in item["dependencies"]):
            raise ConfigError("step " + name + " has an unknown or self dependency")
    def visit(name, stack):
        if name in stack: raise ConfigError("dependency cycle: " + " -> ".join([*stack, name]))
        for dependency in prepared[name]["dependencies"]: visit(dependency, [*stack, name])
    for name in prepared: visit(name, [])
    return raw, root, state, prepared


def _fingerprint(step):
    missing = [str(path) for path in step["inputs"] if not path.is_file()]
    if missing:
        raise ConfigError("missing step input: " + missing[0])
    return {"script_sha256": sha256(step["script"]), "interpreter": str(step["interpreter"]),
            "args": step["args"], "cwd": str(step["cwd"]), "env": step["env"],
            "inputs": {str(path): sha256(path) for path in step["inputs"]}}


def _outputs(step):
    if any(not path.is_file() for path in step["outputs"]):
        return None
    return {str(path): sha256(path) for path in step["outputs"]}


def _dependency_signature(name, steps, trail=None):
    trail = [] if trail is None else trail
    if name in trail: raise ConfigError("dependency cycle: " + " -> ".join([*trail, name]))
    children = []
    for dependency in steps[name]["dependencies"]:
        child = _dependency_signature(dependency, steps, [*trail, name])
        children.append({"name": dependency, "fingerprint": _fingerprint(steps[dependency]), "outputs": _outputs(steps[dependency]), "dependencies": child})
    return children


def _cached(record, fingerprint, step, dependency_signature):
    return bool(record and record.get("status") == "passed" and record.get("fingerprint") == fingerprint
                and record.get("outputs") == _outputs(step) and record.get("dependency_signature") == dependency_signature)


def _cache_valid(name, state, steps, trail=None):
    trail = [] if trail is None else trail
    if name in trail: raise ConfigError("dependency cycle: " + " -> ".join([*trail, name]))
    for dependency in steps[name]["dependencies"]:
        if not _cache_valid(dependency, state, steps, [*trail, name]): return False
    return _cached(state["steps"].get(name), _fingerprint(steps[name]), steps[name], _dependency_signature(name, steps))


def _process_alive(pid):
    """Read-only Windows liveness query; access denial is conservatively busy."""
    try:
        pid = int(pid)
        if pid <= 0: return False
    except (TypeError, ValueError):
        return False
    if os.name != "nt":
        return True  # This wrapper is specified for Windows; do not probe elsewhere.
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    process_query_limited_information = 0x1000
    kernel32.OpenProcess.argtypes = (wintypes.DWORD, wintypes.BOOL, wintypes.DWORD)
    kernel32.OpenProcess.restype = wintypes.HANDLE
    kernel32.GetExitCodeProcess.argtypes = (wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD))
    kernel32.GetExitCodeProcess.restype = wintypes.BOOL
    kernel32.CloseHandle.argtypes = (wintypes.HANDLE,)
    kernel32.CloseHandle.restype = wintypes.BOOL
    handle = kernel32.OpenProcess(process_query_limited_information, False, pid)
    if not handle:
        # A process can be live but protected from inspection; never infer safe
        # to start a second renderer from an access failure.
        return ctypes.get_last_error() != 87  # ERROR_INVALID_PARAMETER means no PID.
    try:
        exit_code = wintypes.DWORD()
        if not kernel32.GetExitCodeProcess(handle, ctypes.byref(exit_code)):
            return True
        return exit_code.value == 259  # STILL_ACTIVE
    finally:
        kernel32.CloseHandle(handle)


def _gpu_status():
    """Observe external GPU compute users; never terminates or changes them."""
    executable = "nvidia-smi.exe" if os.name == "nt" else "nvidia-smi"
    try:
        result = subprocess.run([executable, "--query-compute-apps=pid", "--format=csv,noheader"], shell=False, capture_output=True, text=True, timeout=10)
    except (OSError, subprocess.TimeoutExpired) as exc:
        return "unavailable", str(exc)
    if result.returncode: return "unavailable", result.stderr.strip()[-160:] or "nvidia-smi failed"
    pids = [line.strip() for line in result.stdout.splitlines() if line.strip() and line.strip().lower() != "no running processes found"]
    return ("busy", pids) if pids else ("idle", [])


def _read_state(path):
    if not path.exists():
        return {"schema_version": 1, "steps": {}}
    try:
        state = json.loads(path.read_text(encoding="utf-8-sig"))
        if not isinstance(state, dict) or not isinstance(state.get("steps"), dict):
            raise ValueError("steps missing")
        return state
    except (OSError, ValueError, json.JSONDecodeError) as exc:
        raise ConfigError("invalid state file: " + str(exc)) from exc


def _gpu_lock_path():
    return Path(tempfile.gettempdir()) / "podcast-localizer-gpu.lock"


def status(config_path):
    """Return concise cache and recovery status without starting a child process."""
    _, root, state_path, steps = load_config(config_path)
    run_lock = FileLock(root / ".localizer-run.lock")
    active = not run_lock.acquire()
    if not active:
        run_lock.release()
    state = _read_state(state_path)
    live_child = any(record.get("status") == "running" and _process_alive(record.get("child_pid")) for record in state["steps"].values())
    result = {"status": "busy" if active or live_child else "ready", "steps": {}}
    for name, step in steps.items():
        try:
            fp = _fingerprint(step)
            result["steps"][name] = {"recorded": state["steps"].get(name, {}).get("status", "pending"),
                                     "cache_valid": _cache_valid(name, state, steps)}
        except ConfigError as exc:
            result["steps"][name] = {"recorded": state["steps"].get(name, {}).get("status", "pending"), "error": str(exc)}
        record = state['steps'].get(name, {})
        result['steps'][name].update(child_pid=record.get('child_pid'), started_at=record.get('started_at'),
                                     elapsed_seconds=record.get('elapsed_seconds'), attempts=record.get('attempts', 0))
        result['steps'][name]['progress_files'] = [
            {'path': str(p), 'size': p.stat().st_size, 'mtime_ns': p.stat().st_mtime_ns}
            for p in [*step['outputs'], *[Path(x) for x in record.get('logs', {}).values()]] if p.is_file()]
    pending = [n for n, r in result['steps'].items() if not r.get('cache_valid')]
    result['next_action'] = 'observe_running_process' if result['status'] == 'busy' else ('continue_declared_steps' if pending else 'declared_steps_complete_verify_delivery')
    result['pending_steps'] = pending
    return result


def run(config_path, name):
    """Run one declared step, or return BUSY when another wrapper holds its lock."""
    _, root, state_path, steps = load_config(config_path)
    if name not in steps:
        raise ConfigError("unknown step: " + name)
    run_lock = FileLock(root / ".localizer-run.lock")
    if not run_lock.acquire():
        return BUSY, {"status": "busy", "reason": "another localizer_run process is active"}
    gpu_lock = None
    try:
        state = _read_state(state_path)
        recovered = False
        for record in state["steps"].values():
            if record.get("status") == "running":
                if _process_alive(record.get("child_pid")):
                    return BUSY, {"status": "busy", "reason": "recorded child process is still alive", "child_pid": record["child_pid"]}
                record["status"] = "interrupted"
                record["finished_at"] = _now()
                record["error"] = "recovered after wrapper process ended"
                recovered = True
        if recovered: _atomic_json(state_path, state)
        step = steps[name]
        fingerprint = _fingerprint(step)
        dependency_signature = _dependency_signature(name, steps)
        if _cache_valid(name, state, steps):
            return 0, {"status": "skipped", "step": name, "reason": "verified cached outputs"}
        for dependency in step["dependencies"]:
            if not _cache_valid(dependency, state, steps):
                return 1, {"status": "blocked", "step": name, "reason": "dependency not passed: " + dependency}
        if step["uses_gpu"]:
            gpu_state, detail = _gpu_status()
            if gpu_state != "idle":
                return BUSY if gpu_state == "busy" else 1, {"status": "waiting_gpu" if gpu_state == "busy" else "gpu_unavailable", "step": name, "reason": detail}
            gpu_lock = FileLock(_gpu_lock_path())
            if not gpu_lock.acquire():
                return BUSY, {"status": "busy", "step": name, "reason": "shared GPU lock is held"}
        prior = state['steps'].get(name, {})
        record = {"status": "running", "started_at": _now(), "fingerprint": fingerprint, "dependency_signature": dependency_signature,
                  "attempts": prior.get('attempts', 0) + 1,
                  "prior_attempts": [*prior.get('prior_attempts', []), *([{k: prior.get(k) for k in ('started_at','finished_at','status','elapsed_seconds','logs')} ] if prior else [])],
                  "uses_gpu": step["uses_gpu"], "command": [str(step["interpreter"]), str(step["script"]), *step["args"]]}
        state["steps"][name] = record
        try:
            log_dir = root / 'checks' / 'run-logs'
            log_dir.mkdir(parents=True, exist_ok=True)
            log_id = hashlib.sha256(name.encode()).hexdigest()[:12] + '-' + str(time.time_ns())
            stdout_path, stderr_path = log_dir / (log_id + '.out.log'), log_dir / (log_id + '.err.log')
            record['logs'] = {'stdout': str(stdout_path), 'stderr': str(stderr_path)}
            started = time.monotonic()
            with stdout_path.open('wb') as out, stderr_path.open('wb') as err:
                child = subprocess.Popen(record["command"], cwd=str(step["cwd"]), env={**os.environ, 'PYTHONUNBUFFERED':'1', **step["env"]}, shell=False, stdout=out, stderr=err)
                record["child_pid"] = child.pid
                _atomic_json(state_path, state)
                child.wait()
            record['elapsed_seconds'] = round(time.monotonic() - started, 3)
            with stderr_path.open('rb') as err:
                err.seek(max(0, stderr_path.stat().st_size - 2000))
                stderr = err.read().decode('utf-8', errors='replace')
            completed = type("Completed", (), {"returncode": child.returncode, "stderr": stderr})()
        except OSError as exc:
            record.update(status="failed", finished_at=_now(), error="could not start child: " + str(exc))
            _atomic_json(state_path, state)
            return 1, {"status": "failed", "step": name, "reason": record["error"]}
        record["finished_at"] = _now()
        record["returncode"] = completed.returncode
        record["stderr_summary"] = completed.stderr.strip()[-400:]
        outputs = _outputs(step)
        if completed.returncode == 0 and outputs is not None:
            record.update(status="passed", outputs=outputs)
            code, result = 0, {"status": "passed", "step": name, "outputs": len(outputs)}
        else:
            record.update(status="failed", outputs=outputs, error="child failed" if completed.returncode else "declared output missing")
            code, result = 1, {"status": "failed", "step": name, "returncode": completed.returncode,
                               "reason": record["error"]}
        _atomic_json(state_path, state)
        return code, result
    finally:
        if gpu_lock:
            gpu_lock.release()
        run_lock.release()


def run_all(config_path):
    """Advance declared deterministic steps in dependency order; no invented Agent work."""
    _, _, _, steps = load_config(config_path)
    order = []
    def visit(name):
        if name in order:
            return
        for dependency in steps[name]['dependencies']:
            visit(dependency)
        order.append(name)
    for name in steps:
        visit(name)
    for name in order:
        code, result = run(config_path, name)
        print(json.dumps(result, ensure_ascii=False), flush=True)
        if code:
            return code, result
    return 0, {'status': 'declared_steps_complete', 'steps': order,
               'next_action': 'owner verifies remaining Agent reviews and delivery gate'}


def main(argv=None):
    parser = argparse.ArgumentParser(description="Run a declared localizer CLI step safely and resumably.")
    sub = parser.add_subparsers(dest="command", required=True)
    for command in ("status", "run", "run-all"):
        part = sub.add_parser(command)
        part.add_argument("--config", type=Path, required=True, help="schema-v1 JSON configuration path")
        if command == "run":
            part.add_argument("--step", required=True, help="declared step name")
    args = parser.parse_args(argv)
    try:
        if args.command == "status":
            result, code = status(args.config), 0
        elif args.command == 'run-all':
            code, result = run_all(args.config)
        else:
            code, result = run(args.config, args.step)
    except (ConfigError, OSError, TypeError, ValueError) as exc:
        result, code = {"status": "invalid_config", "reason": str(exc)}, 2
    print(json.dumps(result, ensure_ascii=False, separators=(",", ":")))
    return code


if __name__ == "__main__":
    raise SystemExit(main())
