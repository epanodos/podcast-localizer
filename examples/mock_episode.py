"""1-minute zero-GPU end-to-end showcase for Podcast Localizer V2.

Demonstrates the full V2 pipeline using synthetic PCM tones (NOT real speech):
1. Episode scaffolding + glossary loading + semantic preflight (3 speakers A/B/C)
2. Speaker-grouped rendering (A -> B -> C) assembled strictly in plan order
3. Idempotent resume & 100% cache hit on repeat run
4. Adaptive cadence joining + optional FFmpeg EBU R128 mastering
5. Per-unit acoustic waveform QA + delivery sidecars (show notes, SRT, bilingual)
"""
from __future__ import annotations

import argparse
import array
import json
import math
from pathlib import Path
import shutil
import sys

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from pipeline import audio_qa, core, delivery, mastering, tts_perf
from pipeline.cli import SimpleCharTokenizer
from pipeline.config import ProjectConfig, atomic_write_json, read_json


def _tone_pcm(freq_hz: float, seconds: float, rate: int = 16000, amp: float = 0.22) -> bytes:
    """Generate a smooth-envelope synthetic sine tone (pure stdlib, no numpy)."""
    total = int(rate * seconds)
    fade = min(total // 4, int(rate * 0.04))
    samples = array.array("h")
    for idx in range(total):
        env = 1.0
        if idx < fade:
            env = idx / max(1, fade)
        elif idx >= total - fade:
            env = (total - 1 - idx) / max(1, fade)
        val = int(round(32767 * amp * env * math.sin(2.0 * math.pi * freq_hz * idx / rate)))
        samples.append(val)
    if sys.byteorder != "little":
        samples.byteswap()
    return samples.tobytes()


class SyntheticBackend:
    """Zero-GPU fixture backend tracking render order to prove speaker grouping."""

    tokenizer = SimpleCharTokenizer()

    def __init__(self) -> None:
        self.render_order: list[str] = []

    def runtime_identity(self) -> dict[str, object]:
        return {"backend": "synthetic-v2-fixture", "not_speech": True}

    def render(self, reference: Path, text: str, destination: Path) -> None:
        self.render_order.append(reference.stem)
        freq = {"ref_A": 260.0, "ref_B": 330.0, "ref_C": 415.0}.get(reference.stem, 300.0)
        # Duration roughly proportional to text length so QA speech rate looks realistic.
        secs = max(1.2, len(text) / 4.5)
        core.write_pcm_wav(destination, core.WaveSpec(1, 2, 16000), _tone_pcm(freq, secs))


def run_demo(output_dir: Path) -> dict[str, object]:
    workspace = output_dir.resolve()
    cfg = ProjectConfig(workspace=workspace, podcast_name="Synthetic Demo")
    ep_dir = cfg.episode_dir("demo-001")
    for sub in ("engine", "editorial", "voice_references", "output"):
        (ep_dir / sub).mkdir(parents=True, exist_ok=True)

    # Create synthetic reference WAVs for 3 speakers (A, B, and Guest C).
    refs: dict[str, Path] = {}
    for label, freq in (("A", 260.0), ("B", 330.0), ("C", 415.0)):
        ref_path = ep_dir / "voice_references" / f"ref_{label}.wav"
        if not ref_path.exists():
            core.atomic_wav(ref_path, core.WaveSpec(1, 2, 16000), _tone_pcm(freq, 1.0))
        refs[label] = ref_path

    plan = read_json(ROOT / "examples" / "plan.json")
    chapters = read_json(ROOT / "examples" / "chapters.json")
    meta_bundle = read_json(ROOT / "examples" / "metadata.json")
    prose = meta_bundle["prose"]
    metadata = {k: v for k, v in meta_bundle.items() if k != "prose"}
    glossary_data = read_json(ROOT / "glossary.example.json")

    atomic_write_json(ep_dir / "engine" / "final_plan.json", plan)
    atomic_write_json(ep_dir / "editorial" / "chapters.json", chapters)
    atomic_write_json(ep_dir / "editorial" / "metadata.json", metadata)
    atomic_write_json(ep_dir / "editorial" / "prose.json", prose)

    backend = SyntheticBackend()
    entries = core.validate_plan(plan, allowed_speakers=refs.keys())
    _, reading_rows, token_rows = core.build_reading_units(
        plan, entries, backend.tokenizer, protected_terms=glossary_data["protected_terms"]
    )
    render_plan_path = ep_dir / "engine" / "render_plan.json"
    atomic_write_json(render_plan_path, {"schema_version": 1, "units": entries, "reading_units": reading_rows})

    render_dir = ep_dir / "output" / "render"
    render_res = tts_perf.grouped_render(
        render_plan_path,
        render_dir,
        backend,
        refs,
        glossary=glossary_data["glossary"],
        protected_terms=glossary_data["protected_terms"],
    )

    qa_res = audio_qa.inspect_episode(render_dir / "manifest.json", report_path=ep_dir / "output" / "qa" / "report.json")

    has_ffmpeg = bool(shutil.which("ffmpeg") and shutil.which("ffprobe"))
    master_res = mastering.master_episode(
        render_dir / "manifest.json",
        ep_dir / "output" / "mastered",
        chapters=chapters,
        skip_loudnorm=not has_ffmpeg,
        overwrite=True,
    )

    deliver_res = delivery.deliver_episode(
        cfg,
        ep_dir,
        include_sidecars=True,
        skip_audio_encode=not has_ffmpeg,
        force=True,
    )

    return {
        "status": "ok",
        "scope": "synthetic_v2_demo_not_real_speech",
        "workspace": str(workspace),
        "preflight": {"units": len(entries), "reading_units": len(reading_rows), "max_tokens": max(r["tokens"] for r in token_rows)},
        "render": {
            "status": render_res["status"],
            "rendered_now": render_res["rendered"],
            "cache_hits": render_res["cache_hits"],
            "speaker_render_order": backend.render_order,
        },
        "qa": {"status": qa_res["status"], "flagged_count": qa_res["flagged_count"]},
        "mastering": {"status": master_res["status"], "ffmpeg_loudnorm_used": has_ffmpeg},
        "delivery": deliver_res,
    }


def main(argv: list[str] | None = None) -> int:
    if hasattr(sys.stdout, "reconfigure"):
        try:
            sys.stdout.reconfigure(encoding="utf-8", errors="replace")
        except OSError:
            pass
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, default=Path("work/demo"))
    args = parser.parse_args(argv)
    report = run_demo(args.output)
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
