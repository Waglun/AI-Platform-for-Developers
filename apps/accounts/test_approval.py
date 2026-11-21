from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from threading import Barrier

from django.core.exceptions import PermissionDenied
from django.db import close_old_connections
from django.test import Client, TestCase, TransactionTestCase
from django.utils import timezone

from apps.leads.models import Contact
from .models import ClientRegistration, RegistrationAudit, RegistrationDispute, User
from .services import approve_dispute, register_client, resolve_dispute
from .tests import seed, PHONE


class ApprovalTests(TestCase):
    def setUp(self):
        self.developer, self.agency, self.first, self.second = seed()
        self.manager = User.objects.create_user(username="approver", role="manager")

    def pending(self, requester=None):
        Contact.objects.get_or_create(phone_normalized=PHONE, defaults={"phone": PHONE, "name": "CRM only"})
        register_client(requester or self.second, self.developer.pk, "Requested name", PHONE)
        return RegistrationDispute.objects.get(resolved_at__isnull=True)

    def test_http_approval_creates_visible_registration_and_preserves_crm(self):
        dispute = self.pending()
        self.assertEqual(dispute.requested_name, "Requested name")
        self.client.force_login(self.manager)
        response = self.client.post("/realtor/disputes/", {"dispute": dispute.pk, "approve": "yes"})
        self.assertRedirects(response, "/realtor/disputes/")
        dispute.refresh_from_db()
        item = dispute.approved_registration
        self.assertEqual(item.owner, self.second)
        self.assertEqual(item.name, "Requested name")
        self.assertEqual(Contact.objects.get().name, "CRM only")
        self.assertEqual(dispute.decision, "approved")
        self.client.force_login(self.second)
        self.assertContains(self.client.get("/realtor/"), "Requested name")
        self.assertContains(self.client.get("/realtor/"), "Фиксация подтверждена")
        self.assertEqual(self.client.get("/realtor/api/clients/").json()["clients"][0]["id"], item.pk)
        self.client.force_login(self.first)
        self.assertEqual(self.client.get(f"/realtor/clients/{item.pk}/").status_code, 404)
        self.assertNotContains(self.client.get("/realtor/"), "Requested name")

    def test_transfer_and_repeat_never_extend_term_or_duplicate_audit(self):
        old, _ = register_client(self.first, self.developer.pk, "Original", PHONE)
        register_client(self.second, self.developer.pk, "Requester", PHONE)
        dispute = RegistrationDispute.objects.get()
        result = approve_dispute(self.manager, dispute.pk)
        old.refresh_from_db()
        self.assertEqual(old.status, "cancelled")
        item = result.approved_registration
        self.assertEqual(item.owner, self.second)
        self.assertEqual(RegistrationAudit.objects.count(), 2)
        repeated = approve_dispute(self.manager, dispute.pk, "Changed comment", "Different name")
        self.assertEqual(repeated.approved_registration_id, item.pk)
        self.assertEqual(repeated.approved_registration.expires_at, item.expires_at)
        resolve_dispute(self.manager, dispute.pk, "Reject replay")
        self.assertEqual(ClientRegistration.objects.filter(status="active").count(), 1)
        self.assertEqual(RegistrationAudit.objects.count(), 2)
        dispute.refresh_from_db()
        self.assertEqual(dispute.decision, "approved")

    def test_rejection_and_previously_closed_dispute_are_not_approved(self):
        dispute = self.pending()
        resolve_dispute(self.manager, dispute.pk, "")
        approve_dispute(self.manager, dispute.pk)
        self.assertFalse(ClientRegistration.objects.exists())
        dispute.refresh_from_db()
        self.assertEqual(dispute.decision, "rejected")
        dispute.decision = ""  # Existing rows from before this migration.
        dispute.save()
        approve_dispute(self.manager, dispute.pk)
        self.assertFalse(ClientRegistration.objects.exists())

    def test_manager_approval_requires_csrf(self):
        dispute = self.pending()
        client = Client(enforce_csrf_checks=True)
        client.force_login(self.manager)
        self.assertEqual(client.post("/realtor/disputes/", {
            "dispute": dispute.pk, "approve": "yes"}).status_code, 403)
        self.assertFalse(ClientRegistration.objects.exists())
        dispute.refresh_from_db()
        self.assertIsNone(dispute.resolved_at)

    def test_revoked_scope_and_missing_legacy_name_leave_request_open(self):
        dispute = self.pending()
        with self.assertRaises(PermissionDenied):
            approve_dispute(self.second, dispute.pk)
        self.agency.developers.clear()
        with self.assertRaises(ValueError):
            approve_dispute(self.manager, dispute.pk)
        self.agency.developers.add(self.developer)
        self.second.is_active = False
        self.second.save()
        with self.assertRaises(ValueError):
            approve_dispute(self.manager, dispute.pk)
        self.second.is_active = True
        self.second.save()
        dispute.requested_name = ""
        dispute.save()
        self.client.force_login(self.manager)
        response = self.client.post("/realtor/disputes/", {"dispute": dispute.pk, "approve": "yes"})
        self.assertContains(response, "Укажите имя клиента")
        dispute.refresh_from_db()
        self.assertIsNone(dispute.resolved_at)
        approve_dispute(self.manager, dispute.pk, name="Manager supplied name")
        self.assertEqual(ClientRegistration.objects.get().name, "Manager supplied name")

    def test_expired_registration_is_not_transferred_or_reactivated(self):
        old, _ = register_client(self.first, self.developer.pk, "Original", PHONE)
        register_client(self.second, self.developer.pk, "Requester", PHONE)
        dispute = RegistrationDispute.objects.get()
        ClientRegistration.objects.filter(pk=old.pk).update(
            created_at=timezone.now() - timedelta(days=20), expires_at=timezone.now() - timedelta(days=1))
        approve_dispute(self.manager, dispute.pk)
        old.refresh_from_db()
        self.assertEqual(old.status, "expired")
        self.assertEqual(ClientRegistration.objects.filter(status="active").get().owner, self.second)


class ApprovalConcurrencyTests(TransactionTestCase):
    def setUp(self):
        self.developer, self.agency, self.first, self.second = seed()
        self.manager = User.objects.create_user(username="approver", role="manager")
        Contact.objects.create(phone=PHONE, phone_normalized=PHONE, name="Synthetic")
        register_client(self.second, self.developer.pk, "Requested", PHONE)
        self.dispute = RegistrationDispute.objects.get()

    def run_parallel(self, other_action):
        barrier = Barrier(2)
        def worker(action):
            close_old_connections()
            try:
                barrier.wait(timeout=10)
                if action == "approve":
                    approve_dispute(User.objects.get(pk=self.manager.pk), self.dispute.pk)
                elif action == "register":
                    register_client(User.objects.get(pk=self.second.pk), self.developer.pk, "Requested", PHONE)
                else:
                    resolve_dispute(User.objects.get(pk=self.manager.pk), self.dispute.pk, "")
            finally:
                close_old_connections()
        with ThreadPoolExecutor(max_workers=2) as pool:
            list(pool.map(worker, ["approve", other_action]))

    def test_two_approvals_one_registration(self):
        self.run_parallel("approve")
        self.assertEqual(ClientRegistration.objects.count(), 1)
        self.assertEqual(RegistrationAudit.objects.count(), 1)

    def test_registration_race_cannot_duplicate_approved_client(self):
        self.run_parallel("register")
        self.assertEqual(ClientRegistration.objects.count(), 1)
        self.assertEqual(ClientRegistration.objects.get().owner, self.second)

    def test_reject_approval_race_has_one_immutable_outcome(self):
        self.run_parallel("reject")
        self.dispute.refresh_from_db()
        expected = 1 if self.dispute.decision == "approved" else 0
        self.assertEqual(ClientRegistration.objects.count(), expected)
        self.assertEqual(RegistrationAudit.objects.count(), expected)


class BookedApprovalTests(TestCase):
    def test_transfer_refused_until_booking_cancelled(self):
        from uuid import uuid4
        from .test_bookings import setup_booking
        from .bookings import create_booking, cancel_booking
        first, second, client, _, apartment = setup_booking()
        manager = User.objects.create_user(username="approver", role="manager")
        booking = create_booking(first, client.pk, apartment.pk, uuid4())
        register_client(second, client.developer_id, "Requested", client.phone_normalized)
        dispute = RegistrationDispute.objects.get()
        with self.assertRaisesMessage(ValueError, "действующая учебная бронь"):
            approve_dispute(manager, dispute.pk)
        client.refresh_from_db()
        dispute.refresh_from_db()
        self.assertEqual(client.status, "active")
        self.assertIsNone(dispute.resolved_at)
        cancel_booking(first, booking.pk)
        approve_dispute(manager, dispute.pk)
        dispute.refresh_from_db()
        self.assertEqual(dispute.approved_registration.owner, second)


class BookingApprovalRaceTests(TransactionTestCase):
    def test_booking_and_transfer_cannot_both_succeed(self):
        from uuid import uuid4
        from .test_bookings import setup_booking
        from .bookings import create_booking
        from .models import Booking
        first, second, client, _, apartment = setup_booking()
        manager = User.objects.create_user(username="approver", role="manager")
        register_client(second, client.developer_id, "Requested", client.phone_normalized)
        dispute = RegistrationDispute.objects.get()
        barrier = Barrier(2)
        def worker(action):
            close_old_connections()
            try:
                barrier.wait(timeout=10)
                try:
                    if action == "approve":
                        approve_dispute(User.objects.get(pk=manager.pk), dispute.pk)
                    else:
                        create_booking(User.objects.get(pk=first.pk), client.pk, apartment.pk, uuid4())
                    return True
                except ValueError:
                    return False
            finally:
                close_old_connections()
        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(worker, ["approve", "book"]))
        self.assertEqual(sum(results), 1)
        dispute.refresh_from_db()
        self.assertEqual(Booking.objects.filter(status="active").count(), 0 if dispute.resolved_at else 1)
