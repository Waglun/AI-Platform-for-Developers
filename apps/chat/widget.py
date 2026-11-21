"""Cookie-independent visitor capabilities, limited to anonymous chat routes."""
import re
import uuid
from urllib.parse import urlsplit

from django.conf import settings
from django.core import signing
from django.http import HttpResponse, JsonResponse
from django.shortcuts import render
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_GET

SALT = 'chat-widget-visitor-v1'
CHAT_PATH = re.compile(r'^/api/chat/(?:start/|[0-9a-f-]{36}/(?:messages|contact)/)$')


def profile():
    value = dict(settings.CHAT_WIDGET)
    if str(value['catalog']) != str(settings.CATALOG_COMPLEX_EXTERNAL_ID):
        raise ValueError('Widget catalog must match the server catalog scope')
    for origin in value['origins']:
        parsed = urlsplit(origin)
        if (not re.fullmatch(r'https?://(?:[A-Za-z0-9.-]+|\[[0-9a-fA-F:]+\])(?::[0-9]{1,5})?', origin)
                or parsed.path or parsed.query or parsed.fragment or parsed.username):
            raise ValueError('Widget origins must be exact HTTP(S) origins')
        if parsed.port is not None and not 1 <= parsed.port <= 65535:
            raise ValueError('Invalid widget origin port')
    if not re.fullmatch(r'#[0-9a-fA-F]{6}', value['color']):
        raise ValueError('Widget color must be #RRGGBB')
    if not value['logo'].startswith('/static/') or value['logo'].startswith('//'):
        raise ValueError('Widget logo must be a local static asset')
    return value


class WidgetVisitorMiddleware:
    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        token = request.headers.get('X-Chat-Visitor')
        if token:
            # No cookie authentication or CSRF exemption outside these routes.
            if not CHAT_PATH.fullmatch(request.path):
                return JsonResponse({'detail': 'Invalid widget route'}, status=403)
            try:
                payload = signing.loads(token, salt=SALT, max_age=settings.CHAT_WIDGET_TOKEN_AGE)
                visitor = uuid.UUID(payload['visitor'])
                valid = payload['catalog'] == str(settings.CATALOG_COMPLEX_EXTERNAL_ID)
            except (signing.BadSignature, ValueError, KeyError, TypeError):
                valid = False
            origin = request.headers.get('Origin')
            expected = f'{request.scheme}://{request.get_host()}'
            origin_ok = origin == expected or (request.method in {'GET', 'HEAD'} and origin is None)
            if not valid or not origin_ok:
                return JsonResponse({'detail': 'Invalid widget credential or origin'}, status=403)
            request.widget_visitor_id = visitor
            # Non-ambient signed header + exact same-origin check replaces cookie
            # CSRF only for this credential. Ordinary session requests still use CSRF.
            request._dont_enforce_csrf_checks = True
        return self.get_response(request)


@require_GET
@never_cache
def widget_page(request):
    config = profile()
    parent = request.GET.get('parent', '')
    if parent not in config['origins']:
        return HttpResponse('Embedding origin is not allowed', status=403)
    token = signing.dumps({'visitor': str(uuid.uuid4()), 'catalog': str(config['catalog'])}, salt=SALT)
    response = render(request, 'chat/demo.html', {
        'synthetic': getattr(settings, 'CHAT_SYNTHETIC_DEMO', False),
        'widget': {**config, 'parent': parent, 'token': token},
    })
    response.xframe_options_exempt = True
    response['Content-Security-Policy'] = (
        "default-src 'self'; script-src 'self'; style-src 'self'; img-src 'self'; "
        "connect-src 'self'; object-src 'none'; base-uri 'none'; form-action 'self'; "
        'frame-ancestors ' + ' '.join(config['origins'])
    )
    response['Referrer-Policy'] = 'no-referrer'
    return response
