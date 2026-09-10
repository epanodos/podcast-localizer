"""Evidence gate for one locally produced episode; it does not certify listening.

Gate config schema v1 is a JSON object with absolute ``project_root``, a
three-digit ``episode_number``, and paths (relative to project_root) for
``plan``, ``timing``, ``bilingual``, ``delivery_dir``, ``unit_manifest``,
``content_qa``, ``issues``, ``pre_review``, ``final_review``,
``tokenizer_report``, ``source_coverage``, ``source_inventory``,
``reference_evidence``, ``subtitles`` and ``chapters``. ``delivery_gate`` is
required and supplies an in-memory editorial candidate. ``plan`` has ``units`` (id, zh_text, source_id), optional
``reading_units`` (id, parent_id, text), and optional ``chapters`` (id,
start_unit_id). Timing/bilingual use ordered ``units`` with ids, start/end and
zh_text. Evidence binds with explicitly named ``plan_file_sha256`` or
``plan_canonical_json_sha256``; an engine canonical hash is accepted only when
the plan itself declares ``canonical_hash``. It is deliberately never confused
with the raw file hash. See ``validate_config`` for the remaining compact,
machine-checkable evidence shapes.
"""
import argparse
import hashlib
import json
import math
import os
import re
import shutil
import struct
import subprocess
import sys
from pathlib import Path

import check_delivery
import review_evidence


class GateError(ValueError):
    pass


def sha(path):
    with Path(path).open("rb") as handle:
        return hashlib.file_digest(handle, "sha256").hexdigest()


def atomic_json(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_name(path.name + ".tmp-" + str(os.getpid()))
    temp.write_text(json.dumps(value, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    os.replace(temp, path)


def read_json(path):
    try:
        return json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError, json.JSONDecodeError) as exc:
        raise GateError("invalid JSON " + str(path) + ": " + str(exc)) from exc


def resolve(root, value, label):
    if not isinstance(value, str):
        raise GateError(label + " must be a path string")
    path = Path(value)
    path = path if path.is_absolute() else root / path
    try:
        path = path.resolve(strict=False)
        path.relative_to(root)
    except ValueError as exc:
        raise GateError(label + " is outside project_root") from exc
    return path


def normalize(text):
    return re.sub(r"\s+", "", str(text))


def canonical_json_hash(value):
    return hashlib.sha256(json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")).hexdigest()


def evidence_binds(evidence, plan, raw_hash, canonical_hash):
    """Require an unambiguous plan-hash field; never compare unlike hashes."""
    if not isinstance(evidence, dict):
        return False
    return ((evidence.get("plan_file_sha256") == raw_hash) or
            (evidence.get("plan_canonical_json_sha256") == canonical_hash) or
            (isinstance(plan.get("canonical_hash"), str) and
             evidence.get("plan_engine_canonical_sha256") == plan["canonical_hash"]))


def units(payload):
    data = payload.get("units") if isinstance(payload, dict) else payload
    if not isinstance(data, list):
        raise GateError("expected a units array")
    return data


def ids(rows):
    return [row.get("id") for row in rows if isinstance(row, dict)]


def source_ids(row):
    """Preserve many source segments feeding one delivery unit."""
    values = row.get("source_ids", [row.get("source_id")])
    if not isinstance(values, list) or not values or any(not isinstance(v, str) or not v for v in values) or len(values) != len(set(values)):
        raise GateError("unit needs nonempty unique source_ids (or source_id)")
    return values


def parse_srt(path):
    text = path.read_text(encoding="utf-8-sig")
    blocks = re.split(r"\r?\n\s*\r?\n", text.strip()) if text.strip() else []
    result = []
    for block in blocks:
        lines = [line.strip() for line in block.splitlines() if line.strip()]
        if len(lines) < 3 or " --> " not in lines[1]:
            raise GateError("invalid subtitle block in " + str(path))
        def seconds(value):
            match = re.fullmatch(r"(\d+):(\d{2}):(\d{2})[,.](\d{3})", value)
            if not match:
                raise GateError("invalid subtitle time " + value)
            h, m, s, ms = map(int, match.groups())
            return h * 3600 + m * 60 + s + ms / 1000
        start, end = map(seconds, lines[1].split(" --> "))
        if end <= start or not "".join(lines[2:]).strip():
            raise GateError("empty or reversed subtitle block")
        result.append((start, end, " ".join(lines[2:])))
    return result


def ffmpeg_audio(path):
    exe = shutil.which("ffmpeg")
    if not exe:
        return None, "ffmpeg_not_found"
    decoded = subprocess.run([exe, "-v", "error", "-i", str(path), "-f", "null", "NUL"], shell=False, capture_output=True, text=True)
    if decoded.returncode:
        return None, "decode_failed"
    measured = subprocess.run([exe, "-hide_banner", "-nostats", "-i", str(path), "-filter_complex", "ebur128=peak=true", "-f", "null", "NUL"], shell=False, capture_output=True, text=True)
    match = re.search(r"True peak:\s*(?:\r?\n\s*)?Peak:\s*([+-]?\d+(?:\.\d+)?)\s*dBFS", measured.stderr)
    return (float(match.group(1)) if match else None), ("ok" if match and measured.returncode == 0 else "true_peak_unavailable")


def wav_is_finite(path):
    exe = shutil.which("ffmpeg")
    if not exe:
        return False
    process = subprocess.Popen([exe, "-v", "error", "-i", str(path), "-f", "f32le", "pipe:1"], shell=False, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    finite = True
    while data := process.stdout.read(65536):
        usable = len(data) - len(data) % 4
        if any(not math.isfinite(value[0]) for value in struct.iter_unpack("<f", data[:usable])):
            finite = False
            break
    process.stdout.close()
    process.wait()
    process.stderr.close()
    return finite and process.returncode == 0


def validate_config(config, *, legacy_audit=False):
    """Validate all structural, evidence, audio, subtitle, review, and editorial gates.

    Manifest: ``{units:[{id,wav,status:'passed',wav_sha256}]}`` (or
    ``unit_manifest:{path:'manifest.json',journal:'completion.json'}``, whose
    journal has the same ordered passed unit ids); QA has the
    same ids and each row has ``evidence_type`` ('new_asr' or
    'existing_hash_evidence'), matching ``unit_wav_sha256``, evidence file hash,
    and passed negation/numbers/proper_nouns/roles/content checks. Source
    coverage is checked against independent hashed ``source_inventory`` ids;
    only an inventory item absent from plan may carry a hashed exception. Issues
    use known severities and closed issues bind current/evidence hashes. Pre
    review must be ACCEPT and binds plan/tokenizer/source/reference evidence;
    final review binds all final artifacts, plan/timing/manifest and editorial
    review. Delivery_gate is mandatory, checked in memory through
    check_delivery.validate, and never writes or pre-edits the registry.
    """
    errors = []
    try:
        if not isinstance(config, dict) or config.get("schema_version") != 1:
            raise GateError("schema_version must be 1")
        root = Path(config.get("project_root", ""))
        if not root.is_absolute() or not root.is_dir():
            raise GateError("project_root must be an existing absolute path")
        root = root.resolve()
        if not re.fullmatch(r"\d{3}", str(config.get("episode_number", ""))):
            raise GateError("episode_number must be three digits")
        path_keys = ("plan", "timing", "delivery_dir", "content_qa", "issues", "pre_review", "final_review", "tokenizer_report", "source_coverage", "source_inventory", "reference_evidence")
        paths = {key: resolve(root, config[key], key) for key in path_keys}
        manifest_spec = config["unit_manifest"]
        if isinstance(manifest_spec, str):
            paths["unit_manifest"] = resolve(root, manifest_spec, "unit_manifest")
            journal_path = None
        elif isinstance(manifest_spec, dict) and isinstance(manifest_spec.get("path"), str):
            paths["unit_manifest"] = resolve(root, manifest_spec["path"], "unit_manifest.path")
            journal_path = resolve(root, manifest_spec["journal"], "unit_manifest.journal") if "journal" in manifest_spec else None
        else:
            raise GateError("unit_manifest must be a path or {path, optional journal}")
        plan = read_json(paths["plan"]); plan_rows = units(plan)
        plan_ids = ids(plan_rows)
        if not plan_ids or len(plan_ids) != len(plan_rows) or len(plan_ids) != len(set(plan_ids)) or any(not isinstance(x, str) or not x for x in plan_ids):
            errors.append("plan_ids_invalid")
        for row in plan_rows:
            if not isinstance(row.get("zh_text"), str) or not row["zh_text"].strip():
                errors.append("plan_text_empty:" + str(row.get("id")))
            source_ids(row)
        raw_hash, canonical_hash = sha(paths["plan"]), canonical_json_hash(plan)
        timing = read_json(paths["timing"]); timing_rows = units(timing)
        bilingual_rows = units(timing.get("bilingual", timing)) if isinstance(timing, dict) and "bilingual" in timing else timing_rows
        # A separate bilingual file is permitted and clearer for production artifacts.
        if "bilingual" in config:
            bilingual_path = resolve(root, config["bilingual"], "bilingual")
            bilingual_rows = units(read_json(bilingual_path))
        else:
            bilingual_path = paths["timing"]
        if ids(timing_rows) != plan_ids: errors.append("timing_plan_order_mismatch")
        if ids(bilingual_rows) != plan_ids: errors.append("bilingual_plan_order_mismatch")
        previous_end = 0.0
        for p, t, b in zip(plan_rows, timing_rows, bilingual_rows):
            if (not isinstance(t.get("start"), (int, float)) or not isinstance(t.get("end"), (int, float)) or
                    not math.isfinite(t["start"]) or not math.isfinite(t["end"]) or t["start"] < 0 or t["end"] <= t["start"] or t["start"] < previous_end):
                errors.append("timing_invalid:" + str(p.get("id")))
            previous_end = t.get("end", previous_end) if isinstance(t.get("end"), (int, float)) and math.isfinite(t["end"]) else previous_end
            if normalize(p.get("zh_text", "")) != normalize(b.get("zh_text", "")):
                errors.append("bilingual_text_mismatch:" + str(p.get("id")))
        reading = plan.get("reading_units", [])
        if not isinstance(reading, list): errors.append("reading_units_invalid"); reading = []
        grouped = {unit_id: [] for unit_id in plan_ids}
        reading_ids = []
        for row in reading:
            if not isinstance(row, dict) or not row.get("id") or row.get("parent_id") not in grouped:
                errors.append("reading_unit_invalid"); continue
            grouped[row["parent_id"]].append(row.get("text", "")); reading_ids.append(row["id"])
        if len(reading_ids) != len(set(reading_ids)): errors.append("reading_unit_duplicate_id")
        for row in plan_rows:
            if reading and normalize("".join(grouped[row["id"]])) != normalize(row.get("zh_text", "")):
                errors.append("reading_units_do_not_reconstruct:" + row["id"])
        tokenizer = read_json(paths["tokenizer_report"])
        if not evidence_binds(tokenizer, plan, raw_hash, canonical_hash): errors.append("tokenizer_plan_hash_mismatch")
        token_rows = tokenizer.get("units", []) if isinstance(tokenizer, dict) else []
        expected_token_ids = reading_ids if reading else plan_ids
        if ids(token_rows) != expected_token_ids: errors.append("tokenizer_unit_order_mismatch")
        limit = 120
        for row in token_rows:
            segments = row.get("internal_segments")
            segment_ok = isinstance(segments, list) and len(segments) == 1 and all(isinstance(part, dict) and isinstance(part.get("text"), str) and part["text"].strip() and type(part.get("tokens")) is int and part["tokens"] > 0 for part in segments)
            if (type(row.get("tokens")) is not int or row["tokens"] <= 0 or row["tokens"] > limit or row.get("passed") is not True or
                    not segment_ok or sum(part["tokens"] for part in segments) != row["tokens"]):
                errors.append("tokenizer_not_passed:" + str(row.get("id")))
        manifest = read_json(paths["unit_manifest"]); manifest_rows = units(manifest)
        manifest_by_id = {row.get("id"): row for row in manifest_rows if isinstance(row, dict)}
        journal_by_id = {}
        if journal_path:
            journal_rows = units(read_json(journal_path))
            journal_by_id = {row.get("id"): row for row in journal_rows if isinstance(row, dict)}
            if ids(journal_rows) != plan_ids:
                errors.append("journal_unit_order_mismatch")
            journal_document = read_json(journal_path)
            if not evidence_binds(journal_document, plan, raw_hash, canonical_hash): errors.append("journal_plan_hash_mismatch")
        elif not evidence_binds(manifest, plan, raw_hash, canonical_hash):
            errors.append("manifest_plan_hash_mismatch")
        if ids(manifest_rows) != plan_ids: errors.append("manifest_unit_order_mismatch")
        for unit_id in plan_ids:
            row = manifest_by_id.get(unit_id, {}); wav = resolve(root, row.get("wav", ""), "manifest wav") if row.get("wav") else None
            completion = journal_by_id.get(unit_id, row)
            if completion.get("status") != "passed" or completion.get("wav_sha256") != row.get("wav_sha256") or not wav or not wav.is_file() or row.get("wav_sha256") != sha(wav): errors.append("unit_completion_or_hash_invalid:" + unit_id)
        qa = read_json(paths["content_qa"]); qa_rows = qa.get("units", []) if isinstance(qa, dict) else []
        if not legacy_audit:
            errors.extend(review_evidence.validate_content(root, qa_rows, raw_hash))
        if ids(qa_rows) != plan_ids: errors.append("qa_unit_order_mismatch")
        for row in qa_rows:
            item = manifest_by_id.get(row.get("id"), {})
            if row.get("status") != "passed" or row.get("evidence_type") not in ("new_asr", "existing_hash_evidence") or row.get("unit_wav_sha256") != item.get("wav_sha256"):
                errors.append("qa_evidence_invalid:" + str(row.get("id")))
            required_checks = ("negation", "numbers", "proper_nouns", "roles", "content")
            if any(row.get("checks", {}).get(check) != "passed" for check in required_checks): errors.append("qa_content_checks_missing:" + str(row.get("id")))
            evidence = resolve(root, row.get("evidence_path", ""), "qa evidence") if row.get("evidence_path") else None
            if not evidence or not evidence.is_file() or row.get("evidence_sha256") != sha(evidence): errors.append("qa_evidence_hash_invalid:" + str(row.get("id")))
            if row.get("evidence_type") == "existing_hash_evidence":
                reuse = resolve(root, row.get("reuse_source_path", ""), "qa reuse source") if row.get("reuse_source_path") else None
                if not reuse or not reuse.is_file() or row.get("reuse_source_sha256") != sha(reuse): errors.append("qa_reuse_evidence_invalid:" + str(row.get("id")))
        coverage = read_json(paths["source_coverage"]); coverage_rows = coverage.get("sources", []) if isinstance(coverage, dict) else []
        if not evidence_binds(coverage, plan, raw_hash, canonical_hash): errors.append("source_coverage_plan_hash_mismatch")
        inventory = read_json(paths["source_inventory"]); inventory_rows = inventory.get("sources", []) if isinstance(inventory, dict) else []
        inventory_ids = ids(inventory_rows)
        if not inventory_ids or len(inventory_ids) != len(set(inventory_ids)): errors.append("source_inventory_ids_invalid")
        for item in inventory_rows:
            source_file = resolve(root, item.get("path", ""), "source inventory path") if item.get("path") else None
            if not source_file or not source_file.is_file() or item.get("sha256") != sha(source_file): errors.append("source_inventory_hash_invalid:" + str(item.get("id")))
        source_order = []
        for row in plan_rows:
            for source in source_ids(row):
                if source not in source_order: source_order.append(source)
        if any(source not in inventory_ids for source in source_order): errors.append("plan_source_missing_from_inventory")
        if source_order != [source for source in inventory_ids if source in source_order]: errors.append("plan_source_order_mismatch")
        if [row.get("source_id") for row in coverage_rows if isinstance(row, dict)] != inventory_ids: errors.append("source_coverage_order_mismatch")
        for source in inventory_ids:
            expected = [row["id"] for row in plan_rows if source in source_ids(row)]
            row = next((x for x in coverage_rows if x.get("source_id") == source), {})
            exception = row.get("exception", {}) if isinstance(row, dict) else {}
            evidence = resolve(root, exception.get("evidence_path", ""), "coverage exception evidence") if exception.get("evidence_path") else None
            exception_ok = bool(exception.get("reason") and evidence and evidence.is_file() and exception.get("evidence_sha256") == sha(evidence))
            if expected:
                if row.get("unit_ids") != expected: errors.append("source_coverage_missing:" + str(source))
            elif row.get("unit_ids") != [] or not exception_ok:
                errors.append("source_coverage_missing:" + str(source))
        issue_data = read_json(paths["issues"]); issue_rows = issue_data.get("issues", []) if isinstance(issue_data, dict) else []
        for row in issue_rows:
            severity = str(row.get("severity", "")).lower().replace("-", "")
            if severity not in ("info", "low", "medium", "high", "mustfix", "critical"):
                errors.append("issue_severity_invalid:" + str(row.get("id")))
            if severity in ("mustfix", "critical") and row.get("status") != "closed": errors.append("open_mustfix:" + str(row.get("id")))
            if row.get("status") == "closed":
                evidence = resolve(root, row.get("evidence_path", ""), "issue evidence") if row.get("evidence_path") else None
                current = resolve(root, row.get("current_path", ""), "issue current") if row.get("current_path") else None
                if not row.get("reason") or not evidence or not evidence.is_file() or row.get("evidence_sha256") != sha(evidence) or not current or not current.is_file() or row.get("current_sha256") != sha(current): errors.append("closed_issue_evidence_missing:" + str(row.get("id")))
        reference = read_json(paths["reference_evidence"]); reference_rows = reference.get("references", []) if isinstance(reference, dict) else []
        if not reference_rows: errors.append("reference_evidence_missing")
        for row in reference_rows:
            ref = resolve(root, row.get("path", ""), "reference evidence path") if row.get("path") else None
            if not ref or not ref.is_file() or row.get("sha256") != sha(ref): errors.append("reference_evidence_hash_invalid")
        pre_inputs = {"plan_file_sha256": raw_hash, "tokenizer_report_sha256": sha(paths["tokenizer_report"]), "source_coverage_sha256": sha(paths["source_coverage"]), "source_inventory_sha256": sha(paths["source_inventory"]), "reference_evidence_sha256": sha(paths["reference_evidence"])}
        pre_review = read_json(paths["pre_review"])
        if not legacy_audit:
            errors.extend(review_evidence.validate_review(root, pre_review, pre_inputs, 'pre_review'))
        if pre_review.get("model_requested") != "gpt-6-astra" or pre_review.get("reasoning_effort") != "low": errors.append("pre_review_model_request_invalid")
        if pre_review.get("decision") != "ACCEPT" or not isinstance(pre_review.get("scope"), list) or not pre_review["scope"]: errors.append("pre_review_not_accepted")
        if any(pre_review.get("input_hashes", {}).get(k) != v for k, v in pre_inputs.items()): errors.append("pre_review_stale_inputs")
        delivery = paths["delivery_dir"]
        wav, mp3 = delivery / "final.wav", delivery / "final.mp3"
        for audio in (wav, mp3):
            if not audio.is_file(): errors.append("missing_audio:" + audio.name); continue
            peak, status = ffmpeg_audio(audio)
            if status != "ok": errors.append("audio_" + status + ":" + audio.name)
            if audio.suffix == ".mp3" and (peak is None or peak > -1.0): errors.append("mp3_true_peak_over_minus_1")
        if wav.is_file() and not wav_is_finite(wav): errors.append("wav_nonfinite_or_decode_failed")
        probe = shutil.which("ffprobe")
        if not probe: errors.append("ffprobe_not_found")
        else:
            duration_result = subprocess.run([probe, "-v", "error", "-show_entries", "format=duration", "-of", "default=noprint_wrappers=1:nokey=1", str(wav)], shell=False, capture_output=True, text=True)
            try: duration = float(duration_result.stdout.strip())
            except ValueError: duration = float("nan")
            if not math.isfinite(duration) or duration < previous_end or duration - previous_end > float(config.get("max_trailing_seconds", 5.0)):
                errors.append("audio_duration_timing_mismatch")
        subtitle_path = resolve(root, config["subtitles"], "subtitles")
        srt = parse_srt(subtitle_path)
        if len(srt) != len(plan_rows): errors.append("subtitle_count_mismatch")
        else:
            for row, time_row, item in zip(plan_rows, timing_rows, srt):
                if abs(item[0] - time_row["start"]) > .05 or abs(item[1] - time_row["end"]) > .05 or normalize(item[2]) != normalize(row["zh_text"]): errors.append("subtitle_timing_or_text_mismatch:" + row["id"])
        chapter_path = resolve(root, config["chapters"], "chapters"); chapter_rows = read_json(chapter_path).get("chapters", [])
        planned_chapters = plan.get("chapters", [])
        starts = {row["id"]: row["start"] for row in timing_rows if isinstance(row, dict) and "id" in row}
        if [x.get("id") for x in chapter_rows] != [x.get("id") for x in planned_chapters]: errors.append("chapter_id_order_mismatch")
        for expected, actual in zip(planned_chapters, chapter_rows):
            if actual.get("start") != starts.get(expected.get("start_unit_id")) or actual.get("title") != expected.get("title"):
                errors.append("chapter_actual_start_mismatch:" + str(expected.get("id")))
        dg = config.get("delivery_gate")
        if not isinstance(dg, dict): errors.append("delivery_gate_missing")
        else:
            registry = read_json(resolve(root, dg.get("registry_path", ""), "delivery_gate.registry_path"))["episodes"]
            registry_numbers = [entry["number"] for entry in registry]
            if len(registry_numbers) != len(set(registry_numbers)): errors.append("registry_duplicate_number")
            candidate = dg.get("candidate")
            if not isinstance(candidate, dict) or candidate.get("number") != config["episode_number"]:
                errors.append("delivery_candidate_missing_or_number_mismatch")
            else:
                candidate_delivery = resolve(root, candidate.get("delivery", ""), "delivery candidate delivery")
                if any(entry["number"] == candidate["number"] and entry.get("id") != candidate.get("id") for entry in registry): errors.append("candidate_replaces_other_episode")
                if candidate_delivery != delivery: errors.append("delivery_candidate_path_mismatch")
                intro = resolve(root, candidate.get("introduction", ""), "delivery candidate introduction")
                entries = [entry for entry in registry if entry.get("number") != candidate.get("number")] + [candidate]
                errors.extend("editorial:" + item for item in check_delivery.validate(root, entries, candidate))
                delivery_bilingual = candidate_delivery / "bilingual.json"
                delivery_srt = candidate_delivery / "chinese.srt"
                delivery_notes = candidate_delivery / "show_notes.json"
                if not delivery_srt.is_file() or delivery_srt.read_bytes() != subtitle_path.read_bytes(): errors.append("delivery_subtitle_mismatch")
                try: delivery_bilingual_rows = units(read_json(delivery_bilingual))
                except GateError: delivery_bilingual_rows = []; errors.append("delivery_bilingual_invalid")
                if ids(delivery_bilingual_rows) != plan_ids or any(normalize(left.get("zh_text", "")) != normalize(right.get("zh_text", "")) or left.get("start") != right.get("start") for left, right in zip(delivery_bilingual_rows, bilingual_rows)):
                    errors.append("delivery_bilingual_mismatch")
                try: delivery_notes_rows = read_json(delivery_notes)
                except GateError: delivery_notes_rows = []; errors.append("delivery_show_notes_invalid")
                if not isinstance(delivery_notes_rows, list) or [row.get("id") for row in delivery_notes_rows if isinstance(row, dict)] != [row.get("id") for row in chapter_rows] or any(left.get("unit_id") != right.get("unit_id") or left.get("start") != right.get("start") or left.get("title") != right.get("title") for left, right in zip(delivery_notes_rows, chapter_rows)):
                    errors.append("delivery_show_notes_mismatch")
                editorial_report = resolve(root, candidate.get("editorial_review", ""), "delivery candidate editorial review")
                final_inputs = {"plan_file_sha256": raw_hash, "final_wav_sha256": sha(wav), "final_mp3_sha256": sha(mp3), "issues_sha256": sha(paths["issues"]), "content_qa_sha256": sha(paths["content_qa"]), "timing_sha256": sha(paths["timing"]), "bilingual_sha256": sha(bilingual_path), "unit_manifest_sha256": sha(paths["unit_manifest"]), "subtitles_sha256": sha(subtitle_path), "chapters_sha256": sha(chapter_path), "introduction_sha256": sha(intro), "editorial_review_sha256": sha(editorial_report)}
                final_inputs.update(pre_review_sha256=sha(paths["pre_review"]), bilingual_md_sha256=sha(delivery / "bilingual.md"), show_notes_md_sha256=sha(delivery / "show_notes.md"))
                final_review = read_json(paths["final_review"])
                if not legacy_audit:
                    sound_path = resolve(root, config.get('sound_review'), 'sound_review')
                    sound = read_json(sound_path)
                    final_inputs['sound_review_sha256'] = sha(sound_path)
                    flagged = [r['id'] for r in qa_rows if r.get('asr_needs_review')]
                    errors.extend(review_evidence.validate_sound(root, sound, sha(wav), plan_ids, flagged))
                    gaps = [r['id'] for r in sound.get('samples', []) if r.get('status') != 'passed']
                    if gaps and (sorted(final_review.get('sound_gap_disposition', {}).get('sample_ids', [])) != sorted(gaps) or not final_review.get('sound_gap_disposition', {}).get('reason')):
                        errors.append('sound_review_gaps_not_disposed')
                    errors.extend(review_evidence.validate_review(root, final_review, final_inputs, 'final_review'))
                    candidate_names = candidate.get('hosts', [])
                    if not candidate_names or any(not h.get('name_zh') or not h.get('name_original') for h in candidate_names):
                        errors.append('editorial:host_metadata_required')
                    editorial_doc = read_json(editorial_report)
                    errors.extend(review_evidence.validate_review(root, editorial_doc,
                        {'introduction_sha256': sha(intro), 'bilingual_sha256': sha(delivery_bilingual), 'chapters_sha256': sha(delivery_notes)}, 'editorial_review'))
                if final_review.get("model_requested") != "gpt-6-astra" or final_review.get("reasoning_effort") != "low": errors.append("final_review_model_request_invalid")
                if final_review.get("decision") not in ("ACCEPT", "ACCEPT_WITH_NOTES") or not isinstance(final_review.get("scope"), list) or not final_review["scope"]: errors.append("final_review_not_accepted")
                if any(final_review.get("input_hashes", {}).get(k) != v for k, v in final_inputs.items()): errors.append("final_review_stale_inputs")
    except (GateError, KeyError, TypeError, OverflowError, OSError, AttributeError, ValueError) as exc:
        errors.append("invalid_config:" + str(exc))
    return sorted(set(errors))


def main(argv=None):
    parser = argparse.ArgumentParser(description="Verify local production evidence; never claims automated listening or backend model verification.")
    parser.add_argument("--config", required=True, type=Path, help="schema-v1 production gate JSON")
    parser.add_argument("--report", required=True, type=Path, help="atomic JSON report destination")
    parser.add_argument('--legacy-audit', action='store_true', help='Historical diagnostics only; never authorizes new delivery')
    args = parser.parse_args(argv)
    try:
        config = read_json(args.config)
        errors = validate_config(config, legacy_audit=args.legacy_audit)
    except GateError as exc:
        errors = ["invalid_config:" + str(exc)]
    result = {"status": "passed" if not errors else "blocked", "errors": errors,
              "delivery_authorized": not errors and not args.legacy_audit,
              "mode": "legacy_audit" if args.legacy_audit else "strict_v04",
              "scope": "local structural, hash, decode and declared-review evidence; not automatic listening or backend model verification"}
    atomic_json(args.report, result)
    print(json.dumps({"status": result["status"], "errors": len(errors), "report": str(args.report)}, ensure_ascii=False))
    return int(bool(errors))


if __name__ == "__main__":
    raise SystemExit(main())
