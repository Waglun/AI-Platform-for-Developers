import uuid
from datetime import timedelta
from unittest.mock import patch

from django.core.cache import cache
from django.test import TestCase, override_settings
from django.utils import timezone
from rest_framework.test import APIClient

from apps.chat.llm.base import LLMError
from apps.chat.models import ChatRequest, Conversation
from apps.chat.test_tools import seed, call
from apps.leads.models import Lead


class DemoTests(TestCase):
    def setUp(self):
        self.client = APIClient(enforce_csrf_checks=True)
        self.client.get('/demo/')
        self.headers = {'HTTP_X_CSRFTOKEN': self.client.cookies['csrftoken'].value}

    def start(self):
        result = self.client.post('/api/chat/start/', {}, format='json', **self.headers)
        self.assertEqual(result.status_code, 200)
        self.pk = result.json()['conversation_id']
        self.url = f'/api/chat/{self.pk}/messages/'
        return result.json()

    def send(self, content):
        return self.client.post(self.url, {'request_id': str(uuid.uuid4()), 'content': content},
                                format='json', **self.headers)

    def test_csrf_owner_body_and_frame_headers(self):
        response = self.client.get('/demo/')
        self.assertNotIn('X-Frame-Options', response)
        self.assertIn('frame-ancestors', response['Content-Security-Policy'])
        self.assertContains(response, 'class="sage-chat"')
        self.assertContains(response, 'chat/sage.css')
        self.assertIn("img-src 'self' https://storage.yandexcloud.net;", response['Content-Security-Policy'])
        self.assertEqual(self.client.post('/api/chat/start/', {}, format='json').status_code, 403)
        self.start()
        self.assertEqual(self.client.post(self.url, {}, format='json').status_code, 403)
        self.assertEqual(APIClient().get(self.url).status_code, 404)
        self.assertEqual(self.send('x' * 5001).status_code, 400)
        contact = self.client.get(f'/api/chat/{self.pk}/contact/')
        self.assertNotIn('X-Frame-Options', contact)
        self.assertIn('frame-ancestors', contact['Content-Security-Policy'])

    @override_settings(LLM_ENABLED=True, CATALOG_COMPLEX_EXTERNAL_ID='1368')
    def test_dialog_to_confirmed_lead_and_failure_replay(self):
        seed()
        self.start()
        with patch('apps.chat.llm.base.LLMClient.complete', return_value='Какой бюджет вам подходит?'):
            self.send('Ищу квартиру')
        with patch('apps.chat.llm.base.LLMClient.complete', side_effect=[
                call('search_apartments', {'required': {'budget': 8000000}}), 'Нашёл квартиры']):
            result = self.send('До 8 млн').json()
        self.assertTrue(result['messages'][-1]['metadata']['cards'])
        self.assertEqual(result['messages'][-1]['metadata']['type'], 'llm_reply')
        with patch('apps.chat.llm.base.LLMClient.complete', side_effect=LLMError('timeout')):
            failed = self.send('Расскажите подробнее').json()
        payload = ChatRequest.objects.get(request_id=failed['request_id']).payload
        self.assertEqual(self.client.post(self.url, {'request_id': failed['request_id'], **payload},
                         format='json', **self.headers).json(), failed)
        self.assertTrue(failed['contact_form']['available'])
        self.assertEqual(self.client.get(self.url).json()['messages'], failed['messages'])
        url = failed['contact_form']['url']
        self.client.post(url, {'action': 'preview', 'name': 'Тест', 'phone': '89990000001',
                              'inquiry_type': 'consultation'}, **self.headers)
        token = Conversation.objects.get(pk=self.pk).context['handoff_draft']['token']
        self.assertFalse(Lead.objects.exists())
        for _ in range(2):
            self.client.post(url, {'action': 'submit', 'token': token, 'consent': 'yes'}, **self.headers)
        self.assertEqual(Lead.objects.count(), 1)
        self.assertEqual(len(Lead.objects.get().requirements['history']), len(failed['messages']))

    def test_restore_pending_and_legacy_without_network(self):
        self.start()
        c = Conversation.objects.get(pk=self.pk)
        c.context = {'mode': 'scenario', 'answers': {'budget': 8000000, 'phone': '89990000001'}}
        c.save()
        op = ChatRequest.objects.create(conversation=c, request_id=uuid.uuid4(), payload={'content': 'Текст'}, result={})
        current = self.client.get(self.url).json()
        self.assertEqual(current['pending_request']['content'], 'Текст')
        self.assertEqual(current['context']['mode'], 'free')
        self.assertEqual(current['context']['contact']['phone'], '89990000001')
        ChatRequest.objects.filter(pk=op.pk).update(started_at=timezone.now() - timedelta(hours=1))
        restored = self.client.get(self.url).json()
        self.assertIsNone(restored['pending_request'])
        self.assertEqual(restored['messages'][-1]['metadata']['code'], 'interrupted')
        self.assertEqual(len(self.client.get(self.url).json()['messages']), len(restored['messages']))

    @override_settings(LLM_ENABLED=True)
    def test_oversized_model_context_preserves_entire_visitor_message(self):
        self.start()
        content = 'Длинное пожелание ' * 200
        with patch('apps.chat.llm.base.LLMClient.complete') as model:
            result = self.send(content).json()
        model.assert_not_called()
        self.assertEqual(result['messages'][-2]['content'], content.strip())
        self.assertEqual(result['messages'][-1]['metadata']['code'], 'context_budget')
        self.assertTrue(result['contact_form']['available'])

    @override_settings(CACHES={'default': {'BACKEND': 'django.core.cache.backends.locmem.LocMemCache',
                                         'LOCATION': 'demo-rate-tests'}})
    def test_ip_rate_limit(self):
        cache.clear()
        for _ in range(20):
            self.assertEqual(self.client.post('/api/chat/start/', {}, format='json', **self.headers).status_code, 200)
        self.assertEqual(self.client.post('/api/chat/start/', {}, format='json', **self.headers).status_code, 429)
        cache.clear()
