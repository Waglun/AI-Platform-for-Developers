"""One native Ollama request, optional allowlisted tools; no retries/redirects/proxy."""
import json
import socket
from http.client import HTTPException
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener

from django.conf import settings

from .base import LLMError


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def reject_constant(value):
    raise ValueError("Non-finite JSON number")


class OllamaAdapter:
    def complete(self, messages, tools=None):
        endpoint = settings.LLM_ENDPOINT.rstrip("/")
        try:
            parsed = urlsplit(endpoint)
            parsed.port
        except ValueError:
            raise LLMError("configuration") from None
        if (parsed.scheme != "http" or not settings.LLM_ALLOW_LOOPBACK_HTTP
                or parsed.hostname not in {"127.0.0.1", "::1"} or parsed.path not in {"", "/"}
                or parsed.username or parsed.password or parsed.query or parsed.fragment):
            raise LLMError("configuration")
        request = Request(endpoint + "/api/chat", data=json.dumps({
            "model": settings.LLM_MODEL, "messages": messages,
            **({"tools": tools} if tools else {}),
            "stream": False, "think": False, "keep_alive": "5m",
            "options": {"num_ctx": settings.LLM_NUM_CTX,
                        "num_predict": settings.LLM_MAX_OUTPUT_TOKENS,
                        "temperature": settings.LLM_TEMPERATURE},
        }).encode("utf-8"), headers={
            "Content-Type": "application/json",
        }, method="POST")
        try:
            with build_opener(ProxyHandler({}), NoRedirect()).open(request, timeout=settings.LLM_TIMEOUT_SECONDS) as response:
                body = response.read(131073)
            if len(body) > 131072:
                raise LLMError("invalid_response")
            result = json.loads(body, parse_constant=reject_constant)
            self.metrics = {key: result.get(key) for key in (
                "prompt_eval_count", "eval_count", "load_duration", "total_duration")}
            message = result["message"]
            # Parsing only; Django validates and executes tools. Never accept partial output.
            if (result.get("done") is not True or result.get("done_reason") != "stop"
                    or message.get("role") != "assistant" or (message.get("tool_calls") and not tools)
                    or message.get("thinking")):
                raise LLMError("invalid_response")
            text = message.get("content")
            calls = message.get("tool_calls")
            if calls and tools:
                if not isinstance(calls, list) or len(calls) > 2:
                    raise LLMError("invalid_response")
                for call in calls:
                    function = call["function"]
                    if not isinstance(function["name"], str) or not isinstance(function["arguments"], dict):
                        raise LLMError("invalid_response")
                return {"role": "assistant", "content": "", "tool_calls": calls}
            if (not isinstance(text, str) or not text.strip() or len(text) > 16000
                    or "<think" in text.lower() or "</think" in text.lower()
                    or "<tool_call" in text.lower() or "</tool_call" in text.lower()):
                raise LLMError("invalid_response")
            return text.strip()
        except HTTPError as exc:
            code = "rate_limited" if exc.code == 429 else (
                "authentication" if exc.code in {401, 403} else "unavailable")
            exc.close()
            raise LLMError(code) from None
        except (TimeoutError, socket.timeout):
            raise LLMError("timeout") from None
        except (URLError, OSError, HTTPException):
            raise LLMError("unavailable") from None
        except (ValueError, KeyError, IndexError, TypeError, AttributeError):
            raise LLMError("invalid_response") from None
