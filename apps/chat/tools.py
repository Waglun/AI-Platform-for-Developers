"""Allowlisted tools. Model arguments never determine the catalogue access scope."""
import json
import re
from copy import deepcopy
from datetime import timedelta
from decimal import Decimal
from pathlib import Path

from django.conf import settings
from django.db.models import Case, When, Value, IntegerField
from django.utils import timezone
from rest_framework import serializers
from rest_framework.exceptions import ValidationError

from apps.catalog.models import ResidentialComplex
from apps.catalog.search import available_apartments, search_catalog
from apps.catalog.serializers import ApartmentSerializer
from apps.knowledge.validity import current


class StrictSerializer(serializers.Serializer):
    def to_internal_value(self, data):
        if isinstance(data, dict) and set(data) - set(self.fields):
            raise ValidationError({'arguments': 'Unknown fields: ' + ', '.join(sorted(set(data) - set(self.fields)))
                                   + '. Allowed: ' + ', '.join(self.fields)})
        if not isinstance(data, dict):
            raise ValidationError({"arguments": "Unknown fields or invalid object"})
        return super().to_internal_value(data)


class Filters(StrictSerializer):
    rooms = serializers.IntegerField(min_value=0, max_value=4, required=False, allow_null=True)
    budget = serializers.FloatField(min_value=0, max_value=1e12, required=False, allow_null=True)
    min_budget = serializers.FloatField(min_value=0, max_value=1e12, required=False, allow_null=True)
    min_area = serializers.FloatField(min_value=0, max_value=100000, required=False, allow_null=True)
    max_area = serializers.FloatField(min_value=0, max_value=100000, required=False, allow_null=True)
    min_floor = serializers.IntegerField(min_value=-10, max_value=300, required=False, allow_null=True)
    max_floor = serializers.IntegerField(min_value=-10, max_value=300, required=False, allow_null=True)
    building_id = serializers.IntegerField(min_value=1, required=False, allow_null=True)
    finishing = serializers.CharField(max_length=100, required=False, allow_null=True)

    def to_internal_value(self, data):
        # DRF accepts booleans as numbers in some fields; the tool protocol does not.
        if isinstance(data, dict) and any(isinstance(v, bool) for k, v in data.items() if k != "more"):
            raise ValidationError({"arguments": "Boolean is not a filter value"})
        return super().to_internal_value(data)


class SearchArgs(Filters):
    required = Filters(required=False)
    preferred = Filters(required=False)
    more = serializers.BooleanField(default=False)


class DetailsArgs(StrictSerializer):
    apartment_id = serializers.IntegerField(min_value=1)


class InfoArgs(StrictSerializer):
    query = serializers.CharField(max_length=300, required=False)


def tool(name, properties):
    return {"type": "function", "function": {"name": name, "parameters": {
        "type": "object", "properties": properties, "additionalProperties": False}}}


FILTER_SCHEMA = {"type": "object", "additionalProperties": False, "properties": {
    key: {"type": [kind, "null"]} for key, kind in (
        ("rooms", "integer"), ("budget", "number"), ("min_budget", "number"), ("min_area", "number"), ("max_area", "number"),
        ("min_floor", "integer"), ("max_floor", "integer"), ("building_id", "integer"), ("finishing", "string"))}}
FILTER_SCHEMA["properties"]["rooms"]["enum"] = [0, 1, 2, 3, 4, None]

TOOLS = [
    tool("search_apartments", {**FILTER_SCHEMA["properties"], "preferred": FILTER_SCHEMA,
                               "more": {"type": "boolean"}}),
    tool("get_apartment_details", {"apartment_id": {"type": "integer"}}),
    {**tool("get_complex_info", {"query": {"type": "string"}}), "function": {**tool("get_complex_info", {"query": {"type": "string"}})["function"],
        "description": "Specific factual questions ONLY; NOT project name/interest. Interest: ask flat preference, NO tool."}},
    {**tool("get_purchase_terms", {"query": {"type": "string"}}), "function": {**tool("get_purchase_terms", {"query": {"type": "string"}})["function"],
        "description": "Purchase terms; query=user question."}},
]


def dialog_tools():
    from apps.knowledge.test_terms import enabled
    if not enabled():
        return TOOLS
    tools = deepcopy(TOOLS)
    terms = tools[-1]['function']
    terms['description'] = 'Purchase terms: promotions, mortgage, insurance, approval. Complete synthetic conditions rendered by server.'
    return tools


def validated(schema, arguments):
    serializer = schema(data=arguments)
    serializer.is_valid(raise_exception=True)
    return serializer.validated_data


def catalog_state():
    complex_ = ResidentialComplex.objects.filter(external_id=settings.CATALOG_COMPLEX_EXTERNAL_ID).first()
    synced = complex_.catalog_synced_at if complex_ else None
    now = timezone.now()
    fresh = synced is not None and now - timedelta(minutes=settings.CATALOG_MAX_AGE_MINUTES) <= synced <= now
    return {"status": "ok" if fresh else "catalog_unavailable",
            "catalog_synced_at": synced.isoformat() if synced else None}


def card(apartment):
    data = dict(ApartmentSerializer(apartment).data)
    data.update(status=apartment.source_status, status_label=apartment.get_source_status_display(),
                building_id=apartment.floor.section.building_id, finishing=None)
    return data


def preferences_patch(context, args):
    updated = deepcopy(context)
    required = updated["preferences"]
    preferred = updated.setdefault("preferred", {})
    before = deepcopy((required, preferred))
    for key, value in args.get('preferred', {}).items():
        if value is not None and args.get('required', {}).get(key) is not None:
            raise ValidationError({key: f'Duplicate hard/optional field. For a wish OMIT top-level {key}; '
                                   f'keep only preferred.{key}. For a mandatory limit omit preferred.{key}.'})
    for key, value in args.get('required', {}).items():
        if (value is not None and preferred.get(key) is not None
                and not (key in args.get('preferred', {}) and args['preferred'][key] is None)):
            raise ValidationError({key: 'Existing preference is optional. Omit this unchanged field. '
                                   'Only an explicit stricter request may clear preferred and set required.'})
    for category, target, other in (("required", required, preferred), ("preferred", preferred, required)):
        for key, value in args.get(category, {}).items():
            if category == "preferred" and value is not None and other.get(key) is not None:
                raise ValidationError({key: "Existing required limit cannot become optional implicitly. Update required, or explicitly clear it first only if user relaxed it."})
            target[key] = value
            if value is not None and key in other:
                other[key] = None
    for filters in (required, preferred):
        validated(Filters, {k: v for k, v in filters.items() if k in Filters().fields})
        for low, high in (("min_budget", "budget"), ("min_area", "max_area"), ("min_floor", "max_floor")):
            if filters.get(low) is not None and filters.get(high) is not None and filters[low] > filters[high]:
                raise ValidationError("Lower bound exceeds upper bound")
    if before != (required, preferred):
        clear_page(updated)
    return updated


def clear_page(context):
    context["last_search"] = {"page": 0, "apartment_ids": []}
    context.pop("discussed_apartment_id", None)
    context.pop("nearest_offer", None)


def matching_apartments(context, *, ignore_budget=False):
    required = context["preferences"]
    if required.get("finishing"):
        return available_apartments().none()
    params = {k: v for k, v in required.items() if k in Filters().fields and k != "finishing"}
    ceiling = params.pop("budget", None)
    params["max_price"] = None if ignore_budget else ceiling
    params["min_price"] = params.pop("min_budget", None)
    return search_catalog(params)


def search(context, args, *, price_below=None, target_id=None):
    direct = {k: v for k, v in args.items() if k in Filters().fields}
    nested = args.get("required", {})
    if any(key in nested and nested[key] != value for key, value in direct.items()):
        raise ValidationError({"required": "Conflicting patch values"})
    args = {**args, "required": {**nested, **direct}}
    updated = preferences_patch(context, args)
    updated.pop("nearest_offer", None)
    state = catalog_state()
    if state["status"] != "ok":
        clear_page(updated)
        return updated, state
    required = updated["preferences"]
    if required.get("finishing"):
        clear_page(updated)
        return updated, {**state, "status": "unsupported_filter", "field": "finishing", "cards": []}
    queryset = matching_apartments(updated)
    if target_id is not None:
        queryset = queryset.filter(pk=target_id)
    last = updated["last_search"]
    ceiling = price_below if price_below is not None else last.get("price_below") if args["more"] else None
    if ceiling is not None:
        queryset = queryset.filter(price_rub__lt=Decimal(ceiling))
    score = Value(0, output_field=IntegerField())
    lookups = {"budget": "price_rub__lte", "min_budget": "price_rub__gte", "min_area": "area_m2__gte", "max_area": "area_m2__lte",
               "min_floor": "floor__number__gte", "max_floor": "floor__number__lte",
               "building_id": "floor__section__building_id"}
    for key, value in updated.get("preferred", {}).items():
        if value is None or key == "finishing":
            continue
        if key == "rooms":
            condition = ({"is_studio": True} if value == 0 else
                         {"rooms__gte" if value == 4 else "rooms": value, "is_studio": False})
        elif key in lookups:
            condition = {lookups[key]: value}
        else:
            continue
        score += Case(When(**condition, then=Value(1)), default=Value(0), output_field=IntegerField())
    queryset = queryset.annotate(preference_score=score).order_by("-preference_score", "price_rub", "id")
    page = last.get("page", 0) + 1 if args["more"] and last.get("apartment_ids") else 1
    rows = list(queryset[(page - 1) * 3:page * 3 + 1])
    cards = [card(row) for row in rows[:3]]
    if cards:
        updated.pop("discussed_apartment_id", None)
        updated["last_search"] = {"page": page, "apartment_ids": [c["id"] for c in cards]}
        if ceiling is not None:
            updated["last_search"]["price_below"] = ceiling
    elif page == 1 and price_below is None:
        clear_page(updated)
    return updated, {**state, "status": "ok" if cards else ("no_more" if page > 1 else "no_results"), "cards": cards,
                     "has_more": len(rows) > 3, "page": page,
                     "preferred": updated.get("preferred", {}), "preferred_ranked": True,
                     "unsupported_preferences": ["finishing"] if updated.get("preferred", {}).get("finishing") else []}


def material(kind, query=None):
    # Local allowlist only; no paths/URLs supplied by the model, no recursive ingestion.
    registry = json.loads((Path(settings.BASE_DIR) / "docs/sprint0/sources.json").read_text(encoding="utf-8"))
    now = timezone.now()
    result = []
    if str(registry["project_external_id"]) != str(settings.CATALOG_COMPLEX_EXTERNAL_ID):
        return {"status": "no_approved_material", "sources": []}
    for source in registry["sources"]:
        terms = source.get('query_terms', [])
        if query is not None and (not terms or not any(term.casefold() in query.casefold() for term in terms)):
            continue
        if query is None and terms:
            continue
        if (source.get("status") != "approved" or source.get("audience") != "public"
                or source.get("topic") != kind
                or str(source.get("project_external_id", registry["project_external_id"])) != str(settings.CATALOG_COMPLEX_EXTERNAL_ID)):
            continue
        # Content is explicitly approved inline. A locator alone is never evidence.
        if not current(source, now):
            continue
        content = source.get("content")
        if isinstance(content, str) and 0 < len(content) <= 2000:
            result.append({"id": source["id"], "source": source.get("locator"), "content": content,
                           "facts": source.get("facts", {}),
                           "title": source.get("title", source["id"]),
                           "project_external_id": str(registry["project_external_id"]),
                           "audience": "public", "valid_from": source["valid_from"],
                           "valid_until": source["valid_until"]})
    return {"status": "ok" if result else "no_approved_material", "sources": result,
            "message": "Используй только приведённые факты. Для любого отсутствующего факта: нет подтверждённых данных."}


def execute(name, arguments, context):
    schemas = {"search_apartments": SearchArgs, "get_apartment_details": DetailsArgs,
               "get_complex_info": InfoArgs, "get_purchase_terms": InfoArgs}
    if name not in schemas:
        raise ValidationError("Tool is not allowed")
    args = validated(schemas[name], arguments)
    if name == "search_apartments":
        return search(context, args)
    if name == "get_apartment_details":
        state = catalog_state()
        apartment = matching_apartments(context).filter(pk=args["apartment_id"]).first()
        return context, ({**state, "card": card(apartment)} if apartment else
                         {**state, "status": "unavailable" if state["status"] == "ok" else state["status"]})
    kind = "complex_info" if name == "get_complex_info" else "purchase_terms"
    if name == 'get_purchase_terms':
        from apps.knowledge.test_terms import enabled, search as test_search
        if enabled():
            return context, test_search('all', context.get('selected_apartment_ids', []))
    if args.get('query'):
        from apps.knowledge.retrieval import search_materials
        result = search_materials(kind, args['query'])
        if name == 'get_complex_info' and result['status'] == 'no_approved_material':
            curated = material(kind, args['query'])
            if curated['sources']:
                return context, curated
        if (name == 'get_purchase_terms' and result['status'] == 'no_approved_material'
                and settings.SETTINGS_MODULE == 'config.settings_live'):
            from apps.knowledge.test_terms import demo_promotions, full_payment_requested
            if full_payment_requested(args['query']) or re.search(
                    r'\b(?:акци[яиюей]|акций|скидк\w*|ипоте[кч]\w*)\b', args['query'], re.I):
                return context, demo_promotions(args['query'])
        return context, result
    return context, material(kind)

