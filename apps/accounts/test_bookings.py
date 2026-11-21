from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from threading import Barrier
from unittest.mock import patch
from uuid import uuid4

from django.core.exceptions import PermissionDenied
from django.db import close_old_connections, connection, IntegrityError, transaction
from django.test import TestCase, TransactionTestCase
from django.utils import timezone

from apps.catalog.models import Apartment, Building, ConstructionStage, Floor, ResidentialComplex, Section
from apps.catalog.search import available_apartments
from apps.leads.services.demo import IdempotencyConflict
from .bookings import cancel_booking, create_booking, expire_bookings
from .models import Booking, BookingEvent
from .services import register_client
from .tests import seed


def setup_booking():
    developer, agency, first, second = seed()
    complex_ = ResidentialComplex.objects.create(developer=developer, external_id="booking-only", name="Synthetic", catalog_synced_at=timezone.now())
    stage = ConstructionStage.objects.create(complex=complex_, external_id="s", name="s")
    building = Building.objects.create(stage=stage, external_id="b", name="b")
    section = Section.objects.create(building=building, external_id="s", name="s")
    floor = Floor.objects.create(section=section, external_id="f", number=1)
    apartment = Apartment.objects.create(floor=floor, external_id="a", number="1", source_type=0, source_status=0, source_present=True, price_rub=100)
    client = register_client(first, developer.pk, "Synthetic", "79990000001")[0]
    other = register_client(second, developer.pk, "Synthetic", "79990000002")[0]
    return first, second, client, other, apartment


class BookingTests(TestCase):
    def setUp(self):
        self.first, self.second, self.registration, self.other, self.apartment = setup_booking()
        self.key = uuid4()

    def book(self, key=None):
        return create_booking(self.first, self.registration.pk, self.apartment.pk, key or self.key)

    def test_replay_cancel_and_conflicting_key(self):
        item = self.book()
        self.assertEqual(self.book().pk, item.pk)
        self.assertEqual(self.book().expires_at, item.expires_at)
        with self.assertRaises(IdempotencyConflict):
            create_booking(self.second, self.other.pk, self.apartment.pk, self.key)
        cancel_booking(self.first, item.pk)
        cancel_booking(self.first, item.pk)
        self.assertEqual(self.book().status, "cancelled")
        self.assertEqual(BookingEvent.objects.count(), 2)
        self.assertNotEqual(self.book(uuid4()).pk, item.pk)

    def test_permissions_real_objects_and_revocation(self):
        with self.assertRaises(PermissionDenied):
            create_booking(self.second, self.registration.pk, self.apartment.pk, uuid4())
        developer = self.registration.developer
        developer.is_demo = False
        developer.save()
        with self.assertRaises(PermissionDenied):
            self.book()
        developer.is_demo = True
        developer.save()
        self.first.agency.developers.clear()
        with self.assertRaises(PermissionDenied):
            self.book()

    def test_cancel_foreign_and_expired_registration(self):
        item = self.book()
        with self.assertRaises(PermissionDenied):
            cancel_booking(self.second, item.pk)
        with patch("django.utils.timezone.now", return_value=self.registration.expires_at):
            with self.assertRaises(ValueError):
                self.book(uuid4())

    def test_expiry_and_feed_overlay(self):
        item = self.book()
        with self.settings(CATALOG_COMPLEX_EXTERNAL_ID="booking-only"):
            self.assertFalse(available_apartments().exists())
        # Simulate exactly the fields changed by importer; local row remains active.
        Apartment.objects.filter(pk=self.apartment.pk).update(source_status=3)
        self.assertEqual(self.book().status, "active")
        with patch("django.utils.timezone.now", return_value=item.expires_at):
            self.assertEqual(expire_bookings(), 1)
            self.assertEqual(expire_bookings(), 0)
        self.apartment.refresh_from_db()
        self.assertEqual(self.apartment.source_status, 3)
        self.assertFalse(self.apartment.is_available_for_selection)

    def test_expiry_restores_only_current_feed_availability(self):
        item = self.book()
        with patch("django.utils.timezone.now", return_value=item.expires_at):
            # Refresh synchronization to keep the fixture current.
            complex_ = self.apartment.floor.section.building.stage.complex
            complex_.catalog_synced_at = item.expires_at
            complex_.save()
            expire_bookings()
            self.apartment.refresh_from_db()
            self.assertTrue(self.apartment.is_available_for_selection)
            self.assertNotEqual(self.book(uuid4()).pk, item.pk)

    def test_database_constraints(self):
        self.book()
        with self.assertRaises(IntegrityError), transaction.atomic():
            Booking.objects.create(owner=self.first, client=self.registration, apartment=self.apartment,
                operation_key=uuid4(), expires_at=timezone.now()+timedelta(hours=1))

    def test_http_confirmation_csrf_and_foreign_ids(self):
        self.client.force_login(self.first)
        url = f"/realtor/clients/{self.registration.pk}/book/"
        payload = {"apartment": self.apartment.pk, "operation_key": str(self.key)}
        self.assertEqual(self.client.post(url, payload).status_code, 400)
        from django.test import Client
        csrf_client = Client(enforce_csrf_checks=True)
        csrf_client.force_login(self.first)
        self.assertEqual(csrf_client.post(url, {**payload, "confirmed": "on"}).status_code, 403)
        self.assertEqual(self.client.post(url, {**payload, "confirmed": "on"}).status_code, 302)
        self.assertContains(self.client.get(f"/realtor/clients/{self.registration.pk}/"), "Учебная бронь")
        self.client.force_login(self.second)
        self.assertEqual(self.client.post(url, {**payload, "confirmed": "on"}).status_code, 404)


class BookingRaceTests(TransactionTestCase):
    def setUp(self):
        self.first, self.second, self.registration, self.other, self.apartment = setup_booking()

    def race(self, same):
        self.assertEqual(connection.vendor, "postgresql")
        barrier = Barrier(2)
        key = uuid4()
        def run(index):
            close_old_connections()
            try:
                barrier.wait(timeout=10)
                user, client = (self.first, self.registration) if same or index == 0 else (self.second, self.other)
                try:
                    return create_booking(user, client.pk, self.apartment.pk, key if same else uuid4()).pk
                except ValueError:
                    return None
            finally:
                close_old_connections()
        with ThreadPoolExecutor(max_workers=2) as pool:
            return list(pool.map(run, [0, 1]))

    def test_two_owners_one_winner(self):
        results = self.race(False)
        self.assertEqual(sum(pk is not None for pk in results), 1)
        self.assertEqual(Booking.objects.filter(status="active").count(), 1)

    def test_same_operation_same_result(self):
        results = self.race(True)
        self.assertEqual(results[0], results[1])
        self.assertEqual(Booking.objects.count(), 1)


class BookingImportTests(TestCase):
    def test_actual_import_preserves_booking(self):
        from apps.catalog.importer import import_feed
        from apps.catalog.test_sprint1 import feed, units
        from .models import Agency, User
        data = feed()
        import_feed(data, observed_at=timezone.now())
        apartment = Apartment.objects.get(external_id="1")
        developer = apartment.floor.section.building.stage.complex.developer
        # Entire fixture is synthetic. Temporarily permit its demonstration operation.
        developer.is_demo = True
        developer.save()
        agency = Agency.objects.create(name="Synthetic import agency")
        agency.developers.add(developer)
        owner = User.objects.create_user(username="import-owner", agency=agency)
        client = register_client(owner, developer.pk, "Synthetic", "79990000008")[0]
        item = create_booking(owner, client.pk, apartment.pk, uuid4())
        developer.is_demo = False
        developer.save()
        for status in [3, 0]:
            units(data)[0]["status"] = status
            import_feed(data, observed_at=timezone.now())
            item.refresh_from_db()
            apartment.refresh_from_db()
            self.assertEqual(item.status, "active")
            self.assertEqual(apartment.source_status, status)
            self.assertFalse(apartment.is_available_for_selection)
            self.assertFalse(available_apartments().filter(pk=apartment.pk).exists())
        cancel_booking(owner, item.pk)
        apartment.refresh_from_db()
        self.assertTrue(apartment.is_available_for_selection)
