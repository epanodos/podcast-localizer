"""Single-GPU priority queue daemon for unattended multi-episode batch production.

Automatically scans ``episodes/`` and drains ready stages in priority order:
    deliver (fast CPU) > asr (short GPU, unlocks translation) > render (long GPU) > preflight (CPU)
"""
from __future__ import annotations

from collections import deque
import json
import os
from pathlib import Path
import subprocess
import sys
import time
from typing import Any

from .asr import ASR_PROGRESS, find_source_audio, is_asr_current
from .config import (
    BusyError,
    ProjectConfig,
    atomic_write_json,
    file_sha256,
    gpu_lock_path,
    locked,
    process_alive,
    read_json,
    FileLock,
)

PRIORITY = {"deliver": 0, "asr": 1, "render": 2, "preflight": 3}
CPU_STAGES = {"deliver", "preflight"}


def _lock_held(path: Path) -> bool:
    lock = FileLock(path)
    if not lock.acquire():
        return True
    lock.release()
    return False


def episode_progress(ep_dir: Path, stage: str) -> dict[str, Any]:
    if stage == "asr":
        live = ep_dir / ASR_PROGRESS
        if live.is_file():
            try:
                return read_json(live)
            except (OSError, json.JSONDecodeError):
                pass
        return {"completed_units": 0, "total_units": None, "rtf": None, "eta_seconds": None}
    if stage != "render":
        return {"completed_units": 0, "total_units": 1, "rtf": None, "eta_seconds": None}
    plan_path = ep_dir / "engine" / "render_plan.json"
    if not plan_path.is_file():
        return {"completed_units": 0, "total_units": None, "rtf": None, "eta_seconds": None}
    units = {u["id"]: len(u["text"]) for u in read_json(plan_path).get("units", [])}
    journal = ep_dir / "output" / "render" / "manifest.journal.jsonl"
    latest: dict[str, dict[str, Any]] = {}
    recent: deque[dict[str, Any]] = deque(maxlen=12)
    if journal.is_file():
        with journal.open(encoding="utf-8") as stream:
            for line in stream:
                if not line.strip():
                    continue
                try:
                    row = json.loads(line)
                except json.JSONDecodeError:
                    if not line.endswith("\n"):
                        break
                    continue
                key = row.get("id")
                if key not in units:
                    continue
                if row.get("event") == "complete" and Path(row.get("path", "")).is_file():
                    latest[key] = row
                    if not row.get("reused") and row.get("duration", 0) > 0:
                        recent.append(row)
                elif row.get("event") != "complete":
                    latest.pop(key, None)
    audio = sum(row["duration"] for row in recent)
    rtf = sum(row["elapsed_seconds"] for row in recent) / audio if audio else None
    finished_chars = sum(units[k] for k in latest)
    done_audio = sum(row["duration"] for row in latest.values())
    eta = (
        (sum(units.values()) - finished_chars) * done_audio / finished_chars * rtf
        if finished_chars and rtf is not None
        else None
    )
    return {
        "completed_units": len(latest),
        "total_units": len(units),
        "completed_audio_seconds": round(done_audio, 2),
        "rtf": round(rtf, 3) if rtf is not None else None,
        "eta_seconds": round(eta) if eta is not None else None,
    }


def delivered_ids(cfg: ProjectConfig) -> set[str]:
    registry_path = cfg.state_dir / "episode-registry.json"
    if not registry_path.is_file():
        return set()
    try:
        data = read_json(registry_path)
        return {str(row.get("id")) for row in data.get("episodes", []) if row.get("id")}
    except (OSError, json.JSONDecodeError):
        return set()


def episode_stage(cfg: ProjectConfig, ep_dir: Path, done_ids: set[str] | None = None) -> str:
    """Inspect one episode folder and return its current lifecycle state."""
    done = done_ids if done_ids is not None else delivered_ids(cfg)
    ep_id = ep_dir.name
    meta_path = ep_dir / "editorial" / "metadata.json"
    if meta_path.is_file():
        try:
            ep_id = read_json(meta_path).get("id") or ep_id
        except (OSError, json.JSONDecodeError):
            pass
    if ep_id in done:
        return "delivered"

    render_dir = ep_dir / "output" / "render"
    if all((render_dir / f).is_file() for f in ("manifest.json", "master.wav", "timing.json")):
        return "ready_deliver"

    final_plan = ep_dir / "engine" / "final_plan.json"
    render_plan = ep_dir / "engine" / "render_plan.json"
    preflight_stamp = ep_dir / "engine" / "preflight.json"
    if final_plan.is_file():
        if render_plan.is_file() and preflight_stamp.is_file():
            try:
                stamp = read_json(preflight_stamp)
                if stamp.get("final_plan_sha256") == file_sha256(final_plan) and stamp.get("plan_sha256") == file_sha256(render_plan):
                    return "ready_render"
            except (OSError, json.JSONDecodeError):
                pass
        return "ready_preflight"

    try:
        find_source_audio(ep_dir)
    except FileNotFoundError:
        return "needs_source"

    if not is_asr_current(ep_dir):
        return "ready_asr"
    return "needs_translation"


def scan_ready_jobs(cfg: ProjectConfig) -> tuple[list[tuple[str, str]], list[dict[str, str]]]:
    """Scan ``cfg.episodes_dir`` and return sorted runnable ``(stage, slug)`` jobs."""
    done = delivered_ids(cfg)
    jobs: list[tuple[str, str]] = []
    issues: list[dict[str, str]] = []
    if not cfg.episodes_dir.is_dir():
        return jobs, issues
    for ep_dir in sorted(p for p in cfg.episodes_dir.iterdir() if p.is_dir() and not p.name.startswith(".")):
        try:
            state = episode_stage(cfg, ep_dir, done)
            mapping = {
                "ready_deliver": "deliver",
                "ready_asr": "asr",
                "ready_render": "render",
                "ready_preflight": "preflight",
            }
            if state in mapping:
                jobs.append((mapping[state], ep_dir.name))
        except Exception as exc:
            issues.append({"episode": ep_dir.name, "error": str(exc)})
    jobs.sort(key=lambda item: (PRIORITY[item[0]], item[1]))
    return jobs, issues


def external_gpu_job(cfg: ProjectConfig) -> dict[str, Any] | None:
    if not _lock_held(gpu_lock_path(cfg.workspace)):
        return None
    active = cfg.state_dir / "gpu_active.json"
    if active.is_file():
        try:
            job = read_json(active)
            if process_alive(job.get("pid")):
                return job
        except (OSError, json.JSONDecodeError):
            pass
    return {"episode": None, "stage": "external_gpu", "pid": None}


def run_daemon(
    cfg: ProjectConfig,
    *,
    interval: float = 10.0,
    once: bool = False,
    cli_entrypoint: Path | None = None,
) -> dict[str, Any]:
    """Drain ready jobs continuously (or once) while updating ``state/gpu_queue_status.json``."""
    if interval <= 0:
        raise ValueError("interval must be positive")
    status_path = cfg.state_dir / "gpu_queue_status.json"
    retries_path = cfg.state_dir / "gpu_queue_retries.json"
    logs_dir = cfg.state_dir / "logs"
    retries: dict[str, Any] = read_json(retries_path) if retries_path.is_file() else {}
    children: dict[str, tuple[str, str, subprocess.Popen[bytes], Any]] = {}
    entry = cli_entrypoint or (Path(__file__).resolve().parents[1] / "localizer.py")

    with locked(cfg.state_dir / ".daemon.lock"):
        while True:
            now = time.time()
            for lane, (stage, slug, child, log_file) in list(children.items()):
                rc = child.poll()
                if rc is None:
                    continue
                log_file.close()
                key = f"{stage}/{slug}"
                if rc:
                    attempts = retries.get(key, {}).get("attempts", 0) + (0 if rc == 75 else 1)
                    backoff = 15 if rc == 75 else min(300, 15 * (2 ** min(attempts, 5)))
                    retries[key] = {"attempts": attempts, "exit_code": rc, "last_log": log_file.name, "retry_at": now + backoff}
                else:
                    retries.pop(key, None)
                atomic_write_json(retries_path, retries)
                del children[lane]

            jobs, issues = scan_ready_jobs(cfg)
            other = external_gpu_job(cfg) if "gpu" not in children else None
            busy_eps = {c[1] for c in children.values()}
            if other and other.get("episode"):
                busy_eps.add(other["episode"])

            for stage, slug in jobs:
                lane = "cpu" if stage in CPU_STAGES else "gpu"
                retry_info = retries.get(f"{stage}/{slug}", {})
                if (
                    slug in busy_eps
                    or lane in children
                    or (lane == "gpu" and other)
                    or retry_info.get("attempts", 0) >= 3
                    or retry_info.get("retry_at", 0) > now
                ):
                    continue
                logs_dir.mkdir(parents=True, exist_ok=True)
                log_file = (logs_dir / f"{slug}-{stage}.log").open("ab")
                cmd = [sys.executable, "-B", "-X", "utf8", str(entry)]
                if cfg.config_path:
                    cmd += ["--config", str(cfg.config_path)]
                else:
                    cmd += ["--workspace", str(cfg.workspace)]
                cmd += [stage, "--episode", slug]
                flags = (
                    getattr(subprocess, "BELOW_NORMAL_PRIORITY_CLASS", 0)
                    if (cfg.low_priority_gpu_workers and stage in {"asr", "render"})
                    else 0
                )
                try:
                    child = subprocess.Popen(cmd, stdout=log_file, stderr=subprocess.STDOUT, creationflags=flags)
                except BaseException:
                    log_file.close()
                    raise
                children[lane] = (stage, slug, child, log_file)
                busy_eps.add(slug)

            active = [
                {"stage": st, "episode": sl, "pid": ch.pid, "lane": ln}
                for ln, (st, sl, ch, _) in children.items()
            ]
            if other:
                active.insert(0, {**other, "lane": "gpu"})
            active.sort(key=lambda item: item["lane"] != "gpu")
            for job in active:
                if job.get("episode"):
                    job.update(episode_progress(cfg.episodes_dir / job["episode"], job["stage"]))

            snapshot = {
                "updated_at": now,
                "daemon_pid": os.getpid(),
                "current": active[0] if active else None,
                "active": active,
                "ready": [{"stage": s, "episode": e} for s, e in jobs if e not in busy_eps],
                "retries": retries,
                "issues": issues,
            }
            atomic_write_json(status_path, snapshot)
            if once and not children:
                return snapshot
            time.sleep(interval)
