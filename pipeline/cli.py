"""Unified V2 CLI for Podcast Localizer.

Subcommands:
    doctor      Inspect Python, FFmpeg, GPU, ASR, IndexTTS-2, and project config.
    init        Scaffold a new episode directory from a local audio file.
    asr         Run word-level faster-whisper transcription.
    preflight   Freeze semantic reading units with tokenizer & protected-term checks.
    render      Speaker-grouped resumable TTS rendering + crash recovery.
    master      Adaptive dialogue join + two-pass EBU R128 (-16 LUFS) mastering.
    deliver     Verify final MP3/WAV, build show notes & sidecars, register delivery.
    qa          Run per-unit acoustic QA (silence holes, clipping, pace outliers).
    status      Show lifecycle status for every episode in the workspace.
    daemon      Start the single-GPU automatic priority queue daemon.
    demo        Run a 1-minute zero-GPU synthetic end-to-end showcase.
"""
from __future__ import annotations

import argparse
from contextlib import contextmanager
import importlib.util
import inspect
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
from typing import Any, Iterator

from . import __version__, asr as asr_mod, audio_qa, core, delivery, gpu_daemon, mastering, tts_perf
from .config import (
    BusyError,
    ProjectConfig,
    REPO_ROOT,
    atomic_write_json,
    ensure_cuda_idle,
    file_sha256,
    gpu_lock_path,
    locked,
    read_json,
)


class SimpleCharTokenizer:
    """Lightweight character tokenizer for offline/mock testing when no BPE model is loaded."""

    def tokenize(self, text: str) -> list[str]:
        return list(text)

    def split_segments(self, tokens: list[str], maximum: int) -> list[list[str]]:
        return [tokens[i : i + maximum] for i in range(0, len(tokens), maximum)]


@contextmanager
def gpu_lease(cfg: ProjectConfig, ep_dir: Path, stage: str, *, skip_cuda_check: bool = False) -> Iterator[None]:
    with locked(gpu_lock_path(cfg.workspace)):
        ensure_cuda_idle(skip_check=skip_cuda_check)
        marker = cfg.state_dir / "gpu_active.json"
        atomic_write_json(marker, {"pid": os.getpid(), "episode": ep_dir.name, "stage": stage})
        try:
            yield
        finally:
            marker.unlink(missing_ok=True)


def cmd_doctor(cfg: ProjectConfig, _args: argparse.Namespace) -> dict[str, Any]:
    ffmpeg = shutil.which("ffmpeg")
    ffprobe = shutil.which("ffprobe")
    nvidia_smi = shutil.which("nvidia-smi") or shutil.which("nvidia-smi.exe")
    gpu_info: dict[str, Any] = {"available": False}
    if nvidia_smi:
        probe = subprocess.run(
            [nvidia_smi, "--query-gpu=name,memory.total,memory.free", "--format=csv,noheader"],
            capture_output=True,
            encoding="utf-8",
            errors="replace",
            check=False,
        )
        if probe.returncode == 0 and probe.stdout.strip():
            gpu_info = {"available": True, "devices": [line.strip() for line in probe.stdout.strip().splitlines()]}

    tts_info: dict[str, Any] = {"configured": bool(cfg.tts_runtime), "runtime": str(cfg.tts_runtime) if cfg.tts_runtime else None}
    if cfg.tts_runtime:
        bpe = cfg.tts_runtime / "checkpoints" / "bpe.model"
        infer_file = cfg.tts_runtime / "indextts" / "infer_v2.py"
        tts_info["bpe_exists"] = bpe.is_file()
        tts_info["infer_v2_exists"] = infer_file.is_file()
        if infer_file.is_file():
            text = infer_file.read_text(encoding="utf-8", errors="ignore")
            tts_info["adapter_mode"] = "offline_aux_paths_supported" if "aux_paths" in text else "standard_upstream"
        tts_info["offline_hf_cache_ready"] = (cfg.tts_runtime / "checkpoints" / "hf_cache").is_dir()

    speakers_status = {k: {"path": str(v), "exists": v.is_file()} for k, v in cfg.speakers.items()}
    has_faster_whisper = importlib.util.find_spec("faster_whisper") is not None
    has_pypinyin = importlib.util.find_spec("pypinyin") is not None

    next_steps: list[str] = []
    if not cfg.config_path:
        next_steps.append("Copy project.example.json to project.json and fill in speakers & tts.runtime.")
    if not ffmpeg or not ffprobe:
        next_steps.append("Install FFmpeg and add ffmpeg/ffprobe to PATH for MP3 mastering & decode checks.")
    if not has_faster_whisper and not cfg.asr_python:
        next_steps.append("Install faster-whisper (`pip install faster-whisper`) or configure `asr.python`.")
    if not cfg.tts_runtime or not tts_info.get("bpe_exists"):
        next_steps.append("Point `tts.runtime` to your local IndexTTS-2 directory (see docs/setup.md).")
    if not next_steps:
        next_steps.append("Environment looks ready! Run `python localizer.py init --episode ep001 --audio path/to/ep.mp3`.")

    return {
        "version": __version__,
        "python": sys.version.split()[0],
        "platform": sys.platform,
        "config_path": str(cfg.config_path) if cfg.config_path else None,
        "workspace": str(cfg.workspace),
        "tools": {"ffmpeg": ffmpeg, "ffprobe": ffprobe},
        "gpu": gpu_info,
        "asr": {"faster_whisper_in_current_python": has_faster_whisper, "asr_python": str(cfg.asr_python) if cfg.asr_python else None, "model": cfg.asr_model},
        "tts": tts_info,
        "optional": {"pypinyin": has_pypinyin},
        "speakers": speakers_status,
        "next_steps": next_steps,
    }


def cmd_init(cfg: ProjectConfig, args: argparse.Namespace) -> dict[str, Any]:
    ep_dir = cfg.episode_dir(args.episode)
    for sub in ("input", "asr", "engine", "editorial", "output", "voice_references"):
        (ep_dir / sub).mkdir(parents=True, exist_ok=True)

    copied_audio: str | None = None
    if args.audio:
        src = Path(args.audio).resolve()
        if not src.is_file():
            raise FileNotFoundError(f"Source audio not found: {src}")
        dst = ep_dir / "input" / f"source{src.suffix.lower() or '.mp3'}"
        if not dst.exists() or args.force:
            shutil.copy2(src, dst)
        copied_audio = str(dst)

    ep_meta_path = ep_dir / "episode.json"
    if not ep_meta_path.exists() or args.force:
        atomic_write_json(
            ep_meta_path,
            {
                "schema_version": 1,
                "id": ep_dir.name,
                "number": args.number or "001",
                "title": args.title or ep_dir.name,
                "original_title": args.original_title or ep_dir.name,
                "speakers": {},
            },
        )

    editorial_meta = ep_dir / "editorial" / "metadata.json"
    if not editorial_meta.exists():
        atomic_write_json(
            editorial_meta,
            {
                "id": ep_dir.name,
                "number": args.number or "001",
                "podcast": cfg.podcast_name,
                "original_episode": args.number or "1",
                "original_title": args.original_title or ep_dir.name,
                "chinese_title": args.title or ep_dir.name,
                "hosts": [{"name_zh": "主持人 A", "name_original": "Host A"}, {"name_zh": "主持人 B", "name_original": "Host B"}],
            },
        )

    return {
        "status": "initialized",
        "episode_dir": str(ep_dir),
        "audio": copied_audio,
        "next": f"Run `python localizer.py asr --episode {ep_dir.name}` (or place your translated engine/final_plan.json).",
    }


def _relaunch_in_venv(python_exe: Path, argv: list[str], extra_env: dict[str, str], low_priority: bool) -> int:
    env = dict(os.environ, PYTHONUTF8="1", PYTHONDONTWRITEBYTECODE="1", **extra_env)
    flags = getattr(subprocess, "BELOW_NORMAL_PRIORITY_CLASS", 0) if low_priority else 0
    proc = subprocess.run([str(python_exe), "-B", "-X", "utf8", str(REPO_ROOT / "localizer.py"), *argv], env=env, creationflags=flags)
    return proc.returncode


def cmd_asr(cfg: ProjectConfig, args: argparse.Namespace) -> dict[str, Any]:
    ep_dir = cfg.episode_dir(args.episode)
    if not args.in_worker and cfg.asr_python and cfg.asr_python.is_file() and cfg.asr_python.resolve() != Path(sys.executable).resolve():
        fwd = (["--config", str(cfg.config_path)] if cfg.config_path else ["--workspace", str(cfg.workspace)]) + [
            "asr", "--episode", args.episode, "--in-worker"
        ]
        if args.force:
            fwd.append("--force")
        rc = _relaunch_in_venv(cfg.asr_python, fwd, {}, cfg.low_priority_gpu_workers)
        if rc == 75:
            raise BusyError("GPU or episode lock is busy")
        if rc != 0:
            raise SystemExit(rc)
        return {"status": "completed_in_worker", "episode": ep_dir.name}

    with locked(ep_dir / "asr" / ".worker.lock"):
        use_gpu = cfg.asr_device.lower().startswith("cuda")
        if use_gpu:
            with gpu_lease(cfg, ep_dir, "asr", skip_cuda_check=args.skip_gpu_check):
                return asr_mod.transcribe_episode(
                    ep_dir,
                    model_name_or_path=args.model or cfg.asr_model,
                    device=args.device or cfg.asr_device,
                    compute_type=args.compute_type or cfg.asr_compute_type,
                    language=args.language if args.language is not None else cfg.asr_language,
                    force=args.force,
                )
        return asr_mod.transcribe_episode(
            ep_dir,
            model_name_or_path=args.model or cfg.asr_model,
            device=args.device or cfg.asr_device,
            compute_type=args.compute_type or cfg.asr_compute_type,
            language=args.language if args.language is not None else cfg.asr_language,
            force=args.force,
        )


def cmd_preflight(cfg: ProjectConfig, args: argparse.Namespace) -> dict[str, Any]:
    ep_dir = cfg.episode_dir(args.episode)
    if not args.in_worker and not args.mock_tokenizer and cfg.tts_python and cfg.tts_python.is_file() and cfg.tts_python.resolve() != Path(sys.executable).resolve():
        fwd = (["--config", str(cfg.config_path)] if cfg.config_path else ["--workspace", str(cfg.workspace)]) + [
            "preflight", "--episode", args.episode, "--in-worker"
        ]
        extra = {"PYTHONPATH": str(cfg.tts_runtime)} if cfg.tts_runtime else {}
        if cfg.tts_offline:
            extra.update({"TRANSFORMERS_OFFLINE": "1", "HF_HUB_OFFLINE": "1"})
        rc = _relaunch_in_venv(cfg.tts_python, fwd, extra, False)
        if rc != 0:
            raise SystemExit(rc)
        return {"status": "completed_in_worker", "episode": ep_dir.name}

    final_plan_path = Path(args.plan) if args.plan else (ep_dir / "engine" / "final_plan.json")
    if not final_plan_path.is_file():
        raise FileNotFoundError(f"Reviewed plan not found: {final_plan_path}")
    profile = cfg.pronunciation_profile(ep_dir)
    refs = cfg.references_for_episode(ep_dir)
    plan = read_json(final_plan_path)
    entries = core.validate_plan(plan, allowed_speakers=refs.keys() if refs else None)

    breaks_path = ep_dir / "engine" / "reading_breaks.json"
    explicit_breaks = read_json(breaks_path) if breaks_path.is_file() else None

    if args.mock_tokenizer:
        tokenizer: Any = SimpleCharTokenizer()
        tokenizer_name = "simple_char_mock"
    else:
        if not cfg.tts_runtime:
            raise ValueError("`tts.runtime` is not configured in project.json (or pass --mock-tokenizer for offline dry-run)")
        backend = core.IndexTTSBackend(cfg.tts_runtime, glossary=profile["glossary"], offline=cfg.tts_offline)
        tokenizer = backend.tokenizer
        tokenizer_name = f"indextts_bpe:{cfg.tts_runtime / 'checkpoints/bpe.model'}"

    _, reading_rows, token_rows = core.build_reading_units(
        plan,
        entries,
        tokenizer,
        protected_terms=profile["protected_terms"],
        explicit_breaks=explicit_breaks,
    )
    frozen = {"schema_version": 1, "units": entries, "reading_units": reading_rows}
    render_plan_path = ep_dir / "engine" / "render_plan.json"
    atomic_write_json(render_plan_path, frozen)
    stamp = {
        "status": "passed",
        "tokenizer": tokenizer_name,
        "final_plan_sha256": file_sha256(final_plan_path),
        "plan_sha256": file_sha256(render_plan_path),
        "units": len(entries),
        "reading_units": len(reading_rows),
        "max_tokens": max(row["tokens"] for row in token_rows),
        "protected_terms_count": len(profile["protected_terms"]),
        "glossary_count": len(profile["glossary"]),
    }
    atomic_write_json(ep_dir / "engine" / "preflight.json", stamp)
    return stamp


def cmd_render(cfg: ProjectConfig, args: argparse.Namespace) -> dict[str, Any]:
    ep_dir = cfg.episode_dir(args.episode)
    if not args.in_worker and cfg.tts_python and cfg.tts_python.is_file() and cfg.tts_python.resolve() != Path(sys.executable).resolve():
        fwd = (["--config", str(cfg.config_path)] if cfg.config_path else ["--workspace", str(cfg.workspace)]) + [
            "render", "--episode", args.episode, "--in-worker"
        ]
        if args.mode:
            fwd += ["--mode", args.mode]
        for uid in args.only_id:
            fwd += ["--only-id", uid]
        if args.limit is not None:
            fwd += ["--limit", str(args.limit)]
        if args.force:
            fwd.append("--force")
        if args.render_only:
            fwd.append("--render-only")
        if args.assemble_only:
            fwd.append("--assemble-only")
        extra = {"PYTHONPATH": str(cfg.tts_runtime)} if cfg.tts_runtime else {}
        if cfg.tts_offline:
            extra.update({"TRANSFORMERS_OFFLINE": "1", "HF_HUB_OFFLINE": "1"})
        rc = _relaunch_in_venv(cfg.tts_python, fwd, extra, cfg.low_priority_gpu_workers)
        if rc == 75:
            raise BusyError("GPU or episode lock is busy")
        if rc != 0:
            raise SystemExit(rc)
        return {"status": "completed_in_worker", "episode": ep_dir.name}

    plan_path = ep_dir / "engine" / "render_plan.json"
    if not plan_path.is_file():
        cmd_preflight(cfg, argparse.Namespace(episode=args.episode, plan=None, mock_tokenizer=False, in_worker=True))

    if not cfg.tts_runtime:
        raise ValueError("`tts.runtime` must be configured in project.json before running render")
    refs = cfg.references_for_episode(ep_dir)
    if not refs:
        raise ValueError("No speaker voice references configured in project.json or episode voice_references/")
    profile = cfg.pronunciation_profile(ep_dir)
    mode = args.mode or cfg.tts_mode

    with locked(ep_dir / "engine" / ".worker.lock"), gpu_lease(cfg, ep_dir, "render", skip_cuda_check=args.skip_gpu_check):
        backend = tts_perf.GroupedIndexTTSBackend(
            cfg.tts_runtime,
            refs.values(),
            mode=mode,
            glossary=profile["glossary"],
            offline=cfg.tts_offline,
        )
        return tts_perf.grouped_render(
            plan_path,
            ep_dir / "output" / "render",
            backend,
            refs,
            glossary=profile["glossary"],
            protected_terms=profile["protected_terms"],
            only_ids=args.only_id or None,
            limit=args.limit,
            force=args.force,
            render_only=args.render_only,
            assemble_only=args.assemble_only,
        )


def cmd_master(cfg: ProjectConfig, args: argparse.Namespace) -> dict[str, Any]:
    ep_dir = cfg.episode_dir(args.episode)
    manifest_path = ep_dir / "output" / "render" / "manifest.json"
    if not manifest_path.is_file():
        raise FileNotFoundError(f"Rendered manifest not found: {manifest_path}")
    chapters_path = ep_dir / "editorial" / "chapters.json"
    chapters = read_json(chapters_path) if chapters_path.is_file() else []
    inserts_path = ep_dir / "engine" / "source_inserts.json"
    inserts = read_json(inserts_path) if inserts_path.is_file() else []
    source_audio = None
    if inserts:
        source_audio = asr_mod.find_source_audio(ep_dir)
    return mastering.master_episode(
        manifest_path,
        ep_dir / "output" / "mastered",
        chapters=chapters,
        inserts=inserts,
        source_audio=source_audio,
        target_lufs=args.target_lufs if args.target_lufs is not None else cfg.mastering_target_lufs,
        true_peak_limit=args.true_peak if args.true_peak is not None else cfg.mastering_true_peak_dbtp,
        skip_loudnorm=args.skip_loudnorm,
        overwrite=args.force,
    )


def cmd_deliver(cfg: ProjectConfig, args: argparse.Namespace) -> dict[str, Any]:
    ep_dir = cfg.episode_dir(args.episode)
    if args.with_master and not (ep_dir / "output" / "mastered" / "manifest.json").is_file():
        cmd_master(cfg, argparse.Namespace(episode=args.episode, target_lufs=None, true_peak=None, skip_loudnorm=args.skip_audio_encode, force=args.force))
    return delivery.deliver_episode(
        cfg,
        ep_dir,
        include_sidecars=not args.minimal,
        skip_audio_encode=args.skip_audio_encode,
        force=args.force,
    )


def cmd_qa(cfg: ProjectConfig, args: argparse.Namespace) -> dict[str, Any]:
    ep_dir = cfg.episode_dir(args.episode)
    manifest_path = ep_dir / "output" / "render" / "manifest.json"
    if not manifest_path.is_file():
        raise FileNotFoundError(f"Rendered manifest not found: {manifest_path}")
    report_path = ep_dir / "output" / "qa" / "report.json"
    report = audio_qa.inspect_episode(manifest_path, report_path=report_path)
    return {
        "status": report["status"],
        "total_units": report["total_units"],
        "flagged_count": report["flagged_count"],
        "flagged_units": report["flagged_units"],
        "report_path": str(report_path),
    }


def cmd_status(cfg: ProjectConfig, _args: argparse.Namespace) -> dict[str, Any]:
    done = gpu_daemon.delivered_ids(cfg)
    episodes: list[dict[str, Any]] = []
    if cfg.episodes_dir.is_dir():
        for ep_dir in sorted(p for p in cfg.episodes_dir.iterdir() if p.is_dir() and not p.name.startswith(".")):
            state = gpu_daemon.episode_stage(cfg, ep_dir, done)
            episodes.append({"episode": ep_dir.name, "stage": state})
    queue_path = cfg.state_dir / "gpu_queue_status.json"
    queue = read_json(queue_path) if queue_path.is_file() else None
    return {
        "workspace": str(cfg.workspace),
        "delivered_count": len(done),
        "episodes": episodes,
        "queue": queue,
    }


def cmd_daemon(cfg: ProjectConfig, args: argparse.Namespace) -> dict[str, Any]:
    if args.supervise:
        cmd = [sys.executable, "-B", "-X", "utf8", str(REPO_ROOT / "localizer.py")]
        if cfg.config_path:
            cmd += ["--config", str(cfg.config_path)]
        else:
            cmd += ["--workspace", str(cfg.workspace)]
        cmd += ["daemon", "--interval", str(args.interval)]
        while True:
            proc = subprocess.run(cmd)
            if proc.returncode == 0:
                return {"status": "daemon_stopped"}
            import time

            time.sleep(min(args.interval, 10.0))
    return gpu_daemon.run_daemon(cfg, interval=args.interval, once=args.once)


def cmd_demo(_cfg: ProjectConfig, args: argparse.Namespace) -> dict[str, Any]:
    if str(REPO_ROOT) not in sys.path:
        sys.path.insert(0, str(REPO_ROOT))
    from examples import mock_episode

    return mock_episode.run_demo(args.output)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="localizer.py", description="Podcast Localizer V2 dual-track CLI.")
    parser.add_argument("--config", type=Path, help="Path to project.json (defaults to ./project.json or $PODCAST_LOCALIZER_CONFIG)")
    parser.add_argument("--workspace", type=Path, help="Override workspace directory")
    parser.add_argument("--version", action="version", version=f"podcast-localizer {__version__}")

    sub = parser.add_subparsers(dest="command", required=True)

    p_doc = sub.add_parser("doctor", help="Check environment, GPU, FFmpeg, Whisper, and IndexTTS-2 readiness")
    p_doc.set_defaults(func=cmd_doctor)

    p_init = sub.add_parser("init", help="Create a new episode folder from a local audio file")
    p_init.add_argument("--episode", required=True, help="Episode slug (e.g. ep001-intro)")
    p_init.add_argument("--audio", help="Optional path to local source .mp3/.wav file")
    p_init.add_argument("--number", help="Episode number (e.g. 001)")
    p_init.add_argument("--title", help="Chinese display title")
    p_init.add_argument("--original-title", help="Original episode title")
    p_init.add_argument("--force", action="store_true")
    p_init.set_defaults(func=cmd_init)

    p_asr = sub.add_parser("asr", help="Transcribe source audio with faster-whisper")
    p_asr.add_argument("--episode", required=True)
    p_asr.add_argument("--model")
    p_asr.add_argument("--device")
    p_asr.add_argument("--compute-type")
    p_asr.add_argument("--language")
    p_asr.add_argument("--force", action="store_true")
    p_asr.add_argument("--skip-gpu-check", action="store_true")
    p_asr.add_argument("--in-worker", action="store_true", help=argparse.SUPPRESS)
    p_asr.set_defaults(func=cmd_asr)

    p_pre = sub.add_parser("preflight", help="Validate plan, segment into <=120-token semantic units, and freeze")
    p_pre.add_argument("--episode", required=True)
    p_pre.add_argument("--plan", help="Optional override path to final_plan.json")
    p_pre.add_argument("--mock-tokenizer", action="store_true", help="Use lightweight char tokenizer without IndexTTS")
    p_pre.add_argument("--in-worker", action="store_true", help=argparse.SUPPRESS)
    p_pre.set_defaults(func=cmd_preflight)

    p_ren = sub.add_parser("render", help="Speaker-grouped resumable TTS rendering")
    p_ren.add_argument("--episode", required=True)
    p_ren.add_argument("--mode", choices=sorted(tts_perf.TTS_MODES))
    p_ren.add_argument("--only-id", action="append", default=[], help="Repair or render specific unit ID(s) only")
    p_ren.add_argument("--limit", type=int, help="Render at most N pending units (useful for quick listening checks)")
    p_ren.add_argument("--force", action="store_true", help="Force re-rendering selected/all units ignoring cache")
    p_ren.add_argument("--render-only", action="store_true")
    p_ren.add_argument("--assemble-only", action="store_true")
    p_ren.add_argument("--skip-gpu-check", action="store_true")
    p_ren.add_argument("--in-worker", action="store_true", help=argparse.SUPPRESS)
    p_ren.set_defaults(func=cmd_render)

    p_mas = sub.add_parser("master", help="Adaptive dialogue join + two-pass EBU R128 mastering")
    p_mas.add_argument("--episode", required=True)
    p_mas.add_argument("--target-lufs", type=float)
    p_mas.add_argument("--true-peak", type=float)
    p_mas.add_argument("--skip-loudnorm", action="store_true", help="Join PCM WAV only without FFmpeg loudnorm")
    p_mas.add_argument("--force", action="store_true")
    p_mas.set_defaults(func=cmd_master)

    p_del = sub.add_parser("deliver", help="Verify audio decode, generate show notes & sidecars, and register delivery")
    p_del.add_argument("--episode", required=True)
    p_del.add_argument("--with-master", action="store_true", help="Run mastering first if output/mastered does not exist")
    p_del.add_argument("--minimal", action="store_true", help="Deliver final audio + 节目简介.md only")
    p_del.add_argument("--skip-audio-encode", action="store_true", help="Copy master.wav instead of encoding MP3")
    p_del.add_argument("--force", action="store_true")
    p_del.set_defaults(func=cmd_deliver)

    p_qa = sub.add_parser("qa", help="Run per-unit acoustic QA (silence holes, clipping, pace/loudness outliers)")
    p_qa.add_argument("--episode", required=True)
    p_qa.set_defaults(func=cmd_qa)

    p_st = sub.add_parser("status", help="Show stage of every episode and active GPU queue")
    p_st.set_defaults(func=cmd_status)

    p_dm = sub.add_parser("daemon", help="Continuously drain ready jobs on a single GPU")
    p_dm.add_argument("--interval", type=float, default=10.0)
    p_dm.add_argument("--once", action="store_true", help="Drain ready queue once and exit")
    p_dm.add_argument("--supervise", action="store_true", help="Restart daemon automatically on unexpected exit")
    p_dm.set_defaults(func=cmd_daemon)

    p_demo = sub.add_parser("demo", help="Run a 1-minute zero-GPU synthetic end-to-end showcase")
    p_demo.add_argument("--output", type=Path, default=Path("work/demo"))
    p_demo.set_defaults(func=cmd_demo)

    return parser


def main(argv: list[str] | None = None) -> int:
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            try:
                stream.reconfigure(encoding="utf-8", errors="replace")
            except OSError:
                pass
    parser = build_parser()
    args = parser.parse_args(argv)
    cfg = ProjectConfig.load(config_path=args.config, workspace=args.workspace)
    try:
        result = args.func(cfg, args)
    except BusyError as exc:
        print(str(exc), file=sys.stderr)
        return 75
    if result is not None:
        print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
