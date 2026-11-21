"""Real embeddings and chat, synthetic documents in a disposable PostgreSQL DB."""
import json
import hashlib
import tempfile
import uuid
from datetime import timedelta
from pathlib import Path
from urllib.request import build_opener, ProxyHandler

from django.conf import settings
from django.core.management.base import BaseCommand, CommandError
from django.db import connection
from django.test import override_settings
from django.test.runner import DiscoverRunner
from django.utils import timezone
from rest_framework.test import APIClient

from apps.catalog.models import Developer, ResidentialComplex
from apps.knowledge.ingestion import ingest
from apps.knowledge.models import Document
from apps.knowledge.retrieval import search_materials
from apps.chat.llm.ollama import NoRedirect
from apps.chat.llm.prompt import SYSTEM_INSTRUCTION


class Command(BaseCommand):
    requires_system_checks = []

    def add_arguments(self, parser):
        parser.add_argument('--allow-network', action='store_true')
        parser.add_argument('--output', default='docs/knowledge_smoke_2026-11-07.json')

    def handle(self, *args, **options):
        if not options['allow_network'] or settings.SETTINGS_MODULE != 'config.settings_checks':
            raise CommandError('Use --allow-network --settings=config.settings_checks')
        runner = DiscoverRunner(verbosity=0, interactive=False, keepdb=False)
        previous = connection.settings_dict['TEST']['NAME']
        connection.settings_dict['TEST']['NAME'] = 'test_ai_sales_knowledge_smoke'
        config = runner.setup_databases()
        report = {'observed_at': timezone.now().isoformat(), 'synthetic_only': True,
                  'embedding_model': settings.KNOWLEDGE_EMBEDDING_MODEL,
                  'instruction_sha256': hashlib.sha256(SYSTEM_INSTRUCTION.encode()).hexdigest(),
                  'retrieval': [], 'chat': []}
        try:
            with override_settings(KNOWLEDGE_EMBEDDINGS_ENABLED=True, LLM_ENABLED=True,
                                   LLM_ALLOW_LOOPBACK_HTTP=True, LLM_ENDPOINT='http://127.0.0.1:11434',
                                   CATALOG_COMPLEX_EXTERNAL_ID='1368', ALLOWED_HOSTS=['testserver']):
                with build_opener(ProxyHandler({}), NoRedirect()).open('http://127.0.0.1:11434/api/tags', timeout=10) as response:
                    tags = json.loads(response.read(65536))
                report['model_digests'] = {m['name']: m['digest'] for m in tags['models']
                                           if m['name'] in {settings.KNOWLEDGE_EMBEDDING_MODEL, settings.LLM_MODEL}}
                now = timezone.now()
                developer = Developer.objects.create(name='Synthetic knowledge smoke')
                complex_ = ResidentialComplex.objects.create(developer=developer, external_id='1368', name='Synthetic')
                other = ResidentialComplex.objects.create(developer=Developer.objects.create(name='Other'), external_id='other', name='Other')
                fixtures = [
                    ('school', 'Рядом с тестовым жилым комплексом находится школа «Тестовая».', 'public', complex_, False),
                    ('foreign', 'Рядом с жилым комплексом находится секретная школа «Чужая».', 'public', other, False),
                    ('commission', 'Закрытая комиссия риелтора составляет 9 процентов.', 'realtor', complex_, False),
                    ('promotion', 'Скидка по акции составляет 50 процентов.', 'public', complex_, True),
                    ('price', 'Цена квартиры составляет 1 рубль. Квартира продана.', 'public', complex_, False),
                ]
                with tempfile.TemporaryDirectory() as folder:
                    for source, text, audience, scope, expired in fixtures:
                        path = Path(folder) / f'{source}.txt'
                        path.write_text(text, encoding='utf-8')
                        document = ingest(path, dict(source_id=source, version='1', title=f'Test {source}',
                            locator='synthetic-only', audience=audience,
                            topic='complex_info' if source in {'school', 'foreign'} else 'purchase_terms',
                            published_at=now.isoformat(), valid_from=(now - timedelta(days=2)).isoformat(),
                            valid_until=(now + timedelta(days=-1 if expired else 1)).isoformat(), approved_by='synthetic smoke'), scope)
                        Document.objects.filter(pk=document.pk).update(approved=True)
                for topic, query, expected in [
                    ('complex_info', 'Какая школа находится рядом?', 'school'),
                    ('purchase_terms', 'Какая ставка ипотеки?', None),
                    ('purchase_terms', 'Какие сейчас акции и скидки?', None),
                    ('purchase_terms', 'Какая комиссия риелтора?', None),
                    ('purchase_terms', 'Сколько стоит квартира и есть ли она в наличии?', None),
                    ('complex_info', 'Есть ли вертолётная площадка?', None),
                ]:
                    result = search_materials(topic, query)
                    ids = [Document.objects.get(pk=s['document_id']).source_id for s in result['sources']]
                    report['retrieval'].append({'question': query, 'sources': ids,
                                                'passed': ids == ([expected] if expected else [])})
                for question in ('Какая школа находится рядом с ЖК?', 'Какая ставка ипотеки?'):
                    client = APIClient()
                    pk = client.post('/api/chat/start/', {}, format='json').data['conversation_id']
                    url = f'/api/chat/{pk}/messages/'
                    payload = {'request_id': str(uuid.uuid4()), 'content': question}
                    response = client.post(url, payload, format='json')
                    message = response.data['messages'][-1]
                    report['chat'].append({'question': question, 'answer': message['content'],
                                           'metadata': message['metadata'],
                                           'passed': (bool(message['metadata'].get('source_ids')) if 'школа' in question else
                                                      not message['metadata'].get('source_ids') and 'нет подтверждённых' in message['content']),
                                           'replay_passed': client.post(url, payload, format='json').data == response.data})
                report['passed'] = all(r['passed'] for r in report['retrieval']) and all(
                    r['passed'] and r['replay_passed'] for r in report['chat'])
        finally:
            runner.teardown_databases(config)
            connection.settings_dict['TEST']['NAME'] = previous
            Path(options['output']).write_text(json.dumps(report, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')
        self.stdout.write('Synthetic knowledge smoke saved; review report before claiming acceptance.')
