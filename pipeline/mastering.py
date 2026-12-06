"""Sample-accurate adaptive dialogue joining and two-pass EBU R128 mastering.

Pure Python standard library for PCM editing (zero numpy requirement), calling
FFmpeg only for loudness normalization, optional original-audio inserts, and
final MP3 encoding + true-peak verification.
"""
from __future__ import annotations

import array
import json
import math
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import wave
from typing import Any

from .config import atomic_write_json, atomic_write_text, canonical_hash, file_sha256, read_json
from .core import read_pcm_wav

QUOTATION_END = ("”", "’", "」。", "。”", "！”", "？”")
QUOTATION_START = ("“", "‘", "「")


def boundary_gap_ms(left: dict[str, Any], right: dict[str, Any], chapter_unit_ids: set[str]) -> tuple[int, str]:
    """Choose natural podcast cadence pause based on dialogue & structural boundaries."""
    if right["id"] in chapter_unit_ids:
        return 650, "chapter"
    if left["text"].rstrip().endswith(QUOTATION_END) or right["text"].lstrip().startswith(QUOTATION_START):
        return 330, "quotation"
    if left["speaker"] != right["speaker"]:
        return 235, "speaker_change"
    return 125, "same_speaker"


def _pcm_to_array(frames: bytes) -> array.array:
    samples = array.array("h")
    samples.frombytes(frames)
    if sys.byteorder != "little":
        samples.byteswap()
    return samples


def _array_to_pcm(samples: array.array) -> bytes:
    if sys.byteorder != "little":
        copy = array.array("h", samples)
        copy.byteswap()
        return copy.tobytes()
    return samples.tobytes()


def _apply_edge_fades(samples: array.array, fade_samples: int) -> None:
    """Apply smooth 7ms linear fade-in / fade-out to eliminate click/pop joins."""
    fade = min(len(samples) // 2, max(1, fade_samples))
    if fade <= 1:
        return
    denom = float(fade - 1)
    for i in range(fade):
        factor = i / denom
        samples[i] = int(round(samples[i] * factor))
        samples[-1 - i] = int(round(samples[-1 - i] * factor))


def _active_edges(samples: array.array, threshold: int = 328) -> tuple[int, int]:
    """Return (leading_silent_samples, trailing_silent_samples) below -40 dBFS."""
    n = len(samples)
    first = -1
    for i, val in enumerate(samples):
        if abs(val) >= threshold:
            first = i
            break
    if first == -1:
        return n, n
    last = n - 1
    for i in range(n - 1, -1, -1):
        if abs(samples[i]) >= threshold:
            last = i
            break
    return first, n - last - 1


def edit_mix(
    records: list[dict[str, Any]],
    dest_wav: Path,
    *,
    chapters: list[dict[str, Any]] = (),
    inserts: list[dict[str, Any]] = (),
    source_audio: Path | None = None,
) -> list[dict[str, Any]]:
    """Join unit WAVs with adaptive cadence pauses, edge fades, and optional source clips."""
    if not records:
        raise ValueError("Cannot mix zero units")
    chapter_ids = {row["unit_id"] for row in chapters if row.get("unit_id")}
    clips = {item["after_unit_id"]: item for item in inserts}
    valid_anchors = {row["id"] for row in records[:-1]}
    if len(clips) != len(inserts) or (set(clips) - valid_anchors):
        raise ValueError("Source inserts must specify unique after_unit_id anchors before the final unit")
    if clips and (source_audio is None or not source_audio.is_file()):
        raise FileNotFoundError("source_audio is required when source_inserts are present")

    rows: list[dict[str, Any]] = []
    clock = 0
    previous: dict[str, Any] | None = None
    previous_tail = 0
    initial_spec: tuple[int, int, int] | None = None
    dest_wav.parent.mkdir(parents=True, exist_ok=True)

    with wave.open(str(dest_wav), "wb") as target:
        for record in records:
            path = Path(record["path"])
            if record.get("sha256") and file_sha256(path) != record["sha256"]:
                raise ValueError(f"Unit WAV hash changed since render: {path}")
            audio = read_pcm_wav(path)
            spec = (audio.spec.channels, audio.spec.sample_width, audio.spec.sample_rate)
            if initial_spec is None:
                initial_spec = spec
                target.setparams((*spec, 0, "NONE", "not compressed"))
            elif spec != initial_spec:
                raise ValueError(f"Unit WAV format mismatch: {path}")

            rate = audio.spec.sample_rate
            samples = _pcm_to_array(audio.frames)
            lead, tail = _active_edges(samples)

            if rows and previous is not None:
                desired_ms, kind = boundary_gap_ms(previous, record, chapter_ids)
                gap_samples = max(0, round(rate * desired_ms / 1000) - previous_tail - lead)
                rows[-1].update(gap_after_ms=round(1000 * gap_samples / rate, 2), boundary=kind)
                if gap_samples:
                    target.writeframes(bytes(gap_samples * 2))
                    clock += gap_samples

                clip = clips.get(previous["id"])
                if clip and source_audio is not None:
                    start_s, end_s = float(clip["start"]), float(clip["end"])
                    if not (0 <= start_s < end_s) or (end_s - start_s) < 0.02:
                        raise ValueError(f"Invalid source insert range: {start_s}..{end_s}")
                    length = end_s - start_s
                    ffmpeg = require_ffmpeg()
                    fade_out = max(0.0, length - 0.007)
                    raw_clip = subprocess.run(
                        [
                            ffmpeg, "-nostdin", "-v", "error", "-xerror",
                            "-ss", str(start_s), "-i", str(source_audio), "-t", str(length),
                            "-af", f"afade=t=in:d=0.007,afade=t=out:st={fade_out:.4f}:d=0.007",
                            "-ac", "1", "-ar", str(rate), "-f", "s16le", "pipe:1",
                        ],
                        capture_output=True,
                        check=True,
                    ).stdout
                    clip_frames = len(raw_clip) // 2
                    if abs(clip_frames / rate - length) > 0.05:
                        raise ValueError("Extracted source clip duration diverged from requested interval")
                    target.writeframes(raw_clip)
                    rows[-1]["source_performance"] = {
                        "start": clock / rate,
                        "end": (clock + clip_frames) / rate,
                        "source_start": start_s,
                        "source_end": end_s,
                    }
                    clock += clip_frames

            _apply_edge_fades(samples, round(rate * 0.007))
            target.writeframes(_array_to_pcm(samples))
            start_sample = clock
            clock += len(samples)
            rows.append(
                {
                    "id": record["id"],
                    "speaker": record["speaker"],
                    "text": record["text"],
                    "en_text": record["en_text"],
                    "source_start": record["source_start"],
                    "source_end": record["source_end"],
                    "source_segment_ids": record["source_segment_ids"],
                    "audio_path": str(path),
                    "start": start_sample / rate,
                    "end": clock / rate,
                    "gap_after_ms": 0.0,
                }
            )
            previous, previous_tail = record, tail

    return rows


def require_ffmpeg() -> str:
    exe = shutil.which("ffmpeg")
    if not exe:
        raise RuntimeError("ffmpeg is required in PATH for mastering and MP3 encoding")
    return exe


def _run_ffmpeg(args: list[Any]) -> str:
    ffmpeg = require_ffmpeg()
    proc = subprocess.run(
        [ffmpeg, "-nostdin", "-hide_banner", "-nostats", "-xerror", *[str(a) for a in args]],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE,
        encoding="utf-8",
        errors="replace",
    )
    if proc.returncode:
        raise RuntimeError(proc.stderr[-3000:])
    return proc.stderr


def measure_ebur128(path: Path) -> dict[str, float]:
    log = _run_ffmpeg(["-i", path, "-af", "ebur128=peak=true:framelog=verbose", "-f", "null", os.devnull])
    summary = log.rsplit("Summary:", 1)[-1]
    lufs_match = re.search(r"I:\s+([-\d.]+)\s+LUFS", summary)
    peak_match = re.search(r"Peak:\s+([-\d.]+)\s+dBFS", summary)
    if not lufs_match or not peak_match:
        raise RuntimeError(f"Could not parse EBU R128 measurements for {path}")
    return {"lufs": float(lufs_match.group(1)), "dbtp": float(peak_match.group(1))}


def _measure_loudnorm_pass1(path: Path, target_lufs: float, tp_ceiling: float) -> tuple[str, dict[str, Any]]:
    filt = f"loudnorm=I={target_lufs}:TP={tp_ceiling}:LRA=11:print_format=json"
    log = _run_ffmpeg(["-i", path, "-af", filt, "-f", "null", os.devnull])
    match = re.search(r'(\{\s*"input_i".*?\})', log, re.S)
    if not match:
        raise RuntimeError("Could not parse loudnorm pass-1 statistics")
    return filt, json.loads(match.group(1))


def normalize_loudnorm(
    source_wav: Path,
    out_dir: Path,
    *,
    mp3_name: str = "final.mp3",
    target_lufs: float = -16.0,
    true_peak_limit: float = -1.1,
) -> dict[str, Any]:
    """Run verified two-pass EBU R128 loudness normalization and MP3 encoding."""
    out_dir.mkdir(parents=True, exist_ok=True)
    last_value: dict[str, float] = {}
    for attempt, ceiling in enumerate((-3.0, -3.7, -4.5), start=1):
        filt, stats = _measure_loudnorm_pass1(source_wav, target_lufs, ceiling)
        pass2 = (
            f"{filt}:measured_I={stats['input_i']}:measured_TP={stats['input_tp']}"
            f":measured_LRA={stats['input_lra']}:measured_thresh={stats['input_thresh']}"
            f":offset={stats['target_offset']}:linear=true"
        )
        master_wav = out_dir / "master.wav"
        mp3_path = out_dir / mp3_name
        _run_ffmpeg(["-y", "-i", source_wav, "-af", pass2, "-ar", "44100", "-c:a", "pcm_s24le", master_wav])
        _run_ffmpeg(["-y", "-i", master_wav, "-c:a", "libmp3lame", "-q:a", "2", mp3_path])
        measured = measure_ebur128(mp3_path)
        gain = round(target_lufs - measured["lufs"], 2)
        if abs(gain) > 0.15 and (measured["dbtp"] + gain) <= (true_peak_limit - 0.1):
            calibrated = out_dir / "calibrated.wav"
            _run_ffmpeg(["-y", "-i", master_wav, "-af", f"volume={gain}dB", "-c:a", "pcm_s24le", calibrated])
            os.replace(calibrated, master_wav)
            _run_ffmpeg(["-y", "-i", master_wav, "-c:a", "libmp3lame", "-q:a", "2", mp3_path])
            measured = measure_ebur128(mp3_path)
        else:
            gain = 0.0
        last_value = measured
        if abs(measured["lufs"] - target_lufs) <= 0.35 and measured["dbtp"] <= true_peak_limit:
            return {
                "target_lufs": target_lufs,
                "true_peak_limit_dbtp": true_peak_limit,
                "ceiling_dbtp": ceiling,
                "calibrated_gain_db": gain,
                "ebur128_mp3": measured,
                "encode_attempt": attempt,
                "mp3": str(mp3_path),
                "master_wav": str(master_wav),
            }
    raise ValueError(f"Encoded MP3 outside {target_lufs} LUFS / {true_peak_limit} dBTP: {last_value}")


def master_episode(
    manifest_path: Path,
    target_dir: Path,
    *,
    chapters: list[dict[str, Any]] = (),
    inserts: list[dict[str, Any]] = (),
    source_audio: Path | None = None,
    mp3_name: str = "final.mp3",
    target_lufs: float = -16.0,
    true_peak_limit: float = -1.1,
    skip_loudnorm: bool = False,
    overwrite: bool = False,
) -> dict[str, Any]:
    """Build a mastered episode folder (adaptive mix + optional EBU R128 MP3)."""
    manifest = read_json(manifest_path)
    units = manifest.get("units")
    if not isinstance(units, list) or not units:
        raise ValueError(f"Render manifest has no units: {manifest_path}")

    inputs_fp = {
        "manifest_sha256": file_sha256(manifest_path),
        "chapters": canonical_hash(list(chapters)),
        "inserts": canonical_hash(list(inserts)),
        "target_lufs": target_lufs,
        "true_peak_limit": true_peak_limit,
        "skip_loudnorm": skip_loudnorm,
    }
    if target_dir.exists() and not overwrite:
        saved = read_json(target_dir / "manifest.json")
        if saved.get("mastering_inputs") == inputs_fp:
            return {"status": "already_mastered", "output_dir": str(target_dir), "duration": saved.get("duration")}
        raise FileExistsError(f"Master output already exists with different inputs (pass --force to replace): {target_dir}")

    target_dir.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=target_dir.parent, prefix=".master-") as tmp:
        stage = Path(tmp) / "result"
        stage.mkdir()
        joined = Path(tmp) / "joined.wav"
        rows = edit_mix(units, joined, chapters=list(chapters), inserts=list(inserts), source_audio=source_audio)
        if skip_loudnorm:
            shutil.copy2(joined, stage / "master.wav")
            mastering_meta: dict[str, Any] = {"mode": "pcm_only_no_ffmpeg", "master_wav": str(target_dir / "master.wav")}
            mp3_sha = None
        else:
            mastering_meta = normalize_loudnorm(
                joined, stage, mp3_name=mp3_name, target_lufs=target_lufs, true_peak_limit=true_peak_limit
            )
            mp3_sha = file_sha256(stage / mp3_name)

        atomic_write_json(stage / "timing.json", rows)
        derived = {
            **manifest,
            "master": str(target_dir / "master.wav"),
            "master_sha256": file_sha256(stage / "master.wav"),
            "duration": rows[-1]["end"],
            "mastering": mastering_meta,
            "mastering_inputs": inputs_fp,
            "timing_sha256": file_sha256(stage / "timing.json"),
            **({"mp3": str(target_dir / mp3_name), "mp3_sha256": mp3_sha} if mp3_sha else {}),
        }
        atomic_write_json(stage / "manifest.json", derived)
        if target_dir.exists():
            shutil.rmtree(target_dir)
        os.replace(stage, target_dir)

    return {
        "status": "mastered",
        "output_dir": str(target_dir),
        "duration": derived["duration"],
        "mastering": mastering_meta,
    }
