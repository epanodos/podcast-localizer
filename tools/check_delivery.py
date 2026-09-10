"""Offline editorial delivery gate. Does not certify audio or semantic truth."""
import argparse
import hashlib
import json
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]

def read(p):
    return json.loads(p.read_text(encoding='utf-8-sig'))

def sha(p):
    return hashlib.sha256(p.read_bytes()).hexdigest()

def title(e):
    return f"{e['number']}｜{e['chinese_title']}｜{e['podcast']} EP.{e['original_episode']}"

def registry_errors(entries):
    errors = []
    for key in ['number', 'id']:
        values = [e[key] for e in entries]
        if len(values) != len(set(values)):
            errors.append('duplicate_' + key)
    if any(not re.fullmatch(r'\d{3}', e['number']) for e in entries):
        errors.append('invalid_number')
    sources = [(e['podcast'], e['original_episode']) for e in entries]
    if len(sources) != len(set(sources)):
        errors.append('duplicate_source_episode')
    return errors

def validate(root, entries, e, *, require_review=True):
    errors = registry_errors(entries)
    intro = root / e['introduction']
    delivery = root / e['delivery']
    try:
        text = intro.read_text(encoding='utf-8-sig')
        units = read(delivery / 'bilingual.json')
        chapters = read(delivery / 'show_notes.json')
        contact = read(root / 'config/localizer-output.local.json')['contact_wechat']
    except (OSError, KeyError, ValueError) as ex:
        return errors + ['missing_or_invalid_input: ' + str(ex)]
    if not text.splitlines() or text.splitlines()[0].strip() != '# ' + title(e):
        errors.append('title_mismatch')
    if e['original_title'] not in text or e['podcast'] not in text:
        errors.append('original_identity_missing')
    if e.get('published') and (e['published'] not in text or not (root/e['date_evidence']).is_file()):
        errors.append('date_missing_or_unreferenced')
    if re.search(r'https?://|www\.|\[[^\]]+\]\([^)]*\)', text):
        errors.append('web_link')
    contacts = re.findall(r'微信[：:]\s*(\S+)', text)
    if contacts != ([contact] if contact else []):
        errors.append('contact_mismatch')
    if re.search(r'\[(?:待填|原播客|实际中文)|TODO|待补充|\{\{', text):
        errors.append('placeholder')
    sections = re.split(r'(?m)^\s*(?:#{1,3}\s*)?(?=[📝🎙⏱🌐])', text)
    summary = next((s for s in sections if s.startswith('📝')), '')
    hosts = next((s for s in sections if s.startswith('🎙')), '')
    for host in e.get('hosts', []):
        for key in ('name_zh', 'name_original'):
            if not host.get(key) or host[key] not in hosts:
                errors.append('host_identity_missing:' + str(host.get(key, key)))
    if len(re.findall(r'[\u4e00-\u9fff]', summary)) < 300:
        errors.append('summary_too_thin')
    if len(re.findall(r'[\u4e00-\u9fff]', hosts)) < 60:
        errors.append('hosts_too_thin')
    by_id = {u['id']:u for u in units}
    if len(by_id) != len(units):
        errors.append('duplicate_unit_id')
    displayed = re.findall(r'(?m)^\s*(?:-\s*)?((?:\d{2}:)?\d{2}:\d{2})\s+(.+?)\s*$', text)
    if len(displayed) != len(chapters):
        errors.append('chapter_count')
    prev = -1
    for i, c in enumerate(chapters):
        u = by_id.get(c['unit_id'])
        if u is None or abs(u['start']-c['start']) > .05 or c['start'] <= prev:
            errors.append(f'chapter_binding:{i}')
        prev = c['start']
        if i < len(displayed):
            clock, label = displayed[i]
            seconds = 0
            for part in clock.split(':'):
                seconds = seconds*60 + int(part)
            if abs(seconds-c['start']) > 1 or label != c['title']:
                errors.append(f'chapter_display:{i}')
    for name in ['final.mp3','final.wav','bilingual.md','chinese.srt','show_notes.md']:
        if not (delivery/name).is_file():
            errors.append('missing_delivery:' + name)
    if not require_review:
        return errors
    review_path = root/e['editorial_review']
    if not review_path.is_file():
        errors.append('editorial_review_missing')
    else:
        review = read(review_path)
        required = ['content_faithful','sufficient_detail','host_roles','chapter_meaning']
        if any(review.get('checks',{}).get(k) is not True for k in required):
            errors.append('editorial_review_not_passed')
        for p in [intro, delivery/'bilingual.json', delivery/'show_notes.json']:
            if review.get('hashes',{}).get(p.relative_to(root).as_posix()) != sha(p):
                errors.append('editorial_review_stale:' + p.name)
        if not review.get('notes') or not review.get('reviewer'):
            errors.append('editorial_review_incomplete')
    return errors

def main():
    p=argparse.ArgumentParser()
    p.add_argument('--project-root', type=Path, default=ROOT)
    p.add_argument('--episode')
    p.add_argument('--candidate', type=Path, help='Unregistered metadata JSON, read-only precheck/title generation')
    p.add_argument('--precheck', action='store_true', help='Skip independent review only; does not authorize delivery')
    p.add_argument('--title-only', action='store_true')
    p.add_argument('--report', type=Path)
    a=p.parse_args()
    root = a.project_root.resolve()
    entries=read(root/'config/episode-registry.json')['episodes']
    if a.candidate:
        candidate = read(a.candidate)
        if any(e['number']==candidate['number'] and e['id']!=candidate['id'] for e in entries):
            p.error('candidate number belongs to a different episode')
        entries = [e for e in entries if e['number'] != candidate['number']] + [candidate]
        matches = [candidate]
    else:
        matches=[e for e in entries if e['number']==a.episode or e['id']==a.episode]
    if len(matches)!=1 or registry_errors(entries):
        print(json.dumps({'status':'blocked','errors':registry_errors(entries) or ['episode_not_unique']},ensure_ascii=False))
        return 1
    e=matches[0]
    if a.title_only:
        print(title(e)); return 0
    errors=validate(root,entries,e,require_review=not a.precheck)
    result={'episode':e['number'],'status':'blocked' if errors else 'passed','errors':errors,
            'mode':'precheck' if a.precheck else 'editorial_check', 'delivery_authorized':False,
            'scope':'简介、章节及编辑审核有效性；不等于音频质量验收'}
    if a.report:
        a.report.parent.mkdir(parents=True,exist_ok=True)
        a.report.write_text(json.dumps(result,ensure_ascii=False,indent=2)+'\n',encoding='utf-8')
    print(json.dumps(result,ensure_ascii=False,indent=2))
    return int(bool(errors))

if __name__=='__main__':
    sys.exit(main())
