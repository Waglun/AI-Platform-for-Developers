from io import StringIO
from unittest.mock import patch

from django.core.management import call_command, CommandError
from django.test import TestCase, override_settings
from django.utils import timezone

from apps.catalog.importer import import_feed
from apps.catalog.models import ResidentialComplex
from apps.catalog.tasks import sync_domoplaner
from apps.catalog.test_sprint1 import feed


class FeedSyncTests(TestCase):
    @override_settings(SETTINGS_MODULE="config.settings_live")
    def test_failed_scheduled_refresh_releases_lock_and_can_recover(self):
        with patch("apps.catalog.tasks.call_command", side_effect=CommandError("private feed")):
            with self.assertLogs("apps.catalog.tasks", level="ERROR") as logs:
                self.assertEqual(sync_domoplaner(), "failed")
        self.assertNotIn("private feed", " ".join(logs.output))
        with patch("apps.catalog.tasks.call_command") as command:
            self.assertEqual(sync_domoplaner(), "ok")
            command.assert_called_once()

    @override_settings(SETTINGS_MODULE="config.settings_checks")
    def test_scheduler_does_not_import_in_test_or_synthetic_profile(self):
        with patch("apps.catalog.tasks.call_command") as command:
            self.assertEqual(sync_domoplaner(), "disabled")
            command.assert_not_called()

    @override_settings(DOMOPLANER_FEED_URL="https://private.invalid/feed")
    def test_network_failure_preserves_catalog_and_hides_url(self):
        import_feed(feed(), observed_at=timezone.now())
        observed = ResidentialComplex.objects.get().catalog_synced_at
        with patch("apps.catalog.management.commands.import_domoplaner.urlopen",
                   side_effect=OSError("https://private.invalid/feed")):
            with self.assertRaises(CommandError) as error:
                call_command("import_domoplaner", stdout=StringIO())
        self.assertNotIn("private.invalid", str(error.exception))
        self.assertEqual(ResidentialComplex.objects.get().catalog_synced_at, observed)
