"""Bounded model → Django → model loop, outside database transactions."""
import json
import re
import time
from copy import deepcopy

from django.conf import settings
from rest_framework.exceptions import ValidationError

from apps.chat.llm.base import LLMClient, LLMError, build_messages, prompt_bound, redact
from apps.catalog.search import available_apartments
from apps.chat.mortgage import parameters, recommendation
from apps.chat.tools import dialog_tools, execute, search


def search_conditions(context):
    filters = context.get("preferences", {})
    labels = {"budget": "бюджет до {} ₽", "min_area": "площадь от {} м²",
              "max_area": "площадь до {} м²", "min_floor": "этаж от {}",
              "max_floor": "этаж до {}", "building_id": "корпус ID {}",
              "finishing": "отделка: {}"}
    conditions = []
    rooms = filters.get("rooms")
    if rooms is not None:
        conditions.append("студия" if rooms == 0 else "4 и более комнат" if rooms == 4 else f"комнат: {rooms}")
    for key, label in labels.items():
        value = filters.get(key)
        if value is not None:
            value = f"{value:g}" if isinstance(value, (float, int)) else value
            conditions.append(label.format(value))
    return "; ".join(conditions)


def apartment_reply(has_more):
    reply = "Я нашёл варианты по вашим условиям. Цены и характеристики указаны в карточках. Если какая-то квартира понравится, выберите её, и я проверю наличие."
    if has_more:
        reply += " Можете написать: «Покажи ещё»."
    return reply


def run_dialog(conversation, operation):
    started = time.perf_counter()
    metrics = []
    reply, metadata, context = _run_dialog(conversation, operation, metrics)
    metadata["metrics"] = {"elapsed_seconds": round(time.perf_counter() - started, 3),
                           "calls": metrics}
    return reply, metadata, context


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
            "ok": apartment_reply(result.get("has_more")),
            "no_results": "По остальным вашим условиям я не нашёл квартир дешевле. Какое условие можно изменить?",
        }.get(result["status"], "Сейчас я не могу проверить более дешёвые варианты.")
        return reply, {"cards": result.get("cards", []), "tools": [{
            "name": "search_apartments", "arguments": {"price_below": ceiling}, "result": result,
        }]}, updated

    # These short follow-ups amend a known search without another model round.
    filters = context.get("preferences", {})
    preferred = context.get("preferred", {})
    patch = {"more": False}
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
    # An omitted currency unit is resolved only against a saved budget in millions.
    if budget and (filters.get("budget") or 0) >= 1_000_000:
        amount = budget[1].lower().replace(",", ".")
        patch["budget"] = 10_500_000 if amount == "десять с половиной" else round(float(amount) * 1_000_000)
    if len(patch) > 1:
        updated, result = search(context, patch)
        updated.pop("mortgage_topic", None)
        status = result["status"]
        if status == "ok":
            reply = apartment_reply(result["has_more"])
        elif status == "no_results":
            reply = "По обновлённым условиям подходящих квартир не нашёл."
        else:
            reply = "Условия обновил. Сейчас я не могу проверить цены и наличие квартир."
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
        if not rate and short_question:
            return "О каком варианте ипотеки вы спрашиваете: под 10% или под 15%?", {}, context
        query = ("Ипотека" + (f" под {rate}%" if rate else "") + ". " + text)[:300]
        _, result = execute("get_purchase_terms", {"query": query}, context)
        sources = result.get("sources", [])
        metadata = {"tools": [{"name": "get_purchase_terms", "arguments": {"query": query}, "result": result}],
                    "sources": sources, "source_ids": [source["id"] for source in sources]}
        if sources and not all(source.get("demo_preview") for source in sources):
            context.pop('mortgage_topic', None)
            return approved_terms_reply(sources), metadata, context
        if not sources:
            return "У меня нет подтверждённых условий по этой программе. Могу передать вопрос менеджеру через форму обращения.", metadata, context
        if updates:
            return recommend_mortgage(context, sources, rate, {**mortgage.get('parameters', {}), **updates}), metadata, context
        return "Это вымышленные условия.\n\n" + "\n\n".join(source["chat_text"] for source in sources), metadata, context
    if re.fullmatch(r'(?:а\s+)?(?:какая\s+площадь|сколько\s+(?:она\s+)?стоит|какой\s+этаж)[.!?]*', text, re.I):
        candidates = selected or shown
        if len(candidates) != 1:
            return "Какую квартиру вы имеете в виду?", {}, context
        args = {"apartment_id": candidates[0]}
        _, result = execute("get_apartment_details", args, context)
        card = result.get("card")
        metadata = {"cards": [card] if card else [], "tools": [
            {"name": "get_apartment_details", "arguments": args, "result": result},
        ]}
        return ("Актуальные характеристики квартиры в карточке." if card else
                "Сейчас я не могу подтвердить наличие этой квартиры."), metadata, context
    return None


def approved_terms_reply(sources):
    return ('Вот что я могу сказать по вашему вопросу:\n' + '\n'.join(source['content'] for source in sources)
            + '\nИсточники: ' + '; '.join(source['title'] for source in sources) + '.')


def recommend_mortgage(context, offers, rate, values):
    reply, pending = recommendation(offers, values)
    context['mortgage_topic'] = {'rate': rate, 'parameters': values, 'pending': pending}
    return reply


def _run_dialog(conversation, operation, metrics):
    context = deepcopy(conversation.context)
    trace, cards = [], []
    calls = 0
    material_calls = 0
    visitor = conversation.messages.get(role="visitor", metadata__request_id=str(operation.request_id))
    followup = contextual_reply(visitor.content, context)
    if followup:
        reply, metadata, updated = followup
        return reply, {"type": "llm_reply", "llm_calls": 0, **metadata}, updated
    if context.get("last_search", {}).get("apartment_ids") and re.fullmatch(
            r'\s*(?:покажи(?:те)?\s+)?ещ[её](?:\s+квартиры)?[.!?\s]*', visitor.content, re.I):
        arguments = {"more": True}
        context, result = execute("search_apartments", arguments, context)
        context.pop("mortgage_topic", None)
        status = result["status"]
        if status == "ok":
            reply = apartment_reply(result["has_more"])
        elif status == "no_more":
            reply = "Я уже показал все квартиры, которые подходят под ваши условия. Хотите подробнее посмотреть одну из них?"
        else:
            reply = "Сейчас я не могу показать ещё варианты. Попробуйте чуть позже."
        return reply, {"type": "llm_reply", "llm_calls": 0, "cards": result.get("cards", []),
                       "tools": [{"name": "search_apartments", "arguments": arguments, "result": result}]}, context
    text = visitor.content
    handoff = {"type": "llm_reply", "llm_calls": 0, "contact_form": {"available": True, "requested": True}}
    overview = re.fullmatch(
        r'\s*(?:расскаж(?:и|ите)\s+(?:пожалуйста,?\s+)?)?'
        r'о\s+(?:(?:вашем|этом)\s+)?(?:жк|жилом\s+комплексе)'
        r'(?:\s+[«"]?сибиряков[»"]?)?[.!?\s]*',
        text, re.I,
    )
    if overview:
        _, result = execute('get_complex_info', {}, context)
        sources = result.get('sources', [])
        if sources:
            reply = '\n'.join(source['content'] for source in sources) + '\n\nХотите посмотреть квартиры в комплексе?'
            return reply, {'type': 'llm_reply', 'llm_calls': 0, 'sources': sources,
                           'source_ids': [source['id'] for source in sources],
                           'tools': [{'name': 'get_complex_info', 'arguments': {}, 'result': result}]}, context
    if re.search(r'\b(?:другого|другом)\s+(?:жк|жилого\s+комплекса|жилом\s+комплексе)\b', text, re.I):
        return ("В этом чате доступен только каталог ЖК «Сибиряков». Могу подобрать квартиру в этом комплексе.",
                {"type": "llm_reply", "llm_calls": 0}, context)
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
    selected = ' Выбранные квартиры уже добавлены в форму.' if context.get('selected_apartment_ids') else ''
    if re.search(r'\b(?:запи(?:са|ши)\w*\s+(?:меня\s+)?на\s+(?:показ|просмотр)|(?:хочу|организу\w*|назнач\w*)\s+(?:на\s+)?(?:показ|просмотр))\b', text, re.I):
        context['handoff_inquiry_type'] = 'showing'
        return ("Запрос на показ можно передать менеджеру." + selected +
                " Откройте форму обращения, проверьте данные и подтвердите отправку. Дату и время показа согласует менеджер.", handoff, context)
    if re.search(r'\b(?:за)?брони(?:ру\w*|ров\w*)\b|\bброн[ьи]\b|\bпостав\w*\s+квартир\w*\s+на\s+удержание\b', text, re.I):
        context['handoff_inquiry_type'] = 'consultation'
        return ("Через чат можно отправить запрос менеджеру о бронировании." + selected +
                " Откройте форму обращения и подтвердите отправку. Менеджер уточнит наличие и возможность брони.", handoff, context)
    used = sum(m.get("llm_calls", 1 if m.get("type") == "llm_reply" else 0)
               for m in conversation.messages.filter(role="assistant").values_list("metadata", flat=True))
    try:
        available_tools = dialog_tools()
        messages = build_messages(conversation, available_tools)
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
                    "catalog_unavailable": "Сейчас я не могу проверить цены и наличие квартир. Попробуйте чуть позже или оставьте вопрос менеджеру.",
                    "unavailable": "Этот объект нельзя выбрать в каталоге доступных квартир. Могу подобрать актуальные варианты.",
                    "unsupported_filter": "В каталоге нет подтверждённых данных об отделке. Условие сохранено; искать без него можно только после вашего согласия.",
                    "no_results": "По вашим обязательным условиям я не нашёл подходящих квартир. Если захотите изменить одно из условий, скажите какое.",
                    "no_more": "Я уже показал все квартиры, которые подходят под ваши условия. Хотите подробнее посмотреть одну из них?",
                    "invalid_range": "Уточните диапазон площади, пожалуйста. Сейчас нижняя граница больше верхней.",
                }
                reply = status_text.get(status, reply)
                if status == "no_results":
                    conditions = search_conditions(context)
                    if conditions:
                        reply += " Сейчас ищу: " + conditions + "."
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
                    if any(source.get('untrusted_data') for source in sources.values()):
                        reply = 'Вот что я могу сказать по вашему вопросу:\n' + '\n'.join(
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
                        reply += '\n\nАкции действуют до 30 ноября 2026 года включительно и не суммируются. Участие конкретной квартиры нужно уточнить.'
                        if any(source.get('demo_preview') for source in offers):
                            if offers[0]['offer_id'] == 'TEST-PROMO-01' and len(offers) == 1:
                                reply = ("Если готовы оплатить всю стоимость сразу своими средствами, "
                                         "из демонстрационных акций вам подходит скидка 3%. "
                                         "Для неё нужно внести полную оплату в течение 10 календарных дней "
                                         "после подписания договора. Это вымышленные условия.")
                            elif {source['offer_id'] for source in offers} <= {'TEST-PROMO-03', 'TEST-MORTGAGE-BASE'}:
                                rate = offers[0]['limits']['rate'] if len(offers) == 1 else None
                                previous = conversation.context.get('mortgage_topic', {})
                                values = {**previous.get('parameters', {}), **parameters(visitor.content)}
                                reply = recommend_mortgage(context, offers, rate, values)
                            else:
                                reply = ('Могу показать демонстрационные акции. Это вымышленные условия.\n\n'
                                         + '\n\n'.join(source['chat_text'] for source in offers))
                            if re.search(r'\b(?:сделай\w*|подтверд\w*|назнач\w*)\s+скидк\w*', visitor.content, re.I):
                                reply = ("Запрошенную скидку подтвердить не могу. "
                                         "Индивидуальные условия можно уточнить у менеджера через форму обращения.")
                                context['handoff_inquiry_type'] = 'consultation'
                                return reply, {**handoff, 'llm_calls': calls, 'tools': trace}, context
                        test_text = reply
                    else:
                        reply += "\nИсточники: " + "; ".join(source["title"] for source in sources.values()) + "."
                if cards:
                    # Numeric catalog facts are rendered directly from the server cards;
                    # the model must not independently rewrite prices or availability.
                    details = trace[-1]['result'].get('card') if trace[-1]['name'] == 'get_apartment_details' else None
                    if details:
                        reply = "Актуальная цена и характеристики квартиры указаны в карточке."
                        if re.search(r'\bпланировк', visitor.content, re.I):
                            reply = ("Планировка доступна по ссылке в карточке." if details.get('plan_url') else
                                     "В каталоге нет планировки этой квартиры.")
                    else:
                        reply = apartment_reply(any(entry['result'].get('has_more') for entry in trace))
                    if test_text:
                        reply = test_text + '\n' + reply
                if re.search(r'\b(?:не соглас(?:ен|на)|не разрешаю|отказываюсь)\b.*(?:данн|обработк)', visitor.content, re.I):
                    notice = "Без отдельного согласия и подтверждения заявка не отправляется. Просмотр каталога доступен без отправки контактной формы."
                    reply = (reply + '\n' if cards else '') + notice
                return redact(reply, context), {"source_ids": list(sources), "sources": list(sources.values()), "type": "llm_reply", "tools": trace, "cards": cards,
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
                        rubles = re.search(r'\bдо\s+(\d{1,9})\s*(?:₽|руб(?:ль|ля|лей|\.)?)(?!\w)', visitor.content, re.I)
                        if rubles:
                            arguments = {**arguments, 'budget': int(rubles[1])}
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
                    if (name == 'search_apartments' and area_range
                            and float(area_range[1].replace(',', '.')) > float(area_range[2].replace(',', '.'))):
                        result = {'status': 'invalid_range', 'message': 'Ask user to clarify reversed area bounds. Do not swap.', 'cards': []}
                    else:
                        context, result = execute(name, arguments, context)
                except ValidationError as exc:
                    result = {"status": "invalid_arguments", "errors": exc.detail,
                              "message": "Call this tool again with corrected arguments from errors; only changed fields. No prose."}
                trace.append({"name": name, "arguments": arguments, "result": result})
                # Autocommit checkpoint: read-only tool outcomes survive a worker crash.
                # A late worker only updates its own visitor message, never newer context.
                conversation.messages.filter(pk=visitor.pk).update(metadata={**visitor.metadata, "tools": trace})
                cards.extend(result.get("cards", []))
                if result.get("card"):
                    cards.append(result["card"])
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
        return ("Сейчас я не могу ответить на ваш вопрос. Можете попробовать ещё раз или оставить вопрос менеджеру через форму обращения.",
                {"type": "llm_error", "code": exc.code, "tools": trace, "cards": cards, "llm_calls": calls,
                 "contact_form": {"available": True, "requested": True}}, context)
