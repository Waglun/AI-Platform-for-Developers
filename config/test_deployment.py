import logging
import json
from io import StringIO
from unittest.mock import patch

from django.core.management import call_command, CommandError
from django.test import SimpleTestCase, TestCase, override_settings

from config.observability import SafeErrorFormatter


@override_settings(CACHES={"default": {"BACKEND": "django.core.cache.backends.locmem.LocMemCache"}})
class ReadinessTests(TestCase):
    def test_dependencies_and_safe_failure(self):
        response = self.client.get("/health/ready/")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response["Cache-Control"], "no-store")
        with patch("config.observability.cache.get", side_effect=RuntimeError("private-url secret")):
            response = self.client.get("/health/ready/")
        self.assertEqual(response.status_code, 503)
        self.assertEqual(response.json(), {"status": "unavailable"})

    def test_reset_refuses_other_databases_without_mutation(self):
        with patch("apps.accounts.management.commands.reset_deployment_demo.call_command") as command:
            with self.assertRaises(CommandError):
                call_command("reset_deployment_demo", confirm_database="ai_sales_demo", stdout=StringIO())
            command.assert_not_called()


class LoggingTests(SimpleTestCase):
    def test_error_details_are_not_logged(self):
        record = logging.LogRecord("django.request", logging.ERROR, "file", 10,
                                   "private-url %s", ("79990000000",), None)
        result = SafeErrorFormatter().format(record)
        self.assertEqual(result, "level=ERROR logger=django.request kind=event")

    def test_funnel_retains_only_approved_operational_fields(self):
        payload = {"event": "dialog_started", "conversation_id": "00000000-0000-0000-0000-000000000001",
                   "occurred_at": "2026-11-07T00:00:00+00:00", "phone": "private-contact"}
        record = logging.LogRecord("sales.funnel", logging.INFO, "file", 1, json.dumps(payload), (), None)
        result = json.loads(SafeErrorFormatter().format(record))
        self.assertEqual(set(result), {"event", "conversation_id", "occurred_at"})
