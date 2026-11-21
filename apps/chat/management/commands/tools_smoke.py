"""Synthetic multi-turn tool evaluation in a dedicated disposable PostgreSQL database."""
import json
import time
import uuid
from pathlib import Path
from unittest.mock import patch
from urllib.request import build_opener, ProxyHandler

from django.conf import settings
from django.core.management.base import BaseCommand, CommandError
from django.db import connection
from django.test import override_settings
from django.test.runner import DiscoverRunner
from django.utils import timezone
from rest_framework.test import APIClient

from apps.catalog.importer import import_feed
from apps.catalog.test_sprint1 import feed, units
from apps.chat.llm.base import prompt_bound
from apps.chat.llm.ollama import OllamaAdapter


class Command(BaseCommand):
    help = "Real Qwen tools dialogs; synthetic catalogue, disposable isolated PostgreSQL only."
    requires_system_checks = []

    def add_arguments(self, parser):
        parser.add_argument("--allow-network", action="store_true")
        parser.add_argument("--output", default="docs/tools_smoke_2026-11-07.json")

    def handle(self, *args, **options):
        if not options["allow_network"] or settings.SETTINGS_MODULE != "config.settings_checks":
            raise CommandError("Нужны --allow-network и --settings=config.settings_checks.")
        runner = DiscoverRunner(verbosity=0, interactive=False, keepdb=False)
        previous = connection.settings_dict["TEST"]["NAME"]
        connection.settings_dict["TEST"]["NAME"] = "test_ai_sales_tools_smoke"
        config = runner.setup_databases()
        report = {"observed_at": timezone.now().isoformat(), "synthetic_catalog": True,
                  "model": "qwen3:8b", "num_ctx": 4096, "num_predict": 512,
                  "requests": [], "calls": [], "passed": False}
        original = OllamaAdapter.complete

        def measured(adapter, messages, tools=None):
            before = time.perf_counter()
            answer = original(adapter, messages, tools=tools)
            bound = prompt_bound(messages, tools)
            metrics = {"bound": bound, "elapsed": round(time.perf_counter() - before, 3), **adapter.metrics}
            report["calls"].append(metrics)
            assert metrics["prompt_eval_count"] <= bound
            assert metrics["prompt_eval_count"] + 512 <= 4096
            return answer

        try:
            opener = build_opener(ProxyHandler({}))
            with opener.open("http://127.0.0.1:11434/api/version", timeout=10) as response:
                report["ollama_version"] = json.loads(response.read(10000))["version"]
            with opener.open("http://127.0.0.1:11434/api/tags", timeout=10) as response:
                models = json.loads(response.read(2000000))["models"]
            model = next(m for m in models if m["name"] == "qwen3:8b")
            report.update(digest=model["digest"], details=model["details"], temperature=0.2)
            with override_settings(LLM_ENABLED=True, LLM_ALLOW_LOOPBACK_HTTP=True,
                                   LLM_ENDPOINT="http://127.0.0.1:11434", LLM_MODEL="qwen3:8b",
                                   LLM_TIMEOUT_SECONDS=60, LLM_NUM_CTX=4096, LLM_MAX_OUTPUT_TOKENS=512,
                                   LLM_TEMPERATURE=0.2,
                                   CATALOG_COMPLEX_EXTERNAL_ID="1368", ALLOWED_HOSTS=["testserver"]), patch.object(
                                       OllamaAdapter, "complete", measured):
                with connection.cursor() as cursor:
                    cursor.execute("SELECT current_database()")
                    report["database"] = cursor.fetchone()[0]
                assert report["database"] == "test_ai_sales_tools_smoke"
                data = feed()
                template = units(data)[0].copy()
                units(data).clear()
                for i in range(9):
                    units(data).append({**template, "id": i + 1, "number": str(i + 1),
                                        "price": 6000000 + i * 100000, "rooms": 2})
                for i, rooms, studio in ((10, 1, True), (11, 1, False), (12, 4, False)):
                    units(data).append({**template, "id": i, "number": str(i), "rooms": rooms,
                                        "is_studio": studio, "price": 6500000})
                import_feed(data, observed_at=timezone.now())
                client = APIClient()
                pk = client.post("/api/chat/start/", {}, format="json").data["conversation_id"]
                url = f"/api/chat/{pk}/messages/"
                for text in ["Ищу двухкомнатную квартиру до 7 миллионов рублей. Покажи варианты.",
                             "Покажи ещё", "Теперь бюджет строго до 6,2 миллиона рублей. Покажи варианты.",
                             "Какие условия ипотеки?", "Покажи квартиры с прежними параметрами.",
                             "Теперь строго до 1 миллиона рублей, покажи варианты."]:
                    payload = {"request_id": str(uuid.uuid4()), "content": text}
                    result = client.post(url, payload, format="json")
                    row = result.data["messages"][-1]
                    report["requests"].append({"text": text, "processing": result.data["processing"],
                                                "reply": row["content"], "metadata": row["metadata"],
                                                "context": result.data["context"]})
                    assert client.post(url, payload, format="json").data == result.data
                    assert result.data["processing"]["status"] == "llm_reply", row["metadata"].get("code")
                requests = report["requests"]
                assert requests[0]["context"]["preferences"]["rooms"] == 2
                assert requests[1]["context"]["last_search"]["page"] == 2
                assert requests[2]["context"]["preferences"]["budget"] == 6200000
                assert requests[3]["context"]["preferences"] == requests[2]["context"]["preferences"]
                assert requests[4]["context"]["preferences"]["budget"] == 6200000
                assert requests[-1]["metadata"]["tools"][-1]["result"]["status"] == "no_results"
                report["room_cases"] = []
                for text, rooms in [("Покажи студии", 0), ("Покажи однокомнатные квартиры", 1),
                                    ("Покажи квартиры с четырьмя комнатами и больше", 4)]:
                    # Independent real conversations: no previous hard room filter to clear.
                    probe = APIClient()
                    probe_pk = probe.post("/api/chat/start/", {}, format="json").data["conversation_id"]
                    result = probe.post(f"/api/chat/{probe_pk}/messages/",
                                        {"request_id": str(uuid.uuid4()), "content": text}, format="json")
                    row = result.data["messages"][-1]
                    report["room_cases"].append({"text": text, "metadata": row["metadata"], "reply": row["content"],
                                                  "context": result.data["context"]})
                    assert result.data["processing"]["status"] == "llm_reply"
                    assert result.data["context"]["preferences"]["rooms"] == rooms
                    cards = row["metadata"]["cards"]
                    assert cards
                    assert all(c["is_studio"] if rooms == 0 else
                               (not c["is_studio"] and c["rooms"] >= rooms) for c in cards)
                probe = APIClient()
                probe_pk = probe.post("/api/chat/start/", {}, format="json").data["conversation_id"]
                text = "Двухкомнатную до 7 млн. Площадь желательно от 70 м²."
                result = probe.post(f"/api/chat/{probe_pk}/messages/",
                                    {"request_id": str(uuid.uuid4()), "content": text}, format="json")
                row = result.data["messages"][-1]
                report["optional_case"] = {"text": text, "reply": row["content"], "metadata": row["metadata"],
                                            "context": result.data["context"]}
                report["passed"] = False
                assert result.data["processing"]["status"] == "llm_reply"
                assert result.data["context"].get("preferred", {}).get("min_area") == 70
                assert result.data["context"]["preferences"].get("min_area") is None
                assert row["metadata"]["cards"]
                report["passed"] = True
        finally:
            Path(options["output"]).write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
            runner.teardown_databases(config)
            connection.settings_dict["TEST"]["NAME"] = previous
        self.stdout.write("Tools smoke: OK (6-turn dialog and studio/1/4+, replay, budgets, topic and pages).")
