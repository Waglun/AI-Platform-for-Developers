"""Учебные операции; поля внешнего фида не меняются."""
from datetime import timedelta
from uuid import UUID
from django.core.exceptions import PermissionDenied
from django.db import transaction
from django.utils import timezone
from apps.catalog.models import Apartment
from apps.leads.services.demo import IdempotencyConflict
from .models import Booking, BookingEvent, ClientRegistration, User
from .services import allowed_developers, lock_registration_key


def authorize(user, client):
    user = User.objects.select_related("agency").get(pk=user.pk)
    if (client.owner_id != user.pk or client.agency_id != user.agency_id
            or not allowed_developers(user).filter(pk=client.developer_id).exists()):
        raise PermissionDenied


def finish(item, status):
    item.status = status
    item.save(update_fields=["status"])
    BookingEvent.objects.create(booking=item, action=status)


@transaction.atomic
def create_booking(user, client_id, apartment_id, operation_key):
    key = UUID(str(operation_key))
    client = ClientRegistration.objects.get(pk=client_id)
    authorize(user, client)
    lock_registration_key(client.developer_id, client.phone_normalized)
    client.refresh_from_db()
    authorize(user, client)
    lock_registration_key("booking", str(key))
    previous = Booking.objects.filter(operation_key=key).first()
    if previous:
        if (previous.owner_id, previous.client_id, previous.apartment_id) != (user.pk, client.pk, apartment_id):
            raise IdempotencyConflict()
        return previous
    apartment = Apartment.objects.select_for_update(of=("self",)).select_related(
        "floor__section__building__stage__complex__developer").get(pk=apartment_id)
    complex_ = apartment.floor.section.building.stage.complex
    if not complex_.developer.is_demo or complex_.developer_id != client.developer_id:
        raise PermissionDenied("Разрешены только изолированные учебные объекты.")
    now = timezone.now()
    if client.effective_status != "active":
        raise ValueError("Фиксация не действует.")
    for item in Booking.objects.filter(apartment=apartment, status="active", expires_at__lte=now):
        finish(item, "expired")
    if not apartment.is_available_for_selection or Booking.objects.filter(apartment=apartment, status="active").exists():
        raise ValueError("Квартира недоступна.")
    item = Booking.objects.create(owner=user, client=client, apartment=apartment,
        operation_key=key, expires_at=min(now + timedelta(hours=1), client.expires_at))
    BookingEvent.objects.create(booking=item, action="created")
    return item


@transaction.atomic
def cancel_booking(user, booking_id):
    identity = Booking.objects.get(pk=booking_id)
    authorize(user, identity.client)
    if identity.owner_id != user.pk:
        raise PermissionDenied
    Apartment.objects.select_for_update().get(pk=identity.apartment_id)
    item = Booking.objects.select_for_update().get(pk=booking_id)
    if item.status == "active":
        finish(item, "expired" if item.expires_at <= timezone.now() else "cancelled")
    return item


def expire_bookings():
    count = 0
    for pk in Booking.objects.filter(status="active", expires_at__lte=timezone.now()).values_list("pk", flat=True):
        with transaction.atomic():
            identity = Booking.objects.get(pk=pk)
            Apartment.objects.select_for_update().get(pk=identity.apartment_id)
            item = Booking.objects.select_for_update().get(pk=pk)
            if item.status == "active" and item.expires_at <= timezone.now():
                finish(item, "expired")
                count += 1
    return count
