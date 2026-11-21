"""Atomic full-project import. Feed reads happen outside the transaction."""
from decimal import Decimal

from django.conf import settings
from django.db import transaction
from django.utils import timezone

from apps.catalog.models import (
    Apartment, Building, ConstructionStage, Developer, Floor, ResidentialComplex, Section,
)


def validate_projects(data):
    if not isinstance(data, dict) or not isinstance(data.get("projects"), list):
        raise ValueError("Invalid projects")
    projects = [p for p in data["projects"] if str(p.get("id")) == settings.CATALOG_COMPLEX_EXTERNAL_ID]
    if len(projects) != 1:
        raise ValueError("Expected exactly one configured project")
    def unique(items):
        if not isinstance(items, list):
            raise ValueError("Expected complete list")
        keys = [str(i["id"]) for i in items]
        if len(keys) != len(set(keys)):
            raise ValueError("Duplicate identity")
    seen_units = set()
    for p in projects:
        for field, child in (("stages", "houses"),):
            unique(p[field])
            for stage in p[field]:
                unique(stage[child])
                for house in stage[child]:
                    unique(house["sections"])
                    for section in house["sections"]:
                        unique(section["floors"])
                        for floor in section["floors"]:
                            unique(floor["flats"])
                            for unit in floor["flats"]:
                                key = str(unit["id"])
                                if key in seen_units:
                                    raise ValueError("Duplicate apartment identity within project")
                                seen_units.add(key)
                                if unit["type"] not in Apartment.SourceType.values or unit["status"] not in Apartment.SourceStatus.values:
                                    raise ValueError("Unknown type/status")
                                for name in ("price", "area"):
                                    if unit.get(name) is not None:
                                        value = Decimal(str(unit[name]))
                                        if not value.is_finite() or value < 0:
                                            raise ValueError("Invalid numeric value")
    return projects


def import_feed(data, *, observed_at, allow_empty=False):
    if timezone.is_naive(observed_at) or observed_at > timezone.now():
        raise ValueError("Invalid observation time")
    projects = validate_projects(data)
    with transaction.atomic():
        developer, _ = Developer.objects.get_or_create(
            name="Застройщик Domoplaner", defaults={"is_demo": False},
        )
        for project in projects:
            complex_, created = ResidentialComplex.objects.update_or_create(
                external_id=str(project["id"]),
                defaults={
                    "developer": developer,
                    "name": project["title"],
                },
            )

            complex_ = ResidentialComplex.objects.select_for_update().get(pk=complex_.pk)
            if complex_.catalog_synced_at and observed_at < complex_.catalog_synced_at:
                raise ValueError("Older feed cannot overwrite a newer import")
            seen = []
            for stage_data in project["stages"]:
                stage, stage_created = ConstructionStage.objects.update_or_create(
                    complex=complex_,
                    external_id=str(stage_data["id"]),
                    defaults={
                        "name": stage_data["title"],
                    },
                )

                for house_data in stage_data.get("houses", []):
                    building, building_created = Building.objects.update_or_create(
                        stage=stage,
                        external_id=str(house_data["id"]),
                        defaults={
                            "name": house_data["title"],
                            "deadline_code": house_data.get("deadline"),
                            "building_state": house_data.get("building_state", ""),
                            "building_type": house_data.get("building_type", ""),
                            "latitude": house_data.get("lat"),
                            "longitude": house_data.get("lng"),
                            "address": house_data.get("address", ""),
                            "cadastral_number": house_data.get("cadastral_number") or "",
                        },
                    )

                    for section_data in house_data.get("sections", []):
                        section, section_created = Section.objects.update_or_create(
                            building=building,
                            external_id=str(section_data["id"]),
                            defaults={
                                "name": section_data["title"],
                                "number_short": str(section_data.get("number_short") or ""),
                                "position": section_data.get("position") or 0,
                            },
                        )

                        for floor_data in section_data.get("floors", []):
                            plan = floor_data.get("plan") or {}

                            floor, floor_created = Floor.objects.update_or_create(
                                section=section,
                                external_id=str(floor_data["id"]),
                                defaults={
                                    "number": floor_data["number"],
                                    "plan_url": plan.get("image") or "",
                                    "plan_width": plan.get("width"),
                                    "plan_height": plan.get("height"),
                                },
                            )

                            for flat_data in floor_data.get("flats", []):
                                images = flat_data.get("images") or []

                                plan_url = next(
                                    (
                                        image.get("src")
                                        for image in images
                                        if image.get("type") == "plan" and image.get("src")
                                    ),
                                    "",
                                )

                                matches = Apartment.objects.filter(
                                    floor__section__building__stage__complex=complex_,
                                    external_id=str(flat_data["id"]),
                                )
                                if matches.count() > 1:
                                    raise ValueError("Ambiguous existing apartment identity")
                                existing = matches.first()
                                if existing is not None and existing.floor_id != floor.pk:
                                    existing.floor = floor
                                    existing.save(update_fields=["floor"])
                                flat, flat_created = Apartment.objects.update_or_create(
                                    floor=floor,
                                    external_id=str(flat_data["id"]),
                                    defaults={
                                        "source_present": True,
                                        "source_sid": flat_data.get("sid") or "",
                                        "number": str(flat_data.get("number") or ""),
                                        "flat_code": flat_data.get("flat_code") or "",
                                        "marketing_code": flat_data.get("flat_marketing_code") or "",

                                        "source_type": flat_data["type"],
                                        "source_status": flat_data["status"],

                                        "is_apart": bool(flat_data.get("is_apart")),
                                        "is_studio": bool(flat_data.get("is_studio")),

                                        "rooms": flat_data.get("rooms"),
                                        "rooms_sign": flat_data.get("rooms_sign") or "",

                                        "area_m2": (
                                            Decimal(str(flat_data["area"]))
                                            if flat_data.get("area") is not None else None
                                        ),
                                        "price_rub": (
                                            Decimal(str(flat_data["price"]))
                                            if flat_data.get("price") is not None else None
                                        ),

                                        "plan_id": (
                                            str(flat_data["plan_id"])
                                            if flat_data.get("plan_id") is not None else ""
                                        ),
                                        "plan_url": plan_url,
                                        "images": images,
                                        "tags": flat_data.get("tags") or [],

                                        "position_on_floor": flat_data.get("position_on_floor"),
                                        "path_on_floor_plan": flat_data.get("path_on_floor_plan") or "",
                                        "path_on_floor_plan_svg": (
                                                flat_data.get("path_on_floor_plan_svg_format") or ""
                                        ),
                                    },
                                )

                                flat.full_clean()
                                seen.append(flat.pk)
            existing = Apartment.objects.filter(floor__section__building__stage__complex=complex_)
            if existing.exists() and not seen and not allow_empty:
                raise ValueError("Empty catalogue requires explicit approval")
            existing.exclude(pk__in=seen).update(source_present=False)
            complex_.catalog_synced_at = observed_at
            complex_.save(update_fields=["catalog_synced_at"])
    return len(projects)
