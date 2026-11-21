"""Existing v1 evaluation, container Qwen and isolated checks PostgreSQL only."""
import argparse
import json
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--split', choices=['development', 'holdout'], required=True)
    parser.add_argument('--output', required=True)
    args = parser.parse_args()
    code = '''
import os, json
os.environ['DJANGO_SETTINGS_MODULE'] = 'config.settings_checks'
from django.conf import settings
settings.DATABASES['default']['HOST'] = 'host.docker.internal'
import django
django.setup()
from django.core.management import call_command
from pathlib import Path
try:
    call_command('evaluate_buyer', allow_network=True, split=SPLIT, output='/tmp/sprint8-evaluation.json')
finally:
    p=Path('/tmp/sprint8-evaluation.json')
    if p.exists():
        print('REPORT_JSON:' + json.dumps(json.loads(p.read_text())))
'''.replace('SPLIT', repr(args.split))
    command = ['docker', 'compose', '--env-file', '.env.deploy', '-f', 'compose.demo.yaml',
               '-f', 'compose.live.yaml', 'exec', '-T', 'web', 'python', '-']
    result = subprocess.run(command, input=code.encode(), cwd=ROOT, capture_output=True)
    lines = result.stdout.decode('utf-8', errors='replace').splitlines()
    reports = [line.removeprefix('REPORT_JSON:') for line in lines if line.startswith('REPORT_JSON:')]
    if not reports:
        print('Evaluation infrastructure failed; details withheld')
        return 1
    report = json.loads(reports[-1])
    (ROOT / args.output).write_text(json.dumps(report, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')
    for case in report.get('results', []):
        print(case['id'], 'structural_pass=', case['structural_pass'], 'errors=', case['errors'])
    return result.returncode


if __name__ == '__main__':
    raise SystemExit(main())
