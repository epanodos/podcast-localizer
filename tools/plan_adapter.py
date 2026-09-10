"""Create a review view of a render plan without changing its source fields.

No evidence or approval is generated. Run before freezing review inputs.
"""
import argparse
import copy
import hashlib
import json
from pathlib import Path


def review_view(plan):
    result = copy.deepcopy(plan)
    units = result.get('units')
    if not isinstance(units, list) or not units:
        raise ValueError('nonempty units required')
    seen = set()
    for unit in units:
        uid = unit.get('id')
        if not isinstance(uid, str) or not uid or uid in seen:
            raise ValueError('invalid or duplicate unit id')
        seen.add(uid)
        text = unit.get('text')
        if not isinstance(text, str) or not text.strip():
            raise ValueError(f'{uid}: render text required')
        segments = unit.get('source_segment_ids')
        if not isinstance(segments, list) or not segments:
            raise ValueError(f'{uid}: source_segment_ids required')
        if any(type(s) not in (str, int) or not str(s).strip() for s in segments):
            raise ValueError(f'{uid}: invalid source id')
        sources = list(map(str, segments))
        if len(set(sources)) != len(sources):
            raise ValueError(f'{uid}: duplicate normalized source id')
        if 'zh_text' in unit and unit['zh_text'] != text:
            raise ValueError(f'{uid}: conflicting Chinese text')
        if 'source_ids' in unit and unit['source_ids'] != sources:
            raise ValueError(f'{uid}: conflicting source_ids')
        if 'source_id' in unit and [unit['source_id']] != sources:
            raise ValueError(f'{uid}: conflicting source_id')
        unit['zh_text'] = text
        unit['source_ids'] = sources
    if 'reading_units' in result:
        grouped = {uid: [] for uid in seen}
        reading_ids = set()
        order = {u['id']: i for i, u in enumerate(units)}
        previous = -1
        for reading in result['reading_units']:
            rid, parent, text = reading.get('id'), reading.get('parent_id'), reading.get('text')
            if not isinstance(rid, str) or not rid or rid in reading_ids or parent not in grouped:
                raise ValueError('invalid reading id or parent')
            if not isinstance(text, str) or not text.strip() or order[parent] < previous:
                raise ValueError('invalid reading text or order')
            reading_ids.add(rid)
            previous = order[parent]
            grouped[parent].append(text)
        if any(''.join(grouped[u['id']]) != u['text'] for u in units):
            raise ValueError('readings do not exactly reconstruct parent text')
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--input', required=True, type=Path)
    parser.add_argument('--output', required=True, type=Path)
    args = parser.parse_args()
    source = args.input.read_bytes()
    plan = json.loads(source.decode('utf-8-sig'))
    result = review_view(plan)
    encoded = (json.dumps(result, ensure_ascii=False, indent=2) + '\n').encode('utf-8')
    args.output.parent.mkdir(parents=True, exist_ok=True)
    with args.output.open('xb') as target:
        target.write(encoded)
    print(json.dumps({'input_sha256': hashlib.sha256(source).hexdigest(),
                      'output_sha256': hashlib.sha256(encoded).hexdigest(),
                      'units': len(result['units']), 'review_status': 'not_checked'}))


if __name__ == '__main__':
    main()
