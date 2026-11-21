"""Real worker outage and lost-ack recovery in the synthetic acceptance lane."""
import argparse
import json
import os
import secrets
import ssl
import subprocess
import time
from datetime import datetime, timezone
from pathlib import Path

from deployment_smoke import Browser, Fields

ROOT = Path(__file__).resolve().parents[1]
COMPOSE = ['docker', 'compose', '--env-file', '.env.deploy', '-f', 'compose.demo.yaml',
           '-f', 'compose.live.yaml', '-f', 'compose.acceptance.yaml']


def docker(arguments, mode='off'):
    result = subprocess.run(COMPOSE + arguments, cwd=ROOT, capture_output=True,
                            env={**os.environ, 'ACCEPTANCE_CRM_FAILURE': mode})
    if result.returncode:
        raise RuntimeError('Acceptance Docker command failed')
    return result.stdout.decode()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--output', type=Path, default=ROOT / 'docs/sprint8-delivery-recovery.json')
    args = parser.parse_args()
    report = {'observed_at': datetime.now(timezone.utc).isoformat(), 'database': 'ai_sales_demo', 'checks': []}
    try:
        docker(['stop', 'acceptance-worker'])
        buyer = Browser(ssl.create_default_context(cafile=str(ROOT / 'deploy/tls/fullchain.pem')), 'https://127.0.0.1:8443')
        buyer.request('/demo/')
        start = json.loads(buyer.request('/api/chat/start/', {}, True)[1])
        form = start['contact_form']['url']
        buyer.request(form)
        page = buyer.request(form, {'action': 'preview', 'name': 'Тест восстановления',
            'phone': '7999' + str(secrets.randbelow(10000000)).zfill(7), 'inquiry_type': 'consultation'})[1]
        token = Fields(page).inputs['token']
        assert buyer.request(form, {'action': 'submit', 'token': token, 'consent': 'yes'})[0] == 200
        lead = json.loads(buyer.request(f"/api/chat/{start['conversation_id']}/messages/")[1])['lead_id']

        def state():
            code = ("import json; from apps.leads.models import CRMDelivery,CRMReceipt; "
                    f"d=CRMDelivery.objects.get(lead_id={int(lead)}); "
                    "print(json.dumps({'status':d.status,'attempts':d.attempts,'receipts':CRMReceipt.objects.filter(delivery=d).count()}))")
            text = docker(['exec', '-T', 'acceptance-web', 'python', 'manage.py', 'shell', '-c', code])
            return json.loads(text.strip().splitlines()[-1])

        assert state() == {'status': 'pending', 'attempts': 0, 'receipts': 0}
        report['checks'].append('Worker stopped: committed lead retained in pending outbox')
        docker(['up', '-d', '--no-deps', 'acceptance-worker'], mode='after')
        for _ in range(30):
            failed = state()
            if failed['receipts'] == 1 and failed['status'] == 'pending':
                break
            time.sleep(1)
        else:
            raise AssertionError('lost ack not observed')
        report['after_lost_ack'] = failed
        report['checks'].append('Receiver committed once; lost acknowledgement leaves retryable outbox')
        assert 'Доставлено' not in buyer.request(form)[1]
        docker(['up', '-d', '--no-deps', 'acceptance-worker'])
        for _ in range(45):
            recovered = state()
            if recovered['status'] == 'delivered':
                break
            time.sleep(1)
        assert recovered['status'] == 'delivered' and recovered['receipts'] == 1
        assert 'Доставлено' in buyer.request(form)[1]
        report['recovered'] = recovered
        report['checks'].append('Restart/retry delivered with exactly one receiver record')
        report['status'] = 'passed'
    except Exception as error:
        report.update(status='failed', error_type=type(error).__name__)
    finally:
        docker(['up', '-d', '--no-deps', 'acceptance-worker'])
        args.output.write_text(json.dumps(report, indent=2) + '\n', encoding='utf-8')
    print('Delivery recovery: ' + report['status'])
    return 0 if report['status'] == 'passed' else 1


if __name__ == '__main__':
    raise SystemExit(main())
