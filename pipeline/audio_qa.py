"""Per-unit WAV quality inspection (pure standard library core, optional pypinyin)."""
from __future__ import annotations

import array
import math
from pathlib import Path
import re
import statistics
import sys
import wave
from typing import Any

from .config import atomic_write_json, read_json


def _db(amplitude: float) -> float:
    return round(20.0 * math.log10(max(1e-6, float(amplitude))), 3)


def wave_stats(path: Path, text: str) -> dict[str, Any]:
    """Measure silence holes, clipping, tail cut-off, loudness, and speech rate on one WAV."""
    with wave.open(str(path), "rb") as stream:
        if (stream.getnchannels(), stream.getsampwidth()) != (1, 2):
            raise ValueError(f"Expected mono 16-bit PCM WAV: {path}")
        rate = stream.getframerate()
        nframes = stream.getnframes()
        raw_bytes = stream.readframes(nframes)
    if not nframes or len(raw_bytes) != nframes * 2:
        raise ValueError(f"Empty or truncated WAV: {path}")

    samples = array.array("h")
    samples.frombytes(raw_bytes)
    if sys.byteorder != "little":
        samples.byteswap()

    frame = max(1, round(rate * 0.02))
    quiet_threshold = 10.0 ** (-45.0 / 20.0)
    quiet_flags: list[bool] = []
    sum_sq = 0.0
    max_abs = 0
    clipped = 0
    longest_clip = 0
    current_clip = 0

    for idx in range(0, nframes, frame):
        chunk = samples[idx : idx + frame]
        chunk_sq = 0.0
        for s in chunk:
            a = abs(s)
            if a > max_abs:
                max_abs = a
            if s == 32767 or s == -32768:
                clipped += 1
                current_clip += 1
                if current_clip > longest_clip:
                    longest_clip = current_clip
            else:
                current_clip = 0
            norm = s / 32768.0
            chunk_sq += norm * norm
        sum_sq += chunk_sq
        rms = math.sqrt(chunk_sq / frame)
        quiet_flags.append(rms < quiet_threshold)

    # Identify contiguous quiet spans.
    inside: list[list[float]] = []
    leading = 0.0
    trailing = 0.0
    span_start: int | None = None
    for idx, is_quiet in enumerate(quiet_flags):
        if is_quiet and span_start is None:
            span_start = idx
        elif not is_quiet and span_start is not None:
            start_s = span_start * frame / rate
            end_s = min(nframes, idx * frame) / rate
            if span_start == 0:
                leading = end_s
            elif (end_s - start_s) > 1.2:
                inside.append([round(start_s, 3), round(end_s, 3)])
            span_start = None
    if span_start is not None:
        start_s = span_start * frame / rate
        end_s = nframes / rate
        if span_start == 0:
            leading = end_s
        else:
            trailing = end_s - start_s

    duration = nframes / rate
    effective = max(0.0, duration - leading - trailing - sum(b - a for a, b in inside))
    char_count = len(re.findall(r"[\u3400-\u9fff〇]|[A-Za-z]+|\d", text))
    tail_len = max(1, round(0.03 * rate))
    tail_chunk = samples[-tail_len:]
    tail_rms = math.sqrt(sum((s / 32768.0) ** 2 for s in tail_chunk) / len(tail_chunk))

    return {
        "duration": round(duration, 4),
        "effective_chars": char_count,
        "speech_seconds": round(effective, 3),
        "chars_per_second": round(char_count / max(effective, 0.001), 3),
        "chars_per_second_full": round(char_count / max(duration, 0.001), 3),
        "rms_dbfs": _db(math.sqrt(sum_sq / nframes)),
        "tail_30ms_dbfs": _db(tail_rms),
        "last_sample_dbfs": _db(abs(samples[-1]) / 32768.0),
        "peak_dbfs": _db(max_abs / 32768.0),
        "clipped_samples": clipped,
        "longest_clip_run": longest_clip,
        "inner_silences": inside,
        "leading_s": round(leading, 3),
        "trailing_s": round(trailing, 3),
    }


def spoken_number(word: str, offset: int = 0, digitwise: bool = False) -> list[tuple[str, int]]:
    """Expand Arabic numerals into spoken Chinese digits for pronunciation comparison."""
    digits = "零一二三四五六七八九"
    if digitwise or len(word) > 12 or word.startswith("0"):
        return [(digits[int(d)], offset + i) for i, d in enumerate(word)]
    groups: list[tuple[int, str]] = []
    for end in range(len(word), 0, -4):
        begin = max(0, end - 4)
        groups.append((begin, word[begin:end]))
    result: list[tuple[str, int]] = []
    zero = False
    for groupno in reversed(range(len(groups))):
        begin, group = groups[groupno]
        if not int(group):
            zero = True
            continue
        for i, ch in enumerate(group):
            pos = len(group) - i - 1
            ix = offset + begin + i
            if ch == "0":
                zero = True
                continue
            if zero and result:
                result.append(("零", ix - 1))
            zero = False
            if not (ch == "1" and pos == 1 and not result):
                result.append(("两" if ch == "2" and pos >= 2 else digits[int(ch)], ix))
            if pos:
                result.append((" 十百千"[pos], ix))
        if groupno:
            result.append((" 万亿"[groupno], offset + begin + len(group) - 1))
            zero = False
    return result


def pinyin_diff(reference: str, transcript: str) -> dict[str, Any]:
    """Compute tone-aware Mandarin pinyin edit distance (requires optional ``pypinyin``)."""
    try:
        from pypinyin import Style, lazy_pinyin
    except ModuleNotFoundError as exc:
        raise RuntimeError("Optional dependency pypinyin is required for pinyin_diff: pip install pypinyin") from exc

    def _phonemes(text: str) -> list[tuple[str, int]]:
        items: list[tuple[str, int]] = []
        for match in re.finditer(r"[\u3400-\u9fff〇]+|[A-Za-z]+|[0-9]+", text):
            word = match.group()
            if re.fullmatch(r"[A-Za-z]+", word):
                items.append((word.lower(), match.start()))
                continue
            offsets = list(range(match.start(), match.end()))
            if word.isascii():
                is_year = len(word) == 4 and text[match.end() :].lstrip().startswith("年")
                is_decimal = match.start() > 0 and text[match.start() - 1] in (".", "点", "點")
                spoken = spoken_number(word, match.start(), is_year or is_decimal)
                word = "".join(ch for ch, _ in spoken)
                offsets = [idx for _, idx in spoken]
            word = word.replace("〇", "零")
            tokens = lazy_pinyin(word, style=Style.TONE3, neutral_tone_with_five=True)
            items.extend(zip(tokens, offsets))
        return items

    a, b = _phonemes(reference), _phonemes(transcript)
    grid = [list(range(len(b) + 1))]
    for i, (token, _) in enumerate(a, 1):
        prev, row = grid[-1], [i]
        for j, (other, _) in enumerate(b, 1):
            row.append(min(prev[j] + 1, row[-1] + 1, prev[j - 1] + (token != other)))
        grid.append(row)
    i, j = len(a), len(b)
    edits: list[dict[str, Any]] = []
    while i or j:
        if i and j and grid[i][j] == grid[i - 1][j - 1] + (a[i - 1][0] != b[j - 1][0]):
            i -= 1
            j -= 1
            if a[i][0] == b[j][0]:
                continue
            op = "substitute"
        elif i and grid[i][j] == grid[i - 1][j] + 1:
            i -= 1
            op = "delete"
        else:
            j -= 1
            op = "insert"
        src = a[i] if i < len(a) else ("", len(reference))
        hyp = b[j] if j < len(b) else ("", len(transcript))
        edits.append(
            {
                "op": op,
                "ref_index": src[1],
                "hyp_index": hyp[1],
                "ref": src[0] if op != "insert" else "",
                "hyp": hyp[0] if op != "delete" else "",
            }
        )
    return {
        "reference_tokens": len(a),
        "distance": len(edits),
        "cer": round(len(edits) / max(1, len(a)), 4),
        "edits": edits[::-1],
    }


def _median_mad(values: list[float]) -> dict[str, float]:
    med = statistics.median(values)
    mad = statistics.median(abs(v - med) for v in values)
    return {"n": len(values), "median": round(med, 4), "mad": round(mad, 4)}


def inspect_episode(manifest_path: Path, report_path: Path | None = None) -> dict[str, Any]:
    """Run acoustic waveform QA over every rendered unit in a manifest and flag anomalies."""
    manifest = read_json(manifest_path)
    units = manifest.get("units") or []
    if not units:
        raise ValueError(f"Manifest contains no units: {manifest_path}")

    rows: list[dict[str, Any]] = []
    for unit in units:
        wav_path = Path(unit["path"])
        stats = wave_stats(wav_path, unit["text"])
        flags: list[str] = []
        if stats["inner_silences"]:
            flags.append("inner_silence_hole")
        if stats["longest_clip_run"] >= 3 or stats["clipped_samples"] >= 20:
            flags.append("clipping")
        if stats["tail_30ms_dbfs"] > -20.0 and stats["trailing_s"] < 0.02:
            flags.append("abrupt_tail_cutoff")
        if stats["effective_chars"] >= 6 and stats["chars_per_second"] < 1.8:
            flags.append("very_slow_speech")
        if stats["effective_chars"] >= 6 and stats["chars_per_second"] > 8.5:
            flags.append("very_fast_speech")
        rows.append(
            {
                "id": unit["id"],
                "speaker": unit["speaker"],
                "text": unit["text"],
                "wave": stats,
                "flags": flags,
            }
        )

    # Speaker-cohort outlier detection via median / MAD.
    distributions: dict[str, dict[str, Any]] = {}
    speakers = sorted({r["speaker"] for r in rows})
    for sp in speakers:
        cohort = [r for r in rows if r["speaker"] == sp]
        cps_vals = [r["wave"]["chars_per_second"] for r in cohort]
        rms_vals = [r["wave"]["rms_dbfs"] for r in cohort]
        distributions[sp] = {"chars_per_second": _median_mad(cps_vals), "rms_dbfs": _median_mad(rms_vals)}
        cps_med, cps_mad = distributions[sp]["chars_per_second"]["median"], distributions[sp]["chars_per_second"]["mad"]
        rms_med, rms_mad = distributions[sp]["rms_dbfs"]["median"], distributions[sp]["rms_dbfs"]["mad"]
        for row in cohort:
            if len(cohort) >= 5 and cps_mad > 0 and abs(row["wave"]["chars_per_second"] - cps_med) > max(1.8, 4.0 * cps_mad):
                row["flags"].append("pace_outlier")
            if len(cohort) >= 5 and rms_mad > 0 and abs(row["wave"]["rms_dbfs"] - rms_med) > max(4.5, 4.0 * rms_mad):
                row["flags"].append("loudness_outlier")

    flagged = [{"id": r["id"], "speaker": r["speaker"], "flags": r["flags"]} for r in rows if r["flags"]]
    summary = {
        "status": "flagged" if flagged else "clean",
        "total_units": len(rows),
        "flagged_count": len(flagged),
        "flagged_units": flagged,
        "speaker_distributions": distributions,
        "units": rows,
        "note": "Waveform QA catches clipping, silence holes, cut-offs, and pace/loudness outliers; spot-listen to confirm naturalness.",
    }
    if report_path is not None:
        atomic_write_json(report_path, summary)
    return summary
