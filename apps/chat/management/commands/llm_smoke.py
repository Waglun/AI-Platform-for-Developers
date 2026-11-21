"""Explicit real-model integration probe, isolated PostgreSQL only."""
import json
import time
import uuid
from pathlib import Path
from unittest.mock import patch
from urllib.request import Request, ProxyHandler, build_opener

from django.conf import settings
from django.db import connection
from django.core.management.base import BaseCommand, CommandError
from django.test import override_settings
from django.test.runner import DiscoverRunner
from django.utils import timezone
from rest_framework.test import APIClient

from apps.chat.llm.base import prompt_bound
from apps.chat.llm.ollama import OllamaAdapter
from apps.chat.models import Conversation, Message


class Command(BaseCommand):
    help = "Cold/warm Ollama requests through Django chat on isolated test PostgreSQL."
    requires_system_checks = []

    def add_arguments(self, parser):
        parser.add_argument("--allow-network", action="store_true")
        parser.add_argument("--output", help="Save UTF-8 JSON report")

    def handle(self, *args, **options):
        if not options["allow_network"]:
            raise CommandError("Для локального сетевого испытания нужен --allow-network.")
        if settings.SETTINGS_MODULE != "config.settings_checks":
            raise CommandError("Разрешены только --settings=config.settings_checks и тестовая БД.")
        # Fixed loopback for the probe; private .env endpoint is never used.
        opener = build_opener(ProxyHandler({}))

        def api(path, body=None):
            data = None if body is None else json.dumps(body).encode()
            with opener.open(Request("http://127.0.0.1:11434/api/" + path, data=data,
                                     headers={"Content-Type": "application/json"}), timeout=60) as response:
                return json.loads(response.read(2000000))

        model = "qwen3:8b"
        tags = api("tags")
        tag = next(m for m in tags["models"] if m["name"] == model)
        report = {"observed_at": timezone.now().isoformat(), "version": api("version")["version"], "model": model,
                  "digest": tag["digest"], "details": tag["details"], "runs": []}
        api("generate", {"model": model, "keep_alive": 0})
        if any(m["name"] == model for m in api("ps")["models"]):
            raise CommandError("Модель не выгружена: холодный запуск не подтверждён.")
        runner = DiscoverRunner(verbosity=0, interactive=False, keepdb=True)
        old_test_name = connection.settings_dict["TEST"]["NAME"]
        connection.settings_dict["TEST"]["NAME"] = "test_ai_sales_ollama_smoke"
        old_config = runner.setup_databases()
        with connection.cursor() as cursor:
            cursor.execute("SELECT current_database()")
            report["database"] = cursor.fetchone()[0]
        if report["database"] != "test_ai_sales_ollama_smoke":
            raise CommandError("Unexpected smoke database")
        original = OllamaAdapter.complete
        pk = None
        client = None

        def measured(adapter, messages, tools=None):
            answer = original(adapter, messages, tools=tools)
            report["runs"].append({"bound": prompt_bound(messages, tools), **adapter.metrics})
            return answer

        try:
            with override_settings(LLM_ENABLED=True, LLM_ALLOW_LOOPBACK_HTTP=True,
                                   LLM_ENDPOINT="http://127.0.0.1:11434", LLM_MODEL=model,
                                   LLM_TIMEOUT_SECONDS=60, LLM_NUM_CTX=4096,
                                   LLM_MAX_OUTPUT_TOKENS=512, LLM_TEMPERATURE=0.2,
                                   ALLOWED_HOSTS=["testserver"]), patch.object(OllamaAdapter, "complete", measured):
                client = APIClient()
                start = client.post("/api/chat/start/", {}, format="json")
                pk = start.data["conversation_id"]
                url = f"/api/chat/{pk}/messages/"
                for label in ["cold", "warm", "russian_budget"]:
                    text = "Здравствуйте. Ищу двухкомнатную квартиру. Поможете уточнить пожелания?"
                    if label == "russian_budget":
                        text = "Ищу квартиру, бюджет важен. " * 150
                    payload = {"request_id": str(uuid.uuid4()), "content": text}
                    before = time.perf_counter()
                    result = client.post(url, payload, format="json")
                    elapsed = time.perf_counter() - before
                    if result.status_code != 200 or result.data["processing"]["status"] != "llm_reply":
                        code = result.data.get("messages", [{}])[-1].get("metadata", {}).get("code", "http_error")
                        raise CommandError(f"Chat smoke failed: {result.status_code}, {code}, {result.data.get('processing')}")
                    metrics = report["runs"][-1]
                    metrics.update(label=label, elapsed_seconds=round(elapsed, 3))
                    assert metrics["prompt_eval_count"] <= metrics["bound"]
                    assert metrics["prompt_eval_count"] + 512 <= 4096
                    reply = result.data["messages"][-1]["content"]
                    assert "<think" not in reply.lower()
                    metrics["reply"] = reply  # synthetic text only
                    assert client.post(url, payload, format="json").data == result.data
                report["parameters"] = {"num_ctx": 4096, "num_predict": 512, "think": False,
                                        "temperature": 0.2, "timeout": 60, "pending_seconds": 150}
                report["ps"] = api("ps")
        finally:
            # Remove only this probe's synthetic session/conversation, even on failure.
            if pk is not None:
                conversation = Conversation.objects.get(pk=pk)
                from apps.chat.models import ChatRequest
                ChatRequest.objects.filter(conversation=conversation).delete()
                Message.objects.filter(conversation=conversation).delete()
                conversation.delete()
                client.session.delete()
            runner.teardown_databases(old_config)
            connection.settings_dict["TEST"]["NAME"] = old_test_name
        encoded = json.dumps(report, ensure_ascii=False, indent=2) + "\n"
        if options["output"]:
            Path(options["output"]).write_text(encoded, encoding="utf-8")
            self.stdout.write("Ollama chat smoke: OK (3 real calls, replay checked).")
        else:
            self.stdout.write(encoded)
