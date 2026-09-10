"""Isolated v0.4 behavioral regression: no production audio or reviews are changed."""
import copy
import json
import sys
import tempfile
import unittest
from pathlib import Path

import test_check_production as legacy
import check_production as gate
import check_delivery
import review_evidence as evidence
import localizer_run as runner
import production_support as support
import prepare_delivery


class StrictEvidenceTests(unittest.TestCase):
    def setUp(self):
        self.base = legacy.ProductionGateTests('test_valid_fixture_and_real_audio_measurement')
        self.base.setUp()
        self.addCleanup(self.base.doCleanups)
        self.root = self.base.root
        self.write = self.base.write
        self.config = copy.deepcopy(self.base.config)
        self.write('invocation.json', {'actor_id':'isolated-fixture','recorded_at':'2026-09-08',
                                     'request':{'model':'gpt-6-astra','reasoning_effort':'low'},
                                     'returned_model':None,'returned_effort':None})
        qa = self.read('qa.json')
        semantic = {'method':'source_text_and_audio_evidence_review','reviewer':'fixture',
                    'plan_file_sha256':evidence.sha(self.root/'plan.json'),
                    'units':[{**r,'notes':'isolated test verdict, not real audio approval'} for r in qa['units']]}
        self.write('semantic.json',semantic)
        for r in qa['units']:
            r['semantic_review'] = self.ref('semantic.json')
        self.write('qa.json',qa)
        issues = self.read('issues.json'); issues['issues'][0]['current_sha256'] = evidence.sha(self.root/'qa.json'); self.write('issues.json',issues)
        sound = {'final_wav_sha256':evidence.sha(self.root/'delivery/final.wav'),
                 'selection_rationale':'tiny synthetic fixture; no listening claimed', 'speaker_coverage':['A'],
                 'categories':['speaker_representative','turn_boundary','long_sentence','proper_noun'],
                 'required_samples':[{'id':'sample1','unit_ids':['u001','u002','u003'],'start':0,'end':3}],
                 'samples':[{'id':'sample1','status':'not_checked','capability_gap':'fixture is not real speech','notes':'explicit unknown'}]}
        self.write('sound.json',sound); self.config['sound_review']='sound.json'
        candidate = self.config['delivery_gate']['candidate']
        candidate['hosts']=[{'name_zh':'主持人','name_original':'Host Name'}]
        intro=(self.root/'intro.md').read_text(encoding='utf-8').replace('🎙','🎙 Host Name ')
        self.write('intro.md',intro)
        editorial=self.read('editorial.json')
        editorial['hashes']['intro.md']=evidence.sha(self.root/'intro.md')
        editorial.update(model_requested='gpt-6-astra',reasoning_effort='low',decision='ACCEPT',scope=['fixture'],
            input_hashes={'introduction_sha256':evidence.sha(self.root/'intro.md'),'bilingual_sha256':evidence.sha(self.root/'delivery/bilingual.json'),'chapters_sha256':evidence.sha(self.root/'delivery/show_notes.json')})
        self.seal('editorial.json',editorial)
        self.seal('pre.json',self.read('pre.json'))
        final=self.read('final.json')
        final['input_hashes'].update(content_qa_sha256=evidence.sha(self.root/'qa.json'),issues_sha256=evidence.sha(self.root/'issues.json'),
            pre_review_sha256=evidence.sha(self.root/'pre.json'),editorial_review_sha256=evidence.sha(self.root/'editorial.json'),
            introduction_sha256=evidence.sha(self.root/'intro.md'),sound_review_sha256=evidence.sha(self.root/'sound.json'))
        final['sound_gap_disposition']={'sample_ids':['sample1'],'reason':'synthetic fixture only, no listening certification'}
        self.seal('final.json',final)

    def read(self,name):
        return json.loads((self.root/name).read_text(encoding='utf-8'))

    def ref(self,name):
        return {'path':name,'sha256':evidence.sha(self.root/name)}

    def seal(self,name,doc):
        doc.pop('source_record',None)
        source = dict(doc,reviewer='fixture',created_at='2026-09-08',findings=['isolated fixture'],invocation=self.ref('invocation.json'))
        self.write('source-'+name,source)
        self.write(name,dict(doc,source_record=self.ref('source-'+name)))

    def test_strict_complete_fixture_with_explicit_sound_gap(self):
        self.assertEqual(gate.validate_config(self.config),[])

    def test_old_report_cannot_pass_new_gate(self):
        old = self.read('final.json'); old.pop('source_record'); self.write('final.json',old)
        self.assertTrue(any('final_review:invalid_source' in e for e in gate.validate_config(self.config)))

    def test_rehashed_index_cannot_rebind_old_review(self):
        doc=self.read('final.json'); doc['input_hashes']['final_wav_sha256']='new'
        errors=evidence.validate_review(self.root,doc,{'final_wav_sha256':'new'},'final')
        self.assertIn('final:source_mismatch:input_hashes',errors)
        self.assertIn('final:source_stale_inputs',errors)

    def test_report_edit_invalidates_reference(self):
        doc=self.read('final.json'); source=self.read('source-final.json'); source['decision']='REJECT'; self.write('source-final.json',source)
        self.assertTrue(evidence.validate_review(self.root,doc,{},'final'))

    def test_export_preserves_original_hashes_and_refuses_overwrite(self):
        doc=evidence.export_index(self.root,self.root/'source-final.json',self.root/'export.json')
        self.assertEqual(doc['input_hashes'],self.read('source-final.json')['input_hashes'])
        with self.assertRaises(ValueError):
            evidence.export_index(self.root,self.root/'source-final.json',self.root/'export.json')

    def test_editorial_boolean_cannot_differ_from_original(self):
        doc=self.read('editorial.json'); doc['checks']['host_roles']=False
        self.assertIn('editorial:source_mismatch:checks',evidence.validate_review(self.root,doc,{},'editorial'))

    def test_semantic_flags_require_actual_source_record(self):
        qa=self.read('qa.json')['units']; qa[0].pop('semantic_review')
        self.assertTrue(evidence.validate_content(self.root,qa,evidence.sha(self.root/'plan.json')))

    def test_semantic_review_cannot_follow_changed_audio(self):
        qa=self.read('qa.json')['units']; qa[0]['unit_wav_sha256']='changed'
        self.assertTrue(evidence.validate_content(self.root,qa,evidence.sha(self.root/'plan.json')))

    def test_asr_cannot_certify_sound(self):
        sound=self.read('sound.json'); sound['samples'][0]['status']='passed'
        self.write('asr-sound.json',{'method':'asr','final_wav_sha256':sound['final_wav_sha256'],'sample_id':'sample1','status':'passed','findings':['similarity 1']})
        sound['samples'][0]['evidence']=self.ref('asr-sound.json')
        self.assertTrue(evidence.validate_sound(self.root,sound,sound['final_wav_sha256'],['u001','u002','u003'],[]))

    def test_missing_anomaly_sample_is_rejected(self):
        sound=self.read('sound.json')
        self.assertIn('sound_review_anomaly_coverage', evidence.validate_sound(self.root,sound,sound['final_wav_sha256'],['u001','u002','u003','u004'],['u004']))

    def test_host_original_name_checked_before_reviewer(self):
        self.write('intro.md',(self.root/'intro.md').read_text(encoding='utf-8').replace('Host Name',''))
        c=self.config['delivery_gate']['candidate']
        self.assertIn('host_identity_missing:Host Name',check_delivery.validate(self.root,[c],c,require_review=False))

    def test_prepared_format_has_stable_ids_and_complete_identity(self):
        c=self.config['delivery_gate']['candidate']
        rows=[dict(r,speaker='A',en_text='Source') for r in self.read('bilingual-production.json')['units']]
        chapters=[dict(c,summary='Chapter source') for c in self.read('chapters.json')['chapters']]
        files=prepare_delivery.build(c,rows,chapters,{'summary':'正文','host_roles':'本期主持'},'demo')
        self.assertEqual(files['bilingual.json'][0]['text'],files['bilingual.json'][0]['zh_text'])
        self.assertEqual(files['show_notes.json'][0]['id'],'c001')
        self.assertIn('Host Name',files['节目简介.md'])
        self.assertIn(c['original_title'],files['节目简介.md'])


class ContinuationTests(unittest.TestCase):
    def test_stall_never_instructs_blind_restart(self):
        snap={'status':'busy','next_action':'observe_running_process','steps':{'tts':{'recorded':'running','cache_valid':False,'progress_files':[]}}}
        first=support.classify(snap,{},100)
        later=support.classify(snap,first,701)
        self.assertEqual(later['action'],'inspect_logs_and_process_no_automatic_restart')
        self.assertFalse(later['meaningful_change'])
        snap['status']='ready'; snap['next_action']='continue_declared_steps'
        self.assertEqual(support.classify(snap,later,702)['action'],'continue_declared_steps')

    def test_run_all_real_dependency_resume_and_metrics(self):
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp).resolve()
            script=root/'step.py'
            script.write_text("import pathlib,sys\np=pathlib.Path(sys.argv[1])\np.write_text('done')\nprint('completed')\n",encoding='utf-8')
            def step(name,deps):
                return {'interpreter':sys.executable,'script':str(script),'args':[name+'.txt'],'cwd':str(root),'uses_gpu':False,'inputs':[],'outputs':[name+'.txt'],'dependencies':deps}
            config=root/'run.json'; config.write_text(json.dumps({'schema_version':1,'episode_root':str(root),'state_path':'state.json',
                 'steps':{'second':step('second',['first']),'first':step('first',[])}}),encoding='utf-8')
            code,result=runner.run_all(config)
            self.assertEqual(code,0); self.assertEqual(result['steps'],['first','second'])
            self.assertEqual(runner.run_all(config)[0],0)
            state=json.loads((root/'state.json').read_text())
            self.assertEqual(state['steps']['first']['attempts'],1)
            self.assertIn('completed',Path(state['steps']['first']['logs']['stdout']).read_text())
            self.assertGreaterEqual(support.metrics(config)['measured_process_seconds'],0)
            self.assertEqual(runner.status(config)['next_action'],'declared_steps_complete_verify_delivery')


if __name__=='__main__':
    unittest.main()
