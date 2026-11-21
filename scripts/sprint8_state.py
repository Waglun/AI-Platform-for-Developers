"""Sanitized deployment evidence: no secrets, contacts, source URLs or payloads."""
import hashlib
import json
import subprocess
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
FILES = ('apps/chat/llm/prompt.py', 'apps/chat/llm/base.py', 'apps/chat/dialog.py', 'apps/chat/tools.py')


def main():
    code = '''
import os, json, hashlib, urllib.request
os.environ['DJANGO_SETTINGS_MODULE']='config.settings_live'
import django
django.setup()
from pathlib import Path
from django.conf import settings
from apps.chat.tools import catalog_state
from apps.catalog.models import Apartment
from apps.leads.models import Lead, CRMReceipt
from apps.chat.models import Conversation
report={'settings': settings.SETTINGS_MODULE, 'database': settings.DATABASES['default']['NAME'],
        'catalog': catalog_state(), 'apartment_count': Apartment.objects.count(),
        'excluded_examples': {'parking':Apartment.objects.filter(source_type=1).values_list('pk',flat=True).first(),
                              'sold':Apartment.objects.filter(source_type=0,source_status=3).values_list('pk',flat=True).first()},
        'source_sha256': {p:hashlib.sha256(Path(p).read_bytes()).hexdigest() for p in FILES},
        'leads': []}
for pk in LEADS:
    lead=Lead.objects.get(pk=pk)
    delivery=lead.delivery
    report['leads'].append({'id':pk, 'history_count':len(lead.requirements.get('history',[])),
        'history_sha256': hashlib.sha256(json.dumps(lead.requirements.get('history',[]),sort_keys=True).encode()).hexdigest(),
        'consent_event':lead.requirements.get('consent',{}).get('event'),
        'consent_version':lead.requirements.get('consent',{}).get('version'),
        'delivery':delivery.status,'receipt_count':CRMReceipt.objects.filter(delivery=delivery).count(),
        'conversation_lead_count':Lead.objects.filter(requirements__conversation_id=lead.requirements.get('conversation_id')).count()})
with urllib.request.urlopen('http://127.0.0.1:11434/api/tags',timeout=10) as response:
    report['model']=[{k:m[k] for k in ('name','digest')} for m in json.load(response)['models']]
print(json.dumps(report))
'''.replace('FILES', repr(FILES))
    operations = json.loads((ROOT / 'docs/sprint8-operations.json').read_text(encoding='utf-8'))
    browser = json.loads((ROOT / 'docs/sprint8-browser.json').read_text(encoding='utf-8'))
    code = code.replace('LEADS', repr(operations['live_lead_ids'] + browser['live_lead_ids']))
    result = subprocess.run(['docker', 'compose', '--env-file', '.env.deploy', '-f', 'compose.demo.yaml',
        '-f', 'compose.live.yaml', 'exec', '-T', 'web', 'python', '-'], input=code.encode(), capture_output=True, cwd=ROOT)
    if result.returncode:
        print('State verification failed; details withheld')
        return 1
    report = json.loads(result.stdout)
    report['observed_at'] = datetime.now(timezone.utc).isoformat()
    report['deployed_source_matches'] = report['source_sha256'] == {
        p: hashlib.sha256((ROOT / p).read_bytes()).hexdigest() for p in FILES}
    (ROOT / 'docs/sprint8-state.json').write_text(json.dumps(report, indent=2) + '\n', encoding='utf-8')
    assert report['deployed_source_matches']
    assert all(row['receipt_count'] == 1 and row['delivery'] == 'delivered' for row in report['leads'])
    print('Deployed source, catalogue, consent/history snapshots and unique receipts: OK')
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
