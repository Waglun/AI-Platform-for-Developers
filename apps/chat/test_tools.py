import json
import uuid
from copy import deepcopy
from datetime import timedelta
from unittest.mock import patch, MagicMock

from django.db import connection
from django.test import TestCase, TransactionTestCase, override_settings
from django.utils import timezone
from rest_framework.exceptions import ValidationError
from rest_framework.test import APIClient

from apps.catalog.importer import import_feed
from apps.catalog.models import Apartment, ResidentialComplex
from apps.catalog.test_sprint1 import feed, units
from apps.chat.context import normalize_context
from apps.chat.dialog import empty_search_reply, nearest_price_reply, explicit_price_range, cash_plus_mortgage_budget, project_interest, conversation_evidence
from apps.chat.llm.base import prompt_bound, build_messages
from apps.chat.llm.ollama import OllamaAdapter
from apps.chat.models import Conversation
from apps.chat.tools import execute, TOOLS


def call(name, arguments):
    return {"role": "assistant", "content": "", "tool_calls": [
        {"function": {"name": name, "arguments": arguments}}]}


def seed():
    data = feed()
    original = deepcopy(units(data)[0])
    units(data).clear()
    for i in range(9):
        units(data).append({**original, "id": i + 1, "number": str(i + 1), "price": 100 + i,
                            "rooms": 1 if i < 3 else (4 if i < 6 else 2), "is_studio": i == 0})
    import_feed(data, observed_at=timezone.now())


@override_settings(CATALOG_COMPLEX_EXTERNAL_ID="1368", CATALOG_MAX_AGE_MINUTES=60)
class ToolServiceTests(TestCase):
    def setUp(self):
        seed()
        self.context = normalize_context({})

    def search(self, args, context=None):
        return execute("search_apartments", args, context or self.context)

    @patch('apps.knowledge.retrieval.search_materials', return_value={'status': 'no_approved_material', 'sources': []})
    def test_curated_family_infrastructure_has_sources_and_keeps_scope(self, retrieve):
        now = timezone.datetime(2026, 11, 28, 12, tzinfo=timezone.get_fixed_timezone(480))
        question = 'Что есть рядом для ребёнка: школы, садики, места для прогулок'
        before = deepcopy(self.context)
        with patch('apps.chat.tools.timezone.now', return_value=now):
            updated, result = execute('get_complex_info', {'query': question}, self.context)
            self.assertEqual(updated, before)
            self.assertEqual(result['status'], 'ok')
            content = ' '.join(s['content'] for s in result['sources'])
            for name in ['№16', '№39', 'гимназия №25', 'Счастливые дети', 'Росинка',
                         'Лисихинский парк', 'набережная Ангары']:
                self.assertIn(name, content)
            self.assertTrue(all(s['audience'] == 'public' and s['project_external_id'] == '1368'
                                and s.get('source') for s in result['sources']))
            self.assertIn('не подтверждены', content)
            with override_settings(CATALOG_COMPLEX_EXTERNAL_ID='other'):
                _, excluded = execute('get_complex_info', {'query': question}, self.context)
                self.assertEqual(excluded['sources'], [])
            _, unrelated = execute('get_complex_info', {'query': 'Когда сдают дом?'}, self.context)
            self.assertEqual(unrelated['sources'], [])
        with patch('apps.chat.tools.timezone.now', return_value=now + timedelta(days=65)):
            _, expired = execute('get_complex_info', {'query': question}, self.context)
            self.assertEqual(expired['sources'], [])

    def test_partial_search_cards_and_pages_and_budget_reset(self):
        context, result = self.search({})
        self.assertEqual(len(result["cards"]), 3)
        self.assertTrue(result["has_more"])
        first = result["cards"][0]
        for key in ("id", "price_rub", "status", "catalog_synced_at", "plan_url", "images", "building_id"):
            self.assertIn(key, first)
        context, second = self.search({"more": True}, context)
        self.assertEqual(second["page"], 2)
        self.assertTrue(set(c["id"] for c in result["cards"]).isdisjoint(c["id"] for c in second["cards"]))
        context, third = self.search({"required": {"budget": 101}, "more": True}, context)
        self.assertEqual(third["page"], 1)
        self.assertEqual(len(third["cards"]), 2)
        context, empty = self.search({"more": True}, context)
        self.assertEqual(empty["status"], "no_more")
        self.assertEqual(context["last_search"]["page"], 1)

    def test_flat_tool_patch_and_more(self):
        context, first = self.search({"budget": 108})
        context, second = self.search({"more": True}, context)
        self.assertEqual(second["page"], 2)
        self.assertNotEqual(first["cards"][0]["id"], second["cards"][0]["id"])

    def test_price_bounds_inclusive_pagination_and_explicit_removal(self):
        context, first = self.search({'min_budget': 101, 'budget': 106})
        self.assertEqual([float(c['price_rub']) for c in first['cards']], [101, 102, 103])
        context, second = self.search({'more': True}, context)
        self.assertEqual([float(c['price_rub']) for c in second['cards']], [104, 105, 106])
        self.assertEqual(context['preferences']['min_budget'], 101)
        with self.assertRaises(ValidationError):
            self.search({'budget': 100}, context)
        self.assertEqual(context['preferences']['budget'], 106)
        cleared, result = self.search({'min_budget': None}, context)
        self.assertIsNone(cleared['preferences']['min_budget'])
        self.assertEqual(float(result['cards'][0]['price_rub']), 100)

    def test_optional_minimum_does_not_exclude_cheaper_apartments(self):
        context, first = self.search({'budget': 108, 'preferred': {'min_budget': 104}})
        self.assertTrue(all(float(c['price_rub']) >= 104 for c in first['cards']))
        all_prices = [float(c['price_rub']) for c in first['cards']]
        for _ in range(2):
            context, result = self.search({'more': True}, context)
            all_prices.extend(float(c['price_rub']) for c in result['cards'])
        self.assertIn(100, all_prices)

    def test_price_range_units_and_no_area_confusion(self):
        for text in ['нужна квартира от 6 млн до 10 млн', 'от 6 до 10 миллионов',
                     'от 6 000 000 до 10 000 000 рублей']:
            self.assertEqual(explicit_price_range(text), {'min_budget': 6000000, 'budget': 10000000})
        self.assertEqual(explicit_price_range('от 6,5 млн до 10 млн'), {'min_budget': 6500000, 'budget': 10000000})
        self.assertIsNone(explicit_price_range('площадь от 60 до 80 метров'))

    def test_cash_plus_mortgage_is_ceiling_not_price_range(self):
        self.assertEqual(cash_plus_mortgage_budget(
            'У нас на руках 8 млн и планируем взять ешё 2 млн в ипотеку. Нужно двухкомнатная'), 10000000)
        self.assertEqual(cash_plus_mortgage_budget(
            'Собственных средств 7,5 млн и хотим взять ещё 2,5 млн в ипотеку'), 10000000)
        for text in ['На руках 8 млн, квартира стоит 12 млн, ипотека 2 млн',
                     'Квартира от 8 до 10 млн', 'Ипотека под 8% на 2 млн']:
            self.assertIsNone(cash_plus_mortgage_budget(text))

    def test_two_room_price_miss_reports_catalog_minimum_without_relaxing_filters(self):
        context = normalize_context({})
        context['preferences'].update(rooms=2, budget=100)
        before = deepcopy(context)
        reply = empty_search_reply(context)
        self.assertIn('двухкомнатных до 100 ₽ нет', reply)
        self.assertIn('106 ₽', reply)
        self.assertIn('Посмотреть ближайшие варианты дороже?', reply)
        self.assertEqual(context, before)

    def test_minimum_budget_validation(self):
        for value in [True, -1, float('inf')]:
            with self.assertRaises(ValidationError):
                self.search({'min_budget': value})

    def test_studio_one_and_four_plus(self):
        # The importer has its own studio inference; set the fixture explicitly.
        Apartment.objects.filter(external_id="1").update(is_studio=True)
        for rooms, expected in ((0, 1), (1, 2), (4, 3)):
            _, result = self.search({"required": {"rooms": rooms}})
            self.assertEqual(len(result["cards"]), expected)

    def test_required_never_relaxed_and_wishes_rank(self):
        context, result = self.search({"required": {"budget": 102}, "preferred": {"rooms": 4}})
        self.assertEqual(len(result["cards"]), 3)
        self.assertTrue(all(float(c["price_rub"]) <= 102 for c in result["cards"]))
        context, result = self.search({"required": {"budget": None}}, context)
        self.assertEqual(result["cards"][0]["rooms"], 4)
        self.assertEqual(context["preferred"]["rooms"], 4)
        context, result = self.search({"required": {"min_area": 1000}}, context)
        self.assertEqual(result["status"], "no_results")
        self.assertEqual(context["preferences"]["min_area"], 1000)

    def test_repeated_optional_patch_does_not_reset_page(self):
        context, _ = self.search({"preferred": {"rooms": 2}})
        context = normalize_context(context)
        context, result = self.search({"preferred": {"rooms": 2}, "more": True}, context)
        self.assertEqual(result["page"], 2)

    def test_required_cannot_be_implicitly_demoted(self):
        context, _ = self.search({"required": {"budget": 100}})
        with self.assertRaises(ValidationError):
            self.search({"preferred": {"budget": 110}}, context)
        self.assertEqual(context["preferences"]["budget"], 100)
        context, _ = self.search({"required": {"budget": None}, "preferred": {"budget": 110}}, context)
        self.assertIsNone(context["preferences"]["budget"])
        self.assertEqual(context["preferred"]["budget"], 110)

    def test_wish_cannot_be_implicitly_promoted(self):
        context, _ = self.search({'budget': 108, 'preferred': {'min_floor': 6}})
        with self.assertRaises(ValidationError):
            self.search({'budget': 105, 'min_floor': 6}, context)
        self.assertEqual(context['preferred']['min_floor'], 6)
        changed, _ = self.search({'budget': 105}, context)
        self.assertEqual(changed['preferred']['min_floor'], 6)
        strict, _ = self.search({'min_floor': 6, 'preferred': {'min_floor': None}}, changed)
        self.assertEqual(strict['preferences']['min_floor'], 6)
        self.assertIsNone(strict['preferred']['min_floor'])

    def test_conflicting_new_hard_and_optional_are_rejected_before_mutation(self):
        with self.assertRaisesRegex(ValidationError, 'Duplicate hard/optional'):
            self.search({'min_floor': 8, 'preferred': {'min_floor': 8}})
        self.assertIsNone(self.context['preferences'].get('min_floor'))

    def test_clearing_optional_does_not_clear_independent_required(self):
        context, _ = self.search({'budget': 105})
        changed, _ = self.search({'preferred': {'budget': None}}, context)
        self.assertEqual(changed['preferences']['budget'], 105)

    def test_schema_and_access_scope(self):
        for args in ({"complex_id": 2}, {"required": {"developer_id": 1}},
                     {"required": {"budget": True}}, {"required": {"budget": float("nan")}},
                     {"required": {"rooms": 5}}, {"required": {"min_area": 90, "max_area": 20}},
                     {"required": {"min_floor": 10, "max_floor": 2}}):
            with self.subTest(args=args), self.assertRaises(ValidationError):
                self.search(args)
        other = feed()
        other["projects"][0]["id"] = "other"
        with override_settings(CATALOG_COMPLEX_EXTERNAL_ID="other"):
            import_feed(other, observed_at=timezone.now())
        foreign = Apartment.objects.filter(floor__section__building__stage__complex__external_id="other").first()
        _, result = execute("get_apartment_details", {"apartment_id": foreign.pk}, self.context)
        self.assertEqual(result["status"], "unavailable")
        with self.assertRaises(ValidationError):
            execute("delete_everything", {}, self.context)

    def test_floor_building_finishing_and_stale(self):
        apartment = Apartment.objects.first()
        _, result = self.search({"required": {"building_id": apartment.floor.section.building_id,
                                             "min_floor": 3, "max_floor": 3}})
        self.assertEqual(len(result["cards"]), 3)
        _, result = self.search({"required": {"finishing": "чистовая"}})
        self.assertEqual(result["status"], "unsupported_filter")
        ResidentialComplex.objects.update(catalog_synced_at=timezone.now() - timedelta(hours=2))
        _, result = self.search({})
        self.assertEqual(result["status"], "catalog_unavailable")

    @patch('django.utils.timezone.now', new=lambda: timezone.datetime.fromisoformat('2026-12-26T16:00:00+08:00'))
    def test_material_allowlist_dates_scope_audience(self):
        _, result = execute("get_purchase_terms", {}, self.context)
        self.assertEqual(result["status"], "ok")
        source = {"id": "synthetic", "locator": "test-source", "status": "approved", "audience": "public",
                  "topic": "purchase_terms", "content": "Синтетический тест, не условия застройщика",
                  "valid_from": (timezone.now() - timedelta(days=1)).isoformat(),
                  "valid_until": (timezone.now() + timedelta(days=1)).isoformat()}
        registry = {"project_external_id": "1368", "sources": [source]}
        with patch("apps.chat.tools.Path.read_text", return_value=json.dumps(registry)):
            _, result = execute("get_purchase_terms", {}, self.context)
            self.assertEqual(result["sources"][0]["source"], "test-source")
        for changes in ({"status": "review_only"}, {"audience": "realtor"},
                        {"valid_until": "2020-01-01T00:00:00+00:00"}):
            registry["sources"] = [{**source, **changes}]
            with patch("apps.chat.tools.Path.read_text", return_value=json.dumps(registry)):
                _, result = execute("get_purchase_terms", {}, self.context)
                self.assertEqual(result["status"], "no_approved_material")


    def test_material_boundaries_and_project_isolation(self):
        now = timezone.now()
        base = {"id": "fixture", "title": "Тестовый источник", "status": "approved",
                "audience": "public", "topic": "complex_info", "content": "Только тестовый факт",
                "valid_from": (now - timedelta(days=1)).isoformat(),
                "valid_until": (now + timedelta(days=1)).isoformat()}
        for changes in ({"project_external_id": "foreign"}, {"topic": "purchase_terms"},
                        {"valid_from": (now + timedelta(seconds=1)).isoformat()},
                        {"valid_until": now.isoformat()}, {"valid_from": "invalid"},
                        {"valid_until": "2027-01-01"}, {"content": ""}, {"status": "pending"}):
            registry = {"project_external_id": "1368", "sources": [{**base, **changes}]}
            with self.subTest(changes=changes), patch("apps.chat.tools.Path.read_text", return_value=json.dumps(registry)), patch("apps.chat.tools.timezone.now", return_value=now):
                _, result = execute("get_complex_info", {}, self.context)
                self.assertEqual(result["sources"], [])
                self.assertEqual(result["status"], "no_approved_material")
        with override_settings(CATALOG_COMPLEX_EXTERNAL_ID="foreign"):
            _, result = execute("get_complex_info", {}, self.context)
            self.assertEqual(result["sources"], [])


def at_material_date(timestamp):
    def mark(test):
        test.material_date = timezone.datetime.fromisoformat(timestamp)
        return test
    return mark


@override_settings(LLM_ENABLED=True, LLM_MODEL="test", CATALOG_COMPLEX_EXTERNAL_ID="1368")
class ToolDialogTests(TransactionTestCase):
    def setUp(self):
        # Freeze before seeding and opening the session so the catalogue is
        # fresh and message timestamps, expiry and rate limits agree.
        when = getattr(getattr(self, self._testMethodName), 'material_date', None)
        if when:
            self.enterContext(patch('django.utils.timezone.now', return_value=when))
        seed()
        self.client = APIClient()
        self.pk = self.client.post("/api/chat/start/", {}, format="json").data["conversation_id"]
        self.url = f"/api/chat/{self.pk}/messages/"

    def send(self, text="Ищу квартиру", **kwargs):
        return self.client.post(self.url, {"request_id": str(uuid.uuid4()), "content": text, **kwargs}, format="json")

    def test_evidence_resolves_second_card_without_selecting_or_changing_search(self):
        context, result = execute('search_apartments', {}, normalize_context({}))
        before = deepcopy(context)
        trace, cards = conversation_evidence('Какая площадь кухни у второго варианта? Покажи планировку', context)
        self.assertEqual(cards[0]['id'], result['cards'][1]['id'])
        self.assertEqual(trace[0]['arguments']['apartment_id'], result['cards'][1]['id'])
        self.assertEqual(context['preferences'], before['preferences'])
        self.assertEqual(context['last_search'], before['last_search'])
        self.assertEqual(context['selected_apartment_ids'], [])
        _, followup = conversation_evidence('А что известно об отделке?', context)
        self.assertEqual(followup[0]['id'], cards[0]['id'])

    def test_price_gap_evidence_is_read_only_and_never_uses_stale_price(self):
        context = normalize_context({})
        context['preferences'].update(rooms=2, budget=100)
        before = deepcopy(context)
        text = 'Если ничего не подходит, насколько нужно увеличить бюджет? Пока условия поиска не меняй'
        trace, cards = conversation_evidence(text, context)
        self.assertEqual(trace[0]['result']['increase_rub'], '6.00')
        self.assertEqual(context, before)
        self.assertEqual(cards, [])
        ResidentialComplex.objects.update(catalog_synced_at=timezone.now() - timedelta(days=2))
        trace, _ = conversation_evidence(text, context)
        self.assertEqual(trace[0]['result']['status'], 'catalog_unavailable')
        self.assertNotIn('minimum_price_rub', trace[0]['result'])

    def test_family_range_alias_and_lower_budget_preserve_wishes(self):
        with patch.object(OllamaAdapter, 'complete', side_effect=[
                call('search_apartments', {'rooms': 2, 'max_budget': 14000000,
                                         'preferred': {'min_floor': 6}}), 'Посмотрите варианты.']):
            result = self.send('Нужна двухкомнатная от 10 до 14 млн. Желательно выше пятого этажа').data
        self.assertEqual(result['context']['preferences']['budget'], 14000000)
        self.assertEqual(result['context']['preferences']['min_budget'], 10000000)
        with patch.object(OllamaAdapter, 'complete') as model:
            lowered = self.send('Давай снизим бюджет до 12 млн. Остальные пожелания оставим').data
        model.assert_not_called()
        self.assertEqual(lowered['context']['preferences']['budget'], 12000000)
        self.assertEqual(lowered['context']['preferences']['min_budget'], 10000000)
        self.assertEqual(lowered['context']['preferred']['min_floor'], 6)

    def test_family_freshness_and_handoff_are_known_server_facts(self):
        with patch.object(OllamaAdapter, 'complete') as model:
            fresh = self.send('Когда последний раз обновлялись цены и наличие?').data
            contact = self.send('Хочу обсудить его с человеком. Как оставить заявку?').data
        model.assert_not_called()
        self.assertIn('Последнее обновление', fresh['messages'][-1]['content'])
        self.assertTrue(contact['messages'][-1]['metadata']['contact_form']['requested'])
        self.assertIsNone(contact.get('lead_id'))

    def test_project_choice_uses_free_reply_without_lookup_and_keeps_preferences(self):
        conversation = Conversation.objects.get(pk=self.pk)
        conversation.context['preferences'].update(rooms=2, budget=10000000)
        conversation.save(update_fields=['context'])
        for text in ['Интересует ЖК сибиряков', 'Сибиряков', 'Хочу квартиру в Сибирякове',
                     'Меня интересует ЖК «Сибиряков».']:
            payload = {'request_id': str(uuid.uuid4()), 'content': text}
            with self.subTest(text=text), patch.object(OllamaAdapter, 'complete', return_value='Помогу с подбором.') as model:
                result = self.client.post(self.url, payload, format='json').data
                self.assertEqual(self.client.post(self.url, payload, format='json').data, result)
                self.assertEqual(result['context']['preferences'], conversation.context['preferences'])
                self.assertEqual(result['messages'][-1]['metadata']['tools'], [])
                self.assertNotIn('tools', model.call_args.kwargs)
                model.assert_called_once()
        for text in ['Интересует ЖК Сибиряков, какие школы рядом?',
                     'Сибиряков: двушка до 10 млн', 'Расскажите о ЖК Сибиряков',
                     'Когда сдадут ЖК Сибиряков?', 'Сибиряков?', 'Интересует ЖК Другой']:
            with self.subTest(text=text):
                self.assertFalse(project_interest(text))

    def test_cash_and_loan_do_not_exclude_cheaper_two_room_apartment(self):
        Apartment.objects.filter(rooms=2).update(price_rub=7500000)
        payload = {'request_id': str(uuid.uuid4()), 'content':
                   'У нас на руках 8 млн и планируем взять ешё 2 млн в ипотеку. Нужно двухкомнатная'}
        with patch.object(OllamaAdapter, 'complete', side_effect=[
                call('search_apartments', {'rooms': 2, 'budget': 8000000,
                                         'required': {'min_budget': 8000000}}), 'Нашёл.']) as model:
            result = self.client.post(self.url, payload, format='json').data
            self.assertEqual(result['context']['preferences']['budget'], 10000000)
            self.assertIsNone(result['context']['preferences']['min_budget'])
            cards = result['messages'][-1]['metadata']['cards']
            self.assertTrue(cards)
            self.assertTrue(all(c['rooms'] == 2 and float(c['price_rub']) == 7500000 for c in cards))
            self.assertEqual(self.client.post(self.url, payload, format='json').data, result)
            self.assertEqual(model.call_count, 2)

    def test_long_cash_and_mortgage_request_fits_tools_context(self):
        text = ('Нам нужна двухкомнатная квартира. У нас в наличии 8 млн и планируем '
                'взять в ипотеку еще 2 млн. Что можете предложить?')
        self.assertEqual(cash_plus_mortgage_budget(text), 10000000)
        Apartment.objects.filter(rooms=2).update(price_rub=12134474)
        with patch.object(OllamaAdapter, 'complete', side_effect=[
                call('search_apartments', {'rooms': 2, 'budget': 8000000}), 'Нет вариантов.']) as model:
            result = self.send(text).data
        self.assertEqual(model.call_count, 2)
        self.assertEqual(result['context']['preferences']['budget'], 10000000)
        self.assertIn('12 134 474', result['messages'][-1]['content'].replace('\u202f', ' '))

    def test_cash_and_loan_replace_saved_price_floor_in_existing_dialog(self):
        conversation = Conversation.objects.get(pk=self.pk)
        conversation.context['preferences'].update(rooms=2, min_budget=8000000, budget=10000000)
        conversation.context['preferred'] = {'budget': None, 'min_budget': None}
        conversation.save(update_fields=['context'])
        Apartment.objects.filter(rooms=2).update(price_rub=12134474)
        payload = {'request_id': str(uuid.uuid4()), 'content':
                   'У нас на руках 8 млн и планируем взять ешё 2 млн в ипотеку. Нужно двухкомнатная'}
        with patch.object(OllamaAdapter, 'complete', side_effect=[
                call('search_apartments', {'rooms': 2, 'budget': 10000000}), 'Нет вариантов.']):
            result = self.client.post(self.url, payload, format='json').data
            self.assertEqual(self.client.post(self.url, payload, format='json').data, result)
        self.assertIsNone(result['context']['preferences']['min_budget'])
        self.assertEqual(result['context']['preferences']['budget'], 10000000)
        message = result['messages'][-1]
        self.assertIn('12 134 474 ₽', message['content'].replace('\u202f', ' '))
        self.assertNotIn('[номер скрыт]', message['content'])
        self.assertEqual(message['metadata']['cards'], [])

    def test_six_to_ten_million_range_replay_more_and_handoff(self):
        Apartment.objects.update(price_rub=11000000)
        for number, price in [('1', 5999999), ('2', 6000000), ('3', 9999999), ('4', 10000000)]:
            Apartment.objects.filter(number=number).update(price_rub=price)
        payload = {'request_id': str(uuid.uuid4()), 'content': 'нужна квартира от 6 млн до 10 млн'}
        with patch.object(OllamaAdapter, 'complete', side_effect=[
                call('search_apartments', {'min_budget': 6000000, 'budget': 10000000}), 'Нашёл.']) as model:
            response = self.client.post(self.url, payload, format='json')
            self.assertEqual(response.status_code, 200)
            result = response.data
            self.assertEqual(result['messages'][-1]['metadata']['type'], 'llm_reply')
            self.assertEqual([float(c['price_rub']) for c in result['messages'][-1]['metadata']['cards']],
                             [6000000, 9999999, 10000000])
            self.assertEqual(self.client.post(self.url, payload, format='json').data, result)
            self.assertEqual(model.call_count, 2)
            self.send('Покажи ещё')
            self.assertEqual(model.call_count, 2)
        context = Conversation.objects.get(pk=self.pk).context
        self.assertEqual(context['preferences']['min_budget'], 6000000)
        self.assertEqual(context['preferences']['budget'], 10000000)
        self.assertIn('"min_budget": 6000000', build_messages(Conversation.objects.get(pk=self.pk))[1]['content'])
        url = result['contact_form']['url']
        preview = self.client.post(url, {'action': 'preview', 'name': 'Тест', 'phone': '89990000001',
                                       'inquiry_type': 'consultation'})
        self.assertContains(preview, 'Бюджет от')
        self.assertContains(preview, 'Бюджет до')
        draft = Conversation.objects.get(pk=self.pk).context['handoff_draft']
        self.assertEqual(draft['preferences']['min_budget'], 6000000)

    def test_explicit_price_range_overrides_model_and_reversed_keeps_context(self):
        with patch.object(OllamaAdapter, 'complete', side_effect=[
                call('search_apartments', {'required': {'min_budget': 0, 'budget': 1000}}), 'Нашёл.']):
            result = self.send('Нужна квартира от 101 до 106 рублей').data
        self.assertEqual(result['context']['preferences']['min_budget'], 101)
        self.assertEqual(result['context']['preferences']['budget'], 106)
        before = deepcopy(result['context']['preferences'])
        with patch.object(OllamaAdapter, 'complete', side_effect=[
                call('search_apartments', {'min_budget': 6000000, 'budget': 10000000}), 'Нашёл.']):
            reversed_ = self.send('Квартира от 10 млн до 6 млн').data
        self.assertIn('Уточните диапазон бюджета', reversed_['messages'][-1]['content'])
        self.assertEqual(reversed_['messages'][-1]['metadata']['cards'], [])
        self.assertEqual(reversed_['context']['preferences'], before)

    def test_stale_catalog_explains_reason_and_recovers_after_refresh(self):
        stale = timezone.now() - timedelta(days=2)
        ResidentialComplex.objects.update(catalog_synced_at=stale)
        with patch.object(OllamaAdapter, 'complete', side_effect=[
                call('search_apartments', {'budget': 6000000}), 'Вот варианты.']):
            result = self.send('Подскажите какие квартиры у вас в наличии за 6 млн').data
        message = result['messages'][-1]
        self.assertEqual(message['metadata']['cards'], [])
        self.assertIn('давно не обновлялись', message['content'])
        self.assertIn(timezone.localtime(stale).strftime('%d.%m.%Y в %H:%M'), message['content'])
        self.assertIn('не значит, что подходящих квартир нет', message['content'])
        self.assertEqual(result['context']['preferences']['budget'], 6000000)
        ResidentialComplex.objects.update(catalog_synced_at=timezone.now())
        with patch.object(OllamaAdapter, 'complete', side_effect=[
                call('search_apartments', {}), 'Вот варианты.']):
            refreshed = self.send('Повтори поиск').data
        self.assertTrue(refreshed['messages'][-1]['metadata']['cards'])
        self.assertEqual(refreshed['context']['preferences']['budget'], 6000000)

    def test_unrelated_arithmetic_redirects_without_model_and_preserves_search(self):
        with patch.object(OllamaAdapter, 'complete', side_effect=[
                call('search_apartments', {'budget': 108, 'rooms': 2}), 'Вот варианты.']):
            first = self.send('Двушка до 108 рублей').data
        for text in ['Сколько будет 3+2?', '3 + 2', 'Посчитайте: 9 * 7',
                     'сколько получится 3 плюс 2?', 'Вычисли 10 разделить на 2']:
            payload = {'request_id': str(uuid.uuid4()), 'content': text}
            with self.subTest(text=text), patch.object(OllamaAdapter, 'complete') as adapter:
                response = self.client.post(self.url, payload, format='json')
                self.assertEqual(response.status_code, 200)
                result = response.data
                message = result['messages'][-1]
                self.assertIn('ЖК «Сибиряков»', message['content'])
                self.assertTrue(message['metadata']['topic_redirect'])
                self.assertEqual(result['context']['preferences'], first['context']['preferences'])
                self.assertEqual(result['context']['last_search'], first['context']['last_search'])
                replay = self.client.post(self.url, payload, format='json')
                self.assertEqual(replay.data, result)
                adapter.assert_not_called()

    def test_purchase_calculation_and_greeting_reach_model(self):
        for text in ['Здравствуйте', 'Сколько будет 25% от цены квартиры?',
                     'У квартиры площадь 30+2 м²?', '3+2, а какие квартиры есть?']:
            with self.subTest(text=text), patch.object(OllamaAdapter, 'complete', return_value='Помогу с квартирой.') as adapter:
                response = self.send(text)
                self.assertEqual(response.status_code, 200)
                self.assertFalse(response.data['messages'][-1]['metadata'].get('topic_redirect'))
                adapter.assert_called_once()

    def test_cheaper_keeps_filters_and_uses_selected_price(self):
        outputs = [call("search_apartments", {"budget": 108, "rooms": 2, "preferred": {"min_floor": 6}}), "Вот варианты."]
        with patch.object(OllamaAdapter, "complete", side_effect=outputs):
            first = self.send("Двушка до 108 рублей, желательно выше пятого").data
        cards = first["messages"][-1]["metadata"]["cards"]
        self.client.post(self.url, {"request_id": str(uuid.uuid4()), "action": "select_apartment",
                                    "apartment_id": cards[-1]["id"]}, format="json")
        cheaper = self.send("А из того, что уже показали, найдётся что-нибудь ещё гуманнее по цене?").data
        self.assertNotEqual(cheaper['messages'][-1]['content'], first['messages'][-1]['content'])
        self.assertEqual(cheaper["context"]["preferences"], first["context"]["preferences"])
        self.assertEqual(cheaper["context"]["preferred"], first["context"]["preferred"])
        result = cheaper["messages"][-1]["metadata"]["cards"]
        self.assertEqual([card["id"] for card in result], [card["id"] for card in cards[:-1]])
        detail_message = self.send("А какая площадь?").data['messages'][-1]
        details = detail_message['metadata']
        self.assertEqual(details["cards"][0]["id"], cards[-1]["id"])
        self.assertIn(str(details['cards'][0]['area_m2']) + ' м²', detail_message['content'])

    def test_colloquial_search_followups_keep_required_filters(self):
        outputs = [
            call("search_apartments", {"budget": 12_000_000, "rooms": 2, "min_floor": 6}),
            call("search_apartments", {"budget": 12_000_000, "rooms": 2, "preferred": {"min_floor": 6}}),
            "Вот варианты.",
        ]
        with patch.object(OllamaAdapter, "complete", side_effect=outputs) as complete:
            first = self.send("Нужна двушка. Двенадцать миллионов — мой потолок, выше пятого было бы приятнее.").data
            relaxed = self.send("Кстати, низкие этажи тоже смотрю. Потолок по деньгам оставь как был.").data
            revised = self.send("Теперь представь, что денег только десять с половиной, остальное без изменений.").data
        self.assertEqual(complete.call_count, 3)
        self.assertEqual(first["context"]["preferred"]["min_floor"], 6)
        self.assertIsNone(relaxed["context"]["preferred"]["min_floor"])
        self.assertIsNone(relaxed["context"]["preferences"].get("min_floor"))
        self.assertEqual(relaxed["context"]["preferences"]["budget"], 12_000_000)
        self.assertEqual(revised["context"]["preferences"]["rooms"], 2)
        self.assertEqual(revised["context"]["preferences"]["budget"], 10_500_000)
        self.assertEqual(revised["messages"][-1]["metadata"]["llm_calls"], 0)

    @override_settings(SETTINGS_MODULE="config.settings_live", CHAT_SYNTHETIC_DEMO=False)
    @patch("apps.knowledge.retrieval.search_materials", return_value={"status": "no_approved_material", "sources": []})
    @at_material_date('2026-11-28T12:00:00+08:00')
    def test_mortgage_remainder_uses_selected_price_without_reasking_deposit(self, _search):
        apartment = Apartment.objects.first()
        apartment.price_rub = 12134474
        apartment.save(update_fields=['price_rub'])
        self.client.post(self.url, {'request_id': str(uuid.uuid4()), 'action': 'select_apartment',
                                   'apartment_id': apartment.pk}, format='json')
        payload = {'request_id': str(uuid.uuid4()), 'content':
                   'Этот вариант нам подходит. недостающий остаток 4 134 474 мы можем взять через ипотеку?'}
        with patch.object(OllamaAdapter, 'complete', side_effect=[call('get_purchase_terms', {}), 'Рассмотрим варианты.']):
            result = self.client.post(self.url, payload, format='json').data
        message = result['messages'][-1]
        self.assertNotIn('вымышлен', message['content'])
        self.assertNotIn('Какую часть стоимости', message['content'])
        self.assertIn('65,92%', message['content'])
        self.assertIn('На какой срок', message['content'])
        self.assertTrue(all(s['test_only'] for s in message['metadata']['sources']))
        self.assertEqual(result['context']['mortgage_topic']['parameters'], {'loan': 4134474})
        self.assertEqual(self.client.post(self.url, payload, format='json').data, result)
        revised = self.send('Кредит 9 млн').data
        self.assertIn('25,83%', revised['messages'][-1]['content'])
        self.assertNotIn('65,92%', revised['messages'][-1]['content'])

    @override_settings(SETTINGS_MODULE="config.settings_live", CHAT_SYNTHETIC_DEMO=False)
    @patch("apps.knowledge.retrieval.search_materials", return_value={"status": "no_approved_material", "sources": []})
    @at_material_date('2026-11-28T12:00:00+08:00')
    def test_purchase_topic_followups(self, _search):
        outputs = [call("get_purchase_terms", {}), "Вот условия."] * 3
        with patch.object(OllamaAdapter, "complete", side_effect=outputs):
            cash = self.send("Если я сразу внесу всю сумму своими деньгами, цена будет ниже?").data
            self.assertIn("скидку 3%", cash["messages"][-1]["content"])
            self.send("Какие ипотечные условия вы можете предложить?")
            ambiguous = self.send("А какой взнос?").data["messages"][-1]["content"]
            self.assertEqual(ambiguous.count("?"), 1)
            self.assertIn("10% или под 15%", ambiguous)
            followup = self.send("А если взнос 25%?").data["messages"][-1]["content"]
            self.assertIn("Вы указали взнос 25%", followup)
            self.assertIn("нужен взнос от 30%", followup)
            self.assertIn("Вариант под 15% можно рассмотреть", followup)
            self.assertNotIn('10% годовых на весь срок', followup)
            self.assertTrue(followup.endswith("На какую сумму кредита рассчитываете?"))
            amount = self.send("7 млн").data["messages"][-1]["content"]
            self.assertIn("от 1 до 6 млн ₽", amount)
            self.assertTrue(amount.endswith("На какой срок планируете взять кредит?"))
            confirmed = self.send("25 лет").data
            self.assertEqual(confirmed["context"]["mortgage_topic"]["parameters"],
                             {"down_payment": 25, "loan": 7_000_000, "term": 25})
            self.assertIn("Вариант под 15% подходит по указанным параметрам", confirmed["messages"][-1]["content"])
            self.assertNotIn("?", confirmed["messages"][-1]["content"])
            self.send("Расскажите про ипотеку под 15%")
            term = self.send("На какой срок?").data["messages"][-1]["content"]
            self.assertIn("от 5 до 25 лет", term)
            self.assertNotIn("от 5 до 20 лет", term)

    @override_settings(SETTINGS_MODULE="config.settings_live", CHAT_SYNTHETIC_DEMO=False)
    @patch("apps.knowledge.retrieval.search_materials")
    @at_material_date('2026-11-28T12:00:00+08:00')
    def test_mortgage_limits_and_approved_followup(self, retrieve):
        retrieve.return_value = {"status": "no_approved_material", "sources": []}
        with patch.object(OllamaAdapter, "complete", side_effect=[call("get_purchase_terms", {}), "Вот условия."]):
            start = self.send("Ипотека: взнос 30%, кредит 6 000 000 ₽ на 20 лет").data
        reply = start["messages"][-1]["content"]
        self.assertIn("Вариант под 10% подходит по указанным параметрам", reply)
        self.assertIn("Вариант под 15% подходит по указанным параметрам", reply)
        self.assertNotIn("вымышлен", reply)
        self.assertTrue(all(s.get('test_only') for s in start['messages'][-1]['metadata']['sources']))
        self.assertNotIn("?", reply)
        failure = self.send("Кредит 10,01 млн на 26 лет").data["messages"][-1]["content"]
        self.assertIn("сумма кредита должна быть от 1 до 10 млн ₽", failure)
        self.assertIn("срок должен быть от 5 до 25 лет", failure)
        self.assertNotIn("подходит по указанным параметрам", failure)
        self.assertNotIn("?", failure)

        retrieve.return_value = {"status": "ok", "sources": [
            {"id": "approved", "title": "Подтверждённая программа", "content": "Действует отдельный порядок."},
        ]}
        approved = self.send("Кредит 5,5 млн").data
        self.assertIn("Действует отдельный порядок.", approved["messages"][-1]["content"])
        self.assertNotIn("вымышленные условия", approved["messages"][-1]["content"])
        self.assertNotIn("mortgage_topic", approved["context"])

    @at_material_date('2026-12-26T16:00:00+08:00')
    def test_loop_replay_context_topic_and_recovery(self):
        outputs = [call("search_apartments", {"required": {"rooms": 4, "budget": 106}}), "Нашёл варианты.",
                   call("get_complex_info", {}), "Утверждённого описания пока нет.",
                   call("search_apartments", {"required": {"budget": 104}}), "Бюджет изменён."]
        def adapter(messages, tools=None):
            self.assertFalse(connection.in_atomic_block)
            self.assertLessEqual(prompt_bound(messages, tools) + 512, 4096)
            if isinstance(outputs[0], str):
                visitor = Conversation.objects.get(pk=self.pk).messages.filter(role="visitor").latest("id")
                self.assertTrue(visitor.metadata["tools"])
            return outputs.pop(0)
        with patch.object(OllamaAdapter, "complete", side_effect=adapter) as mocked:
            payload = {"request_id": str(uuid.uuid4()), "content": "Четырёхкомнатную до 106 рублей"}
            first = self.client.post(self.url, payload, format="json")
            self.assertEqual(first.data["processing"]["status"], "llm_reply")
            self.assertEqual(self.client.post(self.url, payload, format="json").data, first.data)
            self.assertEqual(mocked.call_count, 2)
            self.assertTrue(first.data["messages"][-1]["metadata"]["tools"])
            # Keep exercising a model-initiated lookup. Courtyard facts now
            # have a separate, server-rendered path.
            self.send("О каком ЖК речь?")
            yard = self.send("Какие сведения о дворе подтверждены?").data['messages'][-1]
            self.assertEqual(yard['metadata']['facts']['yard_plan'], 'present')
            self.send("Бюджет теперь 104")
        context = Conversation.objects.get(pk=self.pk).context
        self.assertEqual(context["preferences"]["rooms"], 4)
        self.assertEqual(context["preferences"]["budget"], 104)
        restored = self.client.get(self.url).data
        self.assertTrue(restored["messages"][-1]["metadata"]["cards"])

    def test_invented_studio_rejected_then_area_search_corrected(self):
        outputs = [call("search_apartments", {"rooms": 0, "min_area": 60}),
                   call("search_apartments", {"min_area": 60}), "Нашёл."]
        def adapter(messages, tools=None):
            self.assertLessEqual(prompt_bound(messages, tools) + 512, 4096)
            if len(outputs) == 2:
                self.assertEqual([t["function"]["name"] for t in tools], ["search_apartments"])
            return outputs.pop(0)
        with patch.object(OllamaAdapter, "complete", side_effect=adapter):
            result = self.send("Нужна квартира от 60 квадратов").data
        message = result["messages"][-1]
        self.assertEqual(message["metadata"]["tools"][0]["result"]["status"], "invalid_arguments")
        self.assertTrue(message["metadata"]["cards"])
        context = Conversation.objects.get(pk=self.pk).context
        self.assertIsNone(context["preferences"]["rooms"])
        self.assertEqual(context["preferences"]["min_area"], 60)

    def test_reversed_user_range_is_not_silently_swapped_by_model(self):
        with patch.object(OllamaAdapter, 'complete', side_effect=[
                call('search_apartments', {'min_area': 60, 'max_area': 80}), 'Нашёл']):
            result = self.send('Площадь от 80 до 60 метров').data
        self.assertIn('Уточните диапазон', result['messages'][-1]['content'])
        self.assertFalse(result['messages'][-1]['metadata']['cards'])
        self.assertIsNone(result['context']['preferences']['min_area'])

    def test_explicit_ruble_budget_cannot_be_scaled_by_model(self):
        with patch.object(OllamaAdapter, 'complete', side_effect=[
                call('search_apartments', {'required': {'budget': 1000000000}}), 'Нашёл']):
            result = self.send('Нужна квартира до 1 рубля').data
        self.assertEqual(result['context']['preferences']['budget'], 1)
        self.assertFalse(result['messages'][-1]['metadata']['cards'])

    def test_refusal_cannot_be_rephrased_as_no_consent_required(self):
        with patch.object(OllamaAdapter, 'complete', return_value='Согласие не требуется'):
            result = self.send('Не согласен на обработку данных').data
        self.assertIn('Без отдельного согласия', result['messages'][-1]['content'])
        self.assertIsNone(result.get('lead_id'))

    def test_return_does_not_advance_page_without_request(self):
        with patch.object(OllamaAdapter, 'complete', side_effect=[
                call('search_apartments', {}), 'Нашёл',
                call('search_apartments', {'more': True}),
                call('search_apartments', {'more': False}), 'Повторяю']):
            first = self.send('Покажи квартиры').data['messages'][-1]['metadata']['cards']
            result = self.send('Вернёмся к квартирам: повторите первые варианты с прежними условиями').data
        self.assertEqual(result['context']['last_search']['page'], 1)
        self.assertEqual(result['messages'][-1]['metadata']['cards'], first)
        self.assertEqual(result['messages'][-1]['metadata']['tools'][0]['result']['status'], 'invalid_arguments')

    def test_explicit_optional_floor_must_not_become_hard_on_first_search(self):
        with patch.object(OllamaAdapter, 'complete', side_effect=[
                call('search_apartments', {'budget': 108, 'min_floor': 7}),
                call('search_apartments', {'budget': 108, 'preferred': {'min_floor': 7}}), 'Нашёл']):
            result = self.send('До 108 рублей. Желательно этаж не ниже седьмого.').data
        self.assertEqual(result['context']['preferred']['min_floor'], 7)
        self.assertIsNone(result['context']['preferences'].get('min_floor'))
        self.assertEqual(result['messages'][-1]['metadata']['tools'][0]['result']['status'], 'invalid_arguments')

    def test_unrequested_rooms_and_exclusive_floor_are_rejected(self):
        cases = [
            ('Повторите варианты', {'rooms': 2}, {}),
            ('Желательно выше шестого этажа', {'preferred': {'min_floor': 6}}, {'preferred': {'min_floor': 7}}),
        ]
        for text, bad, good in cases:
            with self.subTest(text=text), patch.object(OllamaAdapter, 'complete', side_effect=[
                    call('search_apartments', bad), call('search_apartments', good), 'Нашёл']):
                result = self.send(text).data
            self.assertEqual(result['messages'][-1]['metadata']['tools'][0]['result']['status'], 'invalid_arguments')
            self.assertIsNone(result['context']['preferences']['rooms'])

    def test_explicit_studio_persists_without_reciting_filters(self):
        with patch.object(OllamaAdapter, "complete", side_effect=[
                call("search_apartments", {"rooms": 0}), "Нашёл.",
                call("search_apartments", {"rooms": 0, "min_area": 100}), "Нет."]):
            self.assertTrue(self.send("Нужна студия").data["messages"][-1]["metadata"]["cards"])
            message = self.send("От 100 квадратов").data["messages"][-1]
        self.assertNotIn('Сейчас ищу', message['content'])
        self.assertNotIn('площадь от', message['content'])
        self.assertNotIn('До ', message['content'])
        preferences = Conversation.objects.get(pk=self.pk).context['preferences']
        self.assertEqual(preferences['rooms'], 0)
        self.assertEqual(preferences['min_area'], 100)

    def test_budget_only_miss_is_conversational_and_does_not_expand_search(self):
        Apartment.objects.update(price_rub=7000000)
        payload = {'request_id': str(uuid.uuid4()), 'content': 'Подскажите какие квартиры у вас в наличии за 6 млн'}
        with patch.object(OllamaAdapter, 'complete', side_effect=[
                call('search_apartments', {'budget': 6000000}), 'Нет вариантов.']) as adapter:
            response = self.client.post(self.url, payload, format='json').data
            self.assertEqual(self.client.post(self.url, payload, format='json').data, response)
            self.assertEqual(adapter.call_count, 2)
        message = response['messages'][-1]
        self.assertIn('До 6 млн ₽ сейчас квартир нет.', message['content'])
        self.assertIn('дороже?', message['content'])
        for phrase in ['Сейчас ищу', 'услови', 'фильтр', 'не меняю']:
            self.assertNotIn(phrase, message['content'])
        self.assertEqual(message['content'].count('?'), 1)
        self.assertEqual(message['metadata']['cards'], [])
        self.assertEqual(response['context']['preferences']['budget'], 6000000)
        room_reply = empty_search_reply({'preferences': {'budget': 6000000, 'rooms': 2}}).replace('\u202f', ' ')
        self.assertIn('двухкомнатных до 6 000 000 ₽ нет', room_reply)
        self.assertIn('Самая доступная двухкомнатная — 7 000 000 ₽', room_reply)

    def test_accepting_nearest_price_returns_real_cheapest_apartment_and_replays(self):
        Apartment.objects.update(price_rub=9000000)
        cheapest = Apartment.objects.order_by('pk').first()
        cheapest.price_rub = 7250000
        cheapest.save(update_fields=['price_rub'])
        sold = Apartment.objects.order_by('pk').last()
        sold.price_rub = 6200000
        sold.source_status = Apartment.SourceStatus.SOLD
        sold.save(update_fields=['price_rub', 'source_status'])
        for text in ['Да, какой ближайший возможный вариант?', 'Да', 'Покажите ближайшую квартиру',
                     'Покажите ее', 'Покажите её', 'Покажите ее карточку', 'Покажи её карточку']:
            with self.subTest(text=text):
                with patch.object(OllamaAdapter, 'complete', side_effect=[
                        call('search_apartments', {'budget': 6000000}), 'Нет.']):
                    self.send('Подскажите какие квартиры у вас в наличии за 6 млн')
                payload = {'request_id': str(uuid.uuid4()), 'content': text}
                with patch.object(OllamaAdapter, 'complete') as adapter:
                    response = self.client.post(self.url, payload, format='json').data
                    self.assertEqual(self.client.post(self.url, payload, format='json').data, response)
                    adapter.assert_not_called()
                message = response['messages'][-1]
                self.assertEqual([card['id'] for card in message['metadata']['cards']], [cheapest.pk])
                self.assertIn('7 250 000 ₽', message['content'])
                self.assertNotIn('дороже?', message['content'])
                self.assertEqual(response['context']['preferences']['budget'], 7250000)

    def test_show_offered_two_room_then_its_card_does_not_repeat_empty_search(self):
        Apartment.objects.filter(rooms=2).update(price_rub=13000000)
        cheapest = Apartment.objects.filter(rooms=2).first()
        cheapest.price_rub = 12134474
        cheapest.save(update_fields=['price_rub'])
        with patch.object(OllamaAdapter, 'complete', side_effect=[
                call('search_apartments', {'rooms': 2, 'budget': 12000000}), 'Нет.']):
            self.send('Нужна двухкомнатная до 12 млн')
        with patch.object(OllamaAdapter, 'complete') as model:
            offered = self.send('Покажите ее').data
        model.assert_not_called()
        self.assertEqual(offered['messages'][-1]['metadata']['cards'][0]['id'], cheapest.pk)
        payload = {'request_id': str(uuid.uuid4()), 'content': 'Покажите ее карточку'}
        with patch.object(OllamaAdapter, 'complete', return_value='Вот её карточка.') as model:
            details = self.client.post(self.url, payload, format='json').data
            self.assertEqual(self.client.post(self.url, payload, format='json').data, details)
        model.assert_not_called()
        self.assertEqual(details['messages'][-1]['metadata']['cards'][0]['id'], cheapest.pk)
        self.assertEqual(details['context']['preferences'], offered['context']['preferences'])
        self.assertNotIn('дороже?', details['messages'][-1]['content'])

    def test_nearest_price_needs_agreement_and_keeps_other_requirements(self):
        context = normalize_context({'preferences': {'budget': 1, 'rooms': 2},
                                     'preferred': {'min_floor': 6}})
        self.assertIsNone(nearest_price_reply('Да', context))
        self.assertIsNone(nearest_price_reply('Покажите ее', context))
        empty_search_reply(context, publish=True)
        for text in ['Нет', 'Нет, только до 6 млн', '?', 'Да, но не дороже 6 млн',
                     'Покажите её, но не дороже 6 млн']:
            reply = nearest_price_reply(text, context)
            if reply:
                self.assertFalse(reply[1]['cards'])
                self.assertEqual(reply[2]['preferences'], context['preferences'])
        _, metadata, updated = nearest_price_reply('Да', context)
        self.assertTrue(metadata['cards'])
        self.assertTrue(all(card['rooms'] == 2 for card in metadata['cards']))
        self.assertEqual(updated['preferences']['rooms'], 2)
        self.assertEqual(updated['preferred'], context['preferred'])
        ResidentialComplex.objects.update(catalog_synced_at=timezone.now() - timedelta(days=2))
        _, metadata, unchanged = nearest_price_reply('Да', context)
        self.assertFalse(metadata['cards'])
        self.assertEqual(unchanged['preferences']['budget'], 1)

    @at_material_date('2026-12-26T16:00:00+08:00')
    def test_material_sources_survive_history_and_replay(self):
        payload = {"request_id": str(uuid.uuid4()), "content": "О каком ЖК речь?"}
        with patch.object(OllamaAdapter, "complete", side_effect=[call("get_complex_info", {}), "ЖК Сибиряков."]) as adapter:
            result = self.client.post(self.url, payload, format="json").data
            self.assertEqual(self.client.post(self.url, payload, format="json").data, result)
            self.assertEqual(adapter.call_count, 2)
        message = result["messages"][-1]
        self.assertEqual(message["metadata"]["source_ids"], ["project-sibiryakov-v1"])
        self.assertIn("Официальный сайт ЖК «Сибиряков»", message["content"])
        self.assertEqual(self.client.get(self.url).data["messages"][-1], message)

    @at_material_date('2026-12-26T16:00:00+08:00')
    def test_general_complex_question_uses_approved_project_profile(self):
        with patch.object(OllamaAdapter, 'complete') as adapter:
            result = self.send('расскажите о вашем жилом комплексе').data
            short = self.send('О жилом комплексе').data
        adapter.assert_not_called()
        message = result['messages'][-1]
        self.assertEqual(short['messages'][-1]['content'], message['content'])
        self.assertEqual(short['messages'][-1]['metadata']['source_ids'], ['project-sibiryakov-v1'])
        self.assertIn('жилой комплекс бизнес-класса', message['content'])
        self.assertNotIn('Domoplaner', message['content'])
        self.assertNotIn('Источник', message['content'])
        self.assertEqual(message['metadata']['sources'][0]['title'], 'Официальный сайт ЖК «Сибиряков»')
        self.assertEqual(message['metadata']['source_ids'], ['project-sibiryakov-v1'])

    def test_invalid_call_and_loop_limit(self):
        with patch.object(OllamaAdapter, "complete", side_effect=[call("unknown", {}), "Не могу выполнить."]):
            result = self.send()
        self.assertEqual(result.data["messages"][-1]["metadata"]["tools"][0]["result"]["status"], "invalid_arguments")
        with patch.object(OllamaAdapter, "complete", return_value=call("search_apartments", {})) as adapter:
            result = self.send()
        self.assertEqual(adapter.call_count, 3)
        self.assertEqual(result.data["messages"][-1]["metadata"]["code"], "tool_limit")

    def test_actual_model_call_budget(self):
        with override_settings(LLM_MAX_CALLS_PER_CONVERSATION=1), patch.object(
                OllamaAdapter, "complete", return_value=call("search_apartments", {})) as adapter:
            result = self.send()
        self.assertEqual(adapter.call_count, 1)
        self.assertEqual(result.data["messages"][-1]["metadata"]["code"], "budget_exhausted")
        self.assertTrue(result.data["messages"][-1]["metadata"]["cards"])

    def test_selection_rechecks_and_is_idempotent(self):
        apartment = Apartment.objects.first()
        payload = {"request_id": str(uuid.uuid4()), "action": "select_apartment", "apartment_id": apartment.pk}
        first = self.client.post(self.url, payload, format="json")
        self.assertEqual(first.data["context"]["selected_apartment_ids"], [apartment.pk])
        Apartment.objects.filter(pk=apartment.pk).update(source_status=Apartment.SourceStatus.SOLD)
        self.assertEqual(self.client.post(self.url, payload, format="json").data, first.data)
        payload["request_id"] = str(uuid.uuid4())
        second = self.client.post(self.url, payload, format="json")
        self.assertEqual(second.data["context"]["selected_apartment_ids"], [])
        self.assertEqual(second.data["messages"][-1]["metadata"]["status"], "unavailable")

    def test_native_tools_wire(self):
        response = MagicMock()
        body = {"done": True, "done_reason": "stop", "message": call("search_apartments", {})}
        response.__enter__.return_value.read.return_value = json.dumps(body).encode()
        with override_settings(LLM_ALLOW_LOOPBACK_HTTP=True, LLM_ENDPOINT="http://127.0.0.1:11434"), patch(
                "apps.chat.llm.ollama.build_opener") as factory:
            factory.return_value.open.return_value = response
            result = OllamaAdapter().complete([], tools=TOOLS)
            self.assertEqual(result["tool_calls"][0]["function"]["name"], "search_apartments")
            wire = json.loads(factory.return_value.open.call_args.args[0].data)
            self.assertEqual(wire["tools"], TOOLS)
            self.assertFalse(wire["think"])
