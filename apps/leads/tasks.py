from celery import shared_task
from django.utils import timezone
from .models import CRMDelivery
from .delivery import deliver


@shared_task(ignore_result=True)
def deliver_crm(delivery_id):
    return deliver(delivery_id)


@shared_task(ignore_result=True)
def sweep_outbox():
    # The DB owns retries. Broker loss is harmless: beat rediscovers due rows.
    ids = CRMDelivery.objects.filter(status__in=["pending", "sending"],
        next_attempt_at__lte=timezone.now()).order_by("next_attempt_at").values_list("pk", flat=True)[:100]
    for pk in ids:
        deliver_crm.delay(pk)


@shared_task(ignore_result=True)
def expire_demo_bookings():
    from apps.accounts.bookings import expire_bookings
    return expire_bookings()
