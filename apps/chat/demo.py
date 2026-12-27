from django.conf import settings
from django.http import Http404
from django.shortcuts import render
from django.views.decorators.clickjacking import xframe_options_exempt
from django.views.decorators.csrf import ensure_csrf_cookie
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_GET


@require_GET
@never_cache
def developer_demo(request):
    if not (getattr(settings, "CHAT_SYNTHETIC_DEMO", False)
            or getattr(settings, "DEVELOPER_DEMO_PAGE_ENABLED", False)):
        raise Http404
    from apps.chat.widget import profile

    origin = f"{request.scheme}://{request.get_host()}"
    response = render(request, "chat/developer_demo.html", {
        "widget_allowed": origin in profile()["origins"],
        "synthetic": getattr(settings, "CHAT_SYNTHETIC_DEMO", False),
    })
    response["Referrer-Policy"] = "same-origin"
    return response


def allow_frame(response):
    response.xframe_options_exempt = True
    response.headers["Content-Security-Policy"] = f"frame-ancestors {settings.CHAT_FRAME_ANCESTORS}; form-action 'self'; base-uri 'none'"
    return response


@require_GET
@never_cache
@ensure_csrf_cookie
@xframe_options_exempt
def demo_chat(request):
    response = render(request, "chat/demo.html", {"synthetic": getattr(settings, "CHAT_SYNTHETIC_DEMO", False)})
    response.headers["Content-Security-Policy"] = (
        "default-src 'self'; script-src 'self'; style-src 'self'; "
        "connect-src 'self'; img-src 'self' https://storage.yandexcloud.net; "
        "object-src 'none'; base-uri 'none'; form-action 'self'; "
        f"frame-ancestors {settings.CHAT_FRAME_ANCESTORS}"
    )
    response.headers["Referrer-Policy"] = "same-origin"
    return response
