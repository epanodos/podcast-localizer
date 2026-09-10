import importlib.util
import json
from pathlib import Path
import tempfile
import unittest
import wave

MODULE = Path(__file__).resolve().parents[1] / 'pipeline' / 'inspect_frozen.py'
spec = importlib.util.spec_from_file_location('frozen_inspector', MODULE)
inspector = importlib.util.module_from_spec(spec)
spec.loader.exec_module(inspector)


class FrozenTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.ep = self.root / 'episodes' / 'independent'
        self.ep.mkdir(parents=True)
        self.unit = {'id': 'new001', 'text': '今天很晴朗。', 'en_text': 'It is sunny today.',
                     'speaker': 'A', 'source_start': 0, 'source_end': 1,
                     'source_segment_ids': [1]}
        self.plan = {'schema_version': 1, 'units': [self.unit]}
        self.write('plan.json', self.plan)
        self.wav('render/units/new001.wav')
        self.wav('render/master.wav')
        self.wav('final.wav')
        self.wav('ref.wav')
        self.write('render/units/new001.key.json', {'cache_key': 'fixture-key'})
        self.record = {'id': 'new001', 'event': 'complete', 'cache_key': 'fixture-key',
                       'path': 'render/units/new001.wav', 'sha256': inspector.sha256(self.ep / 'render/units/new001.wav'),
                       'duration': 1}
        self.journal()
        self.write('render/manifest.json', {'references': {'A': {'path': 'ref.wav', 'sha256': inspector.sha256(self.ep / 'ref.wav')}},
                   'master': 'render/master.wav', 'master_sha256': inspector.sha256(self.ep / 'render/master.wav')})
        self.timing = [{**self.unit, 'start': 0, 'end': 1}]
        self.write('render/timing.json', self.timing)
        self.final = {'inputs': {'plan.json': inspector.sha256(self.ep / 'plan.json'),
                                'render/timing.json': inspector.sha256(self.ep / 'render/timing.json')},
                      'outputs': {'final.wav': inspector.sha256(self.ep / 'final.wav')},
                      'speech_offset_seconds': 0, 'units': self.timing}
        self.write('final_manifest.json', self.final)
        (self.root / 'config.json').write_text(json.dumps({'schema_version': 1, 'episode_id': 'independent',
            'episode_root': 'episodes/independent', 'plan': 'plan.json', 'render_dir': 'render',
            'final_manifest': 'final_manifest.json'}), encoding='utf-8')

    def write(self, name, obj):
        path = self.ep / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(obj, ensure_ascii=False), encoding='utf-8')

    def wav(self, name):
        path = self.ep / name
        path.parent.mkdir(parents=True, exist_ok=True)
        with wave.open(str(path), 'wb') as stream:
            stream.setnchannels(1)
            stream.setsampwidth(2)
            stream.setframerate(8000)
            stream.writeframes(b'\x00\x01' * 8000)

    def journal(self):
        self.write('render/manifest.journal.jsonl', self.record)

    def run_check(self):
        return inspector.inspect(self.root, 'config.json')

    def test_independent_zero_reuse_no_music_readonly(self):
        before = {str(p): (inspector.sha256(p), p.stat().st_mtime_ns) for p in self.root.rglob('*') if p.is_file()}
        result = self.run_check()
        self.assertEqual(result['units'], 1)
        self.assertEqual(result['reused_units'], 0)
        self.assertEqual(before, {str(p): (inspector.sha256(p), p.stat().st_mtime_ns) for p in self.root.rglob('*') if p.is_file()})

    def test_duplicate_ids(self):
        self.plan['units'].append(self.unit)
        self.write('plan.json', self.plan)
        with self.assertRaisesRegex(ValueError, 'duplicate'):
            self.run_check()

    def test_empty_translation(self):
        self.unit['text'] = ''
        self.write('plan.json', self.plan)
        with self.assertRaisesRegex(ValueError, 'Empty text'):
            self.run_check()

    def test_missing_source_mapping(self):
        self.unit['source_segment_ids'] = []
        self.write('plan.json', self.plan)
        with self.assertRaisesRegex(ValueError, 'Missing source'):
            self.run_check()

    def test_changed_reference(self):
        (self.ep / 'ref.wav').write_bytes(b'changed')
        with self.assertRaisesRegex(ValueError, 'SHA256'):
            self.run_check()

    def test_incomplete_record(self):
        self.record['event'] = 'started'
        self.journal()
        with self.assertRaisesRegex(ValueError, 'No complete'):
            self.run_check()

    def test_stale_key(self):
        self.write('render/units/new001.key.json', {'cache_key': 'wrong'})
        with self.assertRaisesRegex(ValueError, 'cache key'):
            self.run_check()

    def test_truncated_wav_even_if_hash_updated(self):
        path = self.ep / 'render/units/new001.wav'
        path.write_bytes(path.read_bytes()[:-100])
        self.record['sha256'] = inspector.sha256(path)
        self.journal()
        with self.assertRaisesRegex(ValueError, 'Truncated'):
            self.run_check()

    def test_wrong_order(self):
        self.final['units'] = [{**self.unit, 'id': 'wrong', 'start': 0, 'end': 1}]
        self.write('final_manifest.json', self.final)
        with self.assertRaisesRegex(ValueError, 'order'):
            self.run_check()

    def test_double_offset(self):
        self.final['units'] = [{**self.unit, 'start': 0.4, 'end': 1.4}]
        self.final['speech_offset_seconds'] = 0.2
        self.write('final_manifest.json', self.final)
        with self.assertRaisesRegex(ValueError, 'offset'):
            self.run_check()

    def test_path_escape(self):
        with self.assertRaisesRegex(ValueError, 'escapes'):
            inspector.within(self.ep, '../outside.wav')


if __name__ == '__main__':
    unittest.main()
