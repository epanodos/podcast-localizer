"""Resumable V2 synthesis core: semantic segmentation, caching, and IndexTTS-2 adapter.

Deliberately avoids module-level ML imports so preflight, testing, and mock runs
work with the Python standard library alone. Supports arbitrary speaker labels
(1, 2, or N hosts/guests) and adapts automatically to both upstream IndexTTS-2
and offline ``aux_paths`` runtimes.
"""
from __future__ import annotations

import array
from dataclasses import dataclass
import inspect
import json
import math
import os
from pathlib import Path
import re
import sys
import time
import uuid
import wave
from typing import Any, Iterable, Protocol

from .config import atomic_write_text, canonical_hash, file_sha256, read_json

MAX_TOKENS = 120
SEGMENTATION_STRATEGY = "v8-semantic-dp-sentence-semicolon-v2"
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
SPEAKER_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,31}$")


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


class Tokenizer(Protocol):
    def tokenize(self, text: str) -> list[Any]: ...

    def split_segments(self, tokens: list[Any], maximum: int) -> list[list[Any]]: ...


class Backend(Protocol):
    tokenizer: Tokenizer

    def runtime_identity(self) -> dict[str, Any]: ...

    def render(self, reference: Path, text: str, destination: Path) -> None: ...


def read_pcm_wav(path: Path) -> WaveData:
    try:
        with wave.open(str(path), "rb") as source:
            spec = WaveSpec(source.getnchannels(), source.getsampwidth(), source.getframerate())
            if source.getcomptype() != "NONE" or spec.channels != 1 or spec.sample_width != 2:
                raise ValueError(f"Expected mono 16-bit PCM WAV: {path}")
            frame_count = source.getnframes()
            if spec.sample_rate <= 0 or frame_count <= 0:
                raise ValueError(f"WAV has no PCM frames: {path}")
            frames = source.readframes(frame_count)
    except (wave.Error, EOFError) as exc:
        raise ValueError(f"WAV is not decodable: {path}") from exc
    if len(frames) != frame_count * spec.channels * spec.sample_width:
        raise ValueError(f"WAV has truncated PCM: {path}")
    return WaveData(spec, frames)


def write_pcm_wav(path: Path, spec: WaveSpec, frames: bytes) -> None:
    if not frames or len(frames) % (spec.channels * spec.sample_width):
        raise ValueError("Refusing to write invalid PCM")
    path.parent.mkdir(parents=True, exist_ok=True)
    with wave.open(str(path), "wb") as target:
        target.setnchannels(spec.channels)
        target.setsampwidth(spec.sample_width)
        target.setframerate(spec.sample_rate)
        target.writeframes(frames)


def atomic_wav(path: Path, spec: WaveSpec, frames: bytes, *, overwrite: bool = False) -> None:
    if path.exists() and not overwrite:
        raise FileExistsError(f"Refusing to overwrite output: {path}")
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(f".{path.stem}.{uuid.uuid4().hex}.tmp.wav")
    try:
        write_pcm_wav(temporary, spec, frames)
        read_pcm_wav(temporary)
        if path.exists() and not overwrite:
            raise FileExistsError(f"Refusing to overwrite output: {path}")
        os.replace(temporary, path)
    finally:
        if temporary.exists():
            temporary.unlink(missing_ok=True)


def require_text(value: Any, name: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{name} must be a non-empty string")
    return value


def validate_plan(plan: dict[str, Any], allowed_speakers: Iterable[str] | None = None) -> list[dict[str, Any]]:
    """Validate a translation/reading plan with support for arbitrary speaker labels."""
    if not isinstance(plan, dict):
        raise ValueError("Plan must be a JSON object")
    if set(plan) - {"schema_version", "units", "reading_units", "metadata"}:
        raise ValueError("Plan has unsupported top-level fields")
    if plan.get("schema_version") != 1 or not isinstance(plan.get("units"), list) or not plan["units"]:
        raise ValueError("Plan must contain schema_version 1 and a non-empty units list")

    allowed_set = set(allowed_speakers) if allowed_speakers is not None else None
    ids: set[str] = set()
    validated: list[dict[str, Any]] = []
    required = {"id", "speaker", "text", "en_text", "source_start", "source_end", "source_segment_ids"}
    optional = {"reuse", "source_turn_ids", "note"}

    for index, raw in enumerate(plan["units"], 1):
        if not isinstance(raw, dict) or set(raw) - (required | optional) or not required <= set(raw):
            raise ValueError(f"units[{index}] does not match schema 1")
        unit_id = require_text(raw["id"], f"units[{index}].id")
        if not ID_RE.fullmatch(unit_id) or unit_id in ids:
            raise ValueError(f"units[{index}].id must be a unique safe ID")
        ids.add(unit_id)
        speaker = require_text(raw["speaker"], f"units[{index}].speaker")
        if not SPEAKER_RE.fullmatch(speaker):
            raise ValueError(f"units[{index}].speaker has an invalid label: {speaker}")
        if allowed_set is not None and speaker not in allowed_set:
            raise ValueError(f"units[{index}].speaker {speaker!r} is not configured in speakers {sorted(allowed_set)}")
        text = require_text(raw["text"], f"units[{index}].text")
        en_text = require_text(raw["en_text"], f"units[{index}].en_text")
        if (
            not isinstance(raw["source_start"], (int, float))
            or not isinstance(raw["source_end"], (int, float))
            or not all(math.isfinite(raw[k]) for k in ("source_start", "source_end"))
            or not 0 <= raw["source_start"] < raw["source_end"]
        ):
            raise ValueError(f"units[{index}] has invalid source timing")
        if (
            not isinstance(raw["source_segment_ids"], list)
            or not raw["source_segment_ids"]
            or not all(isinstance(item, int) for item in raw["source_segment_ids"])
        ):
            raise ValueError(f"units[{index}].source_segment_ids must be an integer list")
        if "source_turn_ids" in raw and (
            not isinstance(raw["source_turn_ids"], list)
            or not all(isinstance(item, str) for item in raw["source_turn_ids"])
        ):
            raise ValueError(f"units[{index}].source_turn_ids must be a string list")
        item = dict(raw)
        item["id"], item["speaker"], item["text"], item["en_text"] = unit_id, speaker, text, en_text
        if "reuse" in item:
            item["reuse"] = require_text(item["reuse"], f"units[{index}].reuse")
        validated.append(item)
    return validated


def semantic_units(text: str, tokenizer: Tokenizer, max_tokens: int = MAX_TOKENS) -> list[str]:
    """V8 DP segmentation: split only at semantic punctuation (。！？；), never mid-clause."""
    if len(tokenizer.split_segments(tokenizer.tokenize(text), max_tokens)) == 1:
        return [text]
    clauses = re.findall(r"[^。！？；]+[。！？；]?|[。！？；]", text)
    best: dict[int, tuple[int, list[str]]] = {0: (0, [])}
    for end in range(1, len(clauses) + 1):
        for start in range(end):
            if start not in best:
                continue
            part = "".join(clauses[start:end])
            count = len(tokenizer.tokenize(part))
            if count > max_tokens:
                continue
            cost = best[start][0] + 6000 + (count - 80) ** 2
            if end not in best or cost < best[end][0]:
                best[end] = (cost, best[start][1] + [part])
    if len(clauses) not in best:
        raise ValueError(f"Needs explicit semantic split (single clause > {max_tokens} tokens): {text}")
    result = best[len(clauses)][1]
    if "".join(result) != text:
        raise AssertionError("Semantic split did not reconstruct input text")
    for part in result:
        if len(tokenizer.split_segments(tokenizer.tokenize(part), max_tokens)) != 1:
            raise ValueError(f"Needs explicit semantic split: {part}")
    return result


def check_protected_boundaries(text: str, parts: list[str], protected_terms: Iterable[str] = ()) -> None:
    """Reject any split that cuts through a protected proper noun or phrase."""
    boundaries: list[int] = []
    cursor = 0
    for part in parts:
        cursor += len(part)
        boundaries.append(cursor)
    for term in protected_terms:
        if not term:
            continue
        start = 0
        while (found := text.find(term, start)) >= 0:
            if any(found < boundary < found + len(term) for boundary in boundaries):
                raise ValueError(f"Protected term split across reading units: {term}")
            start = found + len(term)


def build_reading_units(
    plan: dict[str, Any],
    entries: list[dict[str, Any]],
    tokenizer: Tokenizer,
    *,
    protected_terms: Iterable[str] = (),
    explicit_breaks: dict[str, list[str]] | None = None,
    max_tokens: int = MAX_TOKENS,
) -> tuple[dict[str, list[str]], list[dict[str, Any]], list[dict[str, Any]]]:
    """Compute and validate reading units against the real tokenizer and protected terms."""
    terms = tuple(protected_terms)
    authored = explicit_breaks or {}
    unknown = set(authored) - {entry["id"] for entry in entries}
    if unknown:
        raise ValueError(f"Explicit reading breaks refer to unknown units: {sorted(unknown)}")

    # Check consecutive unit boundaries so protected terms are not split across adjacent units.
    for left, right in zip(entries, entries[1:]):
        check_protected_boundaries(left["text"] + right["text"], [left["text"], right["text"]], terms)

    explicit = plan.get("reading_units")
    parts_by_id: dict[str, list[str]] = {}
    reading_rows: list[dict[str, Any]] = []
    token_rows: list[dict[str, Any]] = []

    if explicit is not None and not authored:
        if not isinstance(explicit, list) or not explicit:
            raise ValueError("reading_units must be a non-empty list when supplied")
        parts_by_id = {entry["id"]: [] for entry in entries}
        order = {entry["id"]: idx for idx, entry in enumerate(entries)}
        last = -1
        seen_ids: set[str] = set()
        for idx, part in enumerate(explicit, 1):
            if not isinstance(part, dict) or set(part) != {"id", "parent_id", "text"}:
                raise ValueError("reading_units entries must be {id, parent_id, text}")
            seg_id = require_text(part["id"], f"reading_units[{idx}].id")
            parent = require_text(part["parent_id"], f"reading_units[{idx}].parent_id")
            text = require_text(part["text"], f"reading_units[{idx}].text")
            if not ID_RE.fullmatch(seg_id) or seg_id in seen_ids or parent not in order:
                raise ValueError(f"reading_units[{idx}] has an invalid ID or parent_id")
            if order[parent] < last:
                raise ValueError("reading_units must follow units order")
            last = order[parent]
            seen_ids.add(seg_id)
            parts_by_id[parent].append(text)
        for entry in entries:
            parts = parts_by_id[entry["id"]]
            if not parts or "".join(parts) != entry["text"]:
                raise ValueError(f"reading_units do not reconstruct {entry['id']} text")
            check_protected_boundaries(entry["text"], parts, terms)
            for num, text in enumerate(parts, 1):
                tokens = len(tokenizer.tokenize(text))
                if not entry.get("reuse"):
                    if not 0 < tokens <= max_tokens or len(tokenizer.split_segments(tokenizer.tokenize(text), max_tokens)) != 1:
                        raise ValueError(f"Needs explicit semantic split: {entry['id']}-r{num:02d} ({tokens} tokens)")
                reading_id = f"{entry['id']}-r{num:02d}"
                reading_rows.append({"id": reading_id, "parent_id": entry["id"], "text": text})
                token_rows.append({"id": reading_id, "parent_id": entry["id"], "tokens": tokens})
        return parts_by_id, reading_rows, token_rows

    for entry in entries:
        if entry.get("reuse"):
            parts = [entry["text"]]
        elif entry["id"] in authored:
            parts = authored[entry["id"]]
            if not isinstance(parts, list) or any(not isinstance(p, str) or not p for p in parts):
                raise ValueError(f"Invalid explicit breaks for {entry['id']}")
            if "".join(parts) != entry["text"]:
                raise ValueError(f"Explicit reading breaks changed text in {entry['id']}")
        else:
            parts = semantic_units(entry["text"], tokenizer, max_tokens=max_tokens)
        check_protected_boundaries(entry["text"], parts, terms)
        parts_by_id[entry["id"]] = parts
        for num, text in enumerate(parts, 1):
            tokens = len(tokenizer.tokenize(text))
            if not entry.get("reuse"):
                if not 0 < tokens <= max_tokens or len(tokenizer.split_segments(tokenizer.tokenize(text), max_tokens)) != 1:
                    raise ValueError(f"Unexpected internal split: {entry['id']}-r{num:02d} ({tokens} tokens)")
            reading_id = f"{entry['id']}-r{num:02d}"
            reading_rows.append({"id": reading_id, "parent_id": entry["id"], "text": text})
            token_rows.append({"id": reading_id, "parent_id": entry["id"], "tokens": tokens})
    return parts_by_id, reading_rows, token_rows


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
        if not line.strip():
            continue
        try:
            record = json.loads(line)
        except json.JSONDecodeError as exc:
            raise ValueError(f"Journal is corrupt at line {number}") from exc
        if isinstance(record, dict) and isinstance(record.get("id"), str):
            state[record["id"]] = record
    return state


def recover_uncommitted(output_dir: Path, unit_ids: Iterable[str]) -> list[str]:
    """Safely quarantine truncated journal tails and uncommitted unit files after a crash."""
    if not output_dir.exists():
        return []
    recovered: list[str] = []
    journal = output_dir / "manifest.journal.jsonl"
    quarantine = output_dir / "interrupted" / str(time.time_ns())

    def preserve(path: Path) -> None:
        if path.exists():
            quarantine.mkdir(parents=True, exist_ok=True)
            target = quarantine / path.name
            path.rename(target)
            recovered.append(str(target))

    if journal.exists():
        raw = journal.read_bytes()
        if raw and not raw.endswith(b"\n"):
            complete, _, tail = raw.rpartition(b"\n")
            try:
                json.loads(tail.decode("utf-8"))
            except (ValueError, UnicodeError):
                quarantine.mkdir(parents=True, exist_ok=True)
                (quarantine / "journal-tail.bin").write_bytes(tail)
                with journal.open("r+b") as stream:
                    stream.truncate(len(complete) + (1 if complete else 0))
                recovered.append("journal-tail")
            else:
                with journal.open("ab") as stream:
                    stream.write(b"\n")

    latest = journal_state(journal)
    for uid in unit_ids:
        if latest.get(uid, {}).get("event") != "complete":
            preserve(unit_wav_path(output_dir, uid))
            preserve(wav_key_path(output_dir, uid))
    return recovered


def wav_key_path(output_dir: Path, unit_id: str) -> Path:
    return output_dir / "units" / f"{unit_id}.key.json"


def unit_wav_path(output_dir: Path, unit_id: str) -> Path:
    return output_dir / "units" / f"{unit_id}.wav"


def unit_key(
    entry: dict[str, Any],
    parts: list[str],
    reference: dict[str, Any],
    runtime: dict[str, Any],
    *,
    glossary: dict[str, Any] | None = None,
    protected_terms: Iterable[str] = (),
) -> str:
    return canonical_hash({
        "text": entry["text"],
        "reading_parts": parts,
        "speaker": entry["speaker"],
        "reference": reference,
        "runtime": runtime,
        "glossary": glossary or {},
        "protected_terms": list(protected_terms),
        "decode": DECODE_PARAMETERS,
        "segmentation": SEGMENTATION_STRATEGY,
    })


def trim_outer_padding(audio: WaveData) -> WaveData:
    samples = array.array("h")
    samples.frombytes(audio.frames)
    if sys.byteorder != "little":
        samples.byteswap()
    active = [idx for idx, sample in enumerate(samples) if abs(sample) > 260]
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
    """Adapter supporting both upstream IndexTTS-2 and offline ``aux_paths`` builds."""

    def __init__(self, runtime: Path, *, glossary: dict[str, Any] | None = None, offline: bool = False):
        # Preserve ASCII junction/symlink paths on Windows for SentencePiece native loaders.
        self.runtime = runtime.absolute()
        self.glossary = dict(glossary or {})
        self.offline = offline
        self.tokenizer = self._load_text_tools()
        self._tts: Any | None = None

    def _load_text_tools(self) -> Any:
        bpe = self.runtime / "checkpoints" / "bpe.model"
        if not bpe.is_file():
            raise FileNotFoundError(f"IndexTTS checkpoints/bpe.model is missing: {bpe}")
        if str(self.runtime) not in sys.path:
            sys.path.insert(0, str(self.runtime))
        from indextts.utils.front import TextNormalizer, TextTokenizer

        params = inspect.signature(TextNormalizer.__init__).parameters
        normalizer = TextNormalizer(enable_glossary=True) if "enable_glossary" in params else TextNormalizer()
        if hasattr(normalizer, "load"):
            normalizer.load()
        if self.glossary and hasattr(normalizer, "load_glossary"):
            normalizer.load_glossary(self.glossary)
        return TextTokenizer(str(bpe), normalizer)

    def runtime_identity(self) -> dict[str, Any]:
        required = [
            "checkpoints/config.yaml",
            "checkpoints/bpe.model",
            "checkpoints/gpt.pth",
            "checkpoints/s2mel.pth",
        ]
        missing = [str(self.runtime / rel) for rel in required if not (self.runtime / rel).is_file()]
        if missing:
            raise FileNotFoundError("Required IndexTTS model files are missing: " + ", ".join(missing))
        # Fast fingerprint over checkpoint sizes + code hashes (or full hash for small config/bpe files).
        code_files = sorted((self.runtime / "indextts").rglob("*.py")) if (self.runtime / "indextts").is_dir() else []
        model_files = sorted(p for p in (self.runtime / "checkpoints").rglob("*") if p.is_file())
        return {
            "runtime": str(self.runtime),
            "code_sha256": canonical_hash({str(p.relative_to(self.runtime)): file_sha256(p) for p in code_files}),
            "model_inventory": {
                str(p.relative_to(self.runtime)): [p.stat().st_size, int(p.stat().st_mtime)]
                for p in model_files
            },
        }

    def local_auxiliary_paths(self, *, strict: bool = False) -> dict[str, str] | None:
        """Detect pre-downloaded offline auxiliary weights under checkpoints/hf_cache."""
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
            str(paths["bigvgan"] / "bigvgan_generator.pt")
            if not (paths["bigvgan"] / "bigvgan_generator.pt").is_file()
            else None,
        ]
        if any(missing):
            if strict:
                raise FileNotFoundError(
                    "Offline auxiliary model files are missing: " + ", ".join(m for m in missing if m)
                )
            return None
        return {name: str(path.absolute()) for name, path in paths.items()}

    def build_init_kwargs(self, extra_kwargs: dict[str, Any] | None = None) -> dict[str, Any]:
        """Filter IndexTTS2 constructor kwargs so upstream and offline builds both work."""
        from indextts.infer_v2 import IndexTTS2

        params = inspect.signature(IndexTTS2.__init__).parameters
        kwargs: dict[str, Any] = {
            "cfg_path": str(self.runtime / "checkpoints" / "config.yaml"),
            "model_dir": str(self.runtime / "checkpoints"),
            "use_fp16": True,
            "use_cuda_kernel": False,
            "use_deepspeed": False,
        }
        if extra_kwargs:
            kwargs.update(extra_kwargs)
        if "aux_paths" in params:
            aux = self.local_auxiliary_paths(strict=self.offline)
            if aux is not None:
                kwargs["aux_paths"] = aux
        return {k: v for k, v in kwargs.items() if k in params}

    def render(self, reference: Path, text: str, destination: Path) -> None:
        if self._tts is None:
            from indextts.infer_v2 import IndexTTS2

            self._tts = IndexTTS2(**self.build_init_kwargs())
            if self.glossary and hasattr(self._tts, "normalizer") and hasattr(self._tts.normalizer, "load_glossary"):
                self._tts.normalizer.load_glossary(self.glossary)
        self._tts.infer(
            spk_audio_prompt=str(reference),
            text=text,
            output_path=str(destination),
            interval_silence=0,
            max_text_tokens_per_segment=MAX_TOKENS,
            use_random=False,
            verbose=False,
        )

    def release(self) -> None:
        self._tts = None


def render_entry(
    entry: dict[str, Any],
    parts: list[str],
    output_dir: Path,
    backend: Backend,
    reference: Path,
    key: str,
    journal: Path,
    *,
    force: bool = False,
) -> dict[str, Any]:
    started = time.monotonic()
    append_journal(journal, {"event": "started", "id": entry["id"], "cache_key": key, "at_unix": time.time()})
    try:
        if entry.get("reuse") and not force:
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
                for idx, text in enumerate(parts, 1):
                    temporary = part_dir / f"{entry['id']}.{idx}.{uuid.uuid4().hex}.tmp.wav"
                    backend.render(reference, text, temporary)
                    read_pcm_wav(temporary)
                    rendered.append(temporary)
                audio = combine_rendered_parts(rendered)
                result_path = unit_wav_path(output_dir, entry["id"])
                atomic_wav(result_path, audio.spec, audio.frames, overwrite=force)
                atomic_write_text(wav_key_path(output_dir, entry["id"]), json.dumps({"cache_key": key}, sort_keys=True))
            finally:
                for temporary in rendered:
                    if temporary.exists():
                        temporary.unlink(missing_ok=True)
            reused_flag = False
        elapsed = time.monotonic() - started
        record = {
            "event": "complete",
            "id": entry["id"],
            "cache_key": key,
            "path": str(result_path),
            "sha256": file_sha256(result_path),
            "duration": audio.seconds,
            "elapsed_seconds": elapsed,
            "characters": len(entry["text"]),
            "rtf": elapsed / audio.seconds if audio.seconds else None,
            "reused": reused_flag,
        }
        append_journal(journal, record)
        return record
    except Exception as exc:
        append_journal(
            journal,
            {"event": "failed", "id": entry["id"], "cache_key": key, "error": f"{type(exc).__name__}: {exc}", "at_unix": time.time()},
        )
        raise


def cached_record(
    entry: dict[str, Any],
    output_dir: Path,
    key: str,
    latest: dict[str, dict[str, Any]],
) -> dict[str, Any] | None:
    record = latest.get(entry["id"])
    if not record or record.get("event") != "complete":
        return None
    if record.get("cache_key") != key:
        return None
    path = Path(record.get("path", ""))
    if not path.is_file():
        return None
    try:
        audio = read_pcm_wav(path)
    except (OSError, ValueError):
        return None
    if file_sha256(path) != record.get("sha256"):
        return None
    if not entry.get("reuse"):
        key_path = wav_key_path(output_dir, entry["id"])
        try:
            saved_key = json.loads(key_path.read_text(encoding="utf-8")).get("cache_key")
        except (OSError, json.JSONDecodeError):
            return None
        if saved_key != key:
            return None
    result = dict(record)
    result["duration"] = audio.seconds
    return result


def stamp_srt(seconds: float) -> str:
    milliseconds = round(seconds * 1000)
    seconds_int, milliseconds = divmod(milliseconds, 1000)
    minutes, seconds_int = divmod(seconds_int, 60)
    hours, minutes = divmod(minutes, 60)
    return f"{hours:02d}:{minutes:02d}:{seconds_int:02d},{milliseconds:03d}"


def scale_pcm(frames: bytes, gain: float) -> bytes:
    samples = array.array("h")
    samples.frombytes(frames)
    if sys.byteorder != "little":
        samples.byteswap()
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


def assemble(
    entries: list[dict[str, Any]],
    records: dict[str, dict[str, Any]],
    output_dir: Path,
    plan: dict[str, Any],
    references: dict[str, dict[str, Any]],
    runtime: dict[str, Any],
    *,
    glossary: dict[str, Any] | None = None,
    protected_terms: Iterable[str] = (),
    overwrite: bool = False,
) -> dict[str, Any]:
    """Assemble rendered units into a raw master WAV, timing clock, SRT, bilingual text, and manifest."""
    master = output_dir / "master.wav"
    manifest_path = output_dir / "manifest.json"
    if not overwrite and master.exists() and manifest_path.exists():
        read_pcm_wav(master)
        saved = read_json(manifest_path)
        if saved.get("plan_sha256") == canonical_hash(plan) and saved.get("master_sha256") == file_sha256(master):
            return {"status": "already_assembled", "master": str(master), "duration": saved.get("duration")}

    audios = [read_pcm_wav(Path(records[entry["id"]]["path"])) for entry in entries]
    spec = audios[0].spec
    if any(audio.spec != spec for audio in audios):
        raise ValueError("Cannot assemble WAVs with different sample rates or formats")

    peak = max(peak_of(audio.frames) for audio in audios)
    gain = min(1.0, (10 ** (-1.5 / 20)) * 32767 / max(1, peak))
    timings: list[dict[str, Any]] = []
    elapsed = 0.0
    gap_frames: list[bytes] = []
    for idx, (entry, audio) in enumerate(zip(entries, audios)):
        start, end = elapsed, elapsed + audio.seconds
        gap_ms = 0
        if idx + 1 < len(entries):
            gap_ms = 125 if entry["speaker"] == entries[idx + 1]["speaker"] else 235
            gap_frames.append(bytes(round(spec.sample_rate * gap_ms / 1000) * spec.channels * spec.sample_width))
        else:
            gap_frames.append(b"")
        timings.append({**entry, "start": start, "end": end, "gap_after_ms": gap_ms, "audio_path": records[entry["id"]]["path"]})
        elapsed = end + gap_ms / 1000

    master.parent.mkdir(parents=True, exist_ok=True)
    temporary = master.with_name(f".{master.stem}.{uuid.uuid4().hex}.tmp.wav")
    try:
        with wave.open(str(temporary), "wb") as target:
            target.setnchannels(spec.channels)
            target.setsampwidth(spec.sample_width)
            target.setframerate(spec.sample_rate)
            for audio, gap in zip(audios, gap_frames):
                target.writeframes(scale_pcm(audio.frames, gain))
                target.writeframes(gap)
        read_pcm_wav(temporary)
        os.replace(temporary, master)
    finally:
        if temporary.exists():
            temporary.unlink(missing_ok=True)

    srt = (
        "\n\n".join(
            f"{idx}\n{stamp_srt(item['start'])} --> {stamp_srt(item['end'])}\n{item['speaker']}：{item['text']}"
            for idx, item in enumerate(timings, 1)
        )
        + "\n"
    )
    bilingual_md = (
        "\n\n".join(f"## {item['id']} · {item['speaker']}\n\n{item['en_text']}\n\n{item['text']}" for item in timings)
        + "\n"
    )
    manifest = {
        "schema_version": 1,
        "plan_sha256": canonical_hash(plan),
        "master": str(master),
        "master_sha256": file_sha256(master),
        "duration": elapsed,
        "sample_rate": spec.sample_rate,
        "gain_db": 20 * math.log10(gain),
        "peak_limit_dbfs": -1.5,
        "references": references,
        "runtime": runtime,
        "glossary": glossary or {},
        "protected_terms": list(protected_terms),
        "decode_parameters": DECODE_PARAMETERS,
        "segmentation_strategy": SEGMENTATION_STRATEGY,
        "units": [
            {
                **records[entry["id"]],
                "speaker": entry["speaker"],
                "text": entry["text"],
                "en_text": entry["en_text"],
                "source_start": entry["source_start"],
                "source_end": entry["source_end"],
                "source_segment_ids": entry["source_segment_ids"],
                **({"source_turn_ids": entry["source_turn_ids"]} if "source_turn_ids" in entry else {}),
            }
            for entry in entries
        ],
    }
    atomic_write_text(output_dir / "transcript.srt", srt)
    atomic_write_text(output_dir / "bilingual.json", json.dumps(timings, ensure_ascii=False, indent=2) + "\n")
    atomic_write_text(output_dir / "bilingual.md", bilingual_md)
    atomic_write_text(output_dir / "timing.json", json.dumps(timings, ensure_ascii=False, indent=2) + "\n")
    atomic_write_text(manifest_path, json.dumps(manifest, ensure_ascii=False, indent=2) + "\n")
    return {"status": "assembled", "master": str(master), "duration": elapsed, "units": len(entries)}
