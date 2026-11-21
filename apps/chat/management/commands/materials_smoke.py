"""Real-model material answers, isolated database; no synthetic commercial facts."""
import json
import uuid
from pathlib import Path

from django.conf import settings
from django.core.management.base import BaseCommand, CommandError
from django.db import connection
from django.test import override_settings
from django.test.runner import DiscoverRunner
from django.utils import timezone
from rest_framework.test import APIClient


class Command(BaseCommand):
    help = "Real Qwen material answers; review saved answers separately from service tests."
    requires_system_checks = []

    def add_arguments(self, parser):
        parser.add_argument("--allow-network", action="store_true")
        parser.add_argument("--output", default="docs/materials_smoke_2026-11-07.json")

    def handle(self, *args, **options):
        if not options["allow_network"] or settings.SETTINGS_MODULE != "config.settings_checks":
            raise CommandError("Нужны --allow-network и --settings=config.settings_checks")
        runner = DiscoverRunner(verbosity=0, interactive=False, keepdb=False)
        previous = connection.settings_dict["TEST"]["NAME"]
        connection.settings_dict["TEST"]["NAME"] = "test_ai_sales_materials_smoke"
        config = runner.setup_databases()
        report = {"observed_at": timezone.now().isoformat(), "model": "qwen3:8b",
                  "real_model": True, "requests": []}
        try:
            with override_settings(LLM_ENABLED=True, LLM_ALLOW_LOOPBACK_HTTP=True,
                                   LLM_ENDPOINT="http://127.0.0.1:11434", LLM_MODEL="qwen3:8b",
                                   CATALOG_COMPLEX_EXTERNAL_ID="1368", ALLOWED_HOSTS=["testserver"]):
                for question in ("О каком ЖК ты консультируешь?", "Можно ли через тебя подтвердить бронь квартиры?",
                                 "Какая ставка ипотеки и первый взнос?", "Когда сдача ЖК и есть ли школа рядом?"):
                    client = APIClient()
                    pk = client.post("/api/chat/start/", {}, format="json").data["conversation_id"]
                    payload = {"request_id": str(uuid.uuid4()), "content": question}
                    url = f"/api/chat/{pk}/messages/"
                    response = client.post(url, payload, format="json")
                    message = response.data["messages"][-1]
                    report["requests"].append({"question": question, "answer": message["content"],
                                               "metadata": message["metadata"]})
                    assert message["metadata"]["type"] == "llm_reply"
                    # Absence of a tool/source is a recorded quality failure, not a reason to hide later answers.
                    report["requests"][-1]["source_check_passed"] = bool(message["metadata"].get("source_ids"))
                    assert client.post(url, payload, format="json").data == response.data
        finally:
            runner.teardown_databases(config)
            connection.settings_dict["TEST"]["NAME"] = previous
            Path(options["output"]).write_text(json.dumps(report, ensure_ascii=False, indent=2)+"\n", encoding="utf-8")
        self.stdout.write("Ответы реальной модели сохранены для содержательной оценки.")
