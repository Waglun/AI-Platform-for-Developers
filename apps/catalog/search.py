"""Shared, server-scoped catalogue filters for API and chat."""
from datetime import timedelta
from decimal import Decimal, InvalidOperation

from django.conf import settings
from django.utils import timezone
from rest_framework.exceptions import ValidationError

from apps.catalog.models import Apartment


def available_apartments():
    now = timezone.now()
    return Apartment.objects.filter(
        floor__section__building__stage__complex__external_id=settings.CATALOG_COMPLEX_EXTERNAL_ID,
        floor__section__building__stage__complex__catalog_synced_at__gte=now - timedelta(minutes=settings.CATALOG_MAX_AGE_MINUTES),
        floor__section__building__stage__complex__catalog_synced_at__lte=now,
        source_present=True,
        source_type=Apartment.SourceType.FLAT,
        source_status=Apartment.SourceStatus.AVAILABLE,
        price_rub__gt=0,
    ).exclude(pk__in=Apartment.objects.filter(demo_bookings__status="active", demo_bookings__expires_at__gt=now).values("pk")).select_related("floor__section__building__stage__complex").order_by("price_rub", "id")


def search_catalog(params):
    queryset = available_apartments()

    def number(name, integer=False, negative=False):
        value = params.get(name)
        if value is None or value == "":
            return None
        try:
            result = Decimal(str(value))
            if not result.is_finite() or (not negative and result < 0):
                raise ValueError
            if integer and result != result.to_integral_value():
                raise ValueError
            return int(result) if integer else result
        except (InvalidOperation, ValueError, TypeError, OverflowError):
            raise ValidationError({name: "Укажите корректное конечное число."}) from None

    rooms = number("rooms", integer=True)
    if rooms is not None:
        if rooms == 0:
            queryset = queryset.filter(is_studio=True)
        elif rooms >= 4:
            queryset = queryset.filter(rooms__gte=rooms, is_studio=False)
        else:
            queryset = queryset.filter(rooms=rooms, is_studio=False)
    for name, field in (("complex_id", "floor__section__building__stage__complex_id"),
                        ("floor", "floor__number")):
        value = number(name, integer=True, negative=name == "floor")
        if value is not None:
            queryset = queryset.filter(**{field: value})
    for label, field in (("price", "price_rub"), ("area", "area_m2")):
        low, high = number("min_" + label), number("max_" + label)
        if low is not None and high is not None and low > high:
            raise ValidationError({label: "Нижняя граница превышает верхнюю."})
        if low is not None:
            queryset = queryset.filter(**{field + "__gte": low})
        if high is not None:
            queryset = queryset.filter(**{field + "__lte": high})
    for name, lookup in (("min_floor", "floor__number__gte"), ("max_floor", "floor__number__lte"),
                         ("building_id", "floor__section__building_id")):
        value = number(name, integer=True, negative=name != "building_id")
        if value is not None:
            queryset = queryset.filter(**{lookup: value})
    low, high = number("min_floor", integer=True, negative=True), number("max_floor", integer=True, negative=True)
    if low is not None and high is not None and low > high:
        raise ValidationError({"floor": "Нижняя граница превышает верхнюю."})
    return queryset
