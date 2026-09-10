"""Validate recorded review evidence. Hash binding is not reviewer authentication."""
import hashlib
import json
import math
import argparse
from pathlib import Path


def sha(path):
    with Path(path).open('rb') as stream:
        return hashlib.file_digest(stream, 'sha256').hexdigest()


def bound_document(root, ref):
    if not isinstance(ref, dict) or not ref.get('path') or not ref.get('sha256'):
        raise ValueError('evidence reference requires path and sha256')
    path = (root / ref['path']).resolve()
    if not path.is_relative_to(root.resolve()) or not path.is_file():
        raise ValueError('evidence path missing or outside project')
    if sha(path) != ref['sha256']:
        raise ValueError('source review changed')
    return json.loads(path.read_text(encoding='utf-8-sig'))


def validate_review(root, review, expected, label):
    errors = []
    try:
        source = bound_document(root, review.get('source_record'))
        # Exported indexes may copy these values, but must never invent/update them.
        for key in ('decision', 'scope', 'input_hashes', 'model_requested', 'reasoning_effort'):
            if review.get(key) != source.get(key):
                errors.append(label + ':source_mismatch:' + key)
        if review.get('sound_gap_disposition') != source.get('sound_gap_disposition'):
            errors.append(label + ':source_mismatch:sound_gap_disposition')
        for key in ('checks', 'hashes', 'notes'):
            if review.get(key) != source.get(key):
                errors.append(label + ':source_mismatch:' + key)
        if not source.get('reviewer') or not source.get('created_at') or not source.get('findings'):
            errors.append(label + ':source_incomplete')
        invocation = bound_document(root, source.get('invocation'))
        if not invocation.get('actor_id') or not invocation.get('request') or not invocation.get('recorded_at'):
            errors.append(label + ':invocation_incomplete')
        request = invocation.get('request', {})
        if request.get('model') != source.get('model_requested') or request.get('reasoning_effort') != source.get('reasoning_effort'):
            errors.append(label + ':invocation_request_mismatch')
        # Unknown returned model remains unknown; a prompt is not a routing receipt.
        if 'returned_model' not in invocation or 'returned_effort' not in invocation:
            errors.append(label + ':invocation_identity_fields_missing')
        if any(source.get('input_hashes', {}).get(k) != v for k, v in expected.items()):
            errors.append(label + ':source_stale_inputs')
    except (OSError, ValueError, TypeError, KeyError) as exc:
        errors.append(label + ':invalid_source:' + str(exc))
    return errors


def export_index(root, source_path, output):
    """Copy a reviewer-authored record verbatim; never calculate replacement input hashes."""
    root = root.resolve()
    source_path = source_path.resolve()
    output = output.resolve()
    if not source_path.is_relative_to(root) or not output.is_relative_to(root):
        raise ValueError('review paths must stay inside project')
    if output.exists():
        raise ValueError('review index already exists; use a new reviewed version')
    source = json.loads(source_path.read_text(encoding='utf-8-sig'))
    if source.get('source_record'):
        raise ValueError('source must be the original reviewer record, not another index')
    result = dict(source,source_record={'path':source_path.relative_to(root).as_posix(),'sha256':sha(source_path)})
    errors = validate_review(root,result,source.get('input_hashes',{}),'export')
    if errors:
        raise ValueError(';'.join(errors))
    output.parent.mkdir(parents=True,exist_ok=True)
    with output.open('x',encoding='utf-8') as stream:
        stream.write(json.dumps(result,ensure_ascii=False,indent=2)+'\n')
    return result


def validate_content(root, rows, plan_hash):
    errors = []
    cache = {}
    for row in rows:
        try:
            ref = row.get('semantic_review')
            key = json.dumps(ref, sort_keys=True)
            if key not in cache:
                cache[key] = bound_document(root, ref)
            source = cache[key]
            if source.get('method') != 'source_text_and_audio_evidence_review' or not source.get('reviewer'):
                raise ValueError('semantic review missing; ASR scores are not semantic verdicts')
            if source.get('plan_file_sha256') != plan_hash:
                raise ValueError('semantic plan stale')
            matches = [x for x in source.get('units', []) if x.get('id') == row.get('id')]
            if len(matches) != 1:
                raise ValueError('semantic unit missing or duplicated')
            item = matches[0]
            if item.get('unit_wav_sha256') != row.get('unit_wav_sha256') or item.get('checks') != row.get('checks'):
                raise ValueError('semantic verdict or audio mismatch')
            if not item.get('notes'):
                raise ValueError('semantic reasoning missing')
        except (OSError, ValueError, TypeError, KeyError) as exc:
            errors.append('qa_semantic_evidence:' + str(row.get('id')) + ':' + str(exc))
    return errors


def validate_sound(root, report, wav_hash, unit_ids, flagged_ids):
    errors = []
    if report.get('final_wav_sha256') != wav_hash:
        errors.append('sound_review_stale_audio')
    required = report.get('required_samples', [])
    samples = report.get('samples', [])
    required_ids = [x.get('id') for x in required]
    if not required or len(set(required_ids)) != len(required_ids) or [x.get('id') for x in samples] != required_ids:
        errors.append('sound_review_sample_coverage')
    known = set(unit_ids)
    covered = {u for x in required for u in x.get('unit_ids', [])}
    if not set(flagged_ids).issubset(covered) or not covered.issubset(known):
        errors.append('sound_review_anomaly_coverage')
    if not report.get('selection_rationale') or not report.get('speaker_coverage') or not report.get('categories'):
        errors.append('sound_review_selection_missing')
    if not {'speaker_representative','turn_boundary','long_sentence','proper_noun'}.issubset(set(report.get('categories', []))):
        errors.append('sound_review_required_categories_missing')
    for item in required:
        if not item.get('unit_ids') or not all(isinstance(item.get(k), (float,int)) and math.isfinite(item[k]) for k in ('start','end')) or item['start'] < 0 or item['end'] <= item['start']:
            errors.append('sound_review_invalid_range:' + str(item.get('id')))
    for row in samples:
        status = row.get('status')
        if status not in ('passed', 'issue', 'not_checked') or not row.get('notes'):
            errors.append('sound_review_sample_invalid:' + str(row.get('id')))
        if status == 'not_checked':
            if not row.get('capability_gap'):
                errors.append('sound_review_gap_missing:' + str(row.get('id')))
        else:
            try:
                evidence = bound_document(root, row.get('evidence'))
                if evidence.get('method') not in ('audio_understanding', 'human_listening') or evidence.get('final_wav_sha256') != wav_hash:
                    raise ValueError('no actual audio-understanding/listening evidence')
                if evidence.get('sample_id') != row.get('id') or evidence.get('status') != status or not evidence.get('findings'):
                    raise ValueError('sample verdict not supported')
                selection = next((x for x in required if x.get('id') == row.get('id')), {})
                if any(evidence.get(k) != selection.get(k) for k in ('start','end','unit_ids')):
                    raise ValueError('listening range differs from required sample')
            except (OSError, ValueError, TypeError) as exc:
                errors.append('sound_review_evidence:' + str(row.get('id')) + ':' + str(exc))
    return errors


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description='Export an immutable index of an existing reviewer record; no automatic approval')
    parser.add_argument('--root',required=True,type=Path)
    parser.add_argument('--source',required=True,type=Path)
    parser.add_argument('--output',required=True,type=Path)
    args = parser.parse_args()
    export_index(args.root,args.source,args.output)
