from io import StringIO

from django.core.management import call_command, CommandError
from django.test import TestCase

from apps.catalog.management.commands.refresh_deployment_catalog import validate_fixture
from apps.catalog.models import Apartment, ResidentialComplex
from apps.chat.test_tools import seed
from apps.accounts.management.commands.realtor_demo import seed_realtors


class DemoRefreshTests(TestCase):
    def setUp(self):
        seed()
        seed_realtors()

    def test_exact_seed_and_changed_data_refusal(self):
        for item in ResidentialComplex.objects.select_related("developer"):
            validate_fixture(item)
        apartment = Apartment.objects.filter(external_id="1").get()
        apartment.price_rub = 10000000
        apartment.save(update_fields=["price_rub"])
        with self.assertRaises(CommandError):
            validate_fixture(ResidentialComplex.objects.get(external_id="1368"))

    def test_refuses_checks_database_without_refresh(self):
        before = list(ResidentialComplex.objects.values_list("pk", "catalog_synced_at"))
        with self.assertRaises(CommandError):
            call_command("refresh_deployment_catalog", stdout=StringIO())
        self.assertEqual(list(ResidentialComplex.objects.values_list("pk", "catalog_synced_at")), before)
