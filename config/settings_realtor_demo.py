"""Worker for the disposable realtor_demo DB only; no automatic schema changes."""
import os

from .settings_checks import *  # noqa: F403

DATABASES["default"]["NAME"] = "test_ai_sales_realtor_demo"  # noqa: F405
CELERY_TASK_DEFAULT_QUEUE = "sales-realtor-demo"

CRM_DEMO_FAILURE = os.environ.get("CRM_DEMO_FAILURE", "off")
if CRM_DEMO_FAILURE not in {"off", "before", "after"}:
    raise ValueError("Invalid CRM_DEMO_FAILURE")
