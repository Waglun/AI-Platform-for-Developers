"""Explicit visitor handoff; never callable by the language model."""
import uuid
from types import SimpleNamespace
from copy import deepcopy

from django import forms
from django.http import HttpResponse
from rest_framework.throttling import ScopedRateThrottle
from django.db import DatabaseError, transaction
from django.shortcuts import get_object_or_404, render
from django.utils import timezone
from django.views.decorators.http import require_http_methods
from django.views.decorators.cache import never_cache
from apps.chat.demo import allow_frame
from apps.chat.analytics import emit
from rest_framework.exceptions import ValidationError

from apps.catalog.search import available_apartments
from apps.chat.models import Conversation
from apps.leads.services.demo import DemoCRMClient, normalize_phone

CONSENT_VERSION = "demo-2026-11-07-v1"
CONSENT_TEXT = ("Тестовое согласие: разрешаю обработать указанные тестовые имя, телефон, "
                "выбор квартир и историю диалога для обращения в демонстрационную CRM. "
                "Не используйте реальные персональные данные.")


class ContactForm(forms.Form):
    name = forms.CharField(label="Имя", max_length=150)
    phone = forms.CharField(label="Телефон", max_length=30)
    inquiry_type = forms.ChoiceField(label="Тип обращения", choices=[
        ("consultation", "Консультация"), ("showing", "Запрос показа")])

    apartment_ids = forms.ModelMultipleChoiceField(
        label="Выбранные квартиры (необязательно)", queryset=available_apartments().none(), required=False)

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["apartment_ids"].queryset = available_apartments()

    def clean_phone(self):
        try:
            return normalize_phone(self.cleaned_data["phone"])
        except ValueError as exc:
            raise forms.ValidationError(str(exc)) from exc


@never_cache
@require_http_methods(["GET", "POST"])
@transaction.atomic
def contact_page(request, conversation_id):
    throttle = ScopedRateThrottle()
    if not throttle.allow_request(request, SimpleNamespace(throttle_scope='chat_contact')):
        return HttpResponse('Слишком частые обращения. Подождите минуту.', status=429,
                            headers={'Retry-After': str(int(throttle.wait()) + 1)})
    from apps.chat.views import get_visitor_id, upgrade, recover_pending
    conversation = get_object_or_404(Conversation.objects.select_for_update(),
                                    pk=conversation_id, visitor_id=get_visitor_id(request))
    upgrade(conversation)
    recover_pending(conversation)
    context = conversation.context
    form = ContactForm(request.POST if request.method == "POST" and request.POST.get("action") == "preview" else None,
                       initial={"apartment_ids": context.get("selected_apartment_ids", []),
                                "inquiry_type": context.get("handoff_inquiry_type", "consultation")})
    error = None
    draft = context.get("handoff_draft")
    if request.method == "POST" and request.POST.get("action") == "new":
        if not conversation.lead_id or request.POST.get("previous_lead") != str(conversation.lead_id):
            error = "Обращение изменилось. Обновите страницу перед созданием нового."
        elif conversation.status != Conversation.Status.ACTIVE:
            error = "Диалог закрыт."
        elif conversation.chatrequest_set.filter(result={}).exists():
            error = "Дождитесь завершения обработки сообщения."
        elif not context.get("handoff_new"):
            # Retain the latest lead, preferences and all history. A repeated start
            # for the same lead must not erase an already prepared new draft.
            context["handoff_new"] = {"previous_lead_id": conversation.lead_id}
            context.pop("handoff_draft", None)
            draft = None
            conversation.save(update_fields=["context", "updated_at"])
    elif request.method == "POST" and (not conversation.lead_id or context.get("handoff_new")):
        if conversation.status != Conversation.Status.ACTIVE:
            error = "Диалог закрыт."
        elif conversation.chatrequest_set.filter(result={}).exists():
            error = "Дождитесь завершения обработки сообщения."
        elif request.POST.get("action") == "preview" and form.is_valid():
            if not draft:
                emit("handoff_started", conversation)
            ids = sorted(form.cleaned_data.pop("apartment_ids").values_list("pk", flat=True))
            context["selected_apartment_ids"] = ids
            draft = {"token": str(uuid.uuid4()), "contact": form.cleaned_data,
                     "apartment_ids": sorted(set(context.get("selected_apartment_ids", []))),
                     "preferences": deepcopy(context.get("preferences", {})),
                     "preferred": deepcopy(context.get("preferred", {})),
                     "consent_version": CONSENT_VERSION}
            context["handoff_draft"] = draft
            conversation.save(update_fields=["context"])
        elif request.POST.get("action") == "cancel":
            context.pop("handoff_draft", None)
            context.pop("handoff_new", None)
            draft = None
            conversation.save(update_fields=["context"])
        elif request.POST.get("action") == "submit":
            if not draft or request.POST.get("token") != draft["token"]:
                error = "Состав обращения изменился. Проверьте данные заново."
            elif request.POST.get("consent") != "yes" or draft["consent_version"] != CONSENT_VERSION:
                error = "Для отправки необходимо явное согласие с текущим текстом."
            elif (draft["apartment_ids"] != sorted(set(context.get("selected_apartment_ids", []))) or
                  draft["preferences"] != context.get("preferences", {}) or
                  draft["preferred"] != context.get("preferred", {})):
                error = "Выбор или пожелания изменились. Проверьте данные заново."
            elif set(available_apartments().filter(pk__in=draft["apartment_ids"]).values_list("pk", flat=True)) != set(draft["apartment_ids"]):
                error = "Доступность выбранных квартир изменилась или не подтверждена. Измените выбор либо повторите позже."
            else:
                confirmed = {**draft["contact"], "apartment_ids": draft["apartment_ids"]}
                requirements = {
                    "confirmed_client_data": confirmed,
                    "dialog_preferences_unverified": {"required": draft["preferences"], "preferred": draft["preferred"]},
                    "model_summary": None,
                    "consent": {"accepted_at": timezone.now().isoformat(), "version": CONSENT_VERSION,
                                "text": CONSENT_TEXT, "event": "visitor_form_submit"},
                    "attribution": context.get("attribution", {}),
                    "conversation_id": str(conversation.pk),
                    "history": list(conversation.messages.values("role", "content")),
                }
                try:
                    with transaction.atomic():
                        lead = DemoCRMClient().create_lead({
                            "name": confirmed["name"], "phone": confirmed["phone"],
                            "apartment_ids": confirmed["apartment_ids"], "requirements": requirements,
                            "idempotency_key": f"chat:{conversation.pk}:{draft['token']}",
                        })
                        conversation.lead = lead
                        context.pop("handoff_new", None)
                        conversation.save(update_fields=["lead", "context", "updated_at"])
                        for event in ("handoff_confirmed", "lead_created", "lead_delivered"):
                            emit(event, conversation)
                except DatabaseError:
                    conversation.refresh_from_db()
                    context = conversation.context
                    draft = context.get("handoff_draft")
                    error = "CRM сейчас недоступна. Заявка не отправлена; повторите отправку позже."
                except ValidationError:
                    error = "Заявка не отправлена: доступность выбранных квартир изменилась. Проверьте выбор."
    return allow_frame(render(request, "chat/contact.html", {"conversation": conversation, "form": form,
                  "draft": draft, "error": error, "consent_text": CONSENT_TEXT,
                  "handoff_sent": bool(conversation.lead_id and not context.get("handoff_new"))}))
