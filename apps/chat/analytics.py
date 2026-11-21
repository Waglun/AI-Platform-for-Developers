"""Minimal operational funnel. No visitor text, contacts, URLs or attribution."""
import json
import logging
from django.db import transaction
from django.utils import timezone

logger = logging.getLogger("sales.funnel")
EVENTS = {"dialog_started", "search", "apartments_shown", "handoff_started",
          "handoff_confirmed", "lead_created", "lead_delivered"}


def emit(event, conversation):
    if event not in EVENTS:
        raise ValueError("Unknown funnel event")
    # Emit committed operations only. Demo delivery means the local CRM transaction.
    payload = json.dumps({"event": event, "conversation_id": str(conversation.pk),
                          "occurred_at": timezone.now().isoformat()}, sort_keys=True)
    transaction.on_commit(lambda: logger.info(payload))
