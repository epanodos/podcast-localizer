import importlib.util
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'pipeline'))
sys.path.insert(0, str(ROOT / 'tools'))
import full_pipeline
import prepare_delivery


class PublicValidationTests(unittest.TestCase):
    def test_invalid_source_intervals(self):
        plan = full_pipeline.load_json(ROOT / 'examples/plan.json')
        for start, end in [(-1, 1), (0, 0), (float('nan'), 1), (0, float('inf'))]:
            plan['units'][0].update(source_start=start, source_end=end)
            with self.assertRaises(ValueError):
                full_pipeline.validate_plan(plan)

    def test_empty_source_mapping_rejected(self):
        plan = full_pipeline.load_json(ROOT / 'examples/plan.json')
        plan['units'][0]['source_segment_ids'] = []
        with self.assertRaises(ValueError):
            full_pipeline.validate_plan(plan)

    def test_optional_contact_does_not_leak_placeholder(self):
        metadata = {'number':'001','chinese_title':'测试','podcast':'Demo','original_episode':'1',
                    'original_title':'Test','hosts':[{'name_zh':'甲','name_original':'A'}]}
        files = prepare_delivery.build(metadata,
            [{'id':'u1','text':'测试','en_text':'Test','speaker':'A','start':0,'end':1}],
            [{'unit_id':'u1','title':'测试','summary':'测试'}],
            {'summary':'测试内容','host_roles':'测试角色'}, None)
        self.assertNotIn('微信', files['节目简介.md'])
        self.assertNotIn('None', files['节目简介.md'])


if __name__ == '__main__':
    unittest.main()
