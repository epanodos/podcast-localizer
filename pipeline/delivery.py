"""Render podcast show notes, bilingual transcripts, subtitles, and final deliveries."""
from __future__ import annotations

import json
import math
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
from typing import Any

from .config import ProjectConfig, atomic_write_json, atomic_write_text, file_sha256, locked, read_json


def format_clock(seconds: float, *, srt: bool = False) -> str:
    total = round(seconds * (1000 if srt else 1))
    millis = total % 1000 if srt else 0
    total = total // 1000 if srt else total
    hours, rem = divmod(total, 3600)
    minutes, secs = divmod(rem, 60)
    if srt:
        return f"{hours:02d}:{minutes:02d}:{secs:02d},{millis:03d}"
    return (f"{hours:02d}:" if hours else "") + f"{minutes:02d}:{secs:02d}"


def format_title(metadata: dict[str, Any]) -> str:
    number = str(metadata.get("number", "")).strip()
    zh_title = str(metadata.get("chinese_title", "")).strip()
    if number and zh_title:
        return f"EP.{number}｜{zh_title}"
    return zh_title or str(metadata.get("original_title", "Untitled Episode"))


def build_sidecars(
    metadata: dict[str, Any],
    timing_rows: list[dict[str, Any]],
    chapters: list[dict[str, Any]],
    prose: dict[str, Any],
    *,
    contact_note: str | None = None,
) -> dict[str, Any]:
    """Generate introduction, chapters, bilingual transcripts (MD/JSON), and Chinese SRT."""
    hosts = metadata.get("hosts") or []
    if not hosts or any(not h.get("name_zh") for h in hosts):
        raise ValueError("metadata.hosts needs at least one host with name_zh")
    if not prose.get("summary") or not prose.get("host_roles"):
        raise ValueError("prose requires non-empty 'summary' and 'host_roles' written from this episode")

    normalized: list[dict[str, Any]] = []
    seen: set[str] = set()
    prev_end = 0.0
    for row in timing_rows:
        item = dict(row)
        text = item.get("zh_text", item.get("text"))
        if not text or ("text" in item and "zh_text" in item and item["text"] != item["zh_text"]):
            raise ValueError("Missing or conflicting Chinese text in timing rows")
        if (
            item["id"] in seen
            or not all(math.isfinite(item[k]) for k in ("start", "end"))
            or item["start"] < prev_end - 1e-6
            or item["end"] <= item["start"]
        ):
            raise ValueError(f"Invalid ID or non-monotonic timing at {item.get('id')}")
        en_text = item.get("en_text", item.get("source_text"))
        if not en_text or not item.get("speaker"):
            raise ValueError(f"Timing row {item['id']} requires en_text and speaker")
        seen.add(item["id"])
        prev_end = item["end"]
        item.update(text=text, zh_text=text, en_text=en_text)
        normalized.append(item)

    if not normalized:
        raise ValueError("Timing rows must be non-empty")

    by_id = {row["id"]: row for row in normalized}
    notes: list[dict[str, Any]] = []
    for idx, chap in enumerate(chapters, 1):
        unit_id = chap.get("unit_id")
        if unit_id not in by_id:
            raise ValueError(f"Chapter {idx} refers to unknown unit_id: {unit_id}")
        start = by_id[unit_id]["start"]
        if not chap.get("title") or (notes and start <= notes[-1]["start"]):
            raise ValueError(f"Chapter {idx} has missing title or non-increasing start time")
        notes.append({**chap, "id": f"c{idx:03d}", "start": start, "timecode": format_clock(start)})

    chapters_md = "\n".join(f"{c['timecode']} {c['title']}" for c in notes) + ("\n" if notes else "")
    host_names = "、".join(
        f"{h['name_zh']}（{h['name_original']}）" if h.get("name_original") else h["name_zh"]
        for h in hosts
    )
    source_line = ""
    if metadata.get("podcast") and metadata.get("original_title"):
        ep_tag = f"（EP.{metadata['original_episode']}）" if metadata.get("original_episode") else ""
        source_line = f"本期基于原节目制作：{metadata['podcast']} — {metadata['original_title']}{ep_tag}\n\n"
    published_line = f"原节目发布时间：{metadata['published']}\n\n" if metadata.get("published") else ""
    chapters_section = f"\n\n⏱️ 章节导航\n\n{chapters_md}" if notes else "\n"
    contact_line = f"\n{contact_note.strip()}\n" if contact_note and contact_note.strip() else ""

    intro = (
        f"# {format_title(metadata)}\n\n"
        f"📝 本期简介\n\n"
        f"{source_line}{published_line}{prose['summary'].strip()}\n\n"
        f"🎙️ 主持人 / 嘉宾\n\n"
        f"{host_names}。{prose['host_roles'].strip()}"
        f"{chapters_section}\n"
        f"🌐 制作说明\n\n"
        f"本期音频采用参考声线克隆与 AI 辅助翻译制作，部分表达可能仍有细微瑕疵。"
        f"{contact_line}"
    )

    bilingual_md = (
        "\n\n".join(
            f"## {r['id']}｜{format_clock(r['start'])}｜{r['speaker']}\n\nEN：{r['en_text']}\n\nZH：{r['zh_text']}"
            for r in normalized
        )
        + "\n"
    )
    srt = (
        "\n\n".join(
            f"{idx}\n{format_clock(r['start'], srt=True)} --> {format_clock(r['end'], srt=True)}\n{r['zh_text']}"
            for idx, r in enumerate(normalized, 1)
        )
        + "\n"
    )
    show_notes_md = (
        "\n\n".join(
            f"## {c['timecode']} {c['title']}\n\n{c.get('summary', '').strip()}" for c in notes
        )
        + ("\n" if notes else "")
    )
    return {
        "节目简介.md": intro,
        "bilingual.json": normalized,
        "bilingual.md": bilingual_md,
        "chinese.srt": srt,
        "章节时间轴.md": chapters_md,
        "show_notes.json": notes,
        "show_notes.md": show_notes_md,
    }


def verify_audio_decode(audio_path: Path, expected_seconds: float, *, tolerance: float = 0.35) -> float:
    ffmpeg, ffprobe = shutil.which("ffmpeg"), shutil.which("ffprobe")
    if not ffmpeg or not ffprobe:
        raise RuntimeError("ffmpeg and ffprobe are required in PATH for delivery verification")
    dec = subprocess.run(
        [ffmpeg, "-v", "error", "-xerror", "-i", str(audio_path), "-f", "null", os.devnull],
        capture_output=True,
        encoding="utf-8",
        errors="replace",
        check=False,
    )
    if dec.returncode:
        raise RuntimeError(f"ffmpeg decode failed for {audio_path}: {dec.stderr.strip()}")
    probe = subprocess.run(
        [ffprobe, "-v", "error", "-show_entries", "format=duration", "-of", "default=noprint_wrappers=1:nokey=1", str(audio_path)],
        capture_output=True,
        encoding="utf-8",
        errors="replace",
        check=False,
    )
    try:
        actual = float(probe.stdout.strip())
    except ValueError as exc:
        raise RuntimeError(f"ffprobe duration unavailable for {audio_path}") from exc
    if abs(actual - expected_seconds) > tolerance:
        raise RuntimeError(f"Audio duration ({actual:.2f}s) diverges from timing clock ({expected_seconds:.2f}s)")
    return actual


def deliver_episode(
    cfg: ProjectConfig,
    ep_dir: Path,
    *,
    include_sidecars: bool = True,
    mp3_name: str = "final.mp3",
    skip_audio_encode: bool = False,
    force: bool = False,
) -> dict[str, Any]:
    """Package final audio, show notes, and sidecars into deliveries/<folder> and register."""
    master_dir = ep_dir / "output" / "mastered"
    render_dir = ep_dir / "output" / "render"
    source_dir = master_dir if (master_dir / "manifest.json").is_file() else render_dir
    if not (source_dir / "timing.json").is_file():
        raise FileNotFoundError(f"No rendered or mastered output found in {ep_dir / 'output'}")

    timing = read_json(source_dir / "timing.json")
    rows = timing["units"] if isinstance(timing, dict) else timing
    expected_seconds = float(rows[-1]["end"])

    meta_path = ep_dir / "editorial" / "metadata.json"
    chapters_path = ep_dir / "editorial" / "chapters.json"
    prose_path = ep_dir / "editorial" / "prose.json"
    metadata = read_json(meta_path) if meta_path.is_file() else {
        "id": ep_dir.name,
        "number": "001",
        "chinese_title": ep_dir.name,
        "podcast": cfg.podcast_name,
        "original_title": ep_dir.name,
        "hosts": [{"name_zh": "主持人 A", "name_original": "Host A"}],
    }
    chapters = read_json(chapters_path) if chapters_path.is_file() else []
    prose = read_json(prose_path) if prose_path.is_file() else {
        "summary": "本期由 Podcast Localizer 自动整理生成（可在 editorial/prose.json 中补充定制简介）。",
        "host_roles": "本期对谈声线。",
    }
    sidecars = build_sidecars(metadata, rows, chapters, prose, contact_note=cfg.contact_note)

    folder_name = metadata.get("display_folder") or (
        f"{metadata['number']} {metadata['chinese_title']}" if metadata.get("number") else ep_dir.name
    )
    folder_name = Path(folder_name).name
    target = (cfg.delivery_dir / folder_name).resolve()
    if not target.is_relative_to(cfg.delivery_dir.resolve()):
        raise ValueError(f"Unsafe delivery folder name: {folder_name}")

    registry_path = cfg.state_dir / "episode-registry.json"
    with locked(cfg.state_dir / ".episode-registry.lock"):
        registry = read_json(registry_path) if registry_path.is_file() else {"schema_version": 1, "episodes": []}
        entries = registry.get("episodes", [])
        ep_id = metadata.get("id") or ep_dir.name
        existing = [item for item in entries if item.get("id") == ep_id]
        if existing and target.is_dir() and not force:
            return {"status": "already_delivered", "delivery_dir": str(target)}

        cfg.delivery_dir.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(dir=cfg.delivery_dir, prefix=".deliver-") as tmp:
            stage = Path(tmp) / "product"
            stage.mkdir()
            produced_files: list[str] = []

            if skip_audio_encode:
                shutil.copy2(source_dir / "master.wav", stage / "final.wav")
                produced_files.append("final.wav")
                verified_duration = expected_seconds
            else:
                src_mp3 = source_dir / mp3_name
                dst_mp3 = stage / mp3_name
                if src_mp3.is_file():
                    shutil.copy2(src_mp3, dst_mp3)
                else:
                    ffmpeg = shutil.which("ffmpeg")
                    if not ffmpeg:
                        raise RuntimeError("ffmpeg is required to encode final.mp3 (or pass --skip-audio-encode)")
                    subprocess.run(
                        [ffmpeg, "-v", "error", "-xerror", "-i", str(source_dir / "master.wav"), "-c:a", "libmp3lame", "-q:a", "2", str(dst_mp3)],
                        check=True,
                    )
                verified_duration = verify_audio_decode(dst_mp3, expected_seconds)
                produced_files.append(mp3_name)

            atomic_write_text(stage / "节目简介.md", sidecars["节目简介.md"])
            produced_files.append("节目简介.md")
            if include_sidecars:
                for name, value in sidecars.items():
                    if name == "节目简介.md":
                        continue
                    text = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False, indent=2) + "\n"
                    atomic_write_text(stage / name, text)
                    produced_files.append(name)

            if target.exists():
                shutil.rmtree(target)
            os.replace(stage, target)

        record = {
            "id": ep_id,
            "number": metadata.get("number"),
            "title": metadata.get("chinese_title", ep_dir.name),
            "delivery_dir": str(target),
            "duration_seconds": round(verified_duration, 2),
            "files": produced_files,
            "sha256": {name: file_sha256(target / name) for name in produced_files},
        }
        updated = [item for item in entries if item.get("id") != ep_id] + [record]
        atomic_write_json(registry_path, {"schema_version": 1, "episodes": updated})

    return {"status": "delivered", "delivery_dir": str(target), "duration_seconds": record["duration_seconds"], "files": produced_files}
