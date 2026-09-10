import json
import math
import shutil
import struct
import tempfile
import unittest
import wave
from pathlib import Path
import package_episode as package


@unittest.skipUnless(shutil.which('ffmpeg'), 'FFmpeg required')
class PackagingTests(unittest.TestCase):
    def test_actual_encoding_timing_and_no_overwrite(self):
        with tempfile.TemporaryDirectory(prefix='package test ') as directory:
            root = Path(directory)
            units = []
            for i in range(2):
                uid = f'u{i}'
                with wave.open(str(root/f'{uid}.wav'), 'wb') as out:
                    out.setparams((1, 2, 22050, 0, 'NONE', 'not compressed'))
                    out.writeframes(b''.join(struct.pack('<h', int(3000*math.sin(n*.1))) for n in range(22050)))
                units.append(dict(id=uid, speaker=str(i), text='测试。', en_text='Test.', source_start=i, source_end=i+1))
            (root/'plan.json').write_text(json.dumps({'units': units}), encoding='utf-8')
            (root/'chapters.json').write_text(json.dumps([dict(unit_id='u1', title='Test', summary='Test')]), encoding='utf-8')
            args = ['--plan', str(root/'plan.json'), '--chapters', str(root/'chapters.json'),
                    '--units-dir', str(root), '--output-dir', str(root/'result'), '--speaker-change-gap-ms', '123']
            self.assertEqual(package.main(args), 0)
            notes = json.loads((root/'result/show_notes.json').read_text())
            self.assertAlmostEqual(notes[0]['start'], 1+round(22050*.123)/22050)
            qa = json.loads((root/'result/qa.json').read_text())
            self.assertLessEqual(qa['mp3_true_peak_dbtp'], -1)
            with self.assertRaises(FileExistsError): package.main(args)
            args[args.index(str(root/'result'))] = str(root/'rejected')
            args += ['--true-peak-limit', '-80']
            with self.assertRaises(RuntimeError): package.main(args)
            self.assertFalse((root/'rejected/manifest.json').exists())


if __name__ == '__main__':
    unittest.main()
