"""HTTPS-only isolated demonstration. Never import working .env credentials."""
import os
from django.core.exceptions import ImproperlyConfigured

from .settings import *  # noqa: F403

SECRET_KEY = os.environ.get("DJANGO_SECRET_KEY", "")
if len(SECRET_KEY) < 50 or SECRET_KEY.startswith("replace"):
    raise ImproperlyConfigured("Set a random DJANGO_SECRET_KEY of at least 50 characters")
DEBUG = False
if not ALLOWED_HOSTS or "*" in ALLOWED_HOSTS:  # noqa: F405
    raise ImproperlyConfigured("Explicit DJANGO_ALLOWED_HOSTS required")
_live_catalog = os.environ.get("DJANGO_SETTINGS_MODULE") == "config.settings_live"
if os.environ.get("DB_NAME") != ("ai_sales_live" if _live_catalog else "ai_sales_demo"):
    raise ImproperlyConfigured("Deployment database does not match its settings profile")
CHAT_SYNTHETIC_DEMO = not _live_catalog
DEVELOPER_DEMO_PAGE_ENABLED = True
if any(not origin.startswith("https://") for origin in CHAT_WIDGET["origins"]):  # noqa: F405
    raise ImproperlyConfigured("Deploy widget origins must use HTTPS")
CELERY_WORKER_HIJACK_ROOT_LOGGER = False
STATIC_ROOT = BASE_DIR / "staticfiles"  # noqa: F405
STATIC_URL = "/static/"
SESSION_COOKIE_SECURE = True
CSRF_COOKIE_SECURE = True
SESSION_COOKIE_HTTPONLY = True
SESSION_COOKIE_SAMESITE = "Lax"
CSRF_COOKIE_SAMESITE = "Lax"
SECURE_PROXY_SSL_HEADER = ("HTTP_X_FORWARDED_PROTO", "https")
SECURE_SSL_REDIRECT = True
SECURE_REDIRECT_EXEMPT = [r"^health/ready/$"]
SECURE_HSTS_SECONDS = 3600
SECURE_HSTS_INCLUDE_SUBDOMAINS = False
SECURE_HSTS_PRELOAD = False
CSRF_TRUSTED_ORIGINS = [f"https://{host}" for host in ALLOWED_HOSTS]  # noqa: F405
CHAT_FRAME_ANCESTORS = "'self' " + " ".join(CHAT_WIDGET["origins"])  # noqa: F405
CACHES = {"default": {
    "BACKEND": "django.core.cache.backends.redis.RedisCache",
    "LOCATION": os.environ.get("CACHE_URL", "redis://redis:6379/1"),
    "OPTIONS": {"socket_connect_timeout": 2, "socket_timeout": 2},
}}
REST_FRAMEWORK = {**REST_FRAMEWORK, "NUM_PROXIES": 1}  # noqa: F405
LOGGING = {
    "version": 1, "disable_existing_loggers": False,
    "formatters": {"safe": {"()": "config.observability.SafeErrorFormatter"}},
    "handlers": {"console": {"class": "logging.StreamHandler", "formatter": "safe"}},
    "root": {"handlers": ["console"], "level": "WARNING"},
    "loggers": {
        "django.request": {"handlers": ["console"], "level": "ERROR", "propagate": False},
        "django.server": {"handlers": ["console"], "level": "WARNING", "propagate": False},
        "sales.funnel": {"handlers": ["console"], "level": "INFO", "propagate": False},
    },
}
