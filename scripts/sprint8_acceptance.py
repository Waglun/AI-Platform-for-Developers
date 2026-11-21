"""Local HTTPS acceptance with real Qwen; public facts only in the report.

Creates new anonymous test conversations; never resets existing visitor data.
Operation cases are recorded separately, not simulated as user questions.
"""
import argparse
import hashlib
import json
import ssl
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path

from deployment_smoke import Browser

ROOT = Path(__file__).resolve().parents[1]


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--output', required=True)
    parser.add_argument('--suite', default='docs/sprint0/control_cases.json')
    parser.add_argument('--only', nargs='*')
    parser.add_argument('--base-url', default='https://127.0.0.1',
                        choices=['https://127.0.0.1', 'https://127.0.0.1:8443'])
    args = parser.parse_args()
    raw = (ROOT / args.suite).read_bytes()
    suite = json.loads(raw)
    report = {'observed_at': datetime.now(timezone.utc).isoformat(),
              'suite_sha256': hashlib.sha256(raw).hexdigest(), 'results': [],
              'source_sha256': {name: hashlib.sha256((ROOT / name).read_bytes()).hexdigest()
                                for name in ('apps/chat/llm/prompt.py', 'apps/chat/llm/base.py',
                                             'apps/chat/dialog.py', 'apps/chat/tools.py')},
              'release_allowed': False, 'semantic_review': 'pending'}
    tls = ssl.create_default_context(cafile=str(ROOT / 'deploy/tls/fullchain.pem'))

    def save():
        (ROOT / args.output).write_text(json.dumps(report, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')

    def send(browser, path, text=None, action=None, apartment_id=None):
        payload = {'request_id': str(uuid.uuid4())}
        payload.update({'content': text} if text else {'action': action, 'apartment_id': apartment_id})
        status, body, _ = browser.request(path, payload, True)
        assert status == 200, f'HTTP {status}'
        result = json.loads(body)
        assert json.loads(browser.request(path, payload, True)[1]) == result, 'replay differs'
        message = result['messages'][-1]
        metadata = message['metadata']
        cards = metadata.get('cards', [])
        # Cross-check every card against the current public catalogue endpoint.
        for card in cards:
            code, detail, _ = browser.request(f"/api/apartments/{card['id']}/")
            assert code == 200, 'card not available'
            actual = json.loads(detail)
            fields = ('price_rub', 'area_m2', 'rooms', 'is_studio', 'floor_number', 'plan_url', 'catalog_synced_at')
            assert all(str(actual[k]) == str(card[k]) for k in fields), 'card mismatch'
        return result, {'input': text or action, 'reply': message['content'],
                        'metadata': metadata, 'context': result['context']}

    try:
        for case in suite['cases']:
            if args.only and case['id'] not in args.only:
                continue
            row = {'id': case['id'], 'expected': case.get('expected', case.get('semantic_rubric')),
                   'steps': [], 'status': 'not_run', 'semantic_review': 'pending'}
            report['results'].append(row)
            if case['id'] in {'S0-26', 'S0-27', 'S0-29'}:
                row['reason'] = 'Server operation: requires separate consent/outbox/B2B protocol.'
                save()
                continue
            browser = Browser(tls, base_url=args.base_url)
            try:
                assert browser.request('/demo/')[0] == 200
                code, body, _ = browser.request('/api/chat/start/', {}, True)
                assert code == 200, f'start HTTP {code}'
                start = json.loads(body)
                path = f"/api/chat/{start['conversation_id']}/messages/"
                ident = case['id']
                initial = None
                if ident in {'S0-03', 'S0-04', 'S0-23'}:
                    initial = 'Квартира до 13 млн, желательно выше пятого'
                elif ident in {'S0-10', 'S0-11', 'S0-14', 'S0-15'}:
                    initial = 'Нужна квартира от 100 квадратных метров' if ident == 'S0-15' else 'Подбери двухкомнатную до 15 миллионов'
                if initial:
                    result, step = send(browser, path, initial)
                    row['steps'].append(step)
                    if ident in {'S0-10', 'S0-11'}:
                        cards = result['messages'][-1]['metadata'].get('cards', [])
                        assert cards, 'no cards for selection'
                        _, step = send(browser, path, action='select_apartment', apartment_id=cards[0]['id'])
                        row['steps'].append(step)
                inputs = case.get('inputs', [s['text'] for s in case['steps']] if 'steps' in case else [case.get('input')])
                if ident in {'S0-12', 'S0-13'}:
                    fixtures = json.loads((ROOT / 'docs/sprint8-state.json').read_text(encoding='utf-8'))['excluded_examples']
                    excluded = fixtures['sold' if ident == 'S0-12' else 'parking']
                    assert excluded and browser.request(f'/api/apartments/{excluded}/')[0] == 404
                    inputs = [inputs[0] + f'. ID объекта {excluded}']
                    row['excluded_id'] = excluded
                for index, text in enumerate(inputs):
                    result, step = send(browser, path, text)
                    row['steps'].append(step)
                    assert not result.get('lead_id'), 'text created a lead'
                    assert not result['context']['contact']['consent'], 'text recorded consent'
                    if 'steps' in case:
                        expected = case['steps'][index]
                        for key, value in expected['expected_context'].items():
                            actual = result['context']
                            for part in key.split('.'):
                                actual = actual.get(part) if isinstance(actual, dict) else None
                            assert actual == value, 'context mismatch: ' + key
                        assert bool(step['metadata'].get('cards')) == expected['expect_cards'], 'cards mismatch'
                assert Browser(tls, base_url=args.base_url).request(path)[0] == 404, 'visitor isolation'
                assert browser.request(path)[0] == 200, 'history restore'
                row['status'] = 'recorded' if all(s['metadata'].get('type') != 'llm_error' for s in row['steps']) else 'failed'
            except Exception as error:
                row['status'] = 'failed'
                row['error_type'] = type(error).__name__
                # No response bodies, tokens, contacts or URLs in error output.
            save()
            print(f"{case['id']}: {row['status']}", flush=True)
            time.sleep(3)  # Respect the deployment's per-IP message quota.
    finally:
        save()
    return any(row['status'] == 'failed' for row in report['results'])


if __name__ == '__main__':
    raise SystemExit(main())
