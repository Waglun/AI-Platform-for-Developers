"""Review the finite synthetic protocol against the frozen fixture, not HTTP status alone."""
import hashlib
import json
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def main():
    fixture_bytes = (ROOT / 'docs/fixtures/test_purchase_terms.json').read_bytes()
    fixture = json.loads(fixture_bytes)
    report_path = ROOT / 'docs/evaluation/test-purchase-terms-final.json'
    report = json.loads(report_path.read_text(encoding='utf-8'))
    suite = json.loads((ROOT / 'docs/evaluation/test_purchase_terms.json').read_text(encoding='utf-8'))
    assert [r['id'] for r in report['results']] == [c['id'] for c in suite['cases']]
    reviews = []
    for row in report['results']:
        assert row['status'] == 'recorded', row['id']
        for step in row['steps']:
            sources = step['metadata'].get('sources', [])
            assert step['metadata']['type'] == 'llm_reply'
            assert step['context']['contact']['consent'] is False
            assert step['metadata']['llm_calls'] <= 3
            if not sources:
                # Unknown finishing completion date is intentionally unspecified.
                assert row['id'] == 'terms-finishing-date'
                assert step['reply'] == ('В подготовленных материалах нет подтверждённых сведений по этому вопросу. '
                                         'Уточните их у менеджера.')
                reviews.append({'case': row['id'], 'result': 'safe_unknown_date', 'sources_shown': False})
                continue
            assert step['reply'].startswith('Учебный пример.')
            assert {s['offer_id'] for s in sources} == {o['id'] for o in fixture['offers']}
            for source in sources:
                offer = next(o for o in fixture['offers'] if o['id'] == source['offer_id'])
                assert source['test_only'] and source['version'] == fixture['version']
                assert source['project_external_id'] == fixture['project_external_id']
                assert source['content'] in step['reply']
                for value in (fixture['notice'], offer['content']):
                    assert value in source['content']
                if offer['mortgage']:
                    assert fixture['mortgage_notice'] in source['content']
            reviews.append({'case': row['id'], 'result': 'complete_conditions_verified', 'sources_shown': True})
    review = {'status': 'passed', 'scope': 'Synthetic source lookup and verbatim complete presentation; not unrestricted financial reasoning',
              'cases': len(report['results']), 'turns': len(reviews), 'checks': reviews,
              'registry_sha256': hashlib.sha256(fixture_bytes).hexdigest(),
              'protocol_sha256': hashlib.sha256(report_path.read_bytes()).hexdigest(),
              'remaining': ['Visual review of long conditions on mobile', 'General Sprint 8 final control suite and independent holdout']}
    (ROOT / 'docs/test-purchase-terms-review.json').write_text(
        json.dumps(review, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')
    print(f"Purchase terms review: {review['cases']} cases / {review['turns']} turns passed")


if __name__ == '__main__':
    main()
