from copy import deepcopy
from datetime import timedelta
from io import StringIO
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from django.core.exceptions import ValidationError as ModelValidationError
from django.core.management import call_command
from django.core.management.base import CommandError
from django.db import IntegrityError
from django.test import TestCase, override_settings
from django.utils import timezone
from rest_framework.exceptions import ValidationError
from rest_framework.test import APIClient

from apps.catalog.importer import import_feed
from apps.catalog.models import Apartment, ResidentialComplex
from apps.catalog.search import search_catalog
from apps.chat.services import search_apartments


def feed():
    units = [dict(id=i, number=str(i), type=0, status=0, rooms=2,
                  area=60, price=100, images=[]) for i in range(1, 4)]
    return {"projects": [{"id": "1368", "title": "Test", "stages": [
        {"id": "s", "title": "Stage", "houses": [
            {"id": "b", "title": "Building", "sections": [
                {"id": "sec", "title": "Section", "floors": [
                    {"id": "f", "number": 3, "flats": units}]}]}]}]}]}


def units(data):
    return data["projects"][0]["stages"][0]["houses"][0]["sections"][0]["floors"][0]["flats"]


@override_settings(CATALOG_COMPLEX_EXTERNAL_ID="1368", CATALOG_MAX_AGE_MINUTES=60)
class CatalogSprintTests(TestCase):
    def setUp(self):
        self.data = feed()
        self.observed = timezone.now() - timedelta(seconds=1)
        import_feed(self.data, observed_at=self.observed)
        self.api = APIClient()

    def ids(self, qs):
        return list(qs.values_list("id", flat=True))

    def test_repeat_preserves_ids_and_new_prices(self):
        before = self.ids(search_catalog({}))
        units(self.data)[0]["price"] = 90
        import_feed(self.data, observed_at=timezone.now())
        self.assertEqual(Apartment.objects.count(), 3)
        self.assertEqual(self.ids(search_catalog({})), before)
        self.assertEqual(Apartment.objects.get(external_id="1").price_rub, 90)

    def test_removal_and_reappearance(self):
        removed = units(self.data).pop()
        import_feed(self.data, observed_at=timezone.now())
        self.assertEqual(search_catalog({}).count(), 2)
        self.assertFalse(Apartment.objects.get(external_id="3").source_present)
        units(self.data).append(removed)
        import_feed(self.data, observed_at=timezone.now())
        self.assertEqual(search_catalog({}).count(), 3)

    def test_missing_branch_does_not_hide_objects(self):
        del self.data["projects"][0]["stages"][0]["houses"]
        with self.assertRaises(KeyError):
            import_feed(self.data, observed_at=timezone.now())
        self.assertEqual(search_catalog({}).count(), 3)

    def test_empty_feed_requires_explicit_flag(self):
        units(self.data).clear()
        with self.assertRaises(ValueError):
            import_feed(self.data, observed_at=timezone.now())
        self.assertEqual(search_catalog({}).count(), 3)
        import_feed(self.data, observed_at=timezone.now(), allow_empty=True)
        self.assertEqual(search_catalog({}).count(), 0)

    def test_late_validation_failure_rolls_back_all_writes(self):
        units(self.data)[0]["price"] = 20
        units(self.data)[-1]["rooms"] = -1
        with self.assertRaises((ModelValidationError, IntegrityError)):
            import_feed(self.data, observed_at=timezone.now())
        self.assertEqual(Apartment.objects.get(external_id="1").price_rub, 100)
        self.assertEqual(ResidentialComplex.objects.get().catalog_synced_at, self.observed)

    def test_duplicate_identity_rejected(self):
        units(self.data).append(deepcopy(units(self.data)[0]))
        with self.assertRaises(ValueError):
            import_feed(self.data, observed_at=timezone.now())
        self.assertEqual(Apartment.objects.count(), 3)

    def test_move_to_other_floor_preserves_identity(self):
        floor = self.data["projects"][0]["stages"][0]["houses"][0]["sections"][0]["floors"][0]
        moved = floor["flats"].pop()
        pk = Apartment.objects.get(external_id=str(moved["id"])).pk
        floors = self.data["projects"][0]["stages"][0]["houses"][0]["sections"][0]["floors"]
        floors.append({"id": "f2", "number": 4, "flats": [moved]})
        import_feed(self.data, observed_at=timezone.now())
        obj = Apartment.objects.get(pk=pk)
        self.assertEqual(obj.floor.number, 4)
        self.assertEqual(Apartment.objects.count(), 3)

    def test_statuses_types_and_bad_prices_excluded(self):
        for status in [-1, 1, 2, 3]:
            Apartment.objects.update(source_status=status)
            self.assertFalse(search_catalog({}).exists())
        Apartment.objects.update(source_status=0)
        for source_type in [1, 2]:
            Apartment.objects.update(source_type=source_type)
            self.assertFalse(search_catalog({}).exists())
        Apartment.objects.update(source_type=0)
        for price in [None, 0]:
            Apartment.objects.update(price_rub=price)
            self.assertFalse(search_catalog({}).exists())

    def test_studios_and_four_plus(self):
        Apartment.objects.filter(external_id="1").update(is_studio=True, rooms=1)
        Apartment.objects.filter(external_id="2").update(rooms=4)
        Apartment.objects.filter(external_id="3").update(rooms=5)
        self.assertEqual(search_catalog({"rooms": 0}).count(), 1)
        self.assertEqual(search_catalog({"rooms": 1}).count(), 0)
        self.assertEqual(search_catalog({"rooms": 4}).count(), 2)

    def test_api_chat_same_filters_boundaries_and_stable_sort(self):
        expected = self.ids(search_catalog({"rooms": 2, "min_price": 100, "max_price": 100,
                                            "min_area": 60, "max_area": 60, "floor": 3}))
        self.assertEqual(expected, sorted(expected))
        self.assertEqual(self.ids(search_apartments({"rooms": 2, "budget": 100, "min_area": 60, "max_area": 60, "floor": 3})), expected)
        response = self.api.get("/api/apartments/", {"rooms": 2, "max_price": 100, "min_area": 60, "floor": 3})
        self.assertEqual(response.status_code, 200)
        self.assertEqual([row["id"] for row in response.data], expected)
        self.assertIsNotNone(response.data[0]["catalog_synced_at"])

    def test_invalid_filters(self):
        for params in [{"min_price": 2, "max_price": 1}, {"min_area": 80, "max_area": 60},
                       {"rooms": "1.5"}, {"max_price": "NaN"}, {"max_price": "Infinity"}, {"min_area": -1}]:
            with self.subTest(params=params):
                with self.assertRaises(ValidationError):
                    search_catalog(params)
                self.assertEqual(self.api.get("/api/apartments/", params).status_code, 400)

    def test_scope_and_staleness_apply_to_details_too(self):
        obj = Apartment.objects.first()
        self.assertEqual(self.api.get(f"/api/apartments/{obj.pk}/").status_code, 200)
        with override_settings(CATALOG_COMPLEX_EXTERNAL_ID="other"):
            self.assertFalse(search_catalog({}).exists())
            self.assertEqual(self.api.get(f"/api/apartments/{obj.pk}/").status_code, 404)
        for value in [None, timezone.now() - timedelta(minutes=61), timezone.now()+timedelta(days=1)]:
            ResidentialComplex.objects.update(catalog_synced_at=value)
            self.assertFalse(search_catalog({}).exists())
            self.assertEqual(self.api.get(f"/api/apartments/{obj.pk}/").status_code, 404)
            obj.refresh_from_db()
            self.assertFalse(obj.is_available_for_selection)

    def test_older_snapshot_cannot_overwrite_newer_data(self):
        with self.assertRaises(ValueError):
            import_feed(self.data, observed_at=self.observed-timedelta(days=1))
        self.assertEqual(ResidentialComplex.objects.get().catalog_synced_at, self.observed)

    def test_network_error_hides_secret_and_preserves_sync(self):
        with override_settings(DOMOPLANER_FEED_URL="https://example.invalid/private-token"):
            with patch("apps.catalog.management.commands.import_domoplaner.urlopen", side_effect=OSError("private-token")):
                with self.assertRaises(CommandError) as error:
                    call_command("import_domoplaner", stdout=StringIO())
        self.assertNotIn("private-token", str(error.exception))
        self.assertEqual(ResidentialComplex.objects.get().catalog_synced_at, self.observed)

    def test_local_file_requires_explicit_observation_time(self):
        with TemporaryDirectory() as directory:
            path = Path(directory)/"feed.json"
            path.write_text(json.dumps(self.data), encoding="utf-8")
            with self.assertRaises(CommandError):
                call_command("import_domoplaner", file=path, stdout=StringIO())
            call_command("import_domoplaner", file=path, observed_at=timezone.now().isoformat(), stdout=StringIO())
            self.assertEqual(Apartment.objects.count(), 3)

    def test_real_snapshot_reimports_without_duplicates(self):
        # Isolated test DB only. This timestamp is explicitly a test observation.
        raw = json.loads(Path("domoplaner_feed.json").read_text(encoding="utf-8-sig"))
        import_feed(raw, observed_at=timezone.now())
        count = Apartment.objects.count()
        original = dict(Apartment.objects.values_list("external_id", "pk"))
        import_feed(raw, observed_at=timezone.now())
        self.assertEqual(Apartment.objects.count(), count)
        self.assertEqual(original, dict(Apartment.objects.values_list("external_id", "pk")))
        self.assertEqual(search_catalog({}).count(), 113)
