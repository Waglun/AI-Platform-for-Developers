"""Run via stdin inside demo web; synthetic LLM-only requests, no application writes."""
import json
import os
import time
from datetime import datetime, timezone
from urllib.request import ProxyHandler, build_opener

import django

os.environ.setdefault("DJANGO_SETTINGS_MODULE", "config.settings_deploy")
django.setup()

from django.conf import settings  # noqa: E402
from apps.chat.llm.base import LLMClient  # noqa: E402


def main():
    assert settings.SETTINGS_MODULE == "config.settings_deploy"
    assert settings.LLM_ENDPOINT.rstrip("/") == "http://127.0.0.1:11434"
    report = {"observed_at": datetime.now(timezone.utc).isoformat(),
              "model": settings.LLM_MODEL, "synthetic": True,
              "full_scenario_acceptance": False, "requests": []}
    for label in ("first_after_restart", "warm"):
        client = LLMClient()
        start = time.perf_counter()
        answer = client.complete([
            {"role": "system", "content": "Отвечай кратко по-русски, одним предложением."},
            {"role": "user", "content": "Это техническая проверка. Сообщи, что готов к работе."},
        ])
        assert isinstance(answer, str) and answer.strip()
        report["requests"].append({"label": label,
            "elapsed_seconds": round(time.perf_counter() - start, 3),
            "response_nonempty": True, "metrics": client.metrics})
    opener = build_opener(ProxyHandler({}))
    with opener.open("http://127.0.0.1:11434/api/ps", timeout=5) as response:
        models = json.load(response)["models"]
    model = next(item for item in models if item["name"] == settings.LLM_MODEL)
    report["loaded_model"] = {key: model.get(key) for key in ("name", "size", "size_vram")}
    assert model.get("size_vram", 0) > 0, "Model is not loaded on GPU"
    report["gpu_memory_used"] = True
    print(json.dumps(report, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
