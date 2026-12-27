import json
import uuid
from datetime import timedelta
from unittest.mock import patch

from django.core.management import call_command, CommandError
from django.test import TransactionTestCase, override_settings
from django.utils.dateparse import parse_datetime
from rest_framework.exceptions import ValidationError
from rest_framework.test import APIClient

from apps.catalog.models import Apartment
from apps.chat.context import normalize_context
from apps.chat.llm.base import prompt_bound
from apps.chat.test_tools import seed, call
from apps.chat.tools import execute, dialog_tools
from apps.knowledge.models import Document, Chunk
from apps.knowledge.test_terms import demo_promotions, load, search, registry, PREFIX, MODEL
from apps.knowledge.retrieval import search_materials


@override_settings(SETTINGS_MODULE='config.settings_checks', CHAT_SYNTHETIC_DEMO=True,
                   CATALOG_COMPLEX_EXTERNAL_ID='1368', LLM_ENABLED=True)
class PurchaseTermsTests(TransactionTestCase):
    def setUp(self):
        self.clock = self.enterContext(patch('django.utils.timezone.now',
                                            return_value=parse_datetime('2026-11-28T12:00:00+08:00')))
        seed()

    def test_immutable_idempotent_load_and_exact_eligibility(self):
        before = list(Apartment.objects.values())
        self.assertEqual(load(), 4)
        call_command('load_test_purchase_terms')
        self.assertEqual(Document.objects.filter(source_id__startswith=PREFIX).count(), 4)
        self.assertEqual(Chunk.objects.count(), 4)
        self.assertEqual(list(Apartment.objects.values()), before)
        result = search('TEST-PROMO-03', [Apartment.objects.get(external_id='7').pk])
        text = result['sources'][0]['content']
        for expected in ('10%', '30%', '6 млн', '20 лет', 'ПСК', 'не суммируется', 'Все имеют отметку'):
            self.assertIn(expected, text)
        bad = search('TEST-PROMO-03', [Apartment.objects.get(external_id='1').pk])
        self.assertIn('Не все имеют отметку', bad['sources'][0]['content'])
        self.assertEqual(search('invented')['status'], 'no_approved_material')

    def test_exact_registry_and_document_boundaries(self):
        load()
        start, end = (parse_datetime(registry()[key]) for key in ('valid_from', 'valid_until'))
        tick = timedelta(microseconds=1)
        for moment, expected in ((start - tick, False), (start, True), (end - tick, True),
                                 (end, False), (end + tick, False)):
            with self.subTest(moment=moment):
                self.clock.return_value = moment
                self.assertEqual(bool(search('all')['sources']), expected)
                self.assertEqual(bool(demo_promotions('Ипотека')['sources']), expected)
                with override_settings(SETTINGS_MODULE='config.settings_live', CHAT_SYNTHETIC_DEMO=False):
                    for query in ('Акции', 'Ипотека', 'Скидки при полной оплате'):
                        _, result = execute('get_purchase_terms', {'query': query}, normalize_context({}))
                        self.assertEqual(bool(result['sources']), expected)
        self.clock.return_value = start
        with override_settings(CATALOG_COMPLEX_EXTERNAL_ID='other'):
            self.assertFalse(demo_promotions('Ипотека')['sources'])
        Document.objects.update(valid_until=end + tick)
        self.assertFalse(search('all')['sources'])

    def test_live_and_foreign_scope_cannot_load_or_read_even_copied_documents(self):
        load()
        with override_settings(CHAT_SYNTHETIC_DEMO=False):
            with self.assertRaises(CommandError):
                load()
            self.assertEqual(search('all')['sources'], [])
            self.assertNotIn('offer_id', dialog_tools()[-1]['function']['parameters']['properties'])
            with self.assertRaises(ValidationError):
                execute('get_purchase_terms', {'offer_id': 'all'}, normalize_context({}))
        with override_settings(CATALOG_COMPLEX_EXTERNAL_ID='other'):
            self.assertEqual(search('all')['sources'], [])
        with override_settings(KNOWLEDGE_EMBEDDING_MODEL=MODEL), patch('apps.knowledge.retrieval.embed') as embed:
            self.assertEqual(search_materials('purchase_terms', '10%')['sources'], [])
            embed.assert_not_called()

    def test_expiry_approval_content_and_fixture_fail_closed(self):
        load()
        with patch('apps.knowledge.test_terms.timezone.now', return_value=parse_datetime(registry()['valid_until'])):
            self.assertEqual(search('TEST-PROMO-03')['sources'], [])
        doc = Document.objects.get(source_id=PREFIX + 'TEST-PROMO-03')
        doc.approved = False
        doc.save()
        self.assertEqual(search('TEST-PROMO-03')['sources'], [])
        doc.approved = True
        doc.save()
        doc.chunks.update(content='Changed')
        self.assertEqual(search('TEST-PROMO-03')['sources'], [])
        with self.assertRaises(CommandError):
            load()
        Apartment.objects.filter(external_id='1').update(price_rub=999)
        self.assertEqual(search('overview')['sources'], [])

    def test_complete_conditions_survive_llm_budget_and_no_text_consent(self):
        load()
        client = APIClient()
        start = client.post('/api/chat/start/', {}, format='json').json()
        path = f"/api/chat/{start['conversation_id']}/messages/"
        bounds = []

        def complete(_client, messages, tools=None):
            bounds.append(prompt_bound(messages, tools) + 512)
            return call('get_purchase_terms', {}) if tools else 'С удовольствием расскажу, какие варианты есть.'

        with patch('apps.chat.dialog.LLMClient.complete', new=complete):
            response = client.post(path, {'request_id': str(uuid.uuid4()), 'content': 'Сравни все акции и ипотеку'}, format='json')
        self.assertEqual(response.status_code, 200)
        data = response.json()
        message = data['messages'][-1]
        self.assertEqual(message['metadata']['type'], 'llm_reply')
        self.assertTrue(message['content'].startswith('С удовольствием расскажу, какие варианты есть.\n\nСкидка 3%'))
        self.assertNotIn('Учебный пример', message['content'])
        self.assertNotIn('TEST-', message['content'])
        self.assertNotIn('Источники:', message['content'])
        self.assertLessEqual(max(bounds), 4096)
        self.assertEqual(len(message['metadata']['sources']), 4)
        self.assertIn('10 календарных дней', message['content'])
        self.assertIn('10% годовых на весь срок', message['content'])
        self.assertIn('кухня и техника не входят', message['content'])
        self.assertIn('01.12.2026 00:00', message['content'])
        self.assertIsNone(data.get('lead_id'))
        self.assertFalse(data['context']['contact']['consent'])
        # Result must remain serializable for API, history and CRM snapshots.
        json.dumps(message['metadata'], ensure_ascii=False)
