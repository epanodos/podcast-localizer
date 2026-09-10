"""Read-only environment checks, persistent progress observation and measured metrics."""
import argparse
import json
import shutil
import subprocess
import time
from pathlib import Path

import localizer_run as runner


def preflight(config):
    raw, root, _, steps = runner.load_config(config)
    checks = []
    for name, step in steps.items():
        # Future generated inputs need not exist at startup; external assets do.
        produced = {p for s in steps.values() for p in s['outputs']}
        for path in step['inputs']:
            if path not in produced:
                checks.append({'name':name, 'path':str(path), 'passed':path.is_file(),
                               'sha256':runner.sha256(path) if path.is_file() else None})
    for exe in ('ffmpeg','ffprobe'):
        checks.append({'name':exe, 'path':shutil.which(exe), 'passed':bool(shutil.which(exe))})
    # Explicit read-only probes supplied by the owner (e.g. actual wetext/tokenizer import).
    for probe in raw.get('environment_probes', []):
        command = probe['command']
        if not isinstance(command,list) or not command or not all(isinstance(x,str) for x in command):
            raise ValueError('probe command must be an argument array')
        try:
            r = subprocess.run(command,cwd=probe.get('cwd',root),shell=False,capture_output=True,encoding='utf-8',errors='replace',timeout=60)
            checks.append({'name':probe['name'],'passed':r.returncode==0,'returncode':r.returncode,'detail':r.stderr[-1200:]})
        except (OSError,subprocess.TimeoutExpired) as exc:
            checks.append({'name':probe['name'],'passed':False,'detail':str(exc)})
    return {'status':'passed' if all(x['passed'] for x in checks) else 'blocked', 'checks':checks,
            'runtime_import_verified':bool(raw.get('environment_probes')), 'scope':'declared paths and probes; no TTS or automatic environment repair'}


def classify(snapshot, previous, now, stale_seconds=600):
    signature = {n:{k:r.get(k) for k in ('recorded','cache_valid','progress_files')} for n,r in snapshot['steps'].items()}
    changed = signature != previous.get('signature')
    last_progress = now if changed else previous.get('last_progress_at', now)
    action = snapshot['next_action']
    if snapshot['status']=='busy' and now-last_progress >= stale_seconds:
        action = 'inspect_logs_and_process_no_automatic_restart'
    return {'observed_at':now,'last_progress_at':last_progress,'signature':signature,'action':action,
            'meaningful_change':changed,'snapshot':snapshot}


def observe(config, checkpoint):
    _, root, _, _ = runner.load_config(config)
    target = runner._inside(root, str(checkpoint), 'observation checkpoint')
    old = json.loads(target.read_text(encoding='utf-8')) if target.exists() else {}
    result = classify(runner.status(config), old, time.time())
    runner._atomic_json(target,result)
    return result


def metrics(config):
    _, _, state_path, _ = runner.load_config(config)
    state = runner._read_state(state_path)
    steps = {n:{'status':r.get('status'),'attempts':r.get('attempts',0),
                'elapsed_seconds':sum((x.get('elapsed_seconds') or 0) for x in [*r.get('prior_attempts',[]),r])}
             for n,r in state['steps'].items()}
    return {'steps':steps,'measured_process_seconds':sum(r['elapsed_seconds'] for r in steps.values()),
            'agent_usage':None,'scope':'wrapper process timings only; Agent work, queue waits and account costs not inferred'}


def main():
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument('command',choices=['preflight','observe','metrics'])
    p.add_argument('--config',required=True,type=Path)
    p.add_argument('--checkpoint',default='checks/supervision.json',type=Path)
    a=p.parse_args()
    try:
        result = preflight(a.config) if a.command=='preflight' else (metrics(a.config) if a.command=='metrics' else observe(a.config,a.checkpoint))
    except (OSError,ValueError,KeyError,TypeError) as exc:
        result={'status':'blocked','reason':str(exc)}
    print(json.dumps(result,ensure_ascii=False,indent=2))
    return int(result.get('status')=='blocked')


if __name__=='__main__':
    raise SystemExit(main())
