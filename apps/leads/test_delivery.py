from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from threading import Barrier
from unittest.mock import patch
from uuid import uuid4
import time

from django.db import close_old_connections, transaction
from django.test import TestCase, TransactionTestCase, override_settings
from django.utils import timezone
from apps.accounts.models import User
from .delivery import deliver, MAX_ATTEMPTS, retry_failed
from .models import Contact, Lead, CRMDelivery, CRMReceipt, CRMDeliveryEvent
from .services.demo import DemoCRMClient


def seed_delivery():
    return DemoCRMClient().create_lead({"name": "Synthetic", "phone": "79990000009", "idempotency_key": str(uuid4())}).delivery


def due(item):
    CRMDelivery.objects.filter(pk=item.pk).update(next_attempt_at=timezone.now()-timedelta(seconds=1))


class DeliveryTests(TestCase):
    def test_atomic_outbox_and_replay(self):
        data = {"name": "Synthetic", "phone": "79990000009", "idempotency_key": str(uuid4())}
        with self.assertRaises(RuntimeError), transaction.atomic():
            DemoCRMClient().create_lead(data)
            raise RuntimeError
        self.assertEqual(CRMDelivery.objects.count(), 0)
        self.assertEqual(Lead.objects.count(), 0)
        lead = DemoCRMClient().create_lead(data)
        self.assertEqual(DemoCRMClient().create_lead(data).pk, lead.pk)
        self.assertEqual(CRMDelivery.objects.count(), 1)

    def test_failure_recovery_and_lost_ack_no_duplicate(self):
        item = seed_delivery()
        with override_settings(CRM_DEMO_FAILURE="before"):
            self.assertEqual(deliver(item.pk), "pending")
        self.assertFalse(CRMReceipt.objects.exists())
        due(item)
        with override_settings(CRM_DEMO_FAILURE="after"):
            self.assertEqual(deliver(item.pk), "pending")
        self.assertEqual(CRMReceipt.objects.count(), 1)
        due(item)
        self.assertEqual(deliver(item.pk), "delivered")
        self.assertEqual(deliver(item.pk), "delivered")
        self.assertEqual(CRMReceipt.objects.count(), 1)
        item.refresh_from_db()
        self.assertEqual(item.attempts, 3)
        self.assertEqual(Contact.objects.count(), 1)
        self.assertEqual(CRMReceipt.objects.get().payload["lead_id"], item.lead_id)

    def test_bounded_retries_and_manual_restart(self):
        item = seed_delivery()
        with override_settings(CRM_DEMO_FAILURE="before"):
            for _ in range(MAX_ATTEMPTS):
                due(item)
                deliver(item.pk)
            self.assertEqual(deliver(item.pk), "failed")
        manager = User.objects.create_user(username="manager", role="manager")
        retry_failed(manager, item.pk)
        self.assertEqual(deliver(item.pk), "delivered")
        self.assertTrue(CRMDeliveryEvent.objects.filter(action="manual_retry").exists())

    def test_immutable_snapshot(self):
        item = seed_delivery()
        original = item.payload.copy()
        item.lead.contact.name = "Changed later"
        item.lead.contact.save()
        deliver(item.pk)
        self.assertEqual(CRMReceipt.objects.get().payload, original)

    def test_worker_crash_lease_recovery(self):
        item = seed_delivery()
        # Process disappears after receiver commit, before local acknowledgement.
        CRMReceipt.objects.create(delivery=item)
        CRMDelivery.objects.filter(pk=item.pk).update(status="sending", attempts=1, lease_token=uuid4(),
            next_attempt_at=timezone.now()+timedelta(seconds=120))
        self.assertEqual(deliver(item.pk), "sending")
        due(item)
        self.assertEqual(deliver(item.pk), "delivered")
        self.assertEqual(CRMReceipt.objects.count(), 1)

    def test_safe_journal_and_permission(self):
        from django.core.exceptions import PermissionDenied
        item = seed_delivery()
        user = User.objects.create_user(username="realtor")
        with self.assertRaises(PermissionDenied):
            retry_failed(user, item.pk)
        with patch("apps.leads.delivery.demo_send", side_effect=RuntimeError("SECRET contact URL")):
            deliver(item.pk)
        item.refresh_from_db()
        self.assertEqual(item.last_error, "transport_unavailable")
        self.assertNotIn("SECRET", str(list(CRMDeliveryEvent.objects.values())))


class DeliveryRaceTests(TransactionTestCase):
    def test_parallel_workers_one_receipt(self):
        item = seed_delivery()
        barrier = Barrier(2)
        def run(_):
            close_old_connections()
            try:
                barrier.wait(timeout=10)
                return deliver(item.pk)
            finally:
                close_old_connections()
        with ThreadPoolExecutor(max_workers=2) as pool:
            list(pool.map(run, [0, 1]))
        self.assertEqual(CRMReceipt.objects.count(), 1)
        item.refresh_from_db()
        self.assertEqual(item.status, "delivered")
        self.assertEqual(item.attempts, 1)

    def test_real_redis_worker(self):
        from celery.contrib.testing.worker import start_worker
        from config.celery import app
        from .tasks import sweep_outbox
        item = seed_delivery()
        # Explicit isolated queue; do not consume another application's tasks.
        with override_settings(CELERY_TASK_DEFAULT_QUEUE="sales-checks"), start_worker(
                app, pool="solo", perform_ping_check=False, queues=["sales-checks"], shutdown_timeout=10):
            def wait_for(status, attempts):
                deadline = time.monotonic()+10
                while time.monotonic() < deadline:
                    item.refresh_from_db()
                    if item.status == status and item.attempts >= attempts:
                        return
                    time.sleep(0.1)
                self.fail("Worker did not reach expected delivery state")
            with override_settings(CRM_DEMO_FAILURE="after"):
                sweep_outbox()
                wait_for("pending", 1)
            self.assertEqual(CRMReceipt.objects.count(), 1)
            due(item)
            sweep_outbox()
            wait_for("delivered", 2)
            from apps.accounts.test_bookings import setup_booking
            from apps.accounts.bookings import create_booking
            from apps.accounts.models import Booking
            from .tasks import expire_demo_bookings
            owner, _, client, _, apartment = setup_booking()
            booking = create_booking(owner, client.pk, apartment.pk, uuid4())
            now = timezone.now()
            Booking.objects.filter(pk=booking.pk).update(created_at=now-timedelta(hours=2), expires_at=now-timedelta(hours=1))
            expire_demo_bookings.delay()
            deadline = time.monotonic()+10
            while time.monotonic() < deadline:
                booking.refresh_from_db()
                if booking.status == "expired":
                    break
                time.sleep(0.1)
            self.assertEqual(booking.status, "expired")
        self.assertEqual(item.status, "delivered")
        self.assertEqual(CRMReceipt.objects.count(), 1)


    def test_broker_failure_keeps_outbox(self):
        from kombu.exceptions import OperationalError
        from .tasks import sweep_outbox
        item = seed_delivery()
        with patch("apps.leads.tasks.deliver_crm.delay", side_effect=OperationalError("unavailable")):
            with self.assertRaises(OperationalError):
                sweep_outbox()
        item.refresh_from_db()
        self.assertEqual(item.status, "pending")
        self.assertEqual(item.attempts, 0)
        self.assertEqual(deliver(item.pk), "delivered")

    def test_transport_outside_transaction(self):
        from django.db import connection
        from .delivery import demo_send
        item = seed_delivery()
        def transport(pk):
            self.assertFalse(connection.in_atomic_block)
            return demo_send(pk)
        with patch("apps.leads.delivery.demo_send", side_effect=transport):
            self.assertEqual(deliver(item.pk), "delivered")


    def test_late_worker_cannot_overwrite_new_ack(self):
        from .delivery import demo_send
        item = seed_delivery()
        calls = 0
        def transport(pk):
            nonlocal calls
            calls += 1
            demo_send(pk)
            if calls == 1:
                due(item)  # Simulate lease expiry while the first worker is paused.
                self.assertEqual(deliver(pk), "delivered")
                raise TimeoutError
        with patch("apps.leads.delivery.demo_send", side_effect=transport):
            self.assertEqual(deliver(item.pk), "delivered")
        item.refresh_from_db()
        self.assertEqual(item.status, "delivered")
        self.assertEqual(item.last_error, "")
        self.assertEqual(CRMReceipt.objects.count(), 1)
