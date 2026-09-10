"""Synthetic PCM integration demo. NOT speech synthesis or a listening test."""
import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'pipeline'))
sys.path.insert(0, str(ROOT / 'tools'))
import full_pipeline as pipeline
from prepare_delivery import build


class Tokenizer:
    def tokenize(self, text):
        return list(text)

    def split_segments(self, tokens, maximum):
        return [tokens[i:i + maximum] for i in range(0, len(tokens), maximum)]


class MockBackend:
    tokenizer = Tokenizer()

    def runtime_identity(self):
        return {'backend': 'synthetic-pcm-fixture-v1', 'not_speech': True}

    def render(self, reference, text, destination):
        pipeline.write_pcm_wav(destination, pipeline.WaveSpec(1, 2, 8000), b'\xe8\x03' * 8000)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--output', type=Path, required=True)
    args = parser.parse_args()
    output = args.output.resolve()
    output.mkdir(parents=True, exist_ok=True)
    ref = output / 'synthetic-reference.wav'
    if not ref.exists():
        pipeline.atomic_wav(ref, pipeline.WaveSpec(1, 2, 8000), b'\xe8\x03' * 8000)
    render = output / 'render'
    result = pipeline.run_pipeline(ROOT / 'examples/plan.json', render, ref, ref, None,
                                   resume=render.exists(), backend=MockBackend())
    rows = json.loads((render / 'timing.json').read_text(encoding='utf-8'))
    metadata = {'number': '001', 'chinese_title': '阅读测试', 'podcast': 'Synthetic Demo',
                'original_title': 'Reading Demo', 'original_episode': '1',
                'hosts': [{'name_zh': '测试甲', 'name_original': 'Demo A'},
                          {'name_zh': '测试乙', 'name_original': 'Demo B'}]}
    files = build(metadata, rows, [{'unit_id': 'demo001', 'title': '阅读', 'summary': '人工构造示例。'}],
                  {'summary': '这是工程测试，不是真实节目，也不构成内容或声音验收。',
                   'host_roles': '两个标签仅演示不同话轮。'}, None)
    sidecars = output / 'sidecars'
    if not sidecars.exists():
        sidecars.mkdir()
        for name, value in files.items():
            pipeline.atomic_text(sidecars / name, value if isinstance(value, str) else json.dumps(value, ensure_ascii=False, indent=2))
    report = {**result, 'scope': 'synthetic_fixture_only',
              'not_checked': ['real_tts', 'semantic_fidelity', 'naturalness', 'mp3_delivery']}
    config = {'schema_version': 1, 'episode_root': str(output), 'state_path': 'runner-state.json',
              'steps': {'fixture': {'interpreter': sys.executable, 'script': str(Path(__file__).resolve()),
                        'args': ['--output', str(output)], 'cwd': str(ROOT), 'uses_gpu': False,
                        'inputs': [str(ROOT / 'examples/plan.json'), str(ROOT / 'pipeline/full_pipeline.py'), str(ROOT / 'tools/prepare_delivery.py'), str(ROOT / 'tools/check_delivery.py')],
                        'outputs': ['render/master.wav', 'render/manifest.json'], 'dependencies': []}}}
    if not (output / 'run.json').exists():
        pipeline.atomic_text(output / 'run.json', json.dumps(config, ensure_ascii=False, indent=2))
    print(json.dumps(report, ensure_ascii=False, indent=2))


if __name__ == '__main__':
    main()
