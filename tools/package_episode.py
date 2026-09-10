"""Package a frozen episode into a new candidate directory.

This is a deterministic packaging script.  It does not translate, synthesize,
or alter individual delivery units.  The three preserved original-media clips
are inserted only at their recorded anchors; every other audible segment is a
completed Chinese TTS parent unit.  A single conservative PCM gain is applied
to the whole assembled timeline so that inserting the source clips cannot
create a clipping boundary.
"""
from __future__ import annotations

import argparse
import array
import hashlib
import json
import math
import re
import shutil
import subprocess
import sys
import wave
from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True)
class Audio:
    channels: int
    sample_width: int
    sample_rate: int
    frames: bytes

    @property
    def seconds(self) -> float:
        return len(self.frames) / (self.channels * self.sample_width * self.sample_rate)


def sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def read_wav(path: Path) -> Audio:
    with wave.open(str(path), "rb") as source:
        if source.getcomptype() != "NONE" or source.getsampwidth() != 2:
            raise ValueError(f"{path} must be uncompressed 16-bit PCM WAV")
        count = source.getnframes()
        if count < 1:
            raise ValueError(f"{path} contains no frames")
        frames = source.readframes(count)
        if len(frames) != count * source.getnchannels() * source.getsampwidth():
            raise ValueError(f"{path} is truncated")
        return Audio(source.getnchannels(), source.getsampwidth(), source.getframerate(), frames)


def write_wav(path: Path, spec: Audio, frames: bytes) -> None:
    with wave.open(str(path), "wb") as target:
        target.setnchannels(spec.channels)
        target.setsampwidth(spec.sample_width)
        target.setframerate(spec.sample_rate)
        target.writeframes(frames)


def peak(frames: bytes) -> int:
    values = array.array("h")
    values.frombytes(frames)
    if sys.byteorder != "little":
        values.byteswap()
    return max((abs(sample) for sample in values), default=0)


def scale(frames: bytes, gain: float) -> bytes:
    values = array.array("h")
    values.frombytes(frames)
    if sys.byteorder != "little":
        values.byteswap()
    result = array.array("h", (max(-32768, min(32767, int(sample * gain))) for sample in values))
    if sys.byteorder != "little":
        result.byteswap()
    return result.tobytes()


def stamp(seconds: float) -> str:
    milliseconds = round(seconds * 1000)
    hours, milliseconds = divmod(milliseconds, 3_600_000)
    minutes, milliseconds = divmod(milliseconds, 60_000)
    return f"{hours:02d}:{minutes:02d}:{milliseconds // 1000:02d},{milliseconds % 1000:03d}"


def load_json(path: Path):
    return json.loads(path.read_text(encoding="utf-8"))


def require_ffmpeg() -> str:
    executable = shutil.which("ffmpeg")
    if not executable:
        raise RuntimeError("ffmpeg is required for delivery encoding and decode QA")
    return executable


def decode_check(ffmpeg: str, path: Path) -> None:
    result = subprocess.run([ffmpeg, "-v", "error", "-i", str(path), "-f", "null", "-"], capture_output=True, text=True, check=False)
    if result.returncode:
        raise RuntimeError(f"ffmpeg decode failed for {path}: {result.stderr.strip()}")


def main(argv=None) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--plan", required=True, type=Path)
    parser.add_argument("--units-dir", required=True, type=Path)
    parser.add_argument("--original-media", type=Path)
    parser.add_argument("--media-root", type=Path, help="Base for original-media relative paths; defaults to manifest directory")
    parser.add_argument("--same-speaker-gap-ms", type=int, default=120)
    parser.add_argument("--speaker-change-gap-ms", type=int, default=200)
    parser.add_argument("--true-peak-limit", type=float, default=-1.0)
    parser.add_argument("--chapters", required=True, type=Path)
    parser.add_argument("--output-dir", required=True, type=Path)
    parser.add_argument("--peak-limit-dbfs", type=float, default=-3.5,
                        help="PCM assembly ceiling before MP3 encoding; must be negative")
    args = parser.parse_args(argv)
    if min(args.same_speaker_gap_ms, args.speaker_change_gap_ms) < 0:
        raise ValueError('negative gap')
    if not math.isfinite(args.true_peak_limit) or args.true_peak_limit >= 0:
        raise ValueError('invalid true peak limit')

    if not math.isfinite(args.peak_limit_dbfs) or not args.peak_limit_dbfs < 0:
        raise ValueError("--peak-limit-dbfs must be negative")

    if args.output_dir.exists():
        raise FileExistsError(f"Refusing to overwrite existing delivery directory: {args.output_dir}")
    plan = load_json(args.plan)
    chapters = load_json(args.chapters)
    media_manifest = load_json(args.original_media) if args.original_media else {'segments': []}
    units = plan.get("units")
    if not isinstance(units, list) or not units:
        raise ValueError("plan must contain non-empty units")
    ids = [unit.get("id") for unit in units]
    if any(not isinstance(value, str) or not re.fullmatch(r'[A-Za-z0-9_-]+', value) for value in ids) or len(ids) != len(set(ids)):
        raise ValueError("plan unit IDs must be unique non-empty strings")
    if not isinstance(chapters, list) or not chapters:
        raise ValueError("chapters must be a non-empty list")
    for chapter in chapters:
        if set(chapter) != {"unit_id", "title", "summary"} or chapter["unit_id"] not in ids:
            raise ValueError("invalid chapter entry")
    positions = [ids.index(c['unit_id']) for c in chapters]
    if positions != sorted(set(positions)):
        raise ValueError('chapters must be unique and in plan order')

    before: dict[str, list[dict]] = {item_id: [] for item_id in ids}
    after: dict[str, list[dict]] = {item_id: [] for item_id in ids}
    media_items = media_manifest.get("segments")
    if not isinstance(media_items, list):
        raise ValueError("original-media manifest has no segments")
    for media in media_items:
        anchor = media.get("anchor")
        if not isinstance(anchor, str) or ":" not in anchor:
            raise ValueError("original-media segment has no valid anchor")
        direction, target = anchor.split(":", 1)
        if target not in ids or direction not in {"before", "after"}:
            raise ValueError(f"unsupported original-media anchor {anchor}")
        rel = media.get("path")
        if not isinstance(rel, str):
            raise ValueError("original-media segment has no path")
        base = (args.media_root or args.original_media.parent).resolve()
        path = (base / rel).resolve()
        if not path.is_relative_to(base):
            raise ValueError('original-media path outside media root')
        if not path.is_file() or sha256(path) != media.get("sha256"):
            raise ValueError(f"preserved original-media hash mismatch: {path}")
        item = {"type": "original_media", "anchor": anchor, "path": path, "source_start": media.get("source_start"), "source_end": media.get("source_end")}
        (before if direction == "before" else after)[target].append(item)

    timeline: list[dict] = []
    for unit in units:
        timeline.extend(before[unit["id"]])
        wav = args.units_dir / f"{unit['id']}.wav"
        if not wav.is_file():
            raise FileNotFoundError(wav)
        timeline.append({"type": "unit", "unit": unit, "path": wav.resolve()})
        timeline.extend(after[unit["id"]])
    loaded: list[tuple[dict, Audio]] = [(item, read_wav(item["path"])) for item in timeline]
    spec = loaded[0][1]
    if any(audio.channels != spec.channels or audio.sample_width != spec.sample_width or audio.sample_rate != spec.sample_rate for _, audio in loaded):
        raise ValueError("all unit and original-media WAVs must have identical PCM format")
    highest_peak = max(peak(audio.frames) for _, audio in loaded)
    gain = min(1.0, (10 ** (args.peak_limit_dbfs / 20)) * 32767 / max(1, highest_peak))

    args.output_dir.mkdir(parents=True)
    final_wav = args.output_dir / "final.wav"
    bilingual: list[dict] = []
    timeline_report: list[dict] = []
    elapsed = 0.0
    with wave.open(str(final_wav), "wb") as target:
        target.setnchannels(spec.channels)
        target.setsampwidth(spec.sample_width)
        target.setframerate(spec.sample_rate)
        for index, (item, audio) in enumerate(loaded):
            start, end = elapsed, elapsed + audio.seconds
            target.writeframes(scale(audio.frames, gain))
            row = {"type": item["type"], "start": start, "end": end, "path": str(item["path"]), "sha256": sha256(item["path"])}
            if item["type"] == "unit":
                unit = item["unit"]
                next_is_unit = index + 1 < len(loaded) and loaded[index + 1][0]["type"] == "unit"
                gap_ms = 0
                if next_is_unit:
                    next_speaker = loaded[index + 1][0]["unit"]["speaker"]
                    gap_ms = args.same_speaker_gap_ms if unit["speaker"] == next_speaker else args.speaker_change_gap_ms
                    target.writeframes(bytes(round(spec.sample_rate * gap_ms / 1000) * spec.channels * spec.sample_width))
                bilingual_row = {**unit, "start": start, "end": end, "gap_after_ms": gap_ms, "audio_path": str(item["path"]), "zh_text": unit["text"]}
                bilingual.append(bilingual_row)
                row.update({"id": unit["id"], "speaker": unit["speaker"], "gap_after_ms": gap_ms})
                elapsed = end + round(spec.sample_rate * gap_ms / 1000) / spec.sample_rate
            else:
                row.update({"anchor": item["anchor"], "source_start": item["source_start"], "source_end": item["source_end"], "gap_after_ms": 0})
                elapsed = end
            timeline_report.append(row)
    if [row["id"] for row in bilingual] != ids:
        raise RuntimeError("delivery bilingual order does not match frozen plan")
    master = read_wav(final_wav)
    if not math.isclose(master.seconds, elapsed, abs_tol=1 / spec.sample_rate):
        raise RuntimeError("assembled duration mismatch")

    (args.output_dir / "bilingual.json").write_text(json.dumps(bilingual, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    (args.output_dir / "bilingual.md").write_text("\n\n".join(
        f"## {row['id']} · {row['speaker']}\n\n中文实际时间：{stamp(row['start'])} – {stamp(row['end'])}\n源时间：{row['source_start']:.2f} – {row['source_end']:.2f}\n\n{row['en_text']}\n\n{row['text']}" for row in bilingual
    ) + "\n", encoding="utf-8")
    (args.output_dir / "chinese.srt").write_text("\n\n".join(
        f"{index}\n{stamp(row['start'])} --> {stamp(row['end'])}\n{row['speaker']}：{row['text']}" for index, row in enumerate(bilingual, 1)
    ) + "\n", encoding="utf-8")
    by_id = {row["id"]: row for row in bilingual}
    show_notes = [{**chapter, "start": by_id[chapter["unit_id"]]["start"], "timecode": stamp(by_id[chapter["unit_id"]]["start"])} for chapter in chapters]
    (args.output_dir / "show_notes.json").write_text(json.dumps(show_notes, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    (args.output_dir / "show_notes.md").write_text("\n\n".join(f"## {row['timecode']} · {row['title']}\n\n{row['summary']}" for row in show_notes) + "\n", encoding="utf-8")
    (args.output_dir / "timeline.json").write_text(json.dumps(timeline_report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    ffmpeg = require_ffmpeg()
    final_mp3 = args.output_dir / "final.mp3"
    subprocess.run([ffmpeg, "-v", "error", "-y", "-i", str(final_wav), "-codec:a", "libmp3lame", "-q:a", "2", str(final_mp3)], check=True)
    decode_check(ffmpeg, final_wav)
    decode_check(ffmpeg, final_mp3)
    measurement = subprocess.run([ffmpeg, '-nostdin', '-hide_banner', '-i', str(final_mp3),
        '-af', 'ebur128=peak=true', '-f', 'null', '-'], capture_output=True, text=True, check=True)
    matches = re.findall(r'Peak:\s*([-+]?\d+(?:\.\d+)?)\s*dBFS', measurement.stderr)
    if not matches:
        raise RuntimeError('MP3 true peak measurement unavailable')
    true_peak = float(matches[-1])
    samples = array.array("h"); samples.frombytes(master.frames)
    if sys.byteorder != "little":
        samples.byteswap()
    qa = {
        "schema_version": 1,
        "ffmpeg_decode": {"wav": "passed", "mp3": "passed"},
        "wav_seconds": master.seconds,
        "wav_peak": max((abs(sample) for sample in samples), default=0),
        "wav_rail_samples": sum(abs(sample) >= 32767 for sample in samples),
        "gain_db": 20 * math.log10(gain),
        "gain_peak_limit_dbfs": args.peak_limit_dbfs,
        "mp3_true_peak_dbtp": true_peak,
        "mp3_true_peak_limit_dbtp": args.true_peak_limit,
        "status": "passed" if true_peak <= args.true_peak_limit else "failed",
        "limitations": ["No human listening or audio-understanding pass is asserted by this packaging QA."]
    }
    (args.output_dir / "qa.json").write_text(json.dumps(qa, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    if true_peak > args.true_peak_limit:
        raise RuntimeError('MP3 true peak exceeds limit; candidate retained without completion manifest')
    manifest = {
        "schema_version": 1,
        "plan": str(args.plan.resolve()), "plan_sha256": sha256(args.plan),
        "original_media_manifest": str(args.original_media.resolve()) if args.original_media else None,
        "original_media_manifest_sha256": sha256(args.original_media) if args.original_media else None,
        "chapters": str(args.chapters.resolve()), "chapters_sha256": sha256(args.chapters),
        "unit_count": len(bilingual), "duration_seconds": master.seconds,
        "outputs": {str(path): sha256(path) for path in (final_wav, final_mp3, args.output_dir / "bilingual.json", args.output_dir / "bilingual.md", args.output_dir / "chinese.srt", args.output_dir / "show_notes.json", args.output_dir / "show_notes.md", args.output_dir / "timeline.json", args.output_dir / "qa.json")},
        "original_media_status": "inserted_by_recorded_anchors_not_listened",
        "timeline": timeline_report,
    }
    (args.output_dir / "manifest.json").write_text(json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(json.dumps({"output_dir": str(args.output_dir), "units": len(bilingual), "seconds": master.seconds, "wav": str(final_wav), "mp3": str(final_mp3)}, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
