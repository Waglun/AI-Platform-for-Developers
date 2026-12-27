import json
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from threading import Event
from unittest.mock import MagicMock, patch
from urllib.error import HTTPError, URLError

from django.db import close_old_connections, connection, transaction
from django.core.management import call_command, CommandError
from django.test import SimpleTestCase, TransactionTestCase, override_settings
from django.utils import timezone
from rest_framework.test import APIClient

from apps.chat.llm.base import LLMClient, LLMError, build_messages, prompt_bound
from apps.chat.llm.ollama import OllamaAdapter
from apps.chat.models import ChatRequest, Conversation, Message


@override_settings(LLM_ENABLED=True, LLM_ALLOW_LOOPBACK_HTTP=True, LLM_MODEL="test-model",
                   LLM_ENDPOINT="http://127.0.0.1:11434", LLM_TIMEOUT_SECONDS=2)
class AdapterTests(SimpleTestCase):
    def test_response_diagnostic_only_contains_fixed_category(self):
        for message, reason in [
                ({'content': ''}, 'empty_text'), ({'content': '  '}, 'empty_text'),
                ({'thinking': 'private'}, 'thinking'), ({'tool_calls': ['private']}, 'tools_disabled'),
                ({'content': '<think>private'}, 'thinking_markup')]:
            with self.subTest(reason=reason), patch('apps.chat.llm.ollama.build_opener') as factory:
                body = {'done': True, 'done_reason': 'stop', 'message': {'role': 'assistant', **message}}
                factory.return_value.open.return_value.__enter__.return_value.read.return_value = json.dumps(body).encode()
                with self.assertRaises(LLMError) as caught:
                    OllamaAdapter().complete([{'role': 'user', 'content': 'private'}])
                self.assertEqual(str(caught.exception), 'invalid_response')
                self.assertEqual(vars(caught.exception), {'code': 'invalid_response', 'reason': reason})

    def test_wire_format_and_limits(self):
        response = MagicMock()
        response.__enter__.return_value.read.return_value = json.dumps({
            "done": True, "done_reason": "stop", "message": {"role": "assistant", "content": "Ответ"},
        }).encode()
        with patch("apps.chat.llm.ollama.build_opener") as factory:
            factory.return_value.open.return_value = response
            self.assertEqual(OllamaAdapter().complete([{"role": "user", "content": "Запрос"}]), "Ответ")
            args, kwargs = factory.return_value.open.call_args
            body = json.loads(args[0].data)
            self.assertEqual(body["model"], "test-model")
            self.assertFalse(body["think"])
            self.assertFalse(body["stream"])
            self.assertEqual(body["options"]["num_ctx"], 4096)
            self.assertEqual(body["options"]["num_predict"], 512)
            self.assertNotIn("tools", body)
            self.assertEqual(kwargs["timeout"], 2)
            factory.return_value.open.assert_called_once()

    def test_failures_are_sanitized_and_not_retried(self):
        cases = [(TimeoutError("secret"), "timeout"), (URLError("secret"), "unavailable")]
        cases += [(HTTPError("private", status, "secret", {}, None), code)
                  for status, code in [(429, "rate_limited"), (401, "authentication"),
                                       (403, "authentication"), (503, "unavailable")]]
        for error, code in cases:
            with self.subTest(code=code), patch("apps.chat.llm.ollama.build_opener") as factory:
                factory.return_value.open.side_effect = error
                with self.assertRaises(LLMError) as caught:
                    OllamaAdapter().complete([])
                self.assertEqual(str(caught.exception), code)
                factory.return_value.open.assert_called_once()

    def test_invalid_partial_and_tool_responses(self):
        bodies = [b"not json", b"{}", b"x" * 131073, b'{"number":NaN}']
        for choice in [
            {"done_reason": "length", "message": {"content": "partial"}},
            {"done_reason": "stop", "message": {"content": ""}},
            {"done_reason": "stop", "message": {"content": "text", "tool_calls": [{}]}},
            {"done_reason": "stop", "message": {"content": "text", "thinking": "private"}},
            {"done_reason": "stop", "message": {"content": "<think>private</think>text"}},
            {"done_reason": "stop", "message": {"content": "<tool_call>private</tool_call>"}},
        ]:
            bodies.append(json.dumps({"done": True, **choice, "message": {"role": "assistant", **choice["message"]}}).encode())
        for body in bodies:
            with self.subTest(body=body[:30]), patch("apps.chat.llm.ollama.build_opener") as factory:
                factory.return_value.open.return_value.__enter__.return_value.read.return_value = body
                with self.assertRaisesRegex(LLMError, "invalid_response"):
                    OllamaAdapter().complete([])

    def test_configuration_prevents_network(self):
        with patch("apps.chat.llm.ollama.build_opener") as factory:
            with override_settings(LLM_MODEL=""):
                with self.assertRaisesRegex(LLMError, "not_configured"):
                    LLMClient().complete([])
            with override_settings(LLM_ALLOW_LOOPBACK_HTTP=False):
                with self.assertRaisesRegex(LLMError, "configuration"):
                    OllamaAdapter().complete([])
            for endpoint in ["http://example.com", "https://user:pass@example.com", "https://example.com?key=x",
                             "http://localhost:11434", "http://127.0.0.1:bad", "http://127.0.0.1/path",
                             "http://127.0.0.1?key=x", "http://127.0.0.1@external.test"]:
                with override_settings(LLM_ENDPOINT=endpoint):
                    with self.assertRaisesRegex(LLMError, "configuration"):
                        OllamaAdapter().complete([])
            factory.assert_not_called()

    def test_smoke_is_explicit_and_synthetic(self):
        with self.assertRaises(CommandError):
            call_command("llm_smoke")



@override_settings(LLM_ENABLED=True, LLM_ALLOW_LOOPBACK_HTTP=True, LLM_MODEL="test-model",
                   LLM_MAX_CALLS_PER_CONVERSATION=30)
class LLMChatTests(TransactionTestCase):
    def setUp(self):
        self.client = APIClient()
        start = self.client.post("/api/chat/start/", {}, format="json").data
        self.conversation = Conversation.objects.get(pk=start["conversation_id"])
        self.url = f"/api/chat/{self.conversation.pk}/messages/"

    def payload(self, text="Ищу квартиру"):
        return {"request_id": str(uuid.uuid4()), "content": text}

    @override_settings(LLM_MAX_CALLS_PER_CONVERSATION=2, LLM_BUDGET_WINDOW_SECONDS=900)
    def test_old_calls_and_requests_do_not_permanently_block_conversation(self):
        old = timezone.now() - timedelta(seconds=901)
        message = Message.objects.create(conversation=self.conversation, role='assistant',
                                         content='Ранее обсуждали квартиры.',
                                         metadata={'type': 'llm_reply', 'llm_calls': 30})
        Message.objects.filter(pk=message.pk).update(created_at=old)
        for _ in range(3):
            operation = ChatRequest.objects.create(conversation=self.conversation,
                request_id=uuid.uuid4(), payload={}, result={'old': True})
            ChatRequest.objects.filter(pk=operation.pk).update(started_at=old)
        with patch.object(OllamaAdapter, 'complete', return_value='Расскажу об акциях.') as adapter:
            response = self.client.post(self.url, self.payload('Расскажите про действующие акции'), format='json')
        self.assertEqual(response.data['messages'][-1]['metadata']['type'], 'llm_reply')
        adapter.assert_called_once()
        self.assertTrue(Message.objects.filter(pk=message.pk).exists())

    @override_settings(LLM_MAX_CALLS_PER_CONVERSATION=2, LLM_BUDGET_WINDOW_SECONDS=900)
    def test_recent_call_budget_is_enforced_and_recovers_after_window(self):
        message = Message.objects.create(conversation=self.conversation, role='assistant',
                                         content='Ранее обсуждали квартиры.',
                                         metadata={'type': 'llm_reply', 'llm_calls': 2})
        payload = self.payload('Расскажите про действующие акции')
        with patch.object(OllamaAdapter, 'complete') as adapter:
            response = self.client.post(self.url, payload, format='json').data
            self.assertEqual(response['messages'][-1]['metadata']['code'], 'budget_exhausted')
            self.assertIn('подождём', response['messages'][-1]['content'])
            self.assertEqual(self.client.post(self.url, payload, format='json').data, response)
            adapter.assert_not_called()
        old = timezone.now() - timedelta(seconds=901)
        Message.objects.filter(pk=message.pk).update(created_at=old)
        ChatRequest.objects.filter(conversation=self.conversation).update(started_at=old)
        with patch.object(OllamaAdapter, 'complete', return_value='Продолжим.') as adapter:
            response = self.client.post(self.url, self.payload('Продолжим разговор'), format='json')
        self.assertEqual(response.data['messages'][-1]['metadata']['type'], 'llm_reply')
        adapter.assert_called_once()

    def test_utf8_budget_and_direct_oversize_prevents_network(self):
        for text in ["я" * 5000, "🙂" * 5000, "hello" * 1000]:
            Message.objects.create(conversation=self.conversation, role="visitor", content=text)
            with self.assertRaisesRegex(LLMError, "context_budget"):
                build_messages(self.conversation)
        with patch("apps.chat.llm.ollama.build_opener") as factory:
            with self.assertRaisesRegex(LLMError, "context_budget"):
                LLMClient().complete([{"role": "user", "content": "я" * 5000}])
            factory.assert_not_called()

    def test_global_slot_across_connections_and_release_after_error(self):
        from django.db import connections
        other = connections["default"].copy(alias="slot_test")
        try:
            with other.cursor() as cursor:
                cursor.execute("SELECT pg_advisory_lock(320026, 1)")
            with patch("apps.chat.llm.ollama.OllamaAdapter.complete") as adapter:
                result = self.client.post(self.url, self.payload(), format="json")
                self.assertEqual(result.data["messages"][-1]["metadata"]["code"], "busy")
                adapter.assert_not_called()
        finally:
            other.close()
        with patch("apps.chat.llm.ollama.OllamaAdapter.complete", side_effect=LLMError("timeout")):
            with self.assertRaisesRegex(LLMError, "timeout"):
                LLMClient().complete([])
        with patch("apps.chat.llm.ollama.OllamaAdapter.complete", return_value="ok"):
            self.assertEqual(LLMClient().complete([]), "ok")

    def test_network_outside_transaction_and_durable_replay(self):
        def complete(messages, **kwargs):
            self.assertFalse(connection.in_atomic_block)
            self.assertEqual(ChatRequest.objects.get().result, {})
            self.assertEqual(Message.objects.filter(role="visitor").count(), 1)
            return "Какая площадь вам подходит?"
        payload = self.payload()
        with patch("apps.chat.llm.ollama.OllamaAdapter.complete", side_effect=complete) as adapter:
            first = self.client.post(self.url, payload, format="json")
            self.assertEqual(first.data["processing"]["status"], "llm_reply")
            self.assertEqual(self.client.post(self.url, payload, format="json").data, first.data)
            adapter.assert_called_once()
        self.assertEqual(self.conversation.messages.count(), 3)
        with transaction.atomic():
            with self.assertRaisesRegex(LLMError, "transaction_active"):
                LLMClient().complete([])

    def test_error_replay_and_budget(self):
        payload = self.payload()
        with patch("apps.chat.llm.ollama.OllamaAdapter.complete", side_effect=LLMError("timeout")) as adapter:
            first = self.client.post(self.url, payload, format="json")
            self.assertEqual(first.data["messages"][-1]["metadata"]["code"], "timeout")
            self.assertEqual(self.client.post(self.url, payload, format="json").data, first.data)
            with override_settings(LLM_MAX_CALLS_PER_CONVERSATION=1):
                limited = self.client.post(self.url, self.payload(), format="json")
                self.assertEqual(limited.data["messages"][-1]["metadata"]["code"], "budget_exhausted")
            adapter.assert_called_once()

    def test_missing_model_returns_durable_error_without_network(self):
        with override_settings(LLM_MODEL=""), patch("apps.chat.llm.ollama.build_opener") as factory:
            response = self.client.post(self.url, self.payload(), format="json")
            self.assertEqual(response.data["messages"][-1]["metadata"]["code"], "not_configured")
            self.assertEqual(self.conversation.messages.count(), 3)
            factory.assert_not_called()

    def test_history_minimization(self):
        self.conversation.context["contact"] = {"name": "ТестИмя", "phone": "test-contact", "email": "test@example.org"}
        self.conversation.context["legacy"] = {"secret": "legacy-secret"}
        self.conversation.context["preferences"] = {"budget": 9000000, "unknown": "secret-pref"}
        for index in range(10):
            Message.objects.create(conversation=self.conversation, role="visitor",
                                   content=f"{index} ТестИмя test-contact +7 (999) 123-45-67 test@example.org " + "я" * 100)
        with override_settings(LLM_HISTORY_MESSAGES=3):
            messages = build_messages(self.conversation)
        encoded = json.dumps(messages, ensure_ascii=False)
        for value in ["ТестИмя", "test-contact", "999", "test@example.org", "legacy-secret", "secret-pref"]:
            self.assertNotIn(value, encoded)
        self.assertIn("9000000", encoded)
        self.assertLessEqual(len(messages[2:]), 3)
        self.assertLessEqual(prompt_bound(messages) + 512, 4096)
        self.assertTrue(messages[-1]["content"].startswith("9 "))

    def test_return_preserves_current_message_and_selected_public_id(self):
        from apps.chat.tools import TOOLS
        self.conversation.context.update(preferences={'budget': 13000000},
                                         preferred={'min_floor': 6, 'rooms': None},
                                         selected_apartment_ids=[42])
        Message.objects.create(conversation=self.conversation, role='visitor', content='я' * 3000)
        Message.objects.create(conversation=self.conversation, role='assistant', content='карточки ' * 500,
                               metadata={'cards': [{'id': 42}]})
        current = 'Вернёмся к подбору, теперь бюджет до 12 миллионов'
        Message.objects.create(conversation=self.conversation, role='visitor', content=current)
        messages = build_messages(self.conversation, TOOLS)
        self.assertEqual(messages[-1]['content'], current)
        self.assertIn('selected=[42]', messages[1]['content'])
        self.assertIn('"min_floor": 6', messages[1]['content'])
        self.assertLessEqual(prompt_bound(messages, TOOLS) + 512, 4096)
        self.assertFalse(any(m['content'].startswith('я') for m in messages))

    def test_pending_concurrency_recovery_and_late_worker(self):
        entered, release = Event(), Event()
        payload = self.payload()
        cookies = self.client.cookies.copy()

        def complete(messages, **kwargs):
            entered.set()
            if not release.wait(10):
                raise RuntimeError("Test worker did not release")
            return "Поздний ответ"

        def send():
            close_old_connections()
            try:
                client = APIClient()
                client.cookies = cookies
                return client.post(self.url, payload, format="json")
            finally:
                close_old_connections()

        with patch("apps.chat.llm.ollama.OllamaAdapter.complete", side_effect=complete) as adapter:
            with ThreadPoolExecutor(max_workers=1) as pool:
                future = pool.submit(send)
                try:
                    self.assertTrue(entered.wait(10))
                    self.assertEqual(self.client.post(self.url, payload, format="json").status_code, 202)
                    changed = {**payload, "content": "другой"}
                    self.assertEqual(self.client.post(self.url, changed, format="json").status_code, 409)
                    self.assertEqual(self.client.post(self.url, self.payload(), format="json").status_code, 409)
                    ChatRequest.objects.update(started_at=timezone.now() - timedelta(minutes=5))
                    recovered = self.client.post(self.url, payload, format="json")
                    self.assertEqual(recovered.data["messages"][-1]["metadata"]["code"], "interrupted")
                finally:
                    release.set()
                self.assertEqual(future.result(timeout=10).data, recovered.data)
            adapter.assert_called_once()
        self.assertEqual(self.conversation.messages.count(), 3)

