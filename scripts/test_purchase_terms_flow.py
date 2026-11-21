"""Synthetic HTTPS/Qwen/explicit consent/outbox, with safe read-only DB verification."""
import hashlib
import json
import secrets
import ssl
import subprocess
import time
import uuid
from pathlib import Path

from deployment_smoke import Browser, Fields

ROOT = Path(__file__).resolve().parents[1]
COMPOSE = ['docker', 'compose', '--env-file', '.env.deploy', '-f', 'compose.demo.yaml',
           '-f', 'compose.live.yaml', '-f', 'compose.acceptance.yaml']


def main():
    report = {'status': 'failed', 'origin': 'synthetic HTTPS :8443', 'steps': []}
    tls = ssl.create_default_context(cafile=str(ROOT / 'deploy/tls/fullchain.pem'))
    buyer = Browser(tls, 'https://127.0.0.1:8443')
    try:
        assert buyer.request('/demo/')[0] == 200
        status, body, _ = buyer.request('/api/chat/start/', {}, True)
        assert status == 200
        start = json.loads(body)
        path = f"/api/chat/{start['conversation_id']}/messages/"

        def send(payload):
            payload['request_id'] = str(uuid.uuid4())
            status, body, _ = buyer.request(path, payload, True)
            assert status == 200
            result = json.loads(body)
            assert json.loads(buyer.request(path, payload, True)[1]) == result
            assert not result.get('lead_id')
            message = result['messages'][-1]
            assert message['metadata'].get('type') != 'llm_error'
            report['steps'].append({'content': message['content'], 'metadata': message['metadata']})
            return result

        result = send({'content': 'Подбери двухкомнатную квартиру'})
        cards = result['messages'][-1]['metadata']['cards']
        assert cards
        send({'action': 'select_apartment', 'apartment_id': cards[0]['id']})
        result = send({'content': 'Расскажи про учебную ипотеку 10% по акции 03'})
        assert 'TEST-PROMO-03' in [s['offer_id'] for s in result['messages'][-1]['metadata']['sources']]
        assert 'Все имеют отметку участия' in result['messages'][-1]['content']
        result = send({'content': 'А страховка входит?'})
        assert 'TEST-PROMO-03' in [s['offer_id'] for s in result['messages'][-1]['metadata']['sources']]
        assert 'Страхование, комиссии' in result['messages'][-1]['content']
        form = start['contact_form']['url']
        buyer.request(form)
        status, page, _ = buyer.request(form, {'action': 'preview', 'name': 'Учебная ипотека',
            'phone': '7999' + str(secrets.randbelow(10000000)).zfill(7), 'inquiry_type': 'consultation',
            'apartment_ids': str(cards[0]['id'])})
        assert status == 200
        token = Fields(page).inputs['token']
        buyer.request(form, {'action': 'submit', 'token': token})
        assert not json.loads(buyer.request(path)[1]).get('lead_id')
        payload = {'action': 'submit', 'token': token, 'consent': 'yes'}
        assert buyer.request(form, payload)[0] == 200
        lead = json.loads(buyer.request(path)[1])['lead_id']
        assert lead
        assert buyer.request(form, payload)[0] == 200
        assert json.loads(buyer.request(path)[1])['lead_id'] == lead
        for _ in range(20):
            if 'Доставлено' in buyer.request(form)[1]:
                break
            time.sleep(1)
        else:
            raise AssertionError('Delivery did not complete')
        # Only counts, hashes and non-contact history flags are emitted from DB.
        code = ("from apps.leads.models import Lead,CRMReceipt; import json,hashlib; "
                f"lead=Lead.objects.get(pk={int(lead)}); "
                "history=lead.requirements['history']; "
                "receipt=CRMReceipt.objects.get(delivery_id=lead.delivery.pk); "
                "print(json.dumps({'history_messages':len(history),"
                "'history_sha256':hashlib.sha256(json.dumps(history,ensure_ascii=False,sort_keys=True).encode()).hexdigest(),"
                "'terms_in_history':any('10% годовых на весь срок' in h['content'] for h in history),"
                "'receipt_history_equal':receipt.payload['requirements']['history']==history}))")
        command = subprocess.run(COMPOSE + ['exec', '-T', 'acceptance-web', 'python', 'manage.py', 'shell', '-c', code],
                                 cwd=ROOT, capture_output=True, text=True)
        assert command.returncode == 0, 'Read-only receipt verification failed'
        verification = json.loads(command.stdout.strip().splitlines()[-1])
        assert verification['terms_in_history'] and verification['receipt_history_equal']
        report.update(status='passed', live_database_modified=False, lead_id=lead,
                      conversation_id=start['conversation_id'], verification=verification,
                      registry_sha256=hashlib.sha256((ROOT / 'docs/fixtures/test_purchase_terms.json').read_bytes()).hexdigest())
    except Exception as error:
        report['error_type'] = type(error).__name__
        raise
    finally:
        (ROOT / 'docs/test-purchase-terms-flow.json').write_text(
            json.dumps(report, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')
        print('Purchase terms flow: ' + report['status'])


if __name__ == '__main__':
    main()
