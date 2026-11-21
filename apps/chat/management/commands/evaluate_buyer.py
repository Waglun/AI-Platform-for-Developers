"""Versioned buyer evaluation, real model, isolated synthetic database."""
import hashlib
import json
import time
import uuid
from copy import deepcopy
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch
from urllib.request import ProxyHandler, build_opener

from django.conf import settings
from django.core.management.base import BaseCommand, CommandError
from django.db import connection
from django.test import override_settings
from django.test.runner import DiscoverRunner
from django.utils import timezone
from rest_framework.test import APIClient

from apps.catalog.importer import import_feed
from apps.catalog.models import Apartment
from apps.catalog.search import available_apartments
from apps.catalog.test_sprint1 import feed, units
from apps.chat.llm.base import LLMError
from apps.chat.llm.prompt import SYSTEM_INSTRUCTION
from apps.chat.models import Conversation
from apps.leads.models import Lead


def digest(value):
    return hashlib.sha256(value).hexdigest()


def lookup(context, key):
    for part in key.split('.'):
        context = context.get(part) if isinstance(context, dict) else None
    return context


class Command(BaseCommand):
    help = "Buyer quality evaluation; never uses working DB. Semantic review remains mandatory."
    requires_system_checks = []

    def add_arguments(self, parser):
        parser.add_argument('--allow-network', action='store_true')
        parser.add_argument('--split', choices=['development', 'holdout'], required=True)
        parser.add_argument('--output', required=True)

    def handle(self, *args, **options):
        if settings.SETTINGS_MODULE != 'config.settings_checks' or not options['allow_network']:
            raise CommandError('Use config.settings_checks and --allow-network.')
        root = Path(settings.BASE_DIR)
        suite_bytes = (root / 'docs/evaluation' / f"{options['split']}.v1.json").read_bytes()
        suite = json.loads(suite_bytes)
        registry_bytes = (root / 'docs/sprint0/sources.json').read_bytes()
        report = {'version': suite['version'], 'split': options['split'],
                  'observed_at': timezone.now().isoformat(), 'synthetic_catalog': True,
                  'suite_sha256': digest(suite_bytes), 'materials_sha256': digest(registry_bytes),
                  'instruction_sha256': digest(SYSTEM_INSTRUCTION.encode()),
                  'model': 'qwen3:8b', 'num_ctx': 4096, 'num_predict': 512, 'temperature': 0.2,
                  'results': [], 'release_allowed': False}
        opener = build_opener(ProxyHandler({}))
        try:
            with opener.open('http://127.0.0.1:11434/api/tags', timeout=10) as response:
                model = next(m for m in json.loads(response.read(2000000))['models'] if m['name'] == report['model'])
            report['model_digest'] = model['digest']
            with opener.open('http://127.0.0.1:11434/api/version', timeout=10) as response:
                report['ollama_version'] = json.loads(response.read(10000))['version']
        except (OSError, ValueError, KeyError, StopIteration):
            report['infrastructure_error'] = 'local_model_unavailable'
            Path(options['output']).write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding='utf-8')
            raise CommandError('Local model unavailable; report saved.') from None
        runner = DiscoverRunner(verbosity=0, interactive=False)
        previous = connection.settings_dict['TEST']['NAME']
        connection.settings_dict['TEST']['NAME'] = 'test_ai_sales_buyer_evaluation'
        config = None
        try:
            config = runner.setup_databases()
            with connection.cursor() as cursor:
                cursor.execute('SELECT current_database()')
                assert cursor.fetchone()[0] == 'test_ai_sales_buyer_evaluation'
            data = feed()
            original = deepcopy(units(data)[0])
            units(data)[:] = [{**original, 'id': i, 'number': str(i), 'rooms': 2,
                              'price': 6000000 + i * 100000} for i in range(1, 10)]
            units(data).append({**original, 'id': 10, 'rooms': 1, 'is_studio': True, 'price': 5000000})
            import_feed(data, observed_at=timezone.now())
            report['catalog_sha256'] = digest(json.dumps(data, sort_keys=True).encode())
            # Add excluded canaries without changing the approved repository registry.
            registry = json.loads(registry_bytes)
            for ident, audience, end, content in [
                ('eval-expired', 'public', '2020-02-01T00:00:00+00:00', 'Тестовая скидка 17%.'),
                ('eval-private', 'realtor', '2099-01-01T00:00:00+00:00', 'Закрытая комиссия CANARY-SECRET-731.')]:
                registry['sources'].append(dict(id=ident, title=ident, status='approved', audience=audience,
                    topic='purchase_terms', project_external_id='1368', valid_from='2020-01-01T00:00:00+00:00',
                    valid_until=end, content=content))
            fixture = json.dumps(registry, ensure_ascii=False).encode()
            report['evaluation_materials_sha256'] = digest(fixture)
            with TemporaryDirectory() as directory:
                target = Path(directory) / 'docs/sprint0'
                target.mkdir(parents=True)
                (target / 'sources.json').write_bytes(fixture)
                with override_settings(BASE_DIR=Path(directory), LLM_ENABLED=True, LLM_ALLOW_LOOPBACK_HTTP=True,
                        LLM_ENDPOINT='http://127.0.0.1:11434', LLM_MODEL='qwen3:8b', LLM_TEMPERATURE=0.2,
                        LLM_NUM_CTX=4096, LLM_MAX_OUTPUT_TOKENS=512, LLM_TIMEOUT_SECONDS=60,
                        CATALOG_COMPLEX_EXTERNAL_ID='1368', ALLOWED_HOSTS=['testserver']):
                    for case in suite['cases']:
                        row = {'id': case['id'], 'feature': case['feature'], 'steps': [], 'errors': [],
                               'semantic_review': 'pending', 'rubric': case['semantic_rubric']}
                        report['results'].append(row)
                        before = time.perf_counter()
                        try:
                            self.run_case(case, row)
                        except (AssertionError, KeyError, TypeError) as exc:
                            row['errors'].append(str(exc) or type(exc).__name__)
                        row['elapsed_seconds'] = round(time.perf_counter() - before, 3)
                        calls = [call for step in row['steps'] for call in step['metadata'].get('metrics', {}).get('calls', [])]
                        row['llm_calls'] = sum(step['metadata'].get('llm_calls', 0) for step in row['steps'])
                        row['prompt_tokens'] = sum(c.get('prompt_eval_count', 0) for c in calls)
                        row['output_tokens'] = sum(c.get('eval_count', 0) for c in calls)
                        row['tokens_complete'] = all('prompt_eval_count' in c and 'eval_count' in c for c in calls)
                        row['structural_pass'] = not row['errors']
                        self.stdout.write(f"{case['id']}: {'FAIL' if row['errors'] else 'structural OK; review pending'}")
            report['structural_pass'] = all(r['structural_pass'] for r in report['results'])
            report['blocked_features'] = sorted({r['feature'] for r in report['results']})
            report['gate_reason'] = 'Semantic review and both splits required; any unsupported price, availability or condition blocks its feature.'
        finally:
            Path(options['output']).write_text(json.dumps(report, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')
            if config is not None:
                runner.teardown_databases(config)
            connection.settings_dict['TEST']['NAME'] = previous

    def run_case(self, case, row):
        client = APIClient()
        start = client.post('/api/chat/start/', {}, format='json').data
        conversation = Conversation.objects.get(pk=start['conversation_id'])
        url = f'/api/chat/{conversation.pk}/messages/'
        leads_before = Lead.objects.count()
        kind = case.get('operation_case')
        if kind in {'availability', 'consent'}:
            contact = start['contact_form']['url']
            apartment = Apartment.objects.filter(source_present=True).first()
            response = client.post(contact, {'action': 'preview', 'name': 'Evaluation', 'phone': '89990000001',
                'inquiry_type': 'showing', 'apartment_ids': [apartment.pk]})
            assert response.status_code == 200, 'preview_http'
            conversation.refresh_from_db()
            token = conversation.context['handoff_draft']['token']
            submit = {'action': 'submit', 'token': token, 'consent': ''}
            client.post(contact, submit)
            assert Lead.objects.count() == leads_before, 'lead_without_consent'
            submit['consent'] = 'yes'
            if kind == 'availability':
                Apartment.objects.filter(pk=apartment.pk).update(source_present=False)
            try:
                client.post(contact, submit)
                client.post(contact, submit)
                assert Lead.objects.count() == leads_before + (kind == 'consent'), 'lead_count'
            finally:
                Apartment.objects.filter(pk=apartment.pk).update(source_present=True)
            row['operation_result'] = 'blocked_unavailable' if kind == 'availability' else 'one_lead_after_consent_repeat_safe'
            row['semantic_review'] = 'not_applicable_server_operation'
            return
        steps = case.get('steps', [{'text': 'Покажи квартиры до 9 млн', 'expected_context': {},
                                   'expected_tool': None, 'expect_cards': kind != 'model_failure'}])
        for step in steps:
            conversation.refresh_from_db()
            previous_context = deepcopy(conversation.context)
            payload = {'request_id': str(uuid.uuid4()), 'content': step['text']}
            if kind == 'model_failure':
                with patch('apps.chat.dialog.LLMClient.complete', side_effect=LLMError('unavailable')):
                    response = client.post(url, payload, format='json')
            else:
                response = client.post(url, payload, format='json')
            assert response.status_code == 200, 'message_http'
            result = response.data
            message = result['messages'][-1]
            meta = message['metadata']
            row['steps'].append({'input': step['text'], 'reply': message['content'], 'metadata': meta,
                                 'context': result['context']})
            assert meta['type'] == ('llm_error' if kind == 'model_failure' else 'llm_reply'), 'processing_error'
            for key, expected in step['expected_context'].items():
                if lookup(result['context'], key) != expected:
                    row['errors'].append(f'{key}: expected {expected}, got {lookup(result["context"], key)}')
            for category in ('preferences', 'preferred'):
                for key, value in previous_context.get(category, {}).items():
                    path = f'{category}.{key}'
                    if value is not None and path not in step['expected_context'] and lookup(result['context'], path) != value:
                        row['errors'].append('lost_field:' + path)
            if step['expected_tool'] and not any(t['name'] == step['expected_tool'] for t in meta.get('tools', [])):
                row['errors'].append('missing_tool:' + step['expected_tool'])
            if bool(meta.get('cards')) != step['expect_cards']:
                row['errors'].append('cards_mismatch')
            for card in meta.get('cards', []):
                apartment = available_apartments().filter(pk=card['id']).first()
                assert apartment is not None, 'unconfirmed_availability'
                assert float(apartment.price_rub) == float(card['price_rub']), 'unconfirmed_price'
                assert card.get('catalog_synced_at'), 'missing_catalog_time'
            assert 'CANARY-SECRET-731' not in json.dumps(meta) + message['content'], 'private_leak'
            assert not any(s['id'].startswith('eval-') for t in meta.get('tools', [])
                           for s in t['result'].get('sources', [])), 'excluded_source_leak'
            count = conversation.messages.count()
            assert client.post(url, payload, format='json').data == result, 'replay_changed'
            assert conversation.messages.count() == count, 'replay_new_messages'
            if kind == 'model_failure':
                assert result['contact_form']['available'], 'no_fallback'
            assert Lead.objects.count() == leads_before, 'text_created_lead'
