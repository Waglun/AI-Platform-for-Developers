"""HTTPS consent/repeat/outbox on live and isolated synthetic B2B acceptance."""
import argparse
import json
import re
import secrets
import ssl
import time
import traceback
import uuid
from datetime import datetime, timezone
from pathlib import Path

from deployment_smoke import Browser, Fields

ROOT = Path(__file__).resolve().parents[1]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--output', type=Path, default=ROOT / 'docs/sprint8-operations.json')
    args = parser.parse_args()
    tls = ssl.create_default_context(cafile=str(ROOT / 'deploy/tls/fullchain.pem'))
    passwords = dict(line.split(': ', 1) for line in (ROOT / '.secrets/demo-accounts.txt').read_text(
        encoding='utf-8-sig').splitlines() if ': ' in line)
    report = {'observed_at': datetime.now(timezone.utc).isoformat(), 'checks': [], 'status': 'failed'}

    def checked(name):
        report['checks'].append(name)
        print(name + ': OK', flush=True)

    def phone():
        return '7999' + str(secrets.randbelow(10000000)).zfill(7)

    try:
        buyer = Browser(tls, 'https://127.0.0.1')
        buyer.request('/demo/')
        status, body, _ = buyer.request('/api/chat/start/', {}, True)
        assert status == 200
        start = json.loads(body)
        path = f"/api/chat/{start['conversation_id']}/messages/"
        form = start['contact_form']['url']
        leads = []
        for index in range(2):
            buyer.request(form)
            if index:
                assert buyer.request(form, {'action': 'new', 'previous_lead': leads[-1]})[0] == 200
            status, page, _ = buyer.request(form, {'action': 'preview', 'name': 'Приёмка Sprint 8',
                'phone': phone(), 'inquiry_type': 'consultation'})
            assert status == 200
            token = Fields(page).inputs['token']
            buyer.request(form, {'action': 'submit', 'token': token})
            assert json.loads(buyer.request(path)[1]).get('lead_id') == (leads[-1] if leads else None)
            payload = {'action': 'submit', 'token': token, 'consent': 'yes'}
            assert buyer.request(form, payload)[0] == 200
            lead = json.loads(buyer.request(path)[1])['lead_id']
            assert lead and lead not in leads
            assert buyer.request(form, payload)[0] == 200
            assert json.loads(buyer.request(path)[1])['lead_id'] == lead
            leads.append(lead)
            for _ in range(20):
                if 'Доставлено' in buyer.request(form)[1]:
                    break
                time.sleep(1)
            else:
                raise AssertionError('delivery not observed')
        report['live_lead_ids'] = leads
        checked('Live preview, refusal, explicit consent, two leads, replay, real delivery')
        manager = Browser(tls, 'https://127.0.0.1')
        manager.login('demo_manager', passwords['demo_manager'])
        assert all(manager.request(f'/api/leads/crm/{lead}/')[0] == 200 for lead in leads)
        assert Browser(tls, 'https://127.0.0.1').request(path)[0] == 404
        checked('Manager CRM and visitor isolation')

        first, second, manager = [Browser(tls, 'https://127.0.0.1:8443') for _ in range(3)]
        for client, user in ((first, 'demo_realtor_1'), (second, 'demo_realtor_2'), (manager, 'b2b_manager')):
            client.login(user, passwords[user])
        page = first.request('/realtor/')[1]
        match = re.search(r'href="(/realtor/materials/\d+/download/)"', page)
        assert match and first.request(match[1])[0] == 200
        developer = Fields(first.request('/realtor/clients/new/')[1]).options['developer'][0]
        data = {'developer': developer, 'name': 'Приёмка B2B Sprint 8', 'phone': phone(), 'confirmed': 'on'}
        code, body, _ = first.request('/realtor/api/clients/', data)
        assert code == 201
        registration = json.loads(body)
        assert json.loads(first.request('/realtor/api/clients/', data)[1]) == registration
        assert second.request('/realtor/api/clients/', data)[0] == 409
        client_path = f"/realtor/clients/{registration['id']}/"
        assert second.request(client_path)[0] == 404
        assert first.request('/api/leads/crm/')[0] == 403
        checked('Synthetic B2B materials, registration, replay, conflict, isolation')
        fields = Fields(first.request(client_path)[1])
        booking = {'apartment': fields.options['apartment'][0], 'operation_key': str(uuid.uuid4()), 'confirmed': 'on'}
        for _ in range(2):
            assert first.request(client_path + 'book/', booking)[0] == 200
        data2 = {**data, 'phone': phone()}
        other = json.loads(second.request('/realtor/api/clients/', data2)[1])
        assert second.request(f"/realtor/clients/{other['id']}/book/", {**booking, 'operation_key': str(uuid.uuid4())})[0] == 409
        page = manager.request('/realtor/disputes/')[1]
        section = next(s for s in page.split('<section>') if data['phone'] in s)
        dispute = Fields(section).inputs['dispute']
        decision = {'dispute': dispute, 'approve': 'yes'}
        manager.request('/realtor/disputes/', decision)
        assert json.loads(first.request(f"/realtor/api/clients/{registration['id']}/")[1])['status'] == 'active'
        cancel = re.search(r'action="(/realtor/bookings/\d+/cancel/)"', first.request(client_path)[1])[1]
        assert first.request(cancel, {'confirmed': 'on'})[0] == 200
        checked('Booking replay, apartment conflict, active booking blocks transfer, cancellation')
        manager.request('/realtor/disputes/', decision)
        own = json.loads(second.request('/realtor/api/clients/')[1])['clients']
        approved = next(c for c in own if c['phone'] == data['phone'])
        assert approved['status'] == 'active'
        assert json.loads(first.request(f"/realtor/api/clients/{registration['id']}/")[1])['status'] == 'cancelled'
        manager.request('/realtor/disputes/', decision)
        assert json.loads(second.request(f"/realtor/api/clients/{approved['id']}/")[1]) == approved
        checked('Explicit manager approval, new owner, old cancellation, decision replay')
        report['status'] = 'passed'
    except Exception as error:
        report['error_type'] = type(error).__name__
        report['error_line'] = traceback.extract_tb(error.__traceback__)[-1].lineno
        print('Operations failed: ' + type(error).__name__ + '; response details withheld', flush=True)
    finally:
        args.output.write_text(json.dumps(report, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')
    return 0 if report['status'] == 'passed' else 1


if __name__ == '__main__':
    raise SystemExit(main())
