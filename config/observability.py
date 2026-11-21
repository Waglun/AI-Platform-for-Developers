"""Operational signals without request bodies, URLs, contacts or exception text."""
import logging
import traceback
from pathlib import Path
import json
from uuid import UUID
from datetime import datetime

from django.core.cache import cache
from django.db import connection
from django.http import JsonResponse
from django.views.decorators.http import require_GET


class SafeErrorFormatter(logging.Formatter):
    def format(self, record):
        if record.name == "sales.funnel":
            from apps.chat.analytics import EVENTS
            try:
                payload = json.loads(record.getMessage())
                if payload["event"] in EVENTS:
                    return json.dumps({"event": payload["event"],
                        "conversation_id": str(UUID(payload["conversation_id"])),
                        "occurred_at": datetime.fromisoformat(payload["occurred_at"]).isoformat()})
            except (ValueError, KeyError, TypeError, AttributeError):
                pass
        # Exception values/SQL/URL arguments may contain personal data and secrets.
        kind = record.exc_info[0].__name__ if record.exc_info else "event"
        location = ""
        if record.exc_info and record.exc_info[2]:
            frame = traceback.extract_tb(record.exc_info[2])[-1]
            location = f" file={Path(frame.filename).name} line={frame.lineno}"
        return f"level={record.levelname} logger={record.name} kind={kind}{location}"


@require_GET
def readiness(request):
    try:
        with connection.cursor() as cursor:
            cursor.execute("SELECT 1")
            cursor.fetchone()
            cursor.execute("SELECT 1 FROM django_migrations LIMIT 1")
            cursor.fetchone()
        cache.set("health:ready", "ok", 10)
        if cache.get("health:ready") != "ok":
            raise RuntimeError("cache unavailable")
    except Exception:
        logging.getLogger(__name__).error("readiness failed", exc_info=True)
        response = JsonResponse({"status": "unavailable"}, status=503)
    else:
        response = JsonResponse({"status": "ok"})
    response["Cache-Control"] = "no-store"
    return response
