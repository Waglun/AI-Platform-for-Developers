"""Bounded local embeddings; no credentials, redirects, proxies or model-supplied URL."""
import json
import math
from urllib.parse import urlsplit
from urllib.request import Request, ProxyHandler, build_opener

from django.conf import settings
from django.db import connection

from apps.chat.llm.ollama import NoRedirect


class KnowledgeError(Exception):
    pass


def embed(text):
    if connection.in_atomic_block:
        raise KnowledgeError('Embedding network call inside transaction')
    endpoint = settings.LLM_ENDPOINT.rstrip('/')
    acquired = False
    try:
        url = urlsplit(endpoint)
        url.port
        if (not settings.KNOWLEDGE_EMBEDDINGS_ENABLED or not settings.LLM_ALLOW_LOOPBACK_HTTP
                or url.scheme != 'http' or url.hostname not in {'127.0.0.1', '::1'}
                or url.path not in {'', '/'} or url.username or url.password or url.query or url.fragment):
            raise ValueError()
        request = Request(endpoint + '/api/embed', data=json.dumps({
            'model': settings.KNOWLEDGE_EMBEDDING_MODEL, 'input': text,
            'truncate': False, 'keep_alive': '5m',
        }).encode(), headers={'Content-Type': 'application/json'}, method='POST')
        with connection.cursor() as cursor:
            cursor.execute('SELECT pg_try_advisory_lock(320026, 1)')
            acquired = cursor.fetchone()[0]
        if not acquired:
            raise KnowledgeError('Network slot busy')
        with build_opener(ProxyHandler({}), NoRedirect()).open(request, timeout=15) as response:
            body = response.read(65537)
        if len(body) > 65536:
            raise ValueError()
        vector = json.loads(body)['embeddings'][0]
        if (len(vector) != 768 or any(type(v) not in (float, int) or not math.isfinite(v) for v in vector)
                or sum(v * v for v in vector) <= 0):
            raise ValueError()
        return vector
    except Exception:
        # Never leak endpoint, source contents or upstream response in logs/UI.
        raise KnowledgeError('Embeddings unavailable or invalid') from None
    finally:
        if acquired:
            with connection.cursor() as cursor:
                cursor.execute('SELECT pg_advisory_unlock(320026, 1)')
