"""Build final-format text sidecars before review, into a new directory only."""
import argparse
import json
import math
from pathlib import Path

from check_delivery import title


def read(path):
    return json.loads(Path(path).read_text(encoding='utf-8-sig'))


def clock(seconds, srt=False):
    total = round(seconds * (1000 if srt else 1))
    millis = total % 1000 if srt else 0
    total = total // 1000 if srt else total
    h, rem = divmod(total, 3600)
    m, s = divmod(rem, 60)
    return f'{h:02}:{m:02}:{s:02},{millis:03}' if srt else (f'{h:02}:' if h else '') + f'{m:02}:{s:02}'


def build(metadata, rows, chapters, prose, contact):
    if not metadata.get('hosts') or any(not h.get('name_zh') or not h.get('name_original') for h in metadata['hosts']):
        raise ValueError('metadata needs verified Chinese/original host names')
    if not prose.get('summary') or not prose.get('host_roles'):
        raise ValueError('Terra must write summary and host_roles from this episode first')
    normalized = []
    seen = set()
    end = 0
    for row in rows:
        row = dict(row)
        text = row.get('zh_text', row.get('text'))
        if not text or ('text' in row and 'zh_text' in row and row['text'] != row['zh_text']):
            raise ValueError('missing or conflicting Chinese text')
        if row['id'] in seen or not all(math.isfinite(row[k]) for k in ('start', 'end')) or row['start'] < end or row['end'] <= row['start']:
            raise ValueError('invalid IDs or timing')
        if not row.get('en_text', row.get('source_text')) or not row.get('speaker'):
            raise ValueError('bilingual row requires source_text/en_text and speaker')
        seen.add(row['id']); end = row['end']
        row.update(text=text, zh_text=text)
        normalized.append(row)
    if not normalized or not chapters:
        raise ValueError('empty content or chapters')
    by_id = {r['id']: r for r in normalized}
    notes = []
    for i, chapter in enumerate(chapters, 1):
        item = dict(chapter, id=f'c{i:03}')
        item['start'] = by_id[item['unit_id']]['start']
        if not item.get('title') or not item.get('summary') or (notes and item['start'] <= notes[-1]['start']):
            raise ValueError('chapter title, summary or order invalid')
        notes.append(item)
    chapters_md = '\n'.join(f"{clock(c['start'])} {c['title']}" for c in notes) + '\n'
    host_names = '、'.join(f"{h['name_zh']}（{h['name_original']}）" for h in metadata['hosts'])
    date = f"原内容更新时间：{metadata['published']}\n\n" if metadata.get('published') else ''
    intro = (f"# {title(metadata)}\n\n📝 本期播客简介\n\n本期我们克隆了：{metadata['podcast']} {metadata['original_title']}（EP.{metadata['original_episode']}）\n\n"
             + date + prose['summary'].strip() + '\n\n🎙️ 本期主持人 / 嘉宾\n\n' + host_names + '。' + prose['host_roles'].strip()
             + '\n\n⏱️ 章节导航\n\n' + chapters_md
             + '\n🌐 播客信息补充\n\n本播客采用原有人声声线进行中文音频制作，部分地方可能仍有不自然的表达。\n使用 AI 进行翻译，可能存在不准确或不通顺之处。\n'
             + (f'如果有后续想听中文版的其他外文播客，也欢迎联系微信：{contact}\n' if contact else ''))
    bilingual_md = '\n\n'.join(f"## {r['id']}｜{clock(r['start'])}｜{r['speaker']}\n\nEN：{r.get('en_text', r.get('source_text'))}\n\nZH：{r['zh_text']}" for r in normalized) + '\n'
    srt = '\n\n'.join(f"{i}\n{clock(r['start'], True)} --> {clock(r['end'], True)}\n{r['zh_text']}" for i,r in enumerate(normalized,1)) + '\n'
    return {'bilingual.json':normalized, 'show_notes.json':notes, 'bilingual.md':bilingual_md, 'chinese.srt':srt,
            '章节时间轴.md':chapters_md, '节目简介.md':intro,
            'show_notes.md':'\n\n'.join(f"## {clock(c['start'])} {c['title']}\n\n{c['summary']}" for c in notes)+'\n'}


def main():
    p = argparse.ArgumentParser(description=__doc__)
    for key in ('metadata','bilingual','chapters','prose','contact-config','output-dir'):
        p.add_argument('--'+key, required=True, type=Path)
    a = p.parse_args()
    if a.output_dir.exists():
        p.error('output directory must be new; reviewed files are immutable')
    files = build(read(a.metadata), read(a.bilingual), read(a.chapters), read(a.prose), read(a.contact_config).get('contact_wechat'))
    a.output_dir.mkdir(parents=True)
    for name, value in files.items():
        (a.output_dir/name).write_text((json.dumps(value,ensure_ascii=False,indent=2)+'\n') if not isinstance(value,str) else value,encoding='utf-8')
    print(json.dumps({'status':'prepared_not_reviewed','files':list(files)},ensure_ascii=False))


if __name__ == '__main__':
    main()
