"""Isolated local PostgreSQL settings; never use working DB credentials."""

import os

# Base settings require these variables before reading .env. Override only in
# this process, so checks also run on a clean checkout without a private .env.
os.environ.update(
    DB_NAME="ai_sales_checks",
    DB_USER="ai_sales_checks",
    DB_PASSWORD="local-checks-only",
    DB_HOST="127.0.0.1",
    DB_PORT="55433",
)

from .settings import *  # noqa: E402,F403

SECRET_KEY = "isolated-local-checks-only"
DEBUG = False
LLM_ENABLED = False
DATABASES = {
    "default": {
        "ENGINE": "django.db.backends.postgresql",
        "NAME": "ai_sales_checks",
        "USER": "ai_sales_checks",
        "PASSWORD": "local-checks-only",
        "HOST": "127.0.0.1",
        "PORT": "55433",
        "OPTIONS": {"connect_timeout": 5},
        "TEST": {"NAME": "test_ai_sales_checks"},
    }
}

# Independent test clients must not consume each other's IP quota.
CACHES = {"default": {"BACKEND": "django.core.cache.backends.dummy.DummyCache"}}

CRM_DEMO_FAILURE = "off"
CELERY_BROKER_URL = f"redis://127.0.0.1:{os.environ.get('CHECKS_REDIS_PORT', '56379')}/15"
CELERY_TASK_DEFAULT_QUEUE = "sales-checks"
