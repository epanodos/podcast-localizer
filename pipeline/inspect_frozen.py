"""Verify frozen delivery assets without loading models or writing files."""
import argparse
import hashlib
import json
import math
from pathlib import Path
import sys
import wave


def read_json(path):
    return json.loads(path.read_text(encoding='utf-8'))


def sha256(path):
    digest = hashlib.sha256()
    with path.open('rb') as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b''):
            digest.update(block)
    return digest.hexdigest()


def within(root, value):
    if not isinstance(value, str) or not value:
        raise ValueError('Missing asset path')
    candidate = (root / value.replace('\\', '/')).resolve()
    if not candidate.is_relative_to(root.resolve()):
        raise ValueError(f'Asset escapes configured root: {value}')
    return candidate


def verify_hash(root, name, expected):
    path = within(root, name)
    if sha256(path) != expected:
        raise ValueError(f'SHA256 mismatch: {name}')
    return path


def wav_seconds(path):
    with wave.open(str(path), 'rb') as stream:
        if stream.getcomptype() != 'NONE' or stream.getnframes() <= 0:
            raise ValueError(f'Empty or compressed WAV: {path.name}')
        frames = stream.getnframes()
        frame_size = stream.getnchannels() * stream.getsampwidth()
        actual = 0
        while block := stream.readframes(65536):
            actual += len(block)
        if actual != frames * frame_size:
            raise ValueError(f'Truncated WAV: {path.name}')
        return frames / stream.getframerate()


def inspect(root, config_path):
    root = Path(root).resolve()
    config = read_json(within(root, str(config_path)))
    if config.get('schema_version') != 1:
        raise ValueError('Unsupported config schema')
    episode = within(root, config['episode_root'])
    plan_path = within(episode, config['plan'])
    plan = read_json(plan_path)
    units = plan['units']
    ids = [u['id'] for u in units]
    if not ids or len(ids) != len(set(ids)):
        raise ValueError('Empty plan or duplicate IDs')
    for unit in units:
        if not isinstance(unit.get('text'), str) or not unit['text'].strip():
            raise ValueError(f'Empty text: {unit["id"]}')
        start, end = unit['source_start'], unit['source_end']
        if not all(isinstance(x, (int, float)) and math.isfinite(x) for x in (start, end)) or not 0 <= start < end:
            raise ValueError(f'Invalid source interval: {unit["id"]}')
        if not unit.get('source_segment_ids') and not unit.get('source_turn_ids'):
            raise ValueError(f'Missing source mapping: {unit["id"]}')
    final = read_json(within(episode, config['final_manifest']))
    inputs = final['inputs']
    if not any(within(episode, name) == plan_path for name in inputs):
        raise ValueError('Final manifest does not bind configured plan')
    for group in ('inputs', 'outputs'):
        if not final[group]:
            raise ValueError(f'Empty manifest {group}')
        for name, digest in final[group].items():
            verify_hash(episode, name, digest)
    timed = final['units']
    if [u['id'] for u in timed] != ids:
        raise ValueError('Final unit order differs from plan')
    render = within(episode, config['render_dir'])
    saved = read_json(render / 'manifest.json')
    for reference in saved['references'].values():
        verify_hash(episode, reference['path'], reference['sha256'])
    verify_hash(episode, saved['master'], saved['master_sha256'])
    base_timing = read_json(render / 'timing.json')
    if [u['id'] for u in base_timing] != ids:
        raise ValueError('Speech timing order differs from plan')
    offset = final['speech_offset_seconds']
    if not isinstance(offset, (int, float)) or not math.isfinite(offset) or offset < 0:
        raise ValueError('Invalid offset')
    latest = {}
    with (render / 'manifest.journal.jsonl').open(encoding='utf-8') as stream:
        for line in stream:
            if line.strip():
                record = json.loads(line)
                latest[record['id']] = record
    total = 0.0
    previous_end = 0.0
    for unit, delivered, speech in zip(units, timed, base_timing):
        for key in ('text', 'speaker', 'en_text', 'source_start', 'source_end', 'source_segment_ids'):
            if unit.get(key) != delivered.get(key):
                raise ValueError(f'Delivered content mismatch: {unit["id"]}/{key}')
        for key in ('start', 'end'):
            value = delivered[key]
            if not math.isfinite(value) or abs(value - speech[key] - offset) > 1e-5:
                raise ValueError(f'Timeline offset mismatch: {unit["id"]}')
        if delivered['start'] < previous_end - 1e-5 or delivered['end'] <= delivered['start']:
            raise ValueError(f'Invalid timeline: {unit["id"]}')
        previous_end = delivered['end']
        record = latest.get(unit['id'], {})
        if record.get('event') != 'complete' or not record.get('cache_key'):
            raise ValueError(f'No complete cache record: {unit["id"]}')
        path = verify_hash(episode, record['path'], record['sha256'])
        duration = wav_seconds(path)
        if abs(duration - record['duration']) > 1e-5:
            raise ValueError(f'Cache duration mismatch: {unit["id"]}')
        if not unit.get('reuse'):
            key_path = within(render / 'units', unit['id'] + '.key.json')
            if read_json(key_path).get('cache_key') != record['cache_key']:
                raise ValueError(f'Saved cache key mismatch: {unit["id"]}')
        total += duration
    wav_outputs = [within(episode, name) for name in final['outputs'] if name.lower().endswith('.wav')]
    if not wav_outputs:
        raise ValueError('No final WAV')
    durations = [wav_seconds(path) for path in wav_outputs]
    if any(previous_end > duration + 1e-5 for duration in durations):
        raise ValueError('Timeline exceeds final WAV')
    return {'status': 'passed', 'scope': 'frozen_asset_integrity_only',
            'episode_id': config['episode_id'], 'units': len(units),
            'reused_units': sum(bool(u.get('reuse')) for u in units),
            'unit_audio_seconds': total, 'final_wav_seconds': durations,
            'plan_file_sha256': sha256(plan_path), 'writes': 0, 'model_calls': 0,
            'not_checked': ['current_runtime_cache_compatibility', 'semantic_fidelity',
                            'human_listening', 'new_episode_end_to_end', 'mp3_decode']}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--project-root', required=True)
    parser.add_argument('--config', required=True)
    args = parser.parse_args()
    try:
        result = inspect(args.project_root, args.config)
    except (OSError, ValueError, KeyError, TypeError, wave.Error, EOFError) as exc:
        print(json.dumps({'status': 'failed', 'error': str(exc)}, ensure_ascii=False))
        return 2
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


if __name__ == '__main__':
    sys.exit(main())
