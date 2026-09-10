"""Resumable, single-machine full-episode IndexTTS-2 runner.

This deliberately has no module-level IndexTTS import: ``--check-only`` only
loads the tokenizer/normalizer needed to prove the reading plan is safe.
"""
from __future__ import annotations

import argparse
import array
import hashlib
import json
import math
import os
import re
import sys
import tempfile
import time
import uuid
import wave
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterable, Protocol


GLOSSARY = {"督政府": {"zh": "du1zheng4fu3"}, "霰弹": {"zh": "xian4dan4"}}
PROTECTED_TERMS = ("督政府", "霰弹", "拿破仑", "罗伯斯庇尔", "西德尼·史密斯", "英国皇家海军", "英吉利海峡")
MAX_TOKENS = 120
SEGMENTATION_STRATEGY = "v8-semantic-dp-sentence-semicolon-v1"
DECODE_PARAMETERS = {
    "max_text_tokens_per_segment": MAX_TOKENS,
    "interval_silence": 0,
    "use_random": False,
    "use_fp16": True,
    "use_cuda_kernel": False,
    "use_deepspeed": False,
    "explicit_emotion": False,
    "speed_modified": False,
}
ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]*$")


@dataclass(frozen=True)
class WaveSpec:
    channels: int
    sample_width: int
    sample_rate: int


@dataclass
class WaveData:
    spec: WaveSpec
    frames: bytes

    @property
    def samples(self) -> int:
        return len(self.frames) // (self.spec.channels * self.spec.sample_width)

    @property
    def seconds(self) -> float:
        return self.samples / self.spec.sample_rate


class Backend(Protocol):
    tokenizer: Any

    def runtime_identity(self) -> dict[str, Any]: ...

    def render(self, reference: Path, text: str, destination: Path) -> None: ...


def canonical_hash(value: Any) -> str:
    return hashlib.sha256(json.dumps(value, ensure_ascii=False, sort_keys=True,
                                    separators=(",", ":")).encode("utf-8")).hexdigest()


def file_sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def read_pcm_wav(path: Path) -> WaveData:
    try:
        with wave.open(str(path), "rb") as source:
            spec = WaveSpec(source.getnchannels(), source.getsampwidth(), source.getframerate())
            if source.getcomptype() != "NONE" or spec.channels != 1 or spec.sample_width != 2:
                raise ValueError("expected mono 16-bit PCM WAV")
            frame_count = source.getnframes()
            if spec.sample_rate <= 0 or frame_count <= 0:
                raise ValueError("WAV has no PCM frames")
            frames = source.readframes(frame_count)
    except (wave.Error, EOFError) as exc:
        raise ValueError(f"WAV is not decodable: {path}") from exc
    if len(frames) != frame_count * spec.channels * spec.sample_width:
        raise ValueError(f"WAV has truncated PCM: {path}")
    return WaveData(spec, frames)


def write_pcm_wav(path: Path, spec: WaveSpec, frames: bytes) -> None:
    if not frames or len(frames) % (spec.channels * spec.sample_width):
        raise ValueError("refusing to write invalid PCM")
    with wave.open(str(path), "wb") as target:
        target.setnchannels(spec.channels)
        target.setsampwidth(spec.sample_width)
        target.setframerate(spec.sample_rate)
        target.writeframes(frames)


def atomic_wav(path: Path, spec: WaveSpec, frames: bytes) -> None:
    if path.exists():
        raise FileExistsError(f"Refusing to overwrite output: {path}")
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(f".{path.stem}.{uuid.uuid4().hex}.tmp.wav")
    try:
        write_pcm_wav(temporary, spec, frames)
        read_pcm_wav(temporary)  # Decode and PCM-check before the rename.
        if path.exists():
            raise FileExistsError(f"Refusing to overwrite output: {path}")
        os.replace(temporary, path)
    finally:
        if temporary.exists():
            temporary.unlink()


def atomic_text(path: Path, text: str) -> None:
    if path.exists():
        raise FileExistsError(f"Refusing to overwrite output: {path}")
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile("w", encoding="utf-8", delete=False,
                                     dir=path.parent, prefix=f".{path.name}.") as tmp:
        tmp.write(text)
        temporary = Path(tmp.name)
    try:
        if path.exists():
            raise FileExistsError(f"Refusing to overwrite output: {path}")
        os.replace(temporary, path)
    finally:
        if temporary.exists():
            temporary.unlink()


def load_json(path: Path) -> dict[str, Any]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise ValueError(f"Cannot read JSON plan: {path}") from exc
    if not isinstance(data, dict):
        raise ValueError("Plan must be a JSON object")
    return data


def require_text(value: Any, name: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{name} must be a non-empty string")
    return value


def validate_plan(plan: dict[str, Any]) -> list[dict[str, Any]]:
    if set(plan) - {"schema_version", "units", "reading_units"}:
        raise ValueError("Plan has unsupported top-level fields")
    if plan.get("schema_version") != 1 or not isinstance(plan.get("units"), list) or not plan["units"]:
        raise ValueError("Plan must contain schema_version 1 and a non-empty units list")
    ids: set[str] = set()
    validated: list[dict[str, Any]] = []
    required = {"id", "speaker", "text", "en_text", "source_start", "source_end", "source_segment_ids"}
    optional = {"reuse", "source_turn_ids"}
    for index, raw in enumerate(plan["units"], 1):
        if not isinstance(raw, dict) or set(raw) - (required | optional) or not required <= set(raw):
            raise ValueError(f"units[{index}] does not match schema 1")
        unit_id = require_text(raw["id"], f"units[{index}].id")
        if not ID_RE.fullmatch(unit_id) or unit_id in ids:
            raise ValueError(f"units[{index}].id must be a unique safe ID")
        ids.add(unit_id)
        if raw["speaker"] not in {"A", "B"}:
            raise ValueError(f"units[{index}].speaker must be A or B")
        text = require_text(raw["text"], f"units[{index}].text")
        en_text = require_text(raw["en_text"], f"units[{index}].en_text")
        if (not isinstance(raw["source_start"], (int, float)) or
                not isinstance(raw["source_end"], (int, float)) or
                not all(math.isfinite(raw[k]) for k in ("source_start", "source_end")) or
                not 0 <= raw["source_start"] < raw["source_end"]):
            raise ValueError(f"units[{index}] has invalid source timing")
        if (not isinstance(raw["source_segment_ids"], list) or
                not raw["source_segment_ids"] or
                not all(isinstance(item, int) for item in raw["source_segment_ids"])):
            raise ValueError(f"units[{index}].source_segment_ids must be integer list")
        if ("source_turn_ids" in raw and
                (not isinstance(raw["source_turn_ids"], list) or
                 not all(isinstance(item, str) for item in raw["source_turn_ids"]))):
            raise ValueError(f"units[{index}].source_turn_ids must be string list")
        item = dict(raw)
        item["id"], item["text"], item["en_text"] = unit_id, text, en_text
        if "reuse" in item:
            item["reuse"] = require_text(item["reuse"], f"units[{index}].reuse")
        validated.append(item)
    return validated


def semantic_units(text: str, tokenizer: Any) -> list[str]:
    """The V8 DP split: semantic punctuation only, never token-count cutting."""
    if len(tokenizer.split_segments(tokenizer.tokenize(text), MAX_TOKENS)) == 1:
        return [text]
    clauses = re.findall(r"[^。！？；]+[。！？；]?|[。！？；]", text)
    best: dict[int, tuple[int, list[str]]] = {0: (0, [])}
    for end in range(1, len(clauses) + 1):
        for start in range(end):
            if start not in best:
                continue
            part = "".join(clauses[start:end])
            count = len(tokenizer.tokenize(part))
            if count > MAX_TOKENS:
                continue
            cost = best[start][0] + 6000 + (count - 80) ** 2
            if end not in best or cost < best[end][0]:
                best[end] = (cost, best[start][1] + [part])
    if len(clauses) not in best:
        raise ValueError(f"Needs explicit semantic split: {text}")
    result = best[len(clauses)][1]
    if "".join(result) != text:
        raise AssertionError("semantic split did not reconstruct input")
    for part in result:
        if len(tokenizer.split_segments(tokenizer.tokenize(part), MAX_TOKENS)) != 1:
            raise ValueError(f"Needs explicit semantic split: {part}")
    return result


def check_protected_boundaries(text: str, parts: list[str]) -> None:
    boundaries: list[int] = []
    cursor = 0
    for part in parts:
        cursor += len(part)
        boundaries.append(cursor)
    for term in PROTECTED_TERMS:
        start = 0
        while (found := text.find(term, start)) >= 0:
            if any(found < boundary < found + len(term) for boundary in boundaries):
                raise ValueError(f"Protected term split: {term}")
            start = found + len(term)


def reading_parts(plan: dict[str, Any], entries: list[dict[str, Any]], tokenizer: Any) -> dict[str, list[str]]:
    explicit = plan.get("reading_units")
    if explicit is None:
        result = {}
        for entry in entries:
            # A recognized WAV is an opaque asset; it is never re-segmented or changed.
            parts = [entry["text"]] if entry.get("reuse") else semantic_units(entry["text"], tokenizer)
            check_protected_boundaries(entry["text"], parts)
            result[entry["id"]] = parts
        return result
    if not isinstance(explicit, list) or not explicit:
        raise ValueError("reading_units must be a non-empty list when supplied")
    result = {entry["id"]: [] for entry in entries}
    order = {entry["id"]: index for index, entry in enumerate(entries)}
    last = -1
    seen_ids: set[str] = set()
    for index, part in enumerate(explicit, 1):
        if not isinstance(part, dict) or set(part) != {"id", "parent_id", "text"}:
            raise ValueError("reading_units entries must be {id, parent_id, text}")
        segment_id = require_text(part["id"], f"reading_units[{index}].id")
        parent = require_text(part["parent_id"], f"reading_units[{index}].parent_id")
        text = require_text(part["text"], f"reading_units[{index}].text")
        if not ID_RE.fullmatch(segment_id) or segment_id in seen_ids or parent not in order:
            raise ValueError(f"reading_units[{index}] has an invalid ID or parent_id")
        if order[parent] < last:
            raise ValueError("reading_units must follow units order")
        last = order[parent]
        seen_ids.add(segment_id)
        result[parent].append(text)
    for entry in entries:
        parts = result[entry["id"]]
        if not parts or "".join(parts) != entry["text"]:
            raise ValueError(f"reading_units do not reconstruct {entry['id']} text")
        check_protected_boundaries(entry["text"], parts)
        if not entry.get("reuse"):
            for part in parts:
                if len(tokenizer.split_segments(tokenizer.tokenize(part), MAX_TOKENS)) != 1:
                    raise ValueError(f"Needs explicit semantic split: {part}")
    return result


def append_journal(path: Path, record: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8", newline="\n") as stream:
        stream.write(json.dumps(record, ensure_ascii=False, sort_keys=True) + "\n")
        stream.flush()
        os.fsync(stream.fileno())


def journal_state(path: Path) -> dict[str, dict[str, Any]]:
    if not path.exists():
        return {}
    state: dict[str, dict[str, Any]] = {}
    for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
        try:
            record = json.loads(line)
        except json.JSONDecodeError as exc:
            raise ValueError(f"Journal is corrupt at line {number}") from exc
        if isinstance(record, dict) and isinstance(record.get("id"), str):
            state[record["id"]] = record
    return state


def wav_key_path(output_dir: Path, unit_id: str) -> Path:
    return output_dir / "units" / f"{unit_id}.key.json"


def unit_wav_path(output_dir: Path, unit_id: str) -> Path:
    return output_dir / "units" / f"{unit_id}.wav"


def unit_key(entry: dict[str, Any], parts: list[str], reference: dict[str, Any], runtime: dict[str, Any]) -> str:
    return canonical_hash({
        "text": entry["text"], "reading_parts": parts, "speaker": entry["speaker"],
        "reference": reference, "runtime": runtime, "glossary": GLOSSARY,
        "protected_terms": PROTECTED_TERMS,
        "decode": DECODE_PARAMETERS, "segmentation": SEGMENTATION_STRATEGY,
        "runner_code": file_sha256(Path(__file__).resolve()),
    })


def trim_outer_padding(audio: WaveData) -> WaveData:
    samples = array.array("h")
    samples.frombytes(audio.frames)
    if sys.byteorder != "little":
        samples.byteswap()
    active = [index for index, sample in enumerate(samples) if abs(sample) > 260]
    if not active:
        return audio
    start = max(0, active[0] - round(audio.spec.sample_rate * 0.080))
    end = min(len(samples), active[-1] + 1 + round(audio.spec.sample_rate * 0.160))
    selected = samples[start:end]
    if sys.byteorder != "little":
        selected.byteswap()
    return WaveData(audio.spec, selected.tobytes())


def combine_rendered_parts(paths: list[Path]) -> WaveData:
    pieces = [read_pcm_wav(path) for path in paths]
    spec = pieces[0].spec
    if any(piece.spec != spec for piece in pieces):
        raise ValueError("TTS parts have inconsistent WAV formats")
    gap = bytes(round(spec.sample_rate * 0.120) * spec.channels * spec.sample_width)
    return trim_outer_padding(WaveData(spec, gap.join(piece.frames for piece in pieces)))


def metadata_for_reference(path: Path) -> dict[str, Any]:
    if not path.is_file():
        raise FileNotFoundError(f"Reference WAV is missing: {path}")
    read_pcm_wav(path)
    return {"path": str(path.resolve()), "sha256": file_sha256(path)}


class IndexTTSBackend:
    """Loads IndexTTS only after check-only/preflight have returned."""

    def __init__(self, runtime: Path):
        # Do not resolve the ASCII Junction: SentencePiece's native loader on this
        # machine cannot open the resolved Chinese-path BPE filename.
        self.runtime = runtime.absolute()
        self.tokenizer = self._text_tools()
        self._tts: Any | None = None

    def _text_tools(self) -> Any:
        if not (self.runtime / "checkpoints" / "bpe.model").is_file():
            raise FileNotFoundError("runtime checkpoints/bpe.model is missing")
        if str(self.runtime) not in sys.path:
            sys.path.insert(0, str(self.runtime))
        from indextts.utils.front import TextNormalizer, TextTokenizer
        normalizer = TextNormalizer(enable_glossary=True)
        normalizer.load()
        normalizer.load_glossary(GLOSSARY)
        return TextTokenizer(str(self.runtime / "checkpoints" / "bpe.model"), normalizer)

    def runtime_identity(self) -> dict[str, Any]:
        required = [
            "checkpoints/config.yaml", "checkpoints/bpe.model", "checkpoints/gpt.pth",
            "checkpoints/s2mel.pth", "checkpoints/wav2vec2bert_stats.pt",
            "checkpoints/feat1.pt", "checkpoints/feat2.pt",
        ]
        files = [self.runtime / relative for relative in required]
        missing = [str(path) for path in files if not path.is_file()]
        if missing:
            raise FileNotFoundError("Required model files are missing: " + ", ".join(missing))
        code_files = sorted((self.runtime / "indextts").rglob("*.py"))
        model_files = sorted(path for path in (self.runtime / "checkpoints").rglob("*") if path.is_file())
        return {
            "runtime": str(self.runtime),
            "resolved_runtime_topology": str(self.runtime.resolve()),
            # Hash every model artifact used by this installed runtime once per run.  This is
            # intentionally stricter than a path/mtime inventory: a changed weight cannot
            # silently inherit audio made with a different model.
            "model_files": {str(path.relative_to(self.runtime)): file_sha256(path) for path in model_files},
            "code_files": {str(path.relative_to(self.runtime)): file_sha256(path) for path in code_files},
        }

    def local_auxiliary_paths(self) -> dict[str, str]:
        """Return only pre-existing absolute paths; never enter the downloader."""
        cache = self.runtime / "checkpoints" / "hf_cache"
        paths = {
            "w2v_bert": cache / "w2v-bert-2.0",
            "semantic_codec": cache / "semantic_codec_model.safetensors",
            "campplus": cache / "campplus_cn_common.bin",
            "bigvgan": cache / "bigvgan",
        }
        missing = [
            str(paths["w2v_bert"]) if not paths["w2v_bert"].is_dir() or not any(paths["w2v_bert"].iterdir()) else None,
            str(paths["semantic_codec"]) if not paths["semantic_codec"].is_file() else None,
            str(paths["campplus"]) if not paths["campplus"].is_file() else None,
            str(paths["bigvgan"] / "config.json") if not (paths["bigvgan"] / "config.json").is_file() else None,
            str(paths["bigvgan"] / "bigvgan_generator.pt") if not (paths["bigvgan"] / "bigvgan_generator.pt").is_file() else None,
        ]
        if any(missing):
            raise FileNotFoundError("Offline auxiliary model files are missing; refusing downloader path: " +
                                    ", ".join(item for item in missing if item))
        # Keep the ASCII Junction path all the way into native model loaders.
        return {name: str(path.absolute()) for name, path in paths.items()}

    def render(self, reference: Path, text: str, destination: Path) -> None:
        if self._tts is None:
            from indextts.infer_v2 import IndexTTS2
            import inspect
            if "aux_paths" not in inspect.signature(IndexTTS2).parameters:
                raise RuntimeError("This experimental adapter requires the local aux_paths extension; see docs/setup.md. No model download attempted.")
            self._tts = IndexTTS2(
                cfg_path=str(self.runtime / "checkpoints" / "config.yaml"),
                model_dir=str(self.runtime / "checkpoints"), use_fp16=True,
                use_cuda_kernel=False, use_deepspeed=False,
                aux_paths=self.local_auxiliary_paths(),
            )
            self._tts.normalizer.load_glossary(GLOSSARY)
        self._tts.infer(
            spk_audio_prompt=str(reference), text=text, output_path=str(destination),
            interval_silence=0, max_text_tokens_per_segment=MAX_TOKENS,
            use_random=False, verbose=False,
        )


def render_entry(entry: dict[str, Any], parts: list[str], output_dir: Path, backend: Backend,
                 reference: Path, key: str, journal: Path) -> dict[str, Any]:
    started = time.monotonic()
    append_journal(journal, {"event": "started", "id": entry["id"], "cache_key": key,
                             "at_unix": time.time()})
    try:
        if entry.get("reuse"):
            reused = Path(entry["reuse"])
            if not reused.is_absolute():
                reused = Path.cwd() / reused
            audio = read_pcm_wav(reused)
            result_path = reused.resolve()
            reused_flag = True
        else:
            part_dir = output_dir / ".partial"
            part_dir.mkdir(parents=True, exist_ok=True)
            rendered: list[Path] = []
            try:
                for index, text in enumerate(parts, 1):
                    temporary = part_dir / f"{entry['id']}.{index}.{uuid.uuid4().hex}.tmp.wav"
                    backend.render(reference, text, temporary)
                    read_pcm_wav(temporary)
                    rendered.append(temporary)
                audio = combine_rendered_parts(rendered)
                result_path = unit_wav_path(output_dir, entry["id"])
                atomic_wav(result_path, audio.spec, audio.frames)
                atomic_text(wav_key_path(output_dir, entry["id"]), json.dumps({"cache_key": key}, sort_keys=True))
            finally:
                for temporary in rendered:
                    if temporary.exists():
                        temporary.unlink()
            reused_flag = False
        elapsed = time.monotonic() - started
        record = {
            "event": "complete", "id": entry["id"], "cache_key": key,
            "path": str(result_path), "sha256": file_sha256(result_path), "duration": audio.seconds,
            "elapsed_seconds": elapsed, "characters": len(entry["text"]),
            "rtf": elapsed / audio.seconds if audio.seconds else None, "reused": reused_flag,
        }
        append_journal(journal, record)
        return record
    except Exception as exc:
        append_journal(journal, {"event": "failed", "id": entry["id"], "cache_key": key,
                                 "error": f"{type(exc).__name__}: {exc}", "at_unix": time.time()})
        raise


def cached_record(entry: dict[str, Any], output_dir: Path, key: str, latest: dict[str, dict[str, Any]]) -> dict[str, Any] | None:
    record = latest.get(entry["id"])
    if not record or record.get("event") != "complete":
        return None
    if record.get("cache_key") != key:
        raise RuntimeError(f"Cache key mismatch for {entry['id']}; choose a new output directory")
    path = Path(record.get("path", ""))
    try:
        audio = read_pcm_wav(path)
    except (OSError, ValueError) as exc:
        raise RuntimeError(f"Cached WAV is not valid for {entry['id']}: {path}") from exc
    if file_sha256(path) != record.get("sha256"):
        raise RuntimeError(f"Cached WAV hash mismatch for {entry['id']}: {path}")
    if not entry.get("reuse"):
        key_path = wav_key_path(output_dir, entry["id"])
        try:
            saved_key = json.loads(key_path.read_text(encoding="utf-8")).get("cache_key")
        except (OSError, json.JSONDecodeError) as exc:
            raise RuntimeError(f"Cached unit lacks a valid key: {path}") from exc
        if saved_key != key:
            raise RuntimeError(f"Cache key mismatch for {entry['id']}; choose a new output directory")
    record = dict(record)
    record["duration"] = audio.seconds
    return record


def stamp(seconds: float) -> str:
    milliseconds = round(seconds * 1000)
    seconds, milliseconds = divmod(milliseconds, 1000)
    minutes, seconds = divmod(seconds, 60)
    hours, minutes = divmod(minutes, 60)
    return f"{hours:02d}:{minutes:02d}:{seconds:02d},{milliseconds:03d}"


def scale_pcm(frames: bytes, gain: float) -> bytes:
    samples = array.array("h")
    samples.frombytes(frames)
    if sys.byteorder != "little":
        samples.byteswap()
    # int() rounds toward zero, conservatively preserving the -1.5 dBFS ceiling.
    scaled = array.array("h", (max(-32768, min(32767, int(sample * gain))) for sample in samples))
    if sys.byteorder != "little":
        scaled.byteswap()
    return scaled.tobytes()


def peak_of(frames: bytes) -> int:
    samples = array.array("h")
    samples.frombytes(frames)
    if sys.byteorder != "little":
        samples.byteswap()
    return max((abs(sample) for sample in samples), default=0)


def final_path(output_dir: Path, stem: str, suffix: str, extension: str) -> Path:
    return output_dir / f"{stem}{suffix}{extension}"


def assemble(entries: list[dict[str, Any]], records: dict[str, dict[str, Any]], output_dir: Path,
             plan: dict[str, Any], references: dict[str, dict[str, Any]], runtime: dict[str, Any],
             *, output_version: str | None = None) -> dict[str, Any]:
    suffix = "" if output_version is None else f"_{output_version}"
    master = final_path(output_dir, "master", suffix, ".wav")
    manifest_path = final_path(output_dir, "manifest", suffix, ".json")
    if master.exists() or manifest_path.exists():
        if master.exists() and manifest_path.exists():
            read_pcm_wav(master)
            saved = load_json(manifest_path)
            if saved.get("plan_sha256") == canonical_hash(plan):
                return {"status": "already_assembled", "master": str(master)}
            raise FileExistsError("Existing master belongs to a different plan; use --reassemble --output-version NEW")
        raise FileExistsError("Partial final output exists; choose a new output directory")
    audios = [read_pcm_wav(Path(records[entry["id"]]["path"])) for entry in entries]
    spec = audios[0].spec
    if any(audio.spec != spec for audio in audios):
        raise ValueError("Cannot assemble WAVs with different formats")
    peak = max(peak_of(audio.frames) for audio in audios)
    gain = min(1.0, (10 ** (-1.5 / 20)) * 32767 / max(1, peak))
    timings: list[dict[str, Any]] = []
    elapsed = 0.0
    gap_frames: list[bytes] = []
    for index, (entry, audio) in enumerate(zip(entries, audios)):
        start, end = elapsed, elapsed + audio.seconds
        gap_ms = 0
        if index + 1 < len(entries):
            gap_ms = 120 if entry["speaker"] == entries[index + 1]["speaker"] else 200
            gap_frames.append(bytes(round(spec.sample_rate * gap_ms / 1000) * spec.channels * spec.sample_width))
        else:
            gap_frames.append(b"")
        timings.append({**entry, "start": start, "end": end, "gap_after_ms": gap_ms,
                        "audio_path": records[entry["id"]]["path"]})
        elapsed = end + gap_ms / 1000
    master.parent.mkdir(parents=True, exist_ok=True)
    temporary = master.with_name(f".{master.stem}.{uuid.uuid4().hex}.tmp.wav")
    try:
        with wave.open(str(temporary), "wb") as target:
            target.setnchannels(spec.channels); target.setsampwidth(spec.sample_width); target.setframerate(spec.sample_rate)
            for audio, gap in zip(audios, gap_frames):
                target.writeframes(scale_pcm(audio.frames, gain))
                target.writeframes(gap)
        read_pcm_wav(temporary)
        if master.exists():
            raise FileExistsError(f"Refusing to overwrite output: {master}")
        os.replace(temporary, master)
    finally:
        if temporary.exists():
            temporary.unlink()
    srt = "\n\n".join(
        f"{index}\n{stamp(item['start'])} --> {stamp(item['end'])}\n{item['speaker']}：{item['text']}"
        for index, item in enumerate(timings, 1)
    ) + "\n"
    bilingual_json = json.dumps(timings, ensure_ascii=False, indent=2) + "\n"
    bilingual_md = "\n\n".join(
        f"## {item['id']} · {item['speaker']}\n\n{item['en_text']}\n\n{item['text']}"
        for item in timings
    ) + "\n"
    manifest = {
        "schema_version": 1, "plan_sha256": canonical_hash(plan), "master": str(master),
        "master_sha256": file_sha256(master), "duration": elapsed, "sample_rate": spec.sample_rate,
        "gain_db": 20 * math.log10(gain), "peak_limit_dbfs": -1.5,
        "references": references, "runtime": runtime, "glossary": GLOSSARY,
        "protected_terms": PROTECTED_TERMS,
        "decode_parameters": DECODE_PARAMETERS, "segmentation_strategy": SEGMENTATION_STRATEGY,
        "units": [
            {**records[entry["id"]], "speaker": entry["speaker"], "text": entry["text"],
             "en_text": entry["en_text"], "source_start": entry["source_start"],
             "source_end": entry["source_end"], "source_segment_ids": entry["source_segment_ids"],
             **({"source_turn_ids": entry["source_turn_ids"]} if "source_turn_ids" in entry else {})}
            for entry in entries
        ],
    }
    atomic_text(final_path(output_dir, "transcript", suffix, ".srt"), srt)
    atomic_text(final_path(output_dir, "bilingual", suffix, ".json"), bilingual_json)
    atomic_text(final_path(output_dir, "bilingual", suffix, ".md"), bilingual_md)
    atomic_text(final_path(output_dir, "timing", suffix, ".json"), json.dumps(timings, ensure_ascii=False, indent=2) + "\n")
    atomic_text(manifest_path, json.dumps(manifest, ensure_ascii=False, indent=2) + "\n")
    return {"status": "assembled", "master": str(master), "duration": elapsed}


def run_pipeline(plan_path: Path, output_dir: Path, reference_a: Path, reference_b: Path, runtime: Path | None,
                 *, check_only: bool = False, resume: bool = False, only_ids: Iterable[str] | None = None,
                 limit: int | None = None, assemble_only: bool = False, render_only: bool = False,
                 reassemble: bool = False, output_version: str | None = None,
                 backend: Backend | None = None) -> dict[str, Any]:
    if check_only and (resume or only_ids or limit is not None or assemble_only or render_only or reassemble or output_version):
        raise ValueError("--check-only cannot be combined with execution options")
    if assemble_only and render_only:
        raise ValueError("--assemble-only and --render-only cannot be combined")
    if reassemble and (not resume or not output_version or not ID_RE.fullmatch(output_version)):
        raise ValueError("--reassemble requires --resume and a safe --output-version")
    if output_version and not reassemble:
        raise ValueError("--output-version is only valid with --reassemble")
    if limit is not None and limit < 1:
        raise ValueError("--limit must be positive")
    plan = load_json(plan_path)
    entries = validate_plan(plan)
    for entry in entries:
        if entry.get("reuse") and not Path(entry["reuse"]).is_absolute():
            # Plan assets are resolved from the plan, never from an incidental shell cwd.
            entry["reuse"] = str((plan_path.parent / entry["reuse"]).resolve())
    if backend is None:
        if runtime is None:
            raise ValueError("--runtime is required")
        backend = IndexTTSBackend(runtime)
    references = {"A": metadata_for_reference(reference_a), "B": metadata_for_reference(reference_b)}
    parts_by_id = reading_parts(plan, entries, backend.tokenizer)
    report = [{"id": entry["id"], "speaker": entry["speaker"], "reading_units": parts_by_id[entry["id"]],
               "tokens": [len(backend.tokenizer.tokenize(part)) for part in parts_by_id[entry["id"]]]}
              for entry in entries]
    if check_only:
        return {"status": "checked", "units": report}
    if output_dir.exists() and not resume:
        raise FileExistsError(f"Output directory already exists; use --resume after verifying it: {output_dir}")
    if not output_dir.exists():
        output_dir.mkdir(parents=True)
    journal = output_dir / "manifest.journal.jsonl"
    latest = journal_state(journal)
    runtime_identity = backend.runtime_identity()
    selected = set(only_ids or [])
    known = {entry["id"] for entry in entries}
    unknown = selected - known
    if unknown:
        raise ValueError("Unknown --only-id: " + ", ".join(sorted(unknown)))
    records: dict[str, dict[str, Any]] = {}
    pending: list[tuple[dict[str, Any], str]] = []
    for entry in entries:
        key = unit_key(entry, parts_by_id[entry["id"]], references[entry["speaker"]], runtime_identity)
        cached = cached_record(entry, output_dir, key, latest) if resume else None
        if cached:
            records[entry["id"]] = cached
        else:
            pending.append((entry, key))
    if assemble_only:
        missing = [entry["id"] for entry, _ in pending]
        if missing:
            raise RuntimeError("Assembly requires all units ready: " + ", ".join(missing))
        return assemble(entries, records, output_dir, plan, references, runtime_identity,
                        output_version=output_version)
    work = [(entry, key) for entry, key in pending if not selected or entry["id"] in selected]
    if limit is not None:
        work = work[:limit]
    for entry, key in work:
        records[entry["id"]] = render_entry(entry, parts_by_id[entry["id"]], output_dir, backend,
                                               Path(references[entry["speaker"]]["path"]), key, journal)
    if len(records) != len(entries) or render_only:
        return {"status": "partial", "rendered": [entry["id"] for entry, _ in work], "units": report}
    return assemble(entries, records, output_dir, plan, references, runtime_identity,
                    output_version=output_version)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Run or preflight the a prepared two-speaker TTS plan.")
    parser.add_argument("--plan", type=Path, required=True)
    parser.add_argument("--output-dir", type=Path, required=True)
    parser.add_argument("--reference-a", type=Path, required=True)
    parser.add_argument("--reference-b", type=Path, required=True)
    parser.add_argument("--runtime", type=Path, required=True)
    parser.add_argument("--check-only", action="store_true")
    parser.add_argument("--resume", action="store_true")
    parser.add_argument("--only-id", action="append", default=[])
    parser.add_argument("--limit", type=int)
    parser.add_argument("--assemble-only", action="store_true")
    parser.add_argument("--render-only", action="store_true", help="Render ready plan units but never assemble a master.")
    parser.add_argument("--reassemble", action="store_true", help="Explicitly make a new versioned master from a resumed plan.")
    parser.add_argument("--output-version", help="Required safe suffix for --reassemble, e.g. v2.")
    args = parser.parse_args(argv)
    result = run_pipeline(args.plan, args.output_dir, args.reference_a, args.reference_b, args.runtime,
                          check_only=args.check_only, resume=args.resume, only_ids=args.only_id,
                          limit=args.limit, assemble_only=args.assemble_only,
                          render_only=args.render_only, reassemble=args.reassemble,
                          output_version=args.output_version)
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
