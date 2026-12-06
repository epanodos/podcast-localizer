"""Word-level local ASR via faster-whisper with live progress & idempotent receipts."""
from __future__ import annotations

import json
import os
from pathlib import Path
import tempfile
import time
from typing import Any

from .config import atomic_write_json, file_sha256, read_json
from .core import stamp_srt

ASR_JSON = Path("asr/transcript.json")
ASR_SRT = Path("asr/transcript.srt")
ASR_RECEIPT = Path("asr/receipt.json")
ASR_PROGRESS = Path("asr/progress.json")


def find_source_audio(ep_dir: Path) -> Path:
    input_dir = ep_dir / "input"
    for preferred in ("source.mp3", "source.wav", "source.m4a", "source_original.mp3"):
        candidate = input_dir / preferred
        if candidate.is_file():
            return candidate
    if input_dir.is_dir():
        for ext in ("*.mp3", "*.wav", "*.m4a", "*.flac", "*.ogg", "*.opus"):
            matches = sorted(input_dir.glob(ext))
            if matches:
                return matches[0]
    raise FileNotFoundError(f"No source audio found under {input_dir}")


def is_asr_current(ep_dir: Path) -> bool:
    try:
        audio = find_source_audio(ep_dir)
    except FileNotFoundError:
        return False
    json_path, srt_path, receipt_path = ep_dir / ASR_JSON, ep_dir / ASR_SRT, ep_dir / ASR_RECEIPT
    if not all(p.is_file() for p in (json_path, srt_path, receipt_path)):
        return False
    try:
        receipt = read_json(receipt_path)
    except (OSError, json.JSONDecodeError):
        return False
    return (
        receipt.get("audio_sha256") == file_sha256(audio)
        and receipt.get("json_sha256") == file_sha256(json_path)
        and receipt.get("srt_sha256") == file_sha256(srt_path)
    )


def transcribe_episode(
    ep_dir: Path,
    *,
    model_name_or_path: str = "large-v3-turbo",
    device: str = "cuda",
    compute_type: str = "float16",
    language: str = "en",
    force: bool = False,
) -> dict[str, Any]:
    """Run word-level faster-whisper transcription and emit JSON + SRT atomically."""
    if not force and is_asr_current(ep_dir):
        data = read_json(ep_dir / ASR_JSON)
        return {"status": "already_transcribed", "segments": len(data.get("segments", [])), "json": str(ep_dir / ASR_JSON)}

    audio = find_source_audio(ep_dir)
    audio_hash = file_sha256(audio)
    try:
        from faster_whisper import WhisperModel
    except ModuleNotFoundError as exc:
        raise RuntimeError(
            "faster-whisper is not installed in this Python environment. "
            "Install it with `pip install faster-whisper` or set `asr.python` in project.json."
        ) from exc

    asr_dir = (ep_dir / ASR_JSON).parent
    asr_dir.mkdir(parents=True, exist_ok=True)
    progress_path = ep_dir / ASR_PROGRESS
    started = time.monotonic()
    atomic_write_json(
        progress_path,
        {"completed_units": 0, "total_units": None, "unit": "source_seconds", "rtf": None, "eta_seconds": None},
    )

    model = WhisperModel(model_name_or_path, device=device, compute_type=compute_type)
    segments_iter, info = model.transcribe(
        str(audio),
        language=language or None,
        beam_size=5,
        vad_filter=True,
        word_timestamps=True,
        condition_on_previous_text=True,
    )

    payload: dict[str, Any] = {
        "source": str(audio.resolve()),
        "source_sha256": audio_hash,
        "language": info.language,
        "language_probability": info.language_probability,
        "duration": info.duration,
        "model": model_name_or_path,
        "segments": [],
    }
    srt_blocks: list[str] = []
    last_report = 0.0
    for idx, seg in enumerate(segments_iter, start=1):
        words = [
            {"start": w.start, "end": w.end, "word": w.word, "probability": w.probability}
            for w in (seg.words or [])
        ]
        text = seg.text.strip()
        payload["segments"].append(
            {
                "id": idx,
                "start": seg.start,
                "end": seg.end,
                "text": text,
                "avg_logprob": seg.avg_logprob,
                "no_speech_prob": seg.no_speech_prob,
                "words": words,
            }
        )
        srt_blocks.append(f"{idx}\n{stamp_srt(seg.start)} --> {stamp_srt(seg.end)}\n{text}\n")
        now = time.monotonic()
        if now - last_report >= 3.0 and seg.end > 0:
            rtf = (now - started) / seg.end
            eta = max(0.0, (info.duration or seg.end) - seg.end) * rtf
            atomic_write_json(
                progress_path,
                {
                    "completed_units": round(seg.end, 2),
                    "total_units": round(info.duration, 2) if info.duration else None,
                    "unit": "source_seconds",
                    "rtf": round(rtf, 3),
                    "eta_seconds": round(eta),
                },
            )
            last_report = now

    if not payload["segments"]:
        raise RuntimeError(f"ASR returned zero segments for {audio}")

    with tempfile.TemporaryDirectory(dir=asr_dir) as staging:
        tmp_json = Path(staging) / ASR_JSON.name
        tmp_srt = Path(staging) / ASR_SRT.name
        tmp_json.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        tmp_srt.write_text("\n".join(srt_blocks), encoding="utf-8")
        if file_sha256(audio) != audio_hash:
            raise ValueError("Source audio changed during transcription")
        os.replace(tmp_json, ep_dir / ASR_JSON)
        os.replace(tmp_srt, ep_dir / ASR_SRT)

    receipt = {
        "audio_sha256": audio_hash,
        "json_sha256": file_sha256(ep_dir / ASR_JSON),
        "srt_sha256": file_sha256(ep_dir / ASR_SRT),
        "segments": len(payload["segments"]),
        "duration": info.duration,
        "language": info.language,
    }
    atomic_write_json(ep_dir / ASR_RECEIPT, receipt)
    return {"status": "transcribed", "segments": len(payload["segments"]), "json": str(ep_dir / ASR_JSON)}
