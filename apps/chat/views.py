import json
import uuid
from datetime import timedelta

from django.conf import settings
from django.utils.decorators import method_decorator
from django.views.decorators.csrf import csrf_protect
from django.views.decorators.cache import never_cache
from rest_framework.throttling import ScopedRateThrottle
from django.utils import timezone

from django.db import connection, transaction
from django.urls import reverse
from django.shortcuts import get_object_or_404
from rest_framework.permissions import AllowAny
from rest_framework.response import Response
from rest_framework.renderers import JSONRenderer
from rest_framework.views import APIView

from apps.chat.analytics import emit
from apps.chat.dialog import run_dialog
from apps.chat.llm.base import budget_window_start, budget_limit_reply
from apps.chat.context import normalize_context
from apps.chat.models import ChatRequest, Conversation, Message
from apps.chat.serializers import MessageSerializer, SendMessageSerializer
from apps.chat.services import get_apartment_results
from apps.chat.tools import execute


def attribution(request):
    data = request.data if isinstance(request.data, dict) else {}
    return {key: data[key][:1000] for key in
            ("entry_page", "utm_source", "utm_medium", "utm_campaign", "utm_term", "utm_content")
            if isinstance(data.get(key), str)}


SESSION_VISITOR_KEY = "chat_visitor_id"
SUGGESTIONS = ["Подобрать квартиру", "О жилом комплексе", "Записаться на показ"]
ACTION_TEXT = dict(zip(["apartment_search", "complex_info", "showing"], SUGGESTIONS))
ACTION_TEXT.update({
    "select_apartment": "Выбрать квартиру",
    "show_more": "Показать ещё", "change_filters": "Изменить параметры",
    "location": "Расположение", "infrastructure": "Инфраструктура",
    "buildings": "Дома и сроки сдачи", "purchase_terms": "Условия покупки",
    "selected_apartment": "Квартира уже выбрана", "need_apartment": "Помогите выбрать",
    "budget_any": "Рассмотрю разные варианты", "area_any": "Любая площадь",
})
ACTION_UPDATES = {}
for rooms in range(1, 5):
    key = f"rooms_{rooms}"
    ACTION_TEXT[key] = f"Количество комнат: {rooms}" + ("+" if rooms == 4 else "")
    ACTION_UPDATES[key] = {"rooms": rooms}
for budget in (5, 8, 10):
    key = f"budget_{budget}"
    ACTION_TEXT[key] = f"До {budget} млн ₽"
    ACTION_UPDATES[key] = {"budget": budget * 1_000_000}
ACTION_UPDATES["budget_any"] = {"budget": None, "min_budget": None}
ACTION_UPDATES["area_any"] = {"min_area": None, "max_area": None}
for low, high in [(40, 45), (45, 50), (50, None), (60, 65), (65, 70),
                  (70, None), (60, 70), (70, 85), (85, None)]:
    key = f"area_{low}_{high if high else 'plus'}"
    ACTION_TEXT[key] = f"Площадь: от {low}" + (f" до {high}" if high else "") + " м²"
    ACTION_UPDATES[key] = {"min_area": low, "max_area": high}


def get_visitor_id(request):
    if getattr(request, 'widget_visitor_id', None):
        return request.widget_visitor_id
    try:
        return uuid.UUID(str(request.session.get(SESSION_VISITOR_KEY)))
    except (ValueError, TypeError, AttributeError):
        visitor_id = uuid.uuid4()
        request.session[SESSION_VISITOR_KEY] = str(visitor_id)
        return visitor_id


def upgrade(conversation):
    context = normalize_context(conversation.context)
    if context != conversation.context:
        conversation.context = context
        conversation.save(update_fields=["context"])


def snapshot(conversation):
    return {
        "conversation_id": str(conversation.pk), "status": conversation.status,
        "context": conversation.context,
        "contact_form": {"available": True, "url": reverse("chat-contact", args=[conversation.pk])},
        "lead_id": conversation.lead_id,
        "pending_request": next((dict(request_id=str(op.request_id), **op.payload)
                                 for op in conversation.chatrequest_set.filter(result={})), None),
        "messages": MessageSerializer(conversation.messages.all(), many=True).data,
    }


@method_decorator(csrf_protect, name="dispatch")
@method_decorator(never_cache, name="dispatch")
class ChatStartAPIView(APIView):
    authentication_classes = []
    throttle_classes = [ScopedRateThrottle]
    throttle_scope = "chat_start"
    permission_classes = [AllowAny]

    @transaction.atomic
    def post(self, request):
        visitor_id = get_visitor_id(request)
        # Serialize first start as well as restoration for a stable visitor.
        with connection.cursor() as cursor:
            cursor.execute('SELECT pg_advisory_xact_lock(%s)', [visitor_id.int % (2 ** 63)])
        conversation = Conversation.objects.select_for_update().filter(
            visitor_id=visitor_id, status=Conversation.Status.ACTIVE,
        ).first()
        if conversation is None:
            conversation = Conversation.objects.create(
                visitor_id=visitor_id, context=normalize_context({"attribution": attribution(request)}),
            )
            emit("dialog_started", conversation)
            Message.objects.create(
                conversation=conversation, role=Message.Role.ASSISTANT,
                content=(settings.CHAT_WIDGET['welcome'] if getattr(request, 'widget_visitor_id', None)
                         else "Здравствуйте! Я ИИ-консультант ЖК «Сибиряков». Чем могу помочь?"),
                metadata={"type": "welcome", "suggestions": SUGGESTIONS},
            )
        upgrade(conversation)
        recover_pending(conversation)
        return Response(snapshot(conversation))


@method_decorator(csrf_protect, name="dispatch")
@method_decorator(never_cache, name="dispatch")
class ChatMessagesAPIView(APIView):
    authentication_classes = []
    throttle_classes = [ScopedRateThrottle]
    throttle_scope = "chat_messages"
    permission_classes = [AllowAny]

    def owned(self, request, conversation_id):
        return get_object_or_404(
            Conversation.objects.select_for_update(), pk=conversation_id,
            visitor_id=get_visitor_id(request),
        )

    @transaction.atomic
    def get(self, request, conversation_id):
        conversation = self.owned(request, conversation_id)
        upgrade(conversation)
        recover_pending(conversation)
        return Response(snapshot(conversation))

    def post(self, request, conversation_id):
        prepared = self.prepare(request, conversation_id)
        if isinstance(prepared, Response):
            return prepared
        conversation, operation = prepared
        reply, metadata, context = run_dialog(conversation, operation)
        with transaction.atomic():
            conversation = Conversation.objects.select_for_update().get(pk=conversation.pk)
            operation.refresh_from_db()
            if operation.result:
                return Response(operation.result)
            conversation.context = context
            conversation.save(update_fields=["context"])
            return Response(finish(conversation, operation, reply, metadata))

    @transaction.atomic
    def prepare(self, request, conversation_id):
        conversation = self.owned(request, conversation_id)
        if conversation.status != Conversation.Status.ACTIVE:
            return Response({"detail": "Этот диалог уже не активен."}, status=400)
        serializer = SendMessageSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data
        request_id = data["request_id"]
        payload = {key: value for key, value in data.items() if key != "request_id"}
        previous = ChatRequest.objects.filter(
            conversation=conversation, request_id=request_id,
        ).first()
        pending = ChatRequest.objects.filter(conversation=conversation, result={}).first()
        if pending and pending.started_at < timezone.now() - timedelta(
                seconds=3 * settings.LLM_TIMEOUT_SECONDS + 30):
            finish(conversation, pending, *failure("interrupted"))
            if previous and previous.pk == pending.pk:
                previous.refresh_from_db()
            pending = None
        if previous:
            if previous.payload != payload:
                return Response({"detail": "request_id уже использован с другими данными."}, status=409)
            if not previous.result:
                return Response({"request_id": str(request_id), "processing": {"status": "processing"}}, status=202)
            return Response(previous.result)
        if pending:
            return Response({"detail": "Предыдущее сообщение ещё обрабатывается. Повторите позже."}, status=409)
        action = data.get("action")
        if action is not None and action not in ACTION_TEXT:
            return Response({"detail": "Неизвестное действие."}, status=400)
        upgrade(conversation)
        context = conversation.context
        text = data.get("content") or ACTION_TEXT[action]
        if action in ACTION_UPDATES:
            context["preferences"].update(ACTION_UPDATES[action])
            context["last_search"] = {"page": 1, "apartment_ids": []}
            context.pop("nearest_offer", None)
            context.pop("discussed_apartment_id", None)
        Message.objects.create(
            conversation=conversation, role=Message.Role.VISITOR, content=text,
            metadata={"request_id": str(request_id), **({"legacy_action": action} if action else {})},
        )
        if action == "select_apartment":
            context.pop("nearest_offer", None)
            context.pop("discussed_apartment_id", None)
            context.pop("mortgage_topic", None)
            _, details = execute("get_apartment_details", {"apartment_id": data["apartment_id"]}, context)
            if "card" in details:
                context["selected_apartment_ids"] = [data["apartment_id"]]
                if data["apartment_id"] in context["last_search"]["apartment_ids"]:
                    context["discussed_apartment_id"] = data["apartment_id"]
                reply = "Квартира выбрана. Наличие перепроверено; заявка и бронь не оформлены."
            else:
                context["selected_apartment_ids"] = [pk for pk in context["selected_apartment_ids"]
                                                     if pk != data["apartment_id"]]
                reply = "Не удалось подтвердить квартиру по текущим условиям. Обновите подборку или уточните условия."
            operation = ChatRequest.objects.create(conversation=conversation, request_id=request_id,
                                                   payload=payload, result={})
            conversation.save(update_fields=["context"])
            return Response(finish(conversation, operation, reply, {"type": "apartment_selection", **details}))
        if settings.LLM_ENABLED:
            operation = ChatRequest.objects.create(
                conversation=conversation, request_id=request_id, payload=payload, result={},
            )
            conversation.save(update_fields=["context", "updated_at"])
            if ChatRequest.objects.filter(conversation=conversation, started_at__gte=budget_window_start()).count() > settings.LLM_MAX_CALLS_PER_CONVERSATION:
                return Response(finish(conversation, operation, *failure("budget_exhausted")))
            return conversation, operation
        outcome = "saved_not_processed"
        reply = "Сообщение сохранено. ИИ-консультант ещё не подключён. Для обращения менеджеру откройте форму контакта."
        metadata = {"type": outcome}
        if action == "show_more":
            last = context["last_search"]
            results = get_apartment_results(context["preferences"], page=last["page"] + 1)
            if results["page_count"]:
                context.pop("discussed_apartment_id", None)
                context.pop("nearest_offer", None)
                context["last_search"] = {
                    "page": results["page"], "apartment_ids": results["apartment_ids"],
                }
                reply = results["content"]
            else:
                reply = "Больше подходящих квартир нет."
            outcome = "catalog_page"
            metadata = {"type": outcome, **{k: v for k, v in results.items() if k != "content"}}
        Message.objects.create(conversation=conversation, role=Message.Role.ASSISTANT,
                               content=reply, metadata=metadata)
        conversation.save(update_fields=["context", "updated_at"])
        result = snapshot(conversation)
        result.update(request_id=str(request_id), processing={"status": outcome})
        # JSON-safe durable response, including timestamp strings.
        result = json.loads(JSONRenderer().render(result))
        ChatRequest.objects.create(conversation=conversation, request_id=request_id,
                                   payload=payload, result=result)
        return Response(result)


def recover_pending(conversation):
    pending = conversation.chatrequest_set.filter(result={}).first()
    if pending and pending.started_at < timezone.now() - timedelta(seconds=3 * settings.LLM_TIMEOUT_SECONDS + 30):
        finish(conversation, pending, *failure("interrupted"))


def failure(code):
    return (
        budget_limit_reply() if code == 'budget_exhausted' else
        "ИИ-консультант сейчас недоступен. Сообщение сохранено. "
        "Вы можете повторить обращение позже; заявка не отправлена.",
        {"type": "llm_error", "code": code, "contact_form": {"available": True, "requested": True}},
    )


def finish(conversation, operation, reply, metadata):
    # Caller holds the conversation lock; a late worker cannot append a second answer.
    Message.objects.create(conversation=conversation, role=Message.Role.ASSISTANT,
                           content=reply, metadata=metadata)
    conversation.save(update_fields=["updated_at"])
    result = snapshot(conversation)
    result.update(request_id=str(operation.request_id), processing={"status": metadata["type"]})
    operation.result = json.loads(JSONRenderer().render(result))
    operation.save(update_fields=["result"])
    for entry in metadata.get("tools", []):
        if entry["name"] == "search_apartments":
            emit("search", conversation)
    if metadata.get("cards"):
        emit("apartments_shown", conversation)
    return operation.result
