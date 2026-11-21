"""Refresh only the exact synthetic deployment fixture, without resetting history."""
from django.conf import settings
from django.core.management.base import BaseCommand, CommandError
from django.db import connection, transaction
from django.utils import timezone

from apps.catalog.models import Apartment, ResidentialComplex


def validate_fixture(complex_):
    buyer = complex_.external_id == "1368"
    if buyer:
        expected = [(str(i + 1), str(i + 1), 100 + i, 60,
                     1 if i < 3 else (4 if i < 6 else 2), i == 0,
                     0, 0, True, "s", "b", "sec", "f", 3) for i in range(9)]
        identity = (complex_.name == "Test" and not complex_.developer.is_demo
                    and complex_.developer.name == "Застройщик Domoplaner")
    elif complex_.external_id == "b2b-demo":
        expected = [(f"demo-{i}", str(i), 100, 40, None, False, 0, 0, True,
                     "demo-stage", "demo-building", "demo-section", "demo-floor", 1) for i in (1, 2)]
        identity = complex_.name == "Учебный ЖК B2B" and complex_.developer.is_demo
    else:
        raise CommandError("Unknown synthetic project")
    actual = list(Apartment.objects.filter(floor__section__building__stage__complex=complex_)
        .order_by("external_id").values_list("external_id", "number", "price_rub", "area_m2",
            "rooms", "is_studio", "source_type", "source_status", "source_present",
            "floor__section__building__stage__external_id", "floor__section__building__external_id",
            "floor__section__external_id", "floor__external_id", "floor__number"))
    if not identity or actual != expected:
        raise CommandError("Catalogue differs from the exact synthetic seed; refresh refused")


class Command(BaseCommand):
    help = "Refresh timestamps ONLY for the exact ai_sales_demo synthetic seed; no network or reset."

    @transaction.atomic
    def handle(self, *args, **options):
        if (settings.SETTINGS_MODULE != "config.settings_deploy"
                or not getattr(settings, "CHAT_SYNTHETIC_DEMO", False)
                or connection.settings_dict["NAME"] != "ai_sales_demo"):
            raise CommandError("Only synthetic config.settings_deploy / ai_sales_demo is permitted")
        with connection.cursor() as cursor:
            cursor.execute("SELECT current_database()")
            if cursor.fetchone()[0] != "ai_sales_demo":
                raise CommandError("Database identity mismatch")
        complexes = list(ResidentialComplex.objects.select_for_update(of=("self",))
                         .select_related("developer").order_by("pk"))
        if {item.external_id for item in complexes} != {"1368", "b2b-demo"}:
            raise CommandError("Unexpected projects in demo database")
        for item in complexes:
            validate_fixture(item)
        now = timezone.now()
        ResidentialComplex.objects.filter(pk__in=[item.pk for item in complexes]).update(catalog_synced_at=now)
        self.stdout.write(f"Synthetic catalogue refreshed at {now.isoformat()}; history and operations preserved.")
