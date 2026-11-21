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
from apps.chat.llm.base import prompt_bound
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


@override_settings(LLM_ENABLED=True, LLM_MODEL="test", CATALOG_COMPLEX_EXTERNAL_ID="1368")
class ToolDialogTests(TransactionTestCase):
    def setUp(self):
        seed()
        self.client = APIClient()
        self.pk = self.client.post("/api/chat/start/", {}, format="json").data["conversation_id"]
        self.url = f"/api/chat/{self.pk}/messages/"

    def send(self, text="Ищу квартиру", **kwargs):
        return self.client.post(self.url, {"request_id": str(uuid.uuid4()), "content": text, **kwargs}, format="json")

    def test_cheaper_keeps_filters_and_uses_selected_price(self):
        outputs = [call("search_apartments", {"budget": 108, "rooms": 2, "preferred": {"min_floor": 6}}), "Вот варианты."]
        with patch.object(OllamaAdapter, "complete", side_effect=outputs):
            first = self.send("Двушка до 108 рублей, желательно выше пятого").data
        cards = first["messages"][-1]["metadata"]["cards"]
        self.client.post(self.url, {"request_id": str(uuid.uuid4()), "action": "select_apartment",
                                    "apartment_id": cards[-1]["id"]}, format="json")
        cheaper = self.send("А из того, что уже показали, найдётся что-нибудь ещё гуманнее по цене?").data
        self.assertEqual(cheaper["context"]["preferences"], first["context"]["preferences"])
        self.assertEqual(cheaper["context"]["preferred"], first["context"]["preferred"])
        result = cheaper["messages"][-1]["metadata"]["cards"]
        self.assertEqual([card["id"] for card in result], [card["id"] for card in cards[:-1]])
        details = self.send("А какая площадь?").data["messages"][-1]["metadata"]
        self.assertEqual(details["cards"][0]["id"], cards[-1]["id"])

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
    def test_purchase_topic_followups(self, _search):
        outputs = [call("get_purchase_terms", {}), "Вот условия."] * 3
        with patch.object(OllamaAdapter, "complete", side_effect=outputs):
            cash = self.send("Если я сразу внесу всю сумму своими деньгами, цена будет ниже?").data
            self.assertIn("скидка 3%", cash["messages"][-1]["content"])
            self.send("Какие ипотечные условия вы можете предложить?")
            ambiguous = self.send("А какой взнос?").data["messages"][-1]["content"]
            self.assertEqual(ambiguous.count("?"), 1)
            self.assertIn("10% или под 15%", ambiguous)
            followup = self.send("А если взнос 25%?").data["messages"][-1]["content"]
            self.assertIn("Вы указали взнос 25%", followup)
            self.assertIn("нужен взнос от 30%", followup)
            self.assertIn("Вариант под 15% можно рассмотреть", followup)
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
    def test_mortgage_limits_and_approved_followup(self, retrieve):
        retrieve.return_value = {"status": "no_approved_material", "sources": []}
        with patch.object(OllamaAdapter, "complete", side_effect=[call("get_purchase_terms", {}), "Вот условия."]):
            start = self.send("Ипотека: взнос 30%, кредит 6 000 000 ₽ на 20 лет").data
        reply = start["messages"][-1]["content"]
        self.assertIn("Вариант под 10% подходит по указанным параметрам", reply)
        self.assertIn("Вариант под 15% подходит по указанным параметрам", reply)
        self.assertIn("Это вымышленные условия", reply)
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
            self.send("Какие сведения о дворе подтверждены?")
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

    def test_explicit_studio_persists_on_followup_and_empty_answer_explains_filters(self):
        with patch.object(OllamaAdapter, "complete", side_effect=[
                call("search_apartments", {"rooms": 0}), "Нашёл.",
                call("search_apartments", {"rooms": 0, "min_area": 100}), "Нет."]):
            self.assertTrue(self.send("Нужна студия").data["messages"][-1]["metadata"]["cards"])
            message = self.send("От 100 квадратов").data["messages"][-1]
        self.assertIn("студия", message["content"])
        self.assertIn("площадь от 100 м²", message["content"])
        self.assertEqual(Conversation.objects.get(pk=self.pk).context["preferences"]["rooms"], 0)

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
