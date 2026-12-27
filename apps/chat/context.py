"""Lossless, idempotent upgrade of persisted chat context."""
from copy import deepcopy


def normalize_context(value):
    old = deepcopy(value) if isinstance(value, dict) else {}
    context = deepcopy(old)
    if old.get("version") != 1 and old:
        context["legacy"] = deepcopy(old)
    answers = old.get("answers", {})
    if not isinstance(answers, dict):
        answers = {}
    context.update(version=1, mode="free")
    context.setdefault("intent", old.get("flow"))
    for key, defaults in {
        "preferences": dict(rooms=None, budget=None, min_budget=None, min_area=None, max_area=None),
        "contact": dict(name=None, phone=None, consent=False),
        "last_search": dict(page=1, apartment_ids=[]),
    }.items():
        current = context.get(key)
        current = deepcopy(current) if isinstance(current, dict) else {}
        for field, default in defaults.items():
            current.setdefault(field, answers.get(field, old.get(field, default)))
        context[key] = current
    # Keep unrecognised answers as well: migration must not discard wishes.
    for key, value in answers.items():
        if key not in {"name", "phone", "email", "consent", "page", "selected_apartment_ids"}:
            context["preferences"].setdefault(key, value)
    if "email" in answers:
        context["contact"].setdefault("email", answers["email"])
    if "page" in answers and "last_search" not in old:
        context["last_search"]["page"] = answers["page"]
    context.setdefault("selected_apartment_ids", answers.get("selected_apartment_ids", []))
    for key in ("answers", "flow", "step", "action"):
        context.pop(key, None)
    return context
