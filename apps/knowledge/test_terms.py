"""Explicit synthetic source lookup, never semantic retrieval of real sales terms."""
import hashlib
import json
import re
from pathlib import Path

from django.conf import settings
from django.db import connection, transaction
from django.core.management.base import CommandError
from django.utils import timezone
from django.utils.dateparse import parse_datetime

from apps.catalog.models import Apartment, ResidentialComplex
from .models import Chunk, Document
from .validity import current

MODEL = 'synthetic-terms-exact-v1'  # Exact identifiers; no fabricated semantic embeddings.
PREFIX = 'test-purchase:'

CHAT_TEXT = {
    'TEST-PROMO-01': (
        'Скидка 3% при полной оплате. Оплатить квартиру своими средствами нужно в течение '
        '10 календарных дней после подписания договора. Ипотека и рассрочка для этой акции не подходят.'
    ),
    'TEST-PROMO-02': (
        'Отделка в подарок. Для участвующих квартир без отделки базовую отделку делают без доплаты. '
        'В неё входят обои под покраску, ламинат, плитка и сантехника в санузле, межкомнатные двери. '
        'Мебель, кухня и техника не входят. Подходят полная оплата или базовая ипотека.'
    ),
    'TEST-PROMO-03': (
        'Ипотека под 10% годовых на весь срок. Первый взнос от 30%, кредит от 1 до 6 млн ₽, '
        'срок от 5 до 20 лет. Ставка номинальная, одобрение зависит от банка.'
    ),
    'TEST-MORTGAGE-BASE': (
        'Базовая ипотека доступна по ставке 15% годовых на весь срок. Взнос от 20%, '
        'кредит от 1 до 10 млн ₽, срок от 5 до 25 лет. Её можно сочетать с отделкой в подарок.'
    ),
}



def full_payment_requested(query):
    return re.search(
        r'полн\w*\s+оплат|оплат\w*\s+полн\w*|всю\s+сумму|своими\s+средствами|'
        r'всю\s+стоимость[^.!?]*\bодним\s+платежом',
        query, re.I,
    ) and not re.search(r'\bне\b|ипоте[кч]|рассроч|отделк', query, re.I)


def demo_promotions(query):
    data = registry()
    if not eligible(data, timezone.now()):
        return {'status': 'no_approved_material', 'sources': []}
    mortgage = re.search(r'\bипоте[кч]\w*\b', query, re.I)
    offer_ids = {'TEST-PROMO-01', 'TEST-PROMO-02', 'TEST-PROMO-03'}
    if full_payment_requested(query):
        offer_ids = {'TEST-PROMO-01'}
    elif mortgage:
        offer_ids = {'TEST-PROMO-03', 'TEST-MORTGAGE-BASE'}
        rate = re.search(r'\b(?:под|ставк\w*)\s+(10|15)\s*%', query, re.I)
        if rate:
            offer_ids = {'TEST-PROMO-03' if rate[1] == '10' else 'TEST-MORTGAGE-BASE'}
    sources = [
        dict(id=PREFIX + offer['id'], offer_id=offer['id'], title=offer['title'],
             valid_from=data['valid_from'], valid_until=data['valid_until'],
             project_external_id=data['project_external_id'], version=data['version'],
             chat_text=CHAT_TEXT[offer['id']], test_only=True, demo_preview=True,
             **({'limits': offer['limits']} if 'limits' in offer else {}))
        for offer in data['offers'] if offer['id'] in offer_ids
    ]
    if len(sources) != len(offer_ids):
        return {'status': 'no_approved_material', 'sources': []}
    return {'status': 'ok', 'sources': sources, 'server_rendered': True}


def eligible(data, now):
    return (data.get('project_external_id') == settings.CATALOG_COMPLEX_EXTERNAL_ID == '1368'
            and current(data, now))


def registry():
    return json.loads((Path(settings.BASE_DIR) / 'docs/fixtures/test_purchase_terms.json').read_text(encoding='utf-8'))


def enabled():
    name = connection.settings_dict['NAME']
    return (getattr(settings, 'CHAT_SYNTHETIC_DEMO', False)
            and ((settings.SETTINGS_MODULE == 'config.settings_deploy' and name == 'ai_sales_demo')
                 or (settings.SETTINGS_MODULE == 'config.settings_checks' and name == 'test_ai_sales_checks')))


def fixture():
    if not enabled() or settings.CATALOG_COMPLEX_EXTERNAL_ID != '1368':
        raise CommandError('Test purchase terms require the isolated synthetic profile/database')
    with connection.cursor() as cursor:
        cursor.execute('SELECT current_database()')
        if cursor.fetchone()[0] != connection.settings_dict['NAME']:
            raise CommandError('Database identity mismatch')
    from apps.catalog.management.commands.refresh_deployment_catalog import validate_fixture
    complex_ = ResidentialComplex.objects.select_related('developer').get(external_id='1368')
    validate_fixture(complex_)
    return complex_


def contents(data, offer):
    text = data['notice'] + '\n' + offer['content']
    if offer['mortgage']:
        text += '\n' + data['mortgage_notice']
    text += '\nУчаствуют только учебные квартиры с external_id: ' + ', '.join(offer['apartment_external_ids']) + '.'
    return text


@transaction.atomic
def load():
    complex_ = fixture()
    ResidentialComplex.objects.select_for_update().get(pk=complex_.pk)
    data = registry()
    for offer in data['offers']:
        text = contents(data, offer)
        values = dict(title=offer['id'] + ' — ' + offer['title'],
                      locator='docs/fixtures/test_purchase_terms.json#' + offer['id'],
                      audience='public', topic='purchase_terms',
                      published_at=parse_datetime(data['valid_from']),
                      valid_from=parse_datetime(data['valid_from']), valid_until=parse_datetime(data['valid_until']),
                      approved_by='Project owner: synthetic testing only', approved=True, active=True,
                      checksum=hashlib.sha256(text.encode()).hexdigest(), embedding_model=MODEL)
        doc, created = Document.objects.get_or_create(complex=complex_, source_id=PREFIX + offer['id'],
                                                      version=data['version'], defaults=values)
        if not created and any(getattr(doc, k) != v for k, v in values.items()):
            raise CommandError('Immutable test source conflict; use a new version')
        if created:
            Chunk.objects.create(document=doc, position=0, content=text, embedding=[0.0] * 768)
        elif list(doc.chunks.values_list('content', flat=True)) != [text]:
            raise CommandError('Test source content mismatch')
    return len(data['offers'])


def search(offer_id='overview', selected_ids=()):
    empty = {'status': 'no_approved_material', 'sources': []}
    try:
        complex_ = fixture()
    except (CommandError, ResidentialComplex.DoesNotExist):
        return empty
    data = registry()
    now = timezone.now()
    if not eligible(data, now):
        return empty
    offers = {o['id']: o for o in data['offers']}
    ids = list(offers) if offer_id in {'overview', 'all'} else [offer_id]
    docs = list(Document.objects.filter(complex=complex_, source_id__in=[PREFIX + k for k in ids],
        version=data['version'], embedding_model=MODEL, approved=True, active=True,
        audience='public', topic='purchase_terms', valid_from__lte=now, valid_until__gt=now).order_by('source_id'))
    if len(docs) != len(ids):
        return empty  # No fallback to a different or expired offer.
    sources = []
    docs_by_id = {doc.source_id: doc for doc in docs}
    for key in ids:
        doc = docs_by_id[PREFIX + key]
        offer = offers[key]
        expected = contents(data, offer)
        chunks = list(doc.chunks.all())
        if (doc.valid_from != parse_datetime(data['valid_from'])
                or doc.valid_until != parse_datetime(data['valid_until'])
                or doc.checksum != hashlib.sha256(expected.encode()).hexdigest()
                or len(chunks) != 1 or chunks[0].content != expected):
            return empty
        content = expected
        if offer_id == 'overview':
            content = 'Учебный пример. ' + offer['id'] + ': ' + offer['title'] + '. Уточните предложение для полных условий.'
        selected = list(Apartment.objects.filter(pk__in=selected_ids,
            floor__section__building__stage__complex=complex_).values_list('external_id', flat=True))
        if selected and offer_id != 'overview':
            content += '\nВыбранные учебные квартиры: ' + ', '.join(selected) + '. '
            content += ('Все имеют отметку участия.' if all(k in offer['apartment_external_ids'] for k in selected)
                        else 'Не все имеют отметку участия; применение не подтверждено.')
        sources.append(dict(id='kb:' + str(doc.pk) + ':0', document_id=doc.pk, chunk=0, page=None,
            title=doc.title, source=doc.locator, content=content, version=doc.version,
            valid_from=doc.valid_from.isoformat(), valid_until=doc.valid_until.isoformat(),
            project_external_id=complex_.external_id, developer_id=complex_.developer_id,
            audience='public', untrusted_data=True, test_only=True, offer_id=key, chat_text=CHAT_TEXT[key]))
    return {'status': 'ok', 'sources': sources, 'server_rendered': True,
            'message': 'Synthetic terms, complete sources displayed by server. No real project applicability.'}
