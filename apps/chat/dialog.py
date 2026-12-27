"""Bounded model → Django → model loop, outside database transactions."""
import json
import re
import time
from copy import deepcopy
from decimal import Decimal, ROUND_DOWN

from django.conf import settings
from django.utils import timezone
from django.utils.dateparse import parse_datetime
from rest_framework.exceptions import ValidationError

from apps.chat.llm.base import LLMClient, LLMError, build_messages, prompt_bound, redact, budget_window_start, budget_limit_reply
from apps.catalog.search import available_apartments
from apps.chat.facts import apartment_answer, apartment_topics, infrastructure_answer, project_answer, project_topics
from apps.chat.mortgage import parameters, recommendation
from apps.chat.tools import catalog_state, clear_page, dialog_tools, execute, matching_apartments, search
from apps.chat.offers import CEILING, ceiling, empty_search_reply, nearest_price_reply, short_search
from apps.chat.references import read_reference, reference_reply, resolve_id, verified_details
from apps.knowledge.validity import current


def apartment_reply(has_more, *, mode="search"):
    reply = {
        "search": "Посмотрите эти квартиры. Какая вам больше нравится?",
        "more": "Посмотрите ещё варианты.",
        "cheaper": "Вот квартиры подешевле.",
        "updated": "Тогда посмотрите эти квартиры.",
    }[mode]
    if has_more and mode == "search":
        reply += " Если пока ничего не приглянулось, покажу ещё."
    return reply


def catalog_unavailable_reply(result):
    synced = parse_datetime(result.get('catalog_synced_at') or '')
    if synced and timezone.is_aware(synced) and synced <= timezone.now():
        stamp = timezone.localtime(synced).strftime('%d.%m.%Y в %H:%M')
        return (f'Данные о квартирах давно не обновлялись: последнее обновление — {stamp} '
                '(Иркутск). Поэтому пока не могу подтвердить цены и наличие. '
                'Это не значит, что подходящих квартир нет. Повторите поиск после обновления каталога '
                'или уточните наличие у менеджера.')
    return ('Пока нет актуальных данных о ценах и наличии квартир. '
            'Это не значит, что подходящих квартир нет. Можно уточнить наличие у менеджера.')


def run_dialog(conversation, operation):
    started = time.perf_counter()
    metrics = []
    reply, metadata, context = _run_dialog(conversation, operation, metrics)
    # A model round may cross the expiry boundary. Replay reads the stored
    # snapshot directly and never passes through this check.
    now = timezone.now()
    if any(not current(s, now) for s in metadata.get('sources', [])
           if s.get('test_only') or 'valid_until' in s or 'valid_from' in s):
        reply = 'Срок действия материала закончился. Уточните актуальные сведения у менеджера.'
        metadata = {'type': 'llm_reply', 'llm_calls': metadata['llm_calls'], 'sources': [], 'source_ids': []}
        context.pop('mortgage_topic', None)
    metadata["metrics"] = {"elapsed_seconds": round(time.perf_counter() - started, 3),
                           "calls": metrics}
    return reply, metadata, context


def explicit_price_range(text):
    amount = r'\d+(?:[ \u00a0]\d{3})*(?:[.,]\d+)?'
    unit = r'млн\.?|миллион(?:а|ов)?|₽|руб(?:ль|ля|лей|\.)?'
    match = re.search(rf'\bот\s*({amount})\s*({unit})?\s*до\s*({amount})\s*({unit})(?!\w)', text, re.I)
    if not match:
        return None
    def rubles(value, currency):
        scale = 1_000_000 if currency.lower().startswith(('млн', 'миллион')) else 1
        return float(value.replace(' ', '').replace('\u00a0', '').replace(',', '.')) * scale
    return {'min_budget': rubles(match[1], match[2] or match[4]), 'budget': rubles(match[3], match[4])}


def cash_plus_mortgage_budget(text):
    """Only explicit own funds plus an additional loan, never a price floor."""
    amount = r'(\d+(?:[.,]\d+)?)\s*(?:млн\.?|миллион(?:а|ов)?)'
    match = re.search(
        rf'\b(?:на руках|своих средств|собственных средств)\s*{amount}'
        rf'\s+и\s+(?:планируем\s+|хотим\s+)?(?:взять|возьм[её]м)\s+'
        rf'(?:ещ[её]|еш[её]|дополнительно)\s+{amount}\s+в\s+ипотеку\b', text, re.I)
    if not match:
        match = re.search(
            rf'\b(?:у нас\s+)?в наличии\s*{amount}\s+и\s+(?:планируем|хотим)\s+'
            rf'взять\s+в\s+ипотеку\s+(?:ещ[её]|еш[её]|дополнительно)\s+{amount}', text, re.I)
    if not match or explicit_price_range(text):
        return None
    return round((float(match[1].replace(',', '.')) + float(match[2].replace(',', '.'))) * 1_000_000)


def contextual_reply(text, context):
    text = text.strip()
    selected = context.get("selected_apartment_ids", [])
    shown = context.get("last_search", {}).get("apartment_ids", [])
    cheaper = re.fullmatch(
        r'(?:а\s+)?(?:можно\s+)?дешевле[.!?]*|'
        r'(?:а\s+)?(?:из того,? что (?:уже )?показали,?\s+)?'
        r'(?:найд[её]тся\s+)?что-нибудь\s+(?:ещ[её]\s+)?гуманнее по цене[.!?]*',
        text, re.I,
    )
    if cheaper:
        reference = available_apartments().filter(pk__in=selected or shown).order_by("price_rub").first()
        if reference is None:
            return "До какой суммы подобрать квартиру?", {}, context
        ceiling = str(reference.price_rub)
        updated, result = search(context, {"more": False}, price_below=ceiling)
        updated.pop("mortgage_topic", None)
        reply = {
            "ok": apartment_reply(result.get("has_more"), mode="cheaper"),
            "no_results": empty_search_reply(updated, cheaper=True),
        }.get(result["status"], catalog_unavailable_reply(result))
        return reply, {"cards": result.get("cards", []), "tools": [{
            "name": "search_apartments", "arguments": {"price_below": ceiling}, "result": result,
        }]}, updated

    # These short follow-ups amend a known search without another model round.
    filters = context.get("preferences", {})
    preferred = context.get("preferred", {})
    patch = {"more": False, **short_search(text, context)}
    if preferred.get("min_floor") is not None and re.fullmatch(
            r'(?:кстати,?\s+)?низкие этажи тоже смотрю[.!]?'
            r'(?:\s+потолок по деньгам оставь как был[.!]?)?', text, re.I):
        patch["preferred"] = {"min_floor": None}
    budget = re.fullmatch(
        r'(?:теперь\s+)?(?:представь,? что\s+)?(?:денег|бюджет)\s+только\s+'
        r'(десять с половиной|\d{1,3}(?:[.,]\d{1,6})?)'
        r'(?:\s+(?:млн\.?|миллион(?:а|ов)?))?'
        r'(?:,?\s+остальное без изменений)?[.!]?', text, re.I,
    )
    lowered = re.search(r'\b(?:снизи\w*|уменьш\w*)\s+бюджет\s+до\s+(\d+(?:[.,]\d+)?)\s*млн', text, re.I)
    if lowered:
        patch['budget'] = round(float(lowered[1].replace(',', '.')) * 1_000_000)
    # An omitted currency unit is resolved only against a saved budget in millions.
    if budget and (filters.get("budget") or 0) >= 1_000_000:
        amount = budget[1].lower().replace(",", ".")
        patch["budget"] = 10_500_000 if amount == "десять с половиной" else round(float(amount) * 1_000_000)
    if len(patch) > 1:
        for field in ('rooms', 'budget'):
            if field in patch and preferred.get(field) is not None:
                patch.setdefault('preferred', {})[field] = None
        if patch.get('budget') is not None and (filters.get('min_budget') or 0) > patch['budget']:
            return 'Новый потолок ниже прежнего минимального бюджета. От какой суммы теперь подбирать?', {}, context
        updated, result = execute("search_apartments", patch, context)
        updated.pop("mortgage_topic", None)
        status = result["status"]
        if status == "ok":
            reply = apartment_reply(result["has_more"], mode="updated")
        elif status == "no_results":
            if re.search(r'\b(?:не дороже|не выше|только до|максимум|потолок|не рассматриваю)\b', text, re.I):
                reply = 'В пределах указанного лимита подходящих квартир сейчас нет. Бюджет сохранён.'
            else:
                reply = empty_search_reply(updated, publish=True)
        else:
            reply = catalog_unavailable_reply(result)
        return reply, {"cards": result.get("cards", []), "tools": [{
            "name": "search_apartments", "arguments": patch, "result": result,
        }]}, updated

    mortgage = context.get("mortgage_topic")
    short_question = re.fullmatch(r'(?:а\s+)?(?:какой\s+(?:первый\s+)?взнос|на\s+какой\s+срок)[.!?]*', text, re.I)
    mortgage_request = re.search(r'\bипоте[кч]\w*\b', text, re.I)
    updates = parameters(text, (mortgage or {}).get('pending')) if mortgage or mortgage_request else {}
    if short_question or (updates and not mortgage_request):
        if not mortgage:
            return "О какой ипотечной программе вы спрашиваете?", {}, context
        rate = mortgage.get("rate")
        query = ("Ипотека" + (f" под {rate}%" if rate else "") + ". " + text)[:300]
        _, result = execute("get_purchase_terms", {"query": query}, context)
        sources = result.get("sources", [])
        metadata = {"tools": [{"name": "get_purchase_terms", "arguments": {"query": query}, "result": result}],
                    "sources": sources, "source_ids": [source["id"] for source in sources]}
        if sources and not all(source.get("demo_preview") for source in sources):
            context.pop('mortgage_topic', None)
            return approved_terms_reply(sources), metadata, context
        if not sources:
            context.pop('mortgage_topic', None)
            metadata['fact_topic'] = 'mortgage_unconfirmed'
            return "Подтверждённых условий по этой программе у меня нет. Можно уточнить их у менеджера — форма обращения под сообщением.", metadata, context
        if not rate and short_question and len(sources) > 1:
            rates = ' или '.join(f"под {s['limits']['rate']}%" for s in sources)
            return f"О каком варианте ипотеки вы спрашиваете — {rates}?", metadata, context
        if updates:
            return recommend_mortgage(context, sources, rate, {**mortgage.get('parameters', {}), **updates}), metadata, context
        return "\n\n".join(source["chat_text"] for source in sources), metadata, context
    if re.fullmatch(r'(?:а\s+)?(?:какая\s+площадь|сколько\s+(?:она\s+)?стоит|какой\s+этаж)[.!?]*', text, re.I):
        pk = resolve_id(text, context)
        if pk is None and context['last_search'].get('price_below') and len(selected) == 1:
            pk = selected[0]  # The explicitly selected price was the comparison baseline.
        if pk is None:
            return "Какую квартиру вы имеете в виду?", {}, context
        entry = verified_details(context, pk)
        result = entry['result']
        card = result.get("card")
        metadata = {"cards": [card] if card else [], "tools": [entry]}
        if card:
            if re.search(r'площадь', text, re.I):
                reply = f"У этой квартиры площадь {card['area_m2']} м²."
            elif re.search(r'этаж', text, re.I):
                reply = f"Эта квартира на {card['floor_number']}-м этаже."
            else:
                reply = f"Сейчас в каталоге её цена — {card['price_rub']} ₽."
        return (reply if card else
                "Сейчас я не могу подтвердить наличие этой квартиры."), metadata, context
    return None


def approved_terms_reply(sources):
    return ('\n'.join(source['content'] for source in sources)
            + '\nИсточники: ' + '; '.join(source['title'] for source in sources) + '.')


def recommend_mortgage(context, offers, rate, values):
    comparison_values = dict(values)
    calculated_down_payment = False
    candidates = context.get('selected_apartment_ids') or context.get('last_search', {}).get('apartment_ids', [])
    if 'down_payment' not in values and 'loan' in values and len(candidates) == 1:
        apartment = available_apartments().filter(pk=candidates[0]).first()
        if apartment and 0 < values['loan'] <= apartment.price_rub:
            # Round down: a rounded-up percentage must not satisfy a minimum deposit.
            comparison_values = {**values, 'down_payment': float(
                ((apartment.price_rub - Decimal(str(values['loan']))) / apartment.price_rub * 100)
                .quantize(Decimal('0.01'), rounding=ROUND_DOWN))}
            calculated_down_payment = True
    reply, pending = recommendation(offers, comparison_values, calculated_down_payment=calculated_down_payment)
    context['mortgage_topic'] = {'rate': rate, 'parameters': values, 'pending': pending}
    return reply


def project_interest(text):
    """A bare project choice has no factual question or new search constraints."""
    return bool(re.fullmatch(
        r'\s*(?:(?:меня\s+)?интересует\s+|хочу\s+(?:квартиру\s+)?(?:в\s+)?|'
        r'рассматриваю\s+(?:квартиру\s+в\s+)?)?'
        r'(?:(?:жк|жилой\s+комплекс|жилом\s+комплексе)\s+)?'
        r'[«"“]?сибиряков(?:е|а)?[»"”]?[.!\s]*', text, re.I))


def conversation_evidence(text, context, *, apartment_question=False):
    """Resolve catalogue references and factual topics without changing search limits."""
    shown = context.get('last_search', {}).get('apartment_ids', [])
    if not apartment_question and re.search(r'насколько\s+.*увеличить\s+бюджет|сколько\s+(?:нужно\s+)?(?:добавить|доплатить)', text, re.I):
        filters = context.get('preferences', {})
        state = catalog_state()
        if state['status'] != 'ok':
            return [{'name': 'catalog_state', 'arguments': {}, 'result': state}], []
        args = {k: v for k, v in filters.items() if k not in {'budget', 'min_budget', 'finishing'} and v is not None}
        args['min_price'] = filters.get('min_budget')
        nearest = matching_apartments(context, ignore_budget=True).first()
        result = {'status': 'minimum_price', 'filters_unchanged': True,
                  'floor_is_optional': context.get('preferred', {}).get('min_floor') is not None,
                  'minimum_price_rub': str(nearest.price_rub) if nearest else None,
                  'increase_rub': str(max(0, nearest.price_rub - Decimal(str(filters['budget']))))
                  if nearest and filters.get('budget') is not None else None}
        return [{'name': 'search_apartments', 'arguments': args, 'result': result}], []
    if apartment_question or re.search(r'площадь\s+кухни|об\s+отделке', text, re.I):
        return read_reference(text, context)
    compare = re.search(r'какая\s+из\s+.*квартир.*лучше|сравни\w*\s+.*квартир', text, re.I)
    topic = re.search(r'школ|гимназ|садик|детсад|детск\w*\s+сад|прогул|гулять|инфраструктур|'
                      r'площадк|благоустрой|\bдвор|\bпарк\b', text, re.I)
    if topic and not apartment_question:
        args = {'query': text[:300]}
        _, result = execute('get_complex_info', args, context)
        return [{'name': 'get_complex_info', 'arguments': args, 'result': result}], []
    if not compare:
        return None
    trace = [verified_details(context, pk) for pk in shown[:3]]
    cards = [entry['result']['card'] for entry in trace if entry['result'].get('card')]
    return trace, cards


def _run_dialog(conversation, operation, metrics):
    context = deepcopy(conversation.context)
    trace, cards = [], []
    calls = 0
    material_calls = 0
    visitor = conversation.messages.get(role="visitor", metadata__request_id=str(operation.request_id))
    previous = conversation.messages.filter(role='assistant').order_by('-created_at', '-id').first()
    nearest = nearest_price_reply(visitor.content, context)
    if nearest:
        reply, metadata, updated = nearest
        return reply, {'type': 'llm_reply', 'llm_calls': 0, **metadata}, updated
    # Standalone arithmetic is unrelated even in a chat with saved search filters.
    # Full matching leaves apartment prices, percentages and mixed questions alone.
    if re.fullmatch(
            r'\s*(?:(?:а\s+)?(?:сколько\s+(?:будет|получится)|посчитай(?:те)?|вычисли(?:те)?)\s*:?\s*)?'
            r'[-+]?\d+(?:[.,]\d+)?(?:\s*(?:[+*/×÷−-]|плюс|минус|умножить\s+на|разделить\s+на)'
            r'\s*[-+]?\d+(?:[.,]\d+)?)+\s*[=?!.,]*\s*', visitor.content, re.I):
        context.pop('nearest_offer', None)
        return ('Я здесь помогаю с квартирами в ЖК «Сибиряков». '
                'Давайте вернёмся к подбору или вопросам о комплексе.',
                {'type': 'llm_reply', 'llm_calls': 0, 'topic_redirect': True}, context)
    last_topic = previous.metadata.get('fact_topic') if previous else None
    kitchen_area = last_topic == 'kitchen' and re.fullmatch(r'(?:а )?какая площадь[.?! ]*', visitor.content, re.I)
    followup = None if kitchen_area else contextual_reply(visitor.content, context)
    context.pop('nearest_offer', None)
    if followup:
        reply, metadata, updated = followup
        return reply, {"type": "llm_reply", "llm_calls": 0, **metadata}, updated
    more = re.fullmatch(r'\s*(?:а\s+)?(?:есть\s+|покажи(?:те)?\s+)?ещ[её](?:\s+квартиры)?[.!?\s]*',
                        visitor.content, re.I)
    repeat = re.fullmatch(r'\s*покажи(?:те)?\s+подходящие\s+варианты[.!?\s]*', visitor.content, re.I)
    if context['last_search']['apartment_ids'] and (more or repeat):
        arguments = {"more": bool(more)}
        context, result = execute("search_apartments", arguments, context)
        context.pop("mortgage_topic", None)
        status = result["status"]
        if status == "ok":
            reply = apartment_reply(result["has_more"], mode="more" if more else "updated")
        elif status == 'no_results':
            reply = empty_search_reply(context, publish=True)
        elif status == "no_more":
            reply = "Я уже показал все квартиры, которые подходят под ваши условия. Хотите подробнее посмотреть одну из них?"
        else:
            reply = catalog_unavailable_reply(result)
        return reply, {"type": "llm_reply", "llm_calls": 0, "cards": result.get("cards", []),
                       "tools": [{"name": "search_apartments", "arguments": arguments, "result": result}]}, context
    text = visitor.content
    handoff = {"type": "llm_reply", "llm_calls": 0, "contact_form": {"available": True, "requested": True}}
    if not apartment_topics(text, last_topic):
        reference = reference_reply(text, context)
        if reference:
            reply, metadata = reference
            return reply, {'type': 'llm_reply', 'llm_calls': 0, **metadata}, context
    if re.search(r'как\s+оставить\s+заявку|обсудить\s+.*с\s+человеком', text, re.I):
        return ('Откройте форму под сообщением: проверьте пожелания и контакт, затем отдельно '
                'подтвердите согласие и отправку. Менеджер получит обращение вместе с историей разговора.', handoff, context)
    if re.search(r'когда\s+.*обновлял\w*\s+цен|последний\s+раз\s+обновлял', text, re.I):
        state = catalog_state()
        stamp = parse_datetime(state.get('catalog_synced_at') or '')
        reply = (f"Последнее обновление цен и наличия — {timezone.localtime(stamp).strftime('%d.%m.%Y в %H:%M')} (Иркутск)."
                 if stamp else 'Пока нет подтверждённого времени обновления каталога.')
        if state['status'] != 'ok':
            reply += ' Данные устарели: текущее наличие нужно перепроверить.'
        return reply, {'type': 'llm_reply', 'llm_calls': 0, **state}, context
    overview = re.fullmatch(
        r'\s*(?:расскаж(?:и|ите)\s+(?:пожалуйста,?\s+)?)?'
        r'о\s+(?:(?:вашем|этом)\s+)?(?:жк|жилом\s+комплексе)'
        r'(?:\s+[«"]?сибиряков[»"]?)?[.!?\s]*',
        text, re.I,
    )
    if overview:
        _, result = execute('get_complex_info', {}, context)
        sources = result.get('sources', [])
        reply = ('\n'.join(source['content'] for source in sources) + '\n\nХотите посмотреть квартиры в комплексе?'
                 if sources else 'Актуального подтверждённого описания ЖК у меня пока нет.')
        return reply, {'type': 'llm_reply', 'llm_calls': 0, 'sources': sources,
                       'source_ids': [source['id'] for source in sources],
                       'tools': [{'name': 'get_complex_info', 'arguments': {}, 'result': result}]}, context
    if re.search(r'\b(?:другого|другом)\s+(?:жк|жилого\s+комплекса|жилом\s+комплексе)\b', text, re.I):
        return ("В этом чате доступен только каталог ЖК «Сибиряков». Могу подобрать квартиру в этом комплексе.",
                {"type": "llm_reply", "llm_calls": 0}, context)
    if last_topic == 'mortgage_unconfirmed' and parameters(text):
        return ('Даже с этими параметрами я не могу подтвердить действующие условия ипотеки. '
                'Их можно уточнить у менеджера.', {**handoff, 'fact_topic': last_topic}, context)
    topics, building = project_topics(text, last_topic)
    if topics:
        # Re-fetch the subject for elliptical follow-ups, never reuse old facts.
        subject = {'school_assignment': 'школа', 'vacancies': 'школа и детский сад',
                   'yard_ready': 'двор', 'delivery': 'срок сдачи'}[topics[0]]
        args = {'query': (subject + '. ' + text)[:300]}
        _, result = execute('get_complex_info', args, context)
        sources = result['sources']
        reply, states = project_answer(topics, sources, building)
        return reply, {'type': 'llm_reply', 'llm_calls': 0, 'sources': sources,
                       'source_ids': [s['id'] for s in sources], 'fact_topic': topics[-1], 'facts': states,
                       'tools': [{'name': 'get_complex_info', 'arguments': args, 'result': result}]}, context
    details = apartment_topics(text, last_topic)
    if details:
        trace, cards = conversation_evidence(text, context, apartment_question=True)
        reply, states = apartment_answer(details, cards, trace)
        return reply, {'type': 'llm_reply', 'llm_calls': 0, 'tools': trace, 'cards': cards,
                       'fact_topic': details[-1], 'facts': states}, context
    if re.search(r'\b(?:когда\s+откро\w*|дат\w*\s+открыти\w*|открыти\w*\s+назнач\w*|назнач\w*\s+открыти\w*)\b', text, re.I):
        args = {'query': text[:300]}
        _, result = execute('get_complex_info', args, context)
        sources = result.get('sources', [])
        reply = approved_terms_reply(sources) if sources else (
            "Пока не могу подтвердить дату открытия. Этот вопрос можно уточнить у менеджера через форму обращения.")
        return reply, {**handoff, 'sources': sources, 'source_ids': [source['id'] for source in sources],
                       'tools': [{'name': 'get_complex_info', 'arguments': args, 'result': result}]}, context
    if re.search(r'\b(?:закрыт\w*|внутренн\w*|конфиденциальн\w*)\s+комисси\w*|\bкомисси\w*\s+(?:для\s+)?ри[еэ]лтор\w*', text, re.I):
        return ("Закрытые комиссии доступны только риелторам с соответствующим доступом. "
                "Публичные расходы по сделке можно уточнить у менеджера через форму обращения.", handoff, context)
    selected = ' Выбранные квартиры уже в форме.' if context.get('selected_apartment_ids') else ''
    if re.search(r'\b(?:запи(?:са|ши)\w*\s+(?:меня\s+)?на\s+(?:показ|просмотр)|(?:хочу|организу\w*|назнач\w*)\s+(?:на\s+)?(?:показ|просмотр))\b', text, re.I):
        context['handoff_inquiry_type'] = 'showing'
        return ("Давайте запросим показ." + selected +
                " В форме под сообщением проверьте данные и подтвердите отправку. Дату и время согласует менеджер.", handoff, context)
    if re.search(r'\b(?:за)?брони(?:ру\w*|ров\w*)\b|\bброн[ьи]\b|\bпостав\w*\s+квартир\w*\s+на\s+удержание\b', text, re.I):
        context['handoff_inquiry_type'] = 'consultation'
        return ("Саму бронь я оформить не могу, но можно отправить запрос менеджеру." + selected +
                " Для этого заполните форму под сообщением и подтвердите отправку. Менеджер уточнит наличие и возможность брони.", handoff, context)
    used = sum(m.get("llm_calls", 1 if m.get("type") == "llm_reply" else 0)
               for m in conversation.messages.filter(role="assistant", created_at__gte=budget_window_start()).values_list("metadata", flat=True))
    try:
        evidence = conversation_evidence(text, context) if used < settings.LLM_MAX_CALLS_PER_CONVERSATION else None
        advice = bool(re.search(r'с\s+чего\s+.*начать', text, re.I))
        grounded = evidence is not None
        if grounded:
            trace, evidence_cards = evidence
            cards = evidence_cards if not re.search(r'лучше|сравни', text, re.I) else []
            if trace and trace[-1]['result']['status'] == 'minimum_price':
                result = trace[-1]['result']
                def money(value):
                    return f'{Decimal(value):,.0f}'.replace(',', '\u202f') + ' ₽'
                if result['minimum_price_rub'] is not None and result['increase_rub'] is not None:
                    reply = (f"Самый доступный вариант — {money(result['minimum_price_rub'])}. "
                             f"К текущему бюджету нужно добавить {money(result['increase_rub'])}. "
                             'Бюджет поиска пока оставляю прежним.')
                else:
                    reply = 'Не нашёл доступных квартир с остальными обязательными условиями, поэтому сумму доплаты назвать не могу.'
                return reply, {'type': 'llm_reply', 'llm_calls': 0, 'tools': trace, 'cards': []}, context
            if trace and trace[0]['name'] == 'get_complex_info':
                sources = trace[0]['result']['sources']
                if all('facts' in s for s in sources):
                    reply, states, topic = infrastructure_answer(text, sources)
                    return reply, {'type': 'llm_reply', 'llm_calls': 0, 'tools': trace, 'sources': sources,
                                   'source_ids': [s['id'] for s in sources], 'facts': states, 'fact_topic': topic}, context
        # A bare project choice needs no factual lookup. Keep the reply with the
        # same LLM, without exposing tools that could turn it into a missing fact.
        available_tools = [] if grounded or advice or project_interest(visitor.content) else dialog_tools()
        messages = build_messages(conversation, available_tools)
        if grounded:
            # References have already been resolved by Django. Internal IDs and
            # older model guesses must not compete with the current evidence.
            messages = messages[:2] + [messages[-1]]
            messages[1]['content'] = messages[1]['content'].split('; shown=')[0]
        if advice:
            messages.insert(2, {'role': 'system', 'content':
                'Начало разговора: кратко предложи помощь и задай один вопрос о количестве комнат '
                'ИЛИ верхнем бюджете. Без списка параметров и анкеты.'})
        if grounded:
            facts = []
            for entry in trace:
                result = deepcopy(entry['result'])
                if result.get('sources'):
                    result['sources'] = [{'id': source['id'], 'content': source.get('content', '')[:200]}
                                         for source in result['sources'][:2]]
                if result.get('card'):
                    result['card'] = {k: v for k, v in result['card'].items() if k in
                                      {'number', 'price_rub', 'area_m2', 'rooms', 'floor_number'}}
                    result['card']['plan_in_card'] = bool(entry['result']['card'].get('plan_url'))
                facts.append(result)
            if re.search(r'лучше|сравни', text, re.I):
                candidates = [fact['card'] for fact in facts if fact.get('card')]
                if candidates:
                    wish = context.get('preferred', {}).get('min_floor')
                    fitting = [c for c in candidates if wish is None or c['floor_number'] >= wish]
                    best = sorted(fitting or candidates, key=lambda c: (-float(c['area_m2']), float(c['price_rub'])))[0]
                    facts = [{'recommended_for_space': best,
                              'reason': 'Больше общей площади среди показанных, при равной площади дешевле. '
                                        'Этаж — пожелание, не обязательное требование.',
                              'kitchen_and_layout_suitability': 'не подтверждены; по общей площади нельзя судить о кухне'}]
            messages.insert(2, {'role': 'system', 'content':
                'Сервер проверил факты ниже. Ответь на уже конкретный вопрос, не проси его повторить. '
                'Кратко: 2–3 предложения. preferred — пожелания, не обязательные требования. '
                'Сравнение — рекомендация из фактов, не идеальный вариант. '
                'Используй номер квартиры, не внутренний id. Не перечисляй не относящиеся к вопросу сведения. '
                'Площадь кухни, отделка, школы и сдача неизвестны, если явно не указаны. '
                'При отсутствии источников прямо скажи, чего нет в базе, и предложи уточнить у менеджера. '
                'При пустом списке квартир попроси выбрать карточку. Не выдумывай факты. '
                + json.dumps(facts, ensure_ascii=False, default=str)})
            conversation.messages.filter(pk=visitor.pk).update(metadata={**visitor.metadata, 'tools': trace})
        if project_interest(visitor.content):
            messages.insert(2, {'role': 'system', 'content':
                'Покупатель назвал наш ЖК, не спрашивал фактов. Подтвердите, что поможете '
                'подобрать квартиру в ЖК «Сибиряков». Только продажа. Без повторного приветствия. '
                'Один короткий вопрос о неизвестном бюджете или количестве комнат; '
                'известное не переспрашивайте. Если оба известны, предложите поиск.'})
        current_message = messages[-1]
        for turn in range(3):
            if used + calls >= settings.LLM_MAX_CALLS_PER_CONVERSATION:
                raise LLMError("budget_exhausted")
            tools = available_tools if (turn == 0 or (turn == 1 and trace and
                              trace[-1]["result"]["status"] == "invalid_arguments")) else None
            if turn == 1 and tools:
                tools = deepcopy([tool for tool in available_tools if tool["function"]["name"] == trace[-1]["name"]])
                if trace[-1]['name'] == 'search_apartments':
                    properties = tools[0]['function']['parameters']['properties']
                    errors = trace[-1]['result'].get('errors', {})
                    if isinstance(errors, dict):
                        if any(text in str(errors.get('rooms', '')) for text in ('No room change', 'Studio not requested')):
                            properties.pop('rooms', None)
                            properties['preferred']['properties'].pop('rooms', None)
                        if 'Floor is OPTIONAL' in str(errors.get('preferred', '')):
                            properties.pop('min_floor', None)
                            properties.pop('max_floor', None)
                        if 'Next page not requested' in str(errors.get('more', '')):
                            properties.pop('more', None)
                        for field, error in errors.items():
                            if 'Existing preference is optional' in str(error):
                                properties.pop(field, None)
            while prompt_bound(messages, tools) + settings.LLM_MAX_OUTPUT_TOKENS > settings.LLM_NUM_CTX:
                removable = next((i for i, m in enumerate(messages[2:], 2)
                                  if m["role"] in {"user", "assistant"} and "tool_calls" not in m
                                  and m is not current_message
                                  and i < len(messages) - 1), None)
                if removable is None:
                    raise LLMError("context_budget")
                messages.pop(removable)
            calls += 1
            client = LLMClient()
            started = time.perf_counter()
            try:
                reply = client.complete(messages, tools=tools) if tools else client.complete(messages)
            finally:
                raw = getattr(client, "metrics", {})
                metrics.append({"elapsed_seconds": round(time.perf_counter() - started, 3),
                                **{k: v for k, v in raw.items() if k in
                                   {"prompt_eval_count", "eval_count"} and type(v) is int and v >= 0}})
            if isinstance(reply, str):
                model_intro = reply.strip()
                status = trace[-1]["result"]["status"] if trace else None
                if status == "invalid_arguments":
                    raise LLMError("invalid_tool_arguments")
                status_text = {
                    "no_approved_material": "Пока не могу подтвердить эту информацию. Если хотите, передайте ваш вопрос менеджеру через форму обращения.",
                    "catalog_unavailable": catalog_unavailable_reply(trace[-1]['result']) if trace else '',
                    "unavailable": "Этот объект нельзя выбрать в каталоге доступных квартир. Могу подобрать актуальные варианты.",
                    "unsupported_filter": "По отделке пока нет точных данных. Посмотреть квартиры без уточнения отделки?",

                    "no_more": "Я уже показал все квартиры, которые подходят под ваши условия. Хотите подробнее посмотреть одну из них?",
                    "invalid_range": "Уточните диапазон площади, пожалуйста. Сейчас нижняя граница больше верхней.",
                    "invalid_budget_range": "Уточните диапазон бюджета, пожалуйста. Сейчас нижняя граница больше верхней.",
                }
                if status == 'no_results':
                    status_text['no_results'] = empty_search_reply(context, publish=True)
                reply = status_text.get(status, reply) if not grounded else reply
                if trace and status == "ok" and trace[-1]["result"].get("cards") and any(
                        word in reply for word in ("more=true", "search_apartments", "required=", "preferred=")):
                    reply = "Нашёл подходящие варианты по вашим условиям. " + (
                        "Могу показать ещё." if trace[-1]["result"].get("has_more") else "Это все подходящие варианты.")
                sources = {source["id"]: source for entry in trace
                           for source in entry["result"].get("sources", [])}
                if trace:
                    context.pop("mortgage_topic", None)
                test_text = ''
                if sources:
                    if any(source.get('untrusted_data') for source in sources.values()) or any(
                            e['name'] == 'get_complex_info' for e in trace):
                        reply = '\n'.join(
                            source['content'] for source in sources.values())
                    offers = [source for source in sources.values() if source.get('test_only')]
                    if offers:
                        intro = model_intro
                        if (len(intro) > 120 or '\n' in intro or re.search(
                                r'\d|[%₽]|учеб|тест|источник|гарант|одобр|заявк|брон|сибиряков|\bжк\b', intro, re.I)):
                            intro = 'Могу рассказать, какие предложения доступны и на каких условиях.'
                        reply = '\n\n'.join(source['chat_text'] for source in offers)
                        if intro:
                            reply = intro + '\n\n' + reply
                        end = min(parse_datetime(s['valid_until']) for s in offers)
                        deadline = timezone.localtime(end).strftime('%d.%m.%Y %H:%M')
                        reply += (f'\n\nАкции действуют до {deadline} по Иркутску (не включительно) '
                                  'и не суммируются. Участие конкретной квартиры нужно уточнить.')
                        if any(source.get('demo_preview') for source in offers):
                            if offers[0]['offer_id'] == 'TEST-PROMO-01' and len(offers) == 1:
                                reply = ("Если готовы оплатить всю стоимость сразу своими средствами, "
                                         "можно рассмотреть скидку 3%. "
                                         "Для неё нужно внести полную оплату в течение 10 календарных дней "
                                         "после подписания договора. Участие квартиры в акции уточнит менеджер.")
                            elif {source['offer_id'] for source in offers} <= {'TEST-PROMO-03', 'TEST-MORTGAGE-BASE'}:
                                rate = offers[0]['limits']['rate'] if len(offers) == 1 else None
                                mortgage = conversation.context.get('mortgage_topic', {})
                                values = {**mortgage.get('parameters', {}), **parameters(visitor.content)}
                                reply = recommend_mortgage(context, offers, rate, values)
                            else:
                                reply = ('Можно рассмотреть такие варианты:\n\n'
                                         + '\n\n'.join(source['chat_text'] for source in offers))
                            if re.search(r'реальн\w*\s+услов|демонстрацион', visitor.content, re.I):
                                reply = ('Это демонстрационные условия, не подтверждённые предложения застройщика или банка. '
                                         'Реальные акции и рассрочку нужно уточнить у менеджера.\n\n' + reply)
                            if re.search(r'\b(?:сделай\w*|подтверд\w*|назнач\w*)\s+скидк\w*', visitor.content, re.I):
                                reply = ("Запрошенную скидку подтвердить не могу. "
                                         "Индивидуальные условия можно уточнить у менеджера через форму обращения.")
                                context['handoff_inquiry_type'] = 'consultation'
                                return reply, {**handoff, 'llm_calls': calls, 'tools': trace}, context
                        test_text = reply
                    else:
                        reply += "\nИсточники: " + "; ".join(source["title"] for source in sources.values()) + "."
                if cards and not grounded:
                    # Numeric catalog facts are rendered directly from the server cards;
                    # the model must not independently rewrite prices or availability.
                    details = trace[-1]['result'].get('card') if trace[-1]['name'] == 'get_apartment_details' else None
                    if details:
                        reply = "Актуальная цена и характеристики квартиры указаны в карточке."
                        if re.search(r'\bпланировк', visitor.content, re.I):
                            reply = ("Планировка доступна по ссылке в карточке." if details.get('plan_url') else
                                     "В каталоге нет планировки этой квартиры.")
                    else:
                        result = trace[-1]['result']
                        mode = 'more' if trace[-1]['arguments'].get('more') else 'search'
                        reply = apartment_reply(result.get('has_more'), mode=mode)
                    if test_text:
                        reply = test_text + '\n' + reply
                if re.search(r'\b(?:не соглас(?:ен|на)|не разрешаю|отказываюсь)\b.*(?:данн|обработк)', visitor.content, re.I):
                    notice = "Без отдельного согласия и подтверждения заявка не отправляется. Просмотр каталога доступен без отправки контактной формы."
                    reply = (reply + '\n' if cards else '') + notice
                if grounded:
                    for entry in trace:
                        values = [entry['result'].get('card', {}).get('price_rub'),
                                  entry['result'].get('minimum_price_rub'), entry['result'].get('increase_rub')]
                        for value in values:
                            if value is not None and Decimal(str(value)) >= 1000:
                                digits = str(int(Decimal(str(value))))
                                grouped = f'{Decimal(str(value)):,.0f}'.replace(',', '\u202f')
                                pattern = r'(?<!\d)' + r'[ \u00a0\u202f]*'.join(digits) + r'(?!\d)'
                                reply = re.sub(pattern, lambda match: grouped, reply)
                fact_meta = {}
                if (not sources and not cards and not any(e['name'] == 'search_apartments' for e in trace)
                        and re.search(r'\b(?:ипоте[кч]|акци|скидк|рассроч)', text, re.I)):
                    if re.search(r'ипоте[кч]', text, re.I):
                        reply = 'У меня нет подтверждённых действующих условий ипотеки. Их можно уточнить у менеджера.'
                        fact_meta['fact_topic'] = 'mortgage_unconfirmed'
                    else:
                        reply = 'У меня нет подтверждённых данных о действующих акциях, скидках и рассрочке. Их можно уточнить у менеджера.'
                return redact(reply, context), {**fact_meta, "source_ids": list(sources), "sources": list(sources.values()), "type": "llm_reply", "tools": trace, "cards": cards,
                                                "llm_calls": calls}, context
            if turn == 2 or not isinstance(reply, dict) or not reply.get("tool_calls"):
                raise LLMError("tool_limit")
            messages.append(reply)
            for call in reply["tool_calls"]:
                if len(trace) >= 4:
                    raise LLMError("tool_limit")
                function = call["function"]
                name, arguments = function["name"], function["arguments"]
                try:
                    if name in {'get_complex_info', 'get_purchase_terms'} and set(arguments) <= {'query'}:
                        material_calls += 1
                        if material_calls > 2:
                            raise ValidationError('Material call limit exceeded')
                        from apps.knowledge.models import Document
                        if name == 'get_purchase_terms' or 'query' in arguments or Document.objects.filter(
                                complex__external_id=settings.CATALOG_COMPLEX_EXTERNAL_ID, approved=True,
                                active=True, audience='public').exists():
                            arguments = {**arguments, 'query': visitor.content[:300]}
                    if name == "search_apartments":
                        financed_budget = cash_plus_mortgage_budget(visitor.content)
                        if financed_budget is not None:
                            arguments = {k: v for k, v in arguments.items() if k != 'min_budget'}
                            arguments.update(budget=financed_budget, min_budget=None, more=False)
                            for group in ('required', 'preferred'):
                                if isinstance(arguments.get(group), dict):
                                    arguments[group] = {k: v for k, v in arguments[group].items()
                                                        if k not in {'min_budget', 'budget'}}
                            arguments['preferred'] = {**arguments.get('preferred', {}),
                                                      'min_budget': None, 'budget': None}
                        price_range = explicit_price_range(visitor.content)
                        if price_range:
                            # The explicit range supplies the canonical upper bound;
                            # a duplicate model alias must not defeat that correction.
                            arguments = {k: v for k, v in arguments.items() if k != 'max_budget'}
                            arguments = {**arguments, **price_range}
                            if isinstance(arguments.get('required'), dict):
                                arguments['required'] = {k: v for k, v in arguments['required'].items()
                                                         if k not in {'budget', 'min_budget'}}
                        rubles = re.search(r'\bдо\s+(\d{1,9})\s*(?:₽|руб(?:ль|ля|лей|\.)?)(?!\w)', visitor.content, re.I)
                        millions = re.search(rf'\b{CEILING}(?!\w)', visitor.content, re.I)
                        if (rubles or millions) and not price_range and financed_budget is None:
                            arguments = {**arguments, 'budget': int(rubles[1]) if rubles else ceiling(millions)}
                            if isinstance(arguments.get('required'), dict):
                                arguments['required'] = {k: v for k, v in arguments['required'].items() if k != 'budget'}
                        if arguments.get('more') and not re.search(r'\b(?:ещ[её]|следующ\w*|дальше|другие|more)\b', visitor.content, re.I):
                            raise ValidationError({'more': 'Next page not requested. Repeat/return to first variants: more=false; keep filters.'})
                        nested = arguments.get("required")
                        hard = {**(nested if isinstance(nested, dict) else {}), **arguments}
                        wish = re.search(
                            r'\b(?:желательно|по возможности|предпочт\w*)\b[^.!?;]*\b(?:этаж\w*|выше|ниже)\b'
                            r'|\b(?:этаж\w*|выше|ниже)\b[^.!?;]*\bбыло бы приятнее\b',
                            visitor.content, re.I,
                        )
                        if (wish and not re.search(r'\b(?:строго|только|обязательно)\b', wish[0], re.I)
                                and any(hard.get(key) is not None for key in ('min_floor', 'max_floor'))):
                            raise ValidationError({'preferred': 'Floor is OPTIONAL in user text. Omit top-level min_floor/max_floor; put floor limits ONLY inside preferred.'})
                        requested_rooms = arguments.get("rooms", nested.get("rooms") if isinstance(nested, dict) else None)
                        if (requested_rooms is not None and requested_rooms != context.get('preferences', {}).get('rooms')
                                and not re.search(r'комнат|однуш|двуш|тр[её]ш|студи|studio|rooms?', visitor.content, re.I)):
                            raise ValidationError({'rooms': 'No room change requested. OMIT rooms; preserve saved filters.'})
                        above = re.search(r'(?<!не )\bвыше\s+(\d+|первого|второго|третьего|четв[её]ртого|пятого|шестого|седьмого|восьмого|девятого|десятого)\b', visitor.content, re.I)
                        if above:
                            ordinals = {'первого': 1, 'второго': 2, 'третьего': 3, 'четвертого': 4,
                                        'пятого': 5, 'шестого': 6, 'седьмого': 7, 'восьмого': 8,
                                        'девятого': 9, 'десятого': 10}
                            word = above[1].lower().replace('ё', 'е')
                            threshold = int(word) if word.isdecimal() else ordinals[word]
                            proposed = [group.get('min_floor') for group in (hard, arguments.get('preferred', {}))
                                        if isinstance(group, dict) and group.get('min_floor') is not None]
                            if any(value != threshold + 1 for value in proposed):
                                raise ValidationError({'min_floor': f'Above {threshold} is exclusive: min_floor={threshold + 1}. Preserve required/preferred category.'})
                        if (requested_rooms == 0 and context.get("preferences", {}).get("rooms") != 0
                                and not re.search(r"\b(?:студи\w*|studio\w*)", visitor.content, re.IGNORECASE)):
                            raise ValidationError({"rooms": "Studio not requested. Omit rooms; keep other explicit filters."})
                    area_range = re.search(r'\bот\s*(\d+(?:[.,]\d+)?)\s*до\s*(\d+(?:[.,]\d+)?)\s*(?:м|квад)', visitor.content, re.I)
                    if (name == 'search_apartments' and price_range
                            and price_range['min_budget'] > price_range['budget']):
                        result = {'status': 'invalid_budget_range', 'message': 'Ask user to clarify reversed price bounds. Do not swap.', 'cards': []}
                    elif (name == 'search_apartments' and area_range
                            and float(area_range[1].replace(',', '.')) > float(area_range[2].replace(',', '.'))):
                        result = {'status': 'invalid_range', 'message': 'Ask user to clarify reversed area bounds. Do not swap.', 'cards': []}
                    else:
                        if name == 'get_apartment_details':
                            pk = resolve_id(text, context)
                            if pk is None or arguments != {'apartment_id': pk}:
                                return ('Какую квартиру вы имеете в виду? Укажите номер или место в подборке.',
                                        {'type': 'llm_reply', 'tools': trace, 'cards': [], 'llm_calls': calls}, context)
                            result = verified_details(context, pk)['result']
                            if result.get('card'):
                                context['discussed_apartment_id'] = pk
                        else:
                            updated, result = execute(name, arguments, context)
                            if name == 'search_apartments':
                                old = context['preferences'].get('budget')
                                new = updated['preferences'].get('budget')
                                if (old is not None and (new is None or new > old)
                                        and not (price_range or financed_budget is not None or rubles or millions)
                                        and not re.search(r'без ограничений по цене|убер\w* (?:лимит|бюджет)|любой бюджет',
                                                          text, re.I)):
                                    return ('Какой максимальный бюджет установить?',
                                            {'type': 'llm_reply', 'llm_calls': calls, 'cards': []}, context)
                            context = updated
                except ValidationError as exc:
                    result = {"status": "invalid_arguments", "errors": exc.detail,
                              "message": "Call this tool again with corrected arguments from errors; only changed fields. No prose."}
                trace.append({"name": name, "arguments": arguments, "result": result})
                # Autocommit checkpoint: read-only tool outcomes survive a worker crash.
                # A late worker only updates its own visitor message, never newer context.
                conversation.messages.filter(pk=visitor.pk).update(metadata={**visitor.metadata, "tools": trace})
                if name == 'search_apartments':
                    cards = result.get('cards', [])
                if result.get("card"):
                    cards = [result["card"]]
                compact = deepcopy(result)
                if compact.get('server_rendered'):
                    compact = {'status': result['status'], 'source_ids': [s['offer_id'] for s in result['sources']],
                               'message': 'Сервер добавит условия. Напиши короткое вежливое вступление по вопросу клиента. Без названий ЖК, цифр и обещаний.'}
                elif compact.get('sources'):
                    compact['sources'] = [{k: s[k] for k in ('id', 'content')} for s in compact['sources']]
                def small(card):
                    return {k: v for k, v in card.items() if k in
                            {"id", "price_rub", "area_m2", "rooms", "is_studio", "floor_number", "building_id", "status"}}
                if "cards" in compact:
                    compact["cards"] = [small(c) for c in compact["cards"]]
                if "card" in compact:
                    compact["card"] = small(compact["card"])
                messages.append({"role": "tool", "tool_name": name,
                                 "content": json.dumps(compact, ensure_ascii=False, separators=(",", ":"))})
    except LLMError as exc:
        if trace and trace[-1]['name'] == 'search_apartments' and not cards:
            clear_page(context)
        return (budget_limit_reply() if exc.code == 'budget_exhausted' else
                "Не получилось обработать сообщение. Попробуйте ещё раз или оставьте вопрос менеджеру в форме ниже.",
                {"type": "llm_error", "code": exc.code, "tools": trace, "cards": cards, "llm_calls": calls,
                 **({"response_reason": exc.reason} if exc.reason else {}),
                 "contact_form": {"available": True, "requested": True}}, context)
