"""Periodic full feed refresh; source errors never reach worker logs."""
import logging
from io import StringIO

from celery import shared_task
from django.conf import settings
from django.core.management import call_command
from django.db import connection

logger = logging.getLogger(__name__)


@shared_task(ignore_result=True)
def sync_domoplaner():
    if settings.SETTINGS_MODULE != "config.settings_live":
        return "disabled"
    # A session lock covers the network call without an open DB transaction.
    with connection.cursor() as cursor:
        cursor.execute("SELECT pg_try_advisory_lock(%s, %s)", [320026, 1368])
        acquired = cursor.fetchone()[0]
    if not acquired:
        return "busy"
    try:
        call_command("import_domoplaner", stdout=StringIO())
        return "ok"
    except Exception:
        logger.error("Domoplaner sync failed; previous catalog retained; access details withheld")
        return "failed"
    finally:
        with connection.cursor() as cursor:
            cursor.execute("SELECT pg_advisory_unlock(%s, %s)", [320026, 1368])
