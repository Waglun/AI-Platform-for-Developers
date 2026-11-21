"""Real Qwen regression for area-only requests, without modifying existing visitor history."""
import json
import ssl
import sys
import uuid
from datetime import datetime, timezone
from pathlib import Path

from deployment_smoke import Browser


def main():
    root = Path(__file__).resolve().parents[1]
    report = {"checked_at_utc": datetime.now(timezone.utc).isoformat(), "cases": []}
    queries = ["Нужна хата мастевая, от 100 квадратов. Деньги не проблема, отстегну сколько скажешь.",
               "нужна квартира от 100 квадратных метров", "нужна студия"]
    for query in queries:
        browser = Browser(ssl.create_default_context(cafile=str(root / "deploy/tls/fullchain.pem")))
        browser.request("/demo/")
        status, body, _ = browser.request("/api/chat/start/", {}, as_json=True)
        assert status == 200
        conversation = json.loads(body)["conversation_id"]
        status, body, _ = browser.request(f"/api/chat/{conversation}/messages/",
            {"request_id": str(uuid.uuid4()), "content": query}, as_json=True)
        assert status == 200
        message = json.loads(body)["messages"][-1]
        metadata = message.get("metadata", {})
        cards = metadata.get("cards", [])
        searches = [t for t in metadata.get("tools", []) if t["name"] == "search_apartments"]
        assert searches
        if query == "нужна студия":
            assert not cards and "студия" in message["content"]
        else:
            assert cards and all(float(c["area_m2"]) >= 100 for c in cards)
            assert all(t["arguments"].get("rooms") is None for t in searches
                       if t["result"]["status"] != "invalid_arguments")
        report["cases"].append({"query": query, "card_ids": [c["id"] for c in cards],
                                "search_arguments": [t["arguments"] for t in searches], "verified": True})
    (root / "docs/area-search-smoke.json").write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print("Area-only and explicit studio searches verified; sanitized report saved.")


if __name__ == "__main__":
    try:
        main()
    except Exception as error:
        print(f"Area smoke failed ({type(error).__name__}); response details withheld.", file=sys.stderr)
        raise SystemExit(1) from None
