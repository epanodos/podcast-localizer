import copy
import unittest
from plan_adapter import review_view


class AdapterTests(unittest.TestCase):
    def setUp(self):
        self.plan = {'units': [{'id': 'u1', 'text': '不可以。', 'source_segment_ids': [1, 2],
                               'speaker': 'A', 'custom': {'keep': True}}],
                     'reading_units': [{'id': 'r1', 'parent_id': 'u1', 'text': '不可以。'}]}

    def test_preserves_input_and_unknown_fields(self):
        before = copy.deepcopy(self.plan)
        result = review_view(self.plan)
        self.assertEqual(self.plan, before)
        self.assertEqual(result['units'][0]['source_ids'], ['1', '2'])
        self.assertEqual(result['units'][0]['custom'], {'keep': True})
        for key, value in before.items():
            if key != 'units':
                self.assertEqual(result[key], value)
        for key, value in before['units'][0].items():
            self.assertEqual(result['units'][0][key], value)
        self.assertEqual(review_view(result), result)

    def test_conflicting_aliases_rejected(self):
        for key, value in [('zh_text', '可以。'), ('source_ids', ['3']), ('source_id', '1')]:
            candidate = copy.deepcopy(self.plan)
            candidate['units'][0][key] = value
            with self.assertRaises(ValueError): review_view(candidate)

    def test_missing_negation_in_reading_rejected(self):
        self.plan['reading_units'][0]['text'] = '可以。'
        with self.assertRaises(ValueError): review_view(self.plan)

    def test_source_normalization_collision_rejected(self):
        self.plan['units'][0]['source_segment_ids'] = [1, '1']
        with self.assertRaises(ValueError): review_view(self.plan)

    def test_duplicate_units_rejected(self):
        self.plan['units'].append(copy.deepcopy(self.plan['units'][0]))
        with self.assertRaises(ValueError): review_view(self.plan)


if __name__ == '__main__':
    unittest.main()
