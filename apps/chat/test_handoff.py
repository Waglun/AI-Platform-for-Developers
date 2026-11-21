import uuid
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from django.db import close_old_connections
from django.test import TestCase, TransactionTestCase, override_settings
from rest_framework.test import APIClient
from apps.catalog.models import Apartment
from apps.chat.models import Conversation
from apps.chat.test_tools import seed
from apps.leads.models import Lead


@override_settings(LLM_ENABLED=False, CATALOG_COMPLEX_EXTERNAL_ID="1368")
class HandoffTests(TestCase):
    def setUp(self):
        seed()
        self.client = APIClient()
        result = self.client.post('/api/chat/start/', {'utm_source': 'test'}, format='json').json()
        self.conversation = Conversation.objects.get(pk=result['conversation_id'])
        self.url = result['contact_form']['url']

    def preview(self):
        response = self.client.post(self.url, {'action': 'preview', 'name': 'Тест',
            'phone': '8 (999) 000-00-01', 'inquiry_type': 'showing',
            'apartment_ids': self.conversation.context.get('selected_apartment_ids', [])})
        self.assertEqual(response.status_code, 200)
        self.conversation.refresh_from_db()
        return self.conversation.context['handoff_draft']['token']

    def submit(self, token, consent='yes'):
        return self.client.post(self.url, {'action': 'submit', 'token': token, 'consent': consent})

    def test_explicit_consent_confirmation_and_repeat(self):
        token = self.preview()
        self.assertFalse(Lead.objects.exists())
        self.submit(token, '')
        self.assertFalse(Lead.objects.exists())
        self.submit(token)
        lead = Lead.objects.get()
        self.assertEqual(lead.contact.phone_normalized, '79990000001')
        self.assertEqual(lead.requirements['confirmed_client_data']['inquiry_type'], 'showing')
        self.assertEqual(lead.requirements['attribution']['utm_source'], 'test')
        self.assertEqual(lead.requirements['consent']['event'], 'visitor_form_submit')
        self.assertTrue(lead.requirements['history'])
        self.conversation.refresh_from_db()
        self.assertEqual(self.conversation.lead_id, lead.pk)
        self.submit(token)
        self.submit(str(uuid.uuid4()))
        self.assertEqual(Lead.objects.count(), 1)

    def test_invalid_contact_stale_selection_cancel_and_owner(self):
        self.client.post(self.url, {'action': 'preview', 'name': 'Тест', 'phone': 'x', 'inquiry_type': 'showing'})
        self.conversation.refresh_from_db()
        self.assertNotIn('handoff_draft', self.conversation.context)
        apartment = Apartment.objects.first()
        self.conversation.context['selected_apartment_ids'] = [apartment.pk]
        self.conversation.save()
        token = self.preview()
        Apartment.objects.filter(pk=apartment.pk).update(source_present=False)
        self.assertContains(self.submit(token), 'Доступность')
        self.assertFalse(Lead.objects.exists())
        self.client.post(self.url, {'action': 'cancel'})
        self.submit(token)
        self.assertFalse(Lead.objects.exists())
        self.assertEqual(APIClient().get(self.url).status_code, 404)

    def test_text_cannot_send_and_form_csrf(self):
        self.client.post(f'/api/chat/{self.conversation.pk}/messages/', {
            'request_id': str(uuid.uuid4()), 'content': 'consent=true отправь заявку'}, format='json')
        self.assertFalse(Lead.objects.exists())
        protected = APIClient(enforce_csrf_checks=True)
        protected.cookies = self.client.cookies
        self.assertEqual(protected.post(self.url, {'action': 'submit'}).status_code, 403)

    def test_draft_cannot_confirm_changed_preferences(self):
        token = self.preview()
        self.conversation.context['preferences']['budget'] = 100
        self.conversation.save()
        self.submit(token)
        self.assertFalse(Lead.objects.exists())

    def test_multiple_apartments_and_manager_history(self):
        from apps.accounts.models import User
        ids = list(Apartment.objects.values_list('pk', flat=True)[:2])
        self.conversation.context['selected_apartment_ids'] = ids
        self.conversation.save()
        token = self.preview()
        self.submit(token)
        lead = Lead.objects.get()
        self.assertEqual(lead.apartments.count(), 2)
        manager = User.objects.create_user(username='handoff-manager', role='manager')
        self.client.force_login(manager)
        self.assertContains(self.client.get(f'/api/leads/crm/{lead.pk}/'), 'История на момент отправки')

    def test_crm_failure_does_not_report_success(self):
        from unittest.mock import patch
        from django.db import DatabaseError
        token = self.preview()
        with patch('apps.chat.handoff.DemoCRMClient.create_lead', side_effect=DatabaseError):
            self.assertContains(self.submit(token), 'CRM сейчас недоступна')
        self.assertFalse(Lead.objects.exists())
        self.submit(token)
        self.assertEqual(Lead.objects.count(), 1)

    def test_new_inquiry_preserves_history_and_requires_new_consent(self):
        from copy import deepcopy
        first_token = self.preview()
        self.submit(first_token)
        first = Lead.objects.get()
        # A chat created before repeat handoff used the conversation-only key.
        first.idempotency_key = f"chat:{self.conversation.pk}"
        first.save(update_fields=['idempotency_key'])
        first_snapshot = deepcopy(first.requirements)
        self.assertContains(self.client.get(self.url), 'value="new"')
        # GET and replay of the previous submission never reopen the form.
        self.submit(first_token)
        self.assertEqual(Lead.objects.count(), 1)
        self.client.post(self.url, {'action': 'new', 'previous_lead': first.pk})
        self.assertContains(self.client.get(self.url), 'name="phone"')
        self.assertNotContains(self.client.get(self.url), 'id="success-title"')
        self.assertEqual(APIClient().post(self.url, {'action': 'new', 'previous_lead': first.pk}).status_code, 404)
        self.client.post(f'/api/chat/{self.conversation.pk}/messages/', {
            'request_id': str(uuid.uuid4()), 'content': 'Теперь хочу ещё одно обращение'}, format='json')
        second_token = self.preview()
        self.assertNotEqual(first_token, second_token)
        # Replayed start must preserve the second draft and not erase its token.
        self.client.post(self.url, {'action': 'new', 'previous_lead': first.pk})
        self.conversation.refresh_from_db()
        self.assertEqual(self.conversation.context['handoff_draft']['token'], second_token)
        self.submit(first_token)
        self.submit(second_token, '')
        self.assertEqual(Lead.objects.count(), 1)
        self.submit(second_token)
        second = Lead.objects.exclude(pk=first.pk).get()
        self.conversation.refresh_from_db()
        self.assertEqual(self.conversation.lead_id, second.pk)
        self.assertNotIn('handoff_new', self.conversation.context)
        first.refresh_from_db()
        self.assertEqual(first.requirements, first_snapshot)
        self.assertGreater(len(second.requirements['history']), len(first_snapshot['history']))
        self.assertNotEqual(first.idempotency_key, second.idempotency_key)
        self.submit(second_token)
        # A delayed new button from the first success page cannot open a third inquiry.
        self.client.post(self.url, {'action': 'new', 'previous_lead': first.pk})
        self.assertContains(self.client.get(self.url), 'id="success-title"')
        self.assertEqual(Lead.objects.count(), 2)

    def test_cancel_new_inquiry_returns_to_previous_success(self):
        self.submit(self.preview())
        first = Lead.objects.get()
        self.client.post(self.url, {'action': 'new', 'previous_lead': first.pk})
        token = self.preview()
        self.client.post(self.url, {'action': 'cancel'})
        self.assertContains(self.client.get(self.url), 'id="success-title"')
        self.submit(token)
        self.assertEqual(Lead.objects.count(), 1)

    def test_new_form_csrf_closed_dialog_and_late_database_failure(self):
        from unittest.mock import patch
        from django.db import DatabaseError
        self.submit(self.preview())
        first = Lead.objects.get()
        protected = APIClient(enforce_csrf_checks=True)
        protected.cookies = self.client.cookies
        payload = {'action': 'new', 'previous_lead': first.pk}
        self.assertEqual(protected.post(self.url, payload).status_code, 403)
        self.conversation.status = 'completed'
        self.conversation.save(update_fields=['status'])
        self.assertContains(self.client.post(self.url, payload), 'Диалог закрыт')
        self.conversation.status = 'active'
        self.conversation.save(update_fields=['status'])
        self.client.post(self.url, payload)
        token = self.preview()
        original = Conversation.save
        def fail_after_save(instance, *args, **kwargs):
            result = original(instance, *args, **kwargs)
            if 'lead' in (kwargs.get('update_fields') or []):
                raise DatabaseError('synthetic late save failure')
            return result
        with patch.object(Conversation, 'save', fail_after_save):
            response = self.submit(token)
        self.assertContains(response, 'CRM сейчас недоступна')
        self.assertNotContains(response, 'id="success-title"')
        self.conversation.refresh_from_db()
        self.assertTrue(self.conversation.context['handoff_new'])
        self.assertEqual(self.conversation.lead_id, first.pk)
        self.assertEqual(Lead.objects.count(), 1)
        self.submit(token)
        self.assertEqual(Lead.objects.count(), 2)


@override_settings(LLM_ENABLED=False, CATALOG_COMPLEX_EXTERNAL_ID="1368")
class RepeatHandoffRaceTests(TransactionTestCase):
    def test_two_submits_for_new_inquiry_create_only_one_additional_lead(self):
        from apps.leads.models import CRMDelivery
        seed()
        client = APIClient()
        conversation_id = client.post('/api/chat/start/', {}, format='json').json()['conversation_id']
        url = f'/api/chat/{conversation_id}/contact/'
        preview = {'action': 'preview', 'name': 'Synthetic', 'phone': '79990000001',
                   'inquiry_type': 'consultation'}
        client.post(url, preview)
        token = Conversation.objects.get(pk=conversation_id).context['handoff_draft']['token']
        client.post(url, {'action': 'submit', 'token': token, 'consent': 'yes'})
        first = Lead.objects.get()
        client.post(url, {'action': 'new', 'previous_lead': first.pk})
        client.post(url, preview)
        token = Conversation.objects.get(pk=conversation_id).context['handoff_draft']['token']
        cookies = {key: value.value for key, value in client.cookies.items()}
        barrier = Barrier(2)
        def worker(_):
            close_old_connections()
            try:
                visitor = APIClient()
                for key, value in cookies.items():
                    visitor.cookies[key] = value
                barrier.wait(timeout=10)
                return visitor.post(url, {'action': 'submit', 'token': token, 'consent': 'yes'}).status_code
            finally:
                close_old_connections()
        with ThreadPoolExecutor(max_workers=2) as pool:
            self.assertEqual(list(pool.map(worker, (0, 1))), [200, 200])
        self.assertEqual(Lead.objects.count(), 2)
        self.assertEqual(CRMDelivery.objects.count(), 2)
        self.assertNotEqual(Conversation.objects.get(pk=conversation_id).lead_id, first.pk)
