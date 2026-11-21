"""Read-only comparison of live DB to a fresh feed; emits counts, never URLs/payloads."""
import json
import sys
from decimal import Decimal
from urllib.request import urlopen

import django

django.setup()
from django.conf import settings  # noqa: E402
from apps.catalog.models import Apartment  # noqa: E402


def main():
    if settings.SETTINGS_MODULE != "config.settings_live":
        raise ValueError("Live profile required")
    with urlopen(settings.DOMOPLANER_FEED_URL, timeout=30) as response:
        data = json.load(response)
    project = next(p for p in data["projects"] if str(p["id"]) == settings.CATALOG_COMPLEX_EXTERNAL_ID)
    source = {str(a["id"]): a for t in project["stages"] for b in t["houses"]
              for s in b["sections"] for f in s["floors"] for a in f["flats"]}
    rows = list(Apartment.objects.filter(source_present=True,
        floor__section__building__stage__complex__external_id=settings.CATALOG_COMPLEX_EXTERNAL_ID))
    mismatches = 0
    for row in rows:
        unit = source.get(row.external_id)
        if unit is None:
            mismatches += 1
            continue
        for field, key in [("price_rub", "price"), ("area_m2", "area"),
                           ("source_type", "type"), ("source_status", "status"), ("rooms", "rooms")]:
            value = unit.get(key)
            if key in {"price", "area"} and value is not None:
                value = Decimal(str(value))
            mismatches += getattr(row, field) != value
    report = {"feed_units": len(source), "db_present_units": len(rows), "field_mismatches": mismatches,
              "identities_match": set(source) == {row.external_id for row in rows}}
    print(json.dumps(report))
    if mismatches or not report["identities_match"]:
        raise ValueError("Feed changed or catalog mismatch; refresh and verify again")


if __name__ == "__main__":
    try:
        main()
    except Exception as error:
        print(f"Catalog comparison stopped ({type(error).__name__}); access details withheld.", file=sys.stderr)
        raise SystemExit(1) from None
