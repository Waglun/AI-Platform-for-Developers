import uuid
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from unittest.mock import patch

from django.conf import settings
from django.core import signing
from django.core.cache import cache
from django.db import close_old_connections, connections
from django.test import TestCase, TransactionTestCase, override_settings
from rest_framework.test import APIClient

from apps.chat.models import Conversation
from apps.chat.widget import SALT, profile


class WidgetTests(TestCase):
    def setUp(self):
        self.client = APIClient(enforce_csrf_checks=True)
        self.token = signing.dumps({'visitor': str(uuid.uuid4()), 'catalog': str(settings.CATALOG_COMPLEX_EXTERNAL_ID)}, salt=SALT)
        self.headers = {'HTTP_X_CHAT_VISITOR': self.token, 'HTTP_ORIGIN': 'http://testserver'}

    def start(self, **headers):
        return self.client.post('/api/chat/start/', {}, format='json', **(headers or self.headers))

    def test_no_cookies_restore_and_other_visitor_cannot_read_or_submit(self):
        result = self.start()
        self.assertEqual(result.status_code, 200)
        pk = result.json()['conversation_id']
        self.assertEqual(list(self.client.cookies), [])
        self.client = APIClient(enforce_csrf_checks=True)
        self.assertEqual(self.start().json()['conversation_id'], pk)
        path = f'/api/chat/{pk}/messages/'
        # Same-origin safe fetch has no Origin header in browsers.
        self.assertEqual(self.client.get(path, HTTP_X_CHAT_VISITOR=self.token).status_code, 200)
        stranger = signing.dumps({'visitor': str(uuid.uuid4()), 'catalog': str(settings.CATALOG_COMPLEX_EXTERNAL_ID)}, salt=SALT)
        foreign = {**self.headers, 'HTTP_X_CHAT_VISITOR': stranger}
        self.assertEqual(self.client.get(path, **foreign).status_code, 404)
        self.assertEqual(self.client.post(path, {'content': 'x', 'request_id': str(uuid.uuid4())}, format='json', **foreign).status_code, 404)
        self.assertEqual(self.client.get(f'/api/chat/{pk}/contact/', **foreign).status_code, 404)
        self.assertEqual(Conversation.objects.count(), 1)

    def test_bad_expired_wrong_catalog_and_origin_credentials(self):
        bad_catalog = signing.dumps({'visitor': str(uuid.uuid4()), 'catalog': 'foreign'}, salt=SALT)
        for token in ('broken', self.token + 'x', bad_catalog):
            self.assertEqual(self.start(**{**self.headers, 'HTTP_X_CHAT_VISITOR': token}).status_code, 403)
        for origin in ('http://evil.example', 'null', ''):
            self.assertEqual(self.start(**{**self.headers, 'HTTP_ORIGIN': origin}).status_code, 403)
        with patch('django.core.signing.time.time', return_value=0):
            expired = signing.dumps({'visitor': str(uuid.uuid4()), 'catalog': str(settings.CATALOG_COMPLEX_EXTERNAL_ID)}, salt=SALT)
        self.assertEqual(self.start(**{**self.headers, 'HTTP_X_CHAT_VISITOR': expired}).status_code, 403)
        self.assertEqual(self.client.post('/realtor/', **self.headers).status_code, 403)
        self.assertEqual(self.client.post('/api/chat/start/', {}, format='json').status_code, 403)

    def test_embed_policy_and_configuration(self):
        response = self.client.get('/widget/?parent=http://127.0.0.1:8001')
        self.assertEqual(response.status_code, 200)
        self.assertNotIn('X-Frame-Options', response)
        self.assertIn('frame-ancestors http://127.0.0.1:8001', response['Content-Security-Policy'])
        self.assertIn('no-store', response['Cache-Control'])
        self.assertContains(response, 'widget-config')
        self.assertNotContains(response, 'chat/sage.css')
        self.assertNotContains(response, 'class="sage-chat"')
        self.assertNotContains(response, settings.SECRET_KEY)
        self.assertNotContains(response, 'DOMOPLANER_FEED_URL')
        self.assertEqual(self.client.get('/widget/?parent=https://evil.example').status_code, 403)
        self.assertEqual(self.client.get('/accounts/login/')['X-Frame-Options'], 'DENY')
        with override_settings(CHAT_WIDGET={**settings.CHAT_WIDGET, 'catalog': 'foreign'}):
            with self.assertRaises(ValueError):
                profile()
        with override_settings(CHAT_WIDGET={**settings.CHAT_WIDGET, 'origins': ['https://host/; script-src *']}):
            with self.assertRaises(ValueError):
                profile()
        with override_settings(CHAT_WIDGET={**settings.CHAT_WIDGET, 'origins': ['https://*.example.com']}):
            with self.assertRaises(ValueError):
                profile()

    def test_server_branding_and_catalog_scope(self):
        welcome = '<script>alert("unsafe")</script>'
        with override_settings(CHAT_WIDGET={**settings.CHAT_WIDGET, 'welcome': welcome, 'color': '#123456'}):
            response = self.client.get('/widget/?parent=http://127.0.0.1:8001&catalog=foreign')
            self.assertNotContains(response, welcome)
            self.assertContains(response, '#123456')
            result = self.start().json()
            self.assertEqual(result['messages'][0]['content'], welcome)
            self.assertEqual(Conversation.objects.count(), 1)

    def test_contact_preview_explicit_consent_and_replay_without_cookie(self):
        pk = self.start().json()['conversation_id']
        url = f'/api/chat/{pk}/contact/'
        self.assertEqual(self.client.get(url, **self.headers).status_code, 200)
        self.client.cookies.clear()
        self.client.post(url, {'action': 'preview', 'name': 'Widget Test', 'phone': '+79990000123'}, **self.headers)
        # Required inquiry type must be explicit.
        self.assertNotIn('handoff_draft', Conversation.objects.get(pk=pk).context)
        response = self.client.post(url, {'action': 'preview', 'name': 'Widget Test', 'phone': '+79990000123', 'inquiry_type': 'consultation'}, **self.headers)
        self.assertEqual(response.status_code, 200)
        self.client.cookies.clear()
        draft = Conversation.objects.get(pk=pk).context['handoff_draft']
        data = {'action': 'submit', 'token': draft['token']}
        self.client.post(url, data, **self.headers)
        self.assertIsNone(Conversation.objects.get(pk=pk).lead_id)
        self.client.cookies.clear()
        data['consent'] = 'yes'
        self.client.post(url, data, **self.headers)
        lead = Conversation.objects.get(pk=pk).lead_id
        self.assertIsNotNone(lead)
        self.client.cookies.clear()
        self.client.post(url, data, **self.headers)
        self.assertEqual(Conversation.objects.get(pk=pk).lead_id, lead)
        self.assertNotIn('sessionid', self.client.cookies)
        self.client.post(url, {'action': 'new', 'previous_lead': lead}, **self.headers)
        self.client.cookies.clear()
        self.assertContains(self.client.get(url, **self.headers), 'name="phone"')
        self.client.post(url, {'action': 'preview', 'name': 'Widget Test', 'phone': '+79990000123',
                              'inquiry_type': 'showing'}, **self.headers)
        draft = Conversation.objects.get(pk=pk).context['handoff_draft']
        data = {'action': 'submit', 'token': draft['token'], 'consent': 'yes'}
        self.client.cookies.clear()
        self.client.post(url, data, **self.headers)
        second = Conversation.objects.get(pk=pk).lead_id
        self.assertNotEqual(second, lead)
        self.client.post(url, data, **self.headers)
        self.assertEqual(Conversation.objects.get(pk=pk).lead_id, second)
        self.assertNotIn('sessionid', self.client.cookies)

    @override_settings(CACHES={'default': {'BACKEND': 'django.core.cache.backends.locmem.LocMemCache', 'LOCATION': 'widget-rate'}})
    def test_widget_does_not_bypass_ip_limits(self):
        cache.clear()
        for _ in range(20):
            self.assertEqual(self.start().status_code, 200)
        self.assertEqual(self.start().status_code, 429)
        cache.clear()


class WidgetStartConcurrencyTests(TransactionTestCase):
    def test_simultaneous_starts_share_one_conversation(self):
        barrier = Barrier(2)
        token = signing.dumps({'visitor': str(uuid.uuid4()), 'catalog': str(settings.CATALOG_COMPLEX_EXTERNAL_ID)}, salt=SALT)

        def start():
            close_old_connections()
            try:
                barrier.wait(timeout=10)
                response = APIClient(enforce_csrf_checks=True).post(
                    '/api/chat/start/', {}, format='json', HTTP_X_CHAT_VISITOR=token,
                    HTTP_ORIGIN='http://testserver')
                return response.status_code, response.json().get('conversation_id')
            finally:
                connections.close_all()

        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(lambda _: start(), range(2)))
        self.assertEqual(results[0][0], 200)
        self.assertEqual(results[0], results[1])
        self.assertEqual(Conversation.objects.count(), 1)
