"""Real read-only Domoplaner catalog; CRM remains the local test receiver."""
from django.core.exceptions import ImproperlyConfigured

from .settings_deploy import *  # noqa: F403

if not DOMOPLANER_FEED_URL:  # noqa: F405
    raise ImproperlyConfigured("Live catalog requires a configured feed")
CELERY_TASK_DEFAULT_QUEUE = "sales-live"
CELERY_BEAT_SCHEDULE = {**CELERY_BEAT_SCHEDULE, "domoplaner-sync": {  # noqa: F405
    "task": "apps.catalog.tasks.sync_domoplaner", "schedule": 900.0,
}}
