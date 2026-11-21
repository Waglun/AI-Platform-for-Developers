"""Run the main-chat regression suite over local HTTPS using new visitor sessions."""

import argparse
import json
import ssl
import uuid
from datetime import datetime, timezone
from pathlib import Path

from deployment_smoke import Browser

ROOT = Path(__file__).resolve().parents[1]
BUDGET = 12_000_000
MORTGAGES = {"TEST-MORTGAGE-BASE", "TEST-PROMO-03"}
HANDOFF = {
    "S0-22": ("Закрытые комиссии доступны только", "consultation"),
    "S0-24": ("Запрос на показ можно передать менеджеру.", "showing"),
    "S0-28": ("Через чат можно отправить запрос менеджеру о бронировании.", "consultation"),
}


def check_step(kind, row, first_ids, previous):
    errors = []
    if row["type"] != "llm_reply":
        errors.append("processing_error")
    tools = row["tools"]
    reply = row["reply"].lower()
    if kind in {"first_page", "next_page"} or first_ids:
        if row["filters"].get("budget") != BUDGET:
            errors.append("budget_changed")
        if any(value is not None for key, value in row["filters"].items() if key != "budget"):
            errors.append("unexpected_required_filter")
        if any(value is not None for value in row["preferred"].values()):
            errors.append("unexpected_preference")
    if kind in {"first_page", "next_page"}:
        page = 1 if kind == "first_page" else 2
        searches = [tool for tool in tools if tool["name"] == "search_apartments" and tool["status"] == "ok"]
        if len(searches) != 1 or searches[0]["page"] != page or row["page"] != page:
            errors.append("search_page")
        if searches and not searches[0]["catalog_synced_at"]:
            errors.append("missing_catalog_timestamp")
        ids = {card["id"] for card in row["cards"]}
        if len(row["cards"]) != 3 or len(ids) != 3 or ids & first_ids:
            errors.append("unexpected_cards")
        if any(not 0 < float(card["price_rub"]) <= BUDGET for card in row["cards"]):
            errors.append("card_over_budget_or_missing_price")
        if kind == "first_page":
            first_ids.update(ids)
    elif kind == "cheaper":
        if (len(tools) != 1 or tools[0]["name"] != "search_apartments"
                or tools[0]["status"] not in {"ok", "no_results"}):
            errors.append("missing_cheaper_search")
        else:
            ceiling = min(float(card["price_rub"]) for card in previous["cards"])
            if (float(tools[0]["arguments"]["price_below"]) != ceiling
                    or any(float(card["price_rub"]) >= ceiling for card in row["cards"])):
                errors.append("card_not_cheaper")
    elif kind == "clarify_program":
        if reply.count("?") != 1 or "10%" not in reply or "15%" not in reply or tools:
            errors.append("missing_program_clarification")
    elif kind in HANDOFF:
        prefix, _ = HANDOFF[kind]
        if not row["reply"].startswith(prefix) or "форму обращения" not in reply:
            errors.append("missing_direct_handoff")
        if tools or row["cards"] or row["source_count"] or row["llm_calls"] != 0:
            errors.append("unexpected_handoff_data")
        if not row["contact_form_ok"] or row["lead_created"] or row["consent"]:
            errors.append("unexpected_handoff_state")
        if kind == "S0-24" and "Дату и время показа согласует менеджер." not in row["reply"]:
            errors.append("showing_schedule")
    else:
        offers = {offer for tool in tools for offer in tool["offers"]}
        expected, phrases = {
            "full_payment": ({"TEST-PROMO-01"}, ("3%", "10 календарных дней", "своими средствами")),
            "mortgage": (MORTGAGES, ("10%", "15%", "какой первый взнос")),
            "down_payment": (MORTGAGES, ("вы указали взнос 25%", "нужен взнос от 30%",
                                          "вариант под 15% можно рассмотреть", "на какую сумму кредита")),
            "loan_amount": (MORTGAGES, ("сумма кредита должна быть от 1 до 6 млн ₽", "на какой срок")),
            "recommendation": (MORTGAGES, ("вариант под 15% подходит по указанным параметрам",)),
            "base_mortgage": ({"TEST-MORTGAGE-BASE"}, ("15%", "от 5 до 25 лет")),
        }[kind]
        if offers != expected or not any(tool["name"] == "get_purchase_terms" for tool in tools):
            errors.append("unexpected_purchase_terms")
        if not all(phrase in reply for phrase in (*phrases, "вымышленные условия")):
            errors.append("missing_purchase_terms_in_reply")
        if kind in {"mortgage", "down_payment", "loan_amount", "recommendation"} and reply.count("?") != (kind != "recommendation"):
            errors.append("unexpected_mortgage_question_count")
        if row["cards"]:
            errors.append("unexpected_cards")
    return errors


def post(browser, path, data):
    status, body, _ = browser.request(path, data, True)
    if status != 200:
        raise RuntimeError(f"chat_http_{status}")
    return json.loads(body)


def run_case(tls, case, rows):
    browser = Browser(tls)
    if browser.request("/demo/")[0] != 200:
        raise RuntimeError("demo_unavailable")
    start = post(browser, "/api/chat/start/", {})
    path = f"/api/chat/{start['conversation_id']}/messages/"
    first_ids = set()
    for step in case["steps"]:
        result = post(browser, path, {"request_id": str(uuid.uuid4()), "content": step["text"]})
        message = result["messages"][-1]
        meta = message["metadata"]
        context = result["context"]
        row = {
            "input": step["text"],
            "reply": message["content"],
            "type": meta["type"],
            "error_code": meta.get("code"),
            "filters": context["preferences"],
            "preferred": context.get("preferred", {}),
            "page": context["last_search"]["page"],
            "cards": [{key: card[key] for key in ("id", "price_rub", "rooms", "is_studio")}
                      for card in meta.get("cards", [])],
            "tools": [],
        }
        for tool in meta.get("tools", []):
            outcome = tool["result"]
            row["tools"].append({
                "name": tool["name"],
                "arguments": tool["arguments"],
                "status": outcome["status"],
                "page": outcome.get("page"),
                "catalog_synced_at": outcome.get("catalog_synced_at"),
                "offers": [source["offer_id"] for source in outcome.get("sources", []) if "offer_id" in source],
            })
        if step["check"] in HANDOFF:
            url = result.get("contact_form", {}).get("url")
            expected_url = f"/api/chat/{start['conversation_id']}/contact/"
            row["contact_form_ok"] = False
            if url == expected_url and meta.get("contact_form", {}).get("requested"):
                status, form, _ = browser.request(url)
                _, inquiry_type = HANDOFF[step["check"]]
                row["contact_form_ok"] = (
                    status == 200 and 'name="phone"' in form and 'value="preview"' in form
                    and f'<option value="{inquiry_type}" selected>' in form
                )
            row["source_count"] = len(meta.get("sources", []))
            row["llm_calls"] = meta.get("llm_calls")
            row["lead_created"] = bool(result.get("lead_id"))
            row["consent"] = context["contact"]["consent"]
        row["errors"] = check_step(step["check"], row, first_ids, rows[-1] if rows else None)
        rows.append(row)
        status = row["errors"] or "OK"
        print(f"{case['id']} / {step['check']}: {status}", flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--handoff-only", action="store_true")
    args = parser.parse_args()
    suite = json.loads((ROOT / "docs/evaluation/main-chat.v1.json").read_text(encoding="utf-8"))
    control = json.loads((ROOT / "docs/sprint0/control_cases.json").read_text(encoding="utf-8"))
    handoff = [
        {"id": case["id"], "steps": [{"text": case["input"], "check": case["id"]}]}
        for case in control["cases"] if case["id"] in HANDOFF
    ]
    suite = handoff if args.handoff_only else suite + handoff
    tls = ssl.create_default_context(cafile=str(ROOT / "deploy/tls/fullchain.pem"))
    report = {"observed_at": datetime.now(timezone.utc).isoformat(), "cases": [], "status": "failed"}
    try:
        if Browser(tls).request("/health/ready/")[0] != 200:
            raise RuntimeError("web_not_ready")
        for case in suite:
            entry = {"id": case["id"], "steps": []}
            report["cases"].append(entry)
            run_case(tls, case, entry["steps"])
        if not any(row["errors"] for entry in report["cases"] for row in entry["steps"]):
            report["status"] = "passed"
    finally:
        args.output.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return report["status"] != "passed"


if __name__ == "__main__":
    raise SystemExit(main())
