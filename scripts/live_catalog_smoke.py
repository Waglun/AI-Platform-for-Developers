"""HTTPS real-catalog smoke; no contacts, feed URL, visitor tokens or raw responses in output."""
import json
import ssl
import sys
import uuid
from datetime import datetime, timezone
from pathlib import Path

from deployment_smoke import Browser


def main():
    root = Path(__file__).resolve().parents[1]
    browser = Browser(ssl.create_default_context(cafile=str(root / "deploy/tls/fullchain.pem")))
    report = {"checked_at_utc": datetime.now(timezone.utc).isoformat()}
    for path in ["/developer-demo/", "/widget/?parent=https%3A%2F%2Flocalhost", "/health/ready/"]:
        status, page, _ = browser.request(path)
        assert status == 200
        report[path] = status
        if path == "/developer-demo/":
            assert "объекты и цены в чате синтетические" not in page
            assert "/static/chat/widget.js" in page
    status, body, _ = browser.request("/api/apartments/?rooms=1&max_price=10000000")
    assert status == 200
    apartments = json.loads(body)
    apartments = apartments.get("results", []) if isinstance(apartments, dict) else apartments
    assert apartments
    assert all(a["rooms"] == 1 and not a["is_studio"] and float(a["price_rub"]) <= 10000000
               and a["catalog_synced_at"] for a in apartments)
    report["filtered_api_count"] = len(apartments)
    browser.request("/demo/")
    status, body, _ = browser.request("/api/chat/start/", {}, as_json=True)
    assert status == 200
    conversation = json.loads(body)["conversation_id"]
    payload = {"request_id": str(uuid.uuid4()), "content": "Покажи однокомнатные квартиры до 10 миллионов рублей"}
    status, body, _ = browser.request(f"/api/chat/{conversation}/messages/", payload, as_json=True)
    assert status == 200
    result = json.loads(body)
    metadata = result["messages"][-1].get("metadata", {})
    cards = metadata.get("cards", [])
    assert cards, "Model did not return cards"
    assert all(c["rooms"] == 1 and not c["is_studio"] and float(c["price_rub"]) <= 10000000 for c in cards)
    report["model_card_ids"] = [c["id"] for c in cards]
    report["model_cards_verified"] = True
    report["contacts_submitted"] = False
    (root / "docs/live-catalog-smoke.json").write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print("Live HTTPS/API/model search verified; sanitized report saved.")


if __name__ == "__main__":
    try:
        main()
    except Exception as error:
        print(f"Live smoke failed ({type(error).__name__}); response/access details withheld.", file=sys.stderr)
        raise SystemExit(1) from None
