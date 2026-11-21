"""Durable outbox, bounded attempts and fenced recovery after worker death."""
from datetime import timedelta
from uuid import uuid4
from django.conf import settings
from django.db import transaction
from django.utils import timezone
from .models import CRMDelivery, CRMDeliveryEvent, CRMReceipt

MAX_ATTEMPTS = 5
LEASE_SECONDS = 120


def demo_send(delivery_id):
    # No caller transaction spans transport. Production adapter must also deduplicate
    # this stable key; a local receipt cannot guarantee an external API's semantics.
    mode = settings.CRM_DEMO_FAILURE
    if mode == "before":
        raise ConnectionError
    item = CRMDelivery.objects.get(pk=delivery_id)
    CRMReceipt.objects.get_or_create(delivery_id=delivery_id, defaults={"payload": item.payload})
    if mode == "after":
        raise TimeoutError


def event(item, action):
    CRMDeliveryEvent.objects.create(delivery=item, action=action, attempt=item.attempts)


def deliver(delivery_id):
    with transaction.atomic():
        item = CRMDelivery.objects.select_for_update().get(pk=delivery_id)
        now = timezone.now()
        if item.status in ("delivered", "failed") or item.next_attempt_at > now:
            return item.status
        if item.attempts >= MAX_ATTEMPTS:
            item.status = "failed"
            item.last_error = "attempts_exhausted"
            item.save()
            event(item, "failed")
            return item.status
        token = uuid4()
        item.lease_token = token
        item.status = "sending"
        item.attempts += 1
        item.next_attempt_at = now + timedelta(seconds=LEASE_SECONDS)
        item.save()
        event(item, "sending")
    error = ""
    try:
        demo_send(item.pk)
    except Exception:
        # Never persist exception text, payload, contacts or endpoint.
        error = "transport_unavailable"
    with transaction.atomic():
        item = CRMDelivery.objects.select_for_update().get(pk=delivery_id)
        if item.lease_token != token:
            return item.status
        item.last_error = error
        if not error:
            item.status = "delivered"
            item.delivered_at = timezone.now()
        else:
            item.status = "failed" if item.attempts >= MAX_ATTEMPTS else "pending"
            item.next_attempt_at = timezone.now() + timedelta(seconds=min(300, 2 ** item.attempts))
        item.save()
        event(item, item.status)
        return item.status


@transaction.atomic
def retry_failed(user, delivery_id):
    from .permissions import can_access_crm
    from django.core.exceptions import PermissionDenied
    if not can_access_crm(user):
        raise PermissionDenied
    item = CRMDelivery.objects.select_for_update().get(pk=delivery_id)
    if item.status == "failed":
        item.status = "pending"
        item.attempts = 0
        item.next_attempt_at = timezone.now()
        item.lease_token = None
        item.save()
        event(item, "manual_retry")
    return item
