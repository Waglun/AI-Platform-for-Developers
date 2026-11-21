import json
import uuid
from unittest.mock import patch

from django.test import TestCase, override_settings
from django.db import transaction

from apps.chat.analytics import emit
from apps.chat.models import Conversation
from apps.chat import test_handoff
from apps.chat.test_tools import call, seed
from rest_framework.test import APIClient


class FunnelTests(TestCase):
    def test_commit_only_allowlisted_payload(self):
        conversation = Conversation()
        with patch('apps.chat.analytics.logger.info') as log:
            with self.captureOnCommitCallbacks(execute=True):
                emit('search', conversation)
                log.assert_not_called()
            payload = json.loads(log.call_args.args[0])
            self.assertEqual(set(payload), {'event', 'conversation_id', 'occurred_at'})
            self.assertEqual(payload['event'], 'search')
        with self.assertRaises(ValueError):
            emit('phone', conversation)
        with patch('apps.chat.analytics.logger.info') as log:
            with self.captureOnCommitCallbacks(execute=True):
                try:
                    with transaction.atomic():
                        emit('lead_created', conversation)
                        raise ValueError('rollback')
                except ValueError:
                    pass
            log.assert_not_called()

    @override_settings(LLM_ENABLED=True, CATALOG_COMPLEX_EXTERNAL_ID='1368')
    def test_search_replay_does_not_emit_or_call_model_twice(self):
        seed()
        client = APIClient()
        with patch('apps.chat.analytics.logger.info') as log:
            with self.captureOnCommitCallbacks(execute=True):
                start = client.post('/api/chat/start/', {}, format='json').data
                client.post('/api/chat/start/', {}, format='json')
            self.assertEqual(len(log.call_args_list), 1)
            log.reset_mock()
            payload = {'request_id': str(uuid.uuid4()), 'content': 'Квартиры'}
            url = f'/api/chat/{start["conversation_id"]}/messages/'
            with patch('apps.chat.dialog.LLMClient.complete', side_effect=[call('search_apartments', {}), 'Готово']) as complete:
                with self.captureOnCommitCallbacks(execute=True):
                    result = client.post(url, payload, format='json').data
                    self.assertEqual(client.post(url, payload, format='json').data, result)
                self.assertEqual(complete.call_count, 2)
            self.assertEqual([json.loads(c.args[0])['event'] for c in log.call_args_list],
                             ['search', 'apartments_shown'])
            self.assertEqual(len(result['messages'][-1]['metadata']['metrics']['calls']), 2)


@override_settings(LLM_ENABLED=False, CATALOG_COMPLEX_EXTERNAL_ID="1368")
class HandoffFunnelTests(TestCase):
    setUp = test_handoff.HandoffTests.setUp
    preview = test_handoff.HandoffTests.preview
    submit = test_handoff.HandoffTests.submit

    def test_no_creation_events_on_refusal_or_replay(self):
        with patch('apps.chat.analytics.logger.info') as log:
            with self.captureOnCommitCallbacks(execute=True):
                token = self.preview()
                self.submit(token, '')
            self.assertEqual([json.loads(c.args[0])['event'] for c in log.call_args_list], ['handoff_started'])
            log.reset_mock()
            with self.captureOnCommitCallbacks(execute=True):
                self.submit(token)
                self.submit(token)
            self.assertEqual([json.loads(c.args[0])['event'] for c in log.call_args_list],
                             ['handoff_confirmed', 'lead_created', 'lead_delivered'])
