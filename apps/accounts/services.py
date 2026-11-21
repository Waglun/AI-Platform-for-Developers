from datetime import timedelta

from django.core.exceptions import PermissionDenied
from django.db import connection, transaction
from django.utils import timezone

from apps.leads.models import Contact
from apps.leads.services.demo import normalize_phone
from .models import Agency, ClientRegistration, RegistrationAudit, RegistrationDispute, User


def realtor_allowed(user):
    return bool(user.is_authenticated and user.is_active and user.role == User.Role.REALTOR
                and user.agency_id and user.agency.active)


def allowed_developers(user):
    if not realtor_allowed(user):
        raise PermissionDenied
    return user.agency.developers.all()


def lock_registration_key(developer_id, phone):
    with connection.cursor() as cursor:
        cursor.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))", [f"realtor:{developer_id}:{phone}"])


@transaction.atomic
def register_client(user, developer_id, name, phone):
    # Recheck membership under a lock; serialize even when no registration exists yet.
    if not realtor_allowed(user):
        raise PermissionDenied
    if not Agency.objects.select_for_update().filter(pk=user.agency_id, active=True).exists():
        raise PermissionDenied
    if not allowed_developers(user).filter(pk=developer_id).exists():
        raise PermissionDenied
    name = name.strip()
    if not name or len(name) > 150:
        raise ValueError("Укажите имя до 150 символов.")
    phone = normalize_phone(phone)
    # Exact key, shared by every agency; PostgreSQL releases it on commit/rollback.
    lock_registration_key(developer_id, phone)
    now = timezone.now()
    ClientRegistration.objects.filter(developer_id=developer_id, phone_normalized=phone,
        status="active", expires_at__lte=now).update(status="expired")
    active = ClientRegistration.objects.filter(developer_id=developer_id, phone_normalized=phone, status="active").first()
    if active and active.owner_id == user.pk:
        return active, False
    reason = "other_owner" if active else None
    # CRM has no developer ownership yet. Conservatively send any matching contact
    # for review; do not reveal whether it exists to the requesting realtor.
    if not reason and Contact.objects.filter(phone_normalized=phone).exists():
        reason = "direct_client"
    if reason:
        RegistrationDispute.objects.get_or_create(developer_id=developer_id, requester=user,
            phone_normalized=phone, resolved_at__isnull=True,
            defaults={"reason": reason, "requested_name": name})
        return None, False
    return ClientRegistration.objects.create(developer_id=developer_id, owner=user,
        agency=user.agency, phone_normalized=phone, name=name, expires_at=now + timedelta(days=14)), True


@transaction.atomic
def cancel_registration(user, registration_id, reason):
    from apps.leads.permissions import can_access_crm
    if not can_access_crm(user):
        raise PermissionDenied
    if not reason.strip():
        raise ValueError("Укажите причину отмены.")
    identity = ClientRegistration.objects.get(pk=registration_id)
    lock_registration_key(identity.developer_id, identity.phone_normalized)
    item = ClientRegistration.objects.select_for_update().get(pk=registration_id)
    if item.effective_status != "active":
        raise ValueError("Фиксация уже не действует.")
    item.status = "cancelled"
    item.save(update_fields=["status"])
    RegistrationAudit.objects.create(registration=item, actor=user, reason=reason.strip())
    return item


@transaction.atomic
def resolve_dispute(user, dispute_id, reason, cancel=False):
    from apps.leads.permissions import can_access_crm
    if not can_access_crm(user):
        raise PermissionDenied
    if len(reason) > 2000:
        raise ValueError("Комментарий должен содержать не более 2000 символов.")
    resolution = ("Решение: отменить действующую фиксацию." if cancel
                  else "Решение: сохранить действующую фиксацию.")
    if reason.strip():
        resolution += " Комментарий: " + reason.strip()
    identity = RegistrationDispute.objects.get(pk=dispute_id)
    lock_registration_key(identity.developer_id, identity.phone_normalized)
    dispute = RegistrationDispute.objects.select_for_update().get(pk=dispute_id)
    if dispute.resolved_at is not None:
        return dispute
    if cancel:
        active = ClientRegistration.objects.filter(developer=dispute.developer,
            phone_normalized=dispute.phone_normalized, status="active", expires_at__gt=timezone.now()).first()
        if active:
            # The shared key prevents concurrent registration/cancellation. Expiry
            # is checked once at decision time, not again a few microseconds later.
            active.status = "cancelled"
            active.save(update_fields=["status"])
            RegistrationAudit.objects.create(registration=active, actor=user, reason=resolution)
    dispute.resolved_at = timezone.now()
    dispute.resolved_by = user
    dispute.resolution = resolution
    dispute.decision = "cancelled" if cancel else "rejected"
    dispute.save()
    return dispute


@transaction.atomic
def approve_dispute(user, dispute_id, reason="", name=None):
    """Explicit manager approval, including a reviewed CRM-contact exception."""
    from apps.leads.permissions import can_access_crm
    from .models import Booking
    if not can_access_crm(user):
        raise PermissionDenied
    if len(reason) > 2000:
        raise ValueError("Комментарий должен содержать не более 2000 символов.")
    identity = RegistrationDispute.objects.get(pk=dispute_id)
    # A replay must never transfer a client again or extend their term.
    if identity.resolved_at is not None:
        return identity
    requester = User.objects.select_related("agency").get(pk=identity.requester_id)
    if not realtor_allowed(requester):
        raise ValueError("Риелтор или агентство неактивны. Фиксация не подтверждена.")
    agency_id = requester.agency_id
    # Keep the same agency -> registration-key ordering as register_client.
    if not Agency.objects.select_for_update().filter(pk=agency_id, active=True).exists():
        raise ValueError("Агентство неактивно.")
    lock_registration_key(identity.developer_id, identity.phone_normalized)
    dispute = RegistrationDispute.objects.select_for_update().get(pk=dispute_id)
    if dispute.resolved_at is not None:
        return dispute
    requester = User.objects.select_related("agency").get(pk=identity.requester_id)
    if (not realtor_allowed(requester) or requester.agency_id != agency_id
            or not allowed_developers(requester).filter(pk=dispute.developer_id).exists()):
        raise ValueError("У риелтора нет действующего допуска к застройщику.")
    requested_name = (dispute.requested_name if name is None else name).strip()
    if not requested_name or len(requested_name) > 150:
        raise ValueError("Укажите имя клиента (до 150 символов), чтобы подтвердить фиксацию.")
    now = timezone.now()
    ClientRegistration.objects.filter(developer_id=dispute.developer_id,
        phone_normalized=dispute.phone_normalized, status="active", expires_at__lte=now).update(status="expired")
    active = ClientRegistration.objects.select_for_update().filter(developer_id=dispute.developer_id,
        phone_normalized=dispute.phone_normalized, status="active").first()
    resolution = f"Фиксация подтверждена менеджером по запросу №{dispute.pk}."
    if reason.strip():
        resolution += " Комментарий: " + reason.strip()
    if active and (active.owner_id != requester.pk or active.agency_id != agency_id):
        if Booking.objects.filter(client=active, status="active", expires_at__gt=now).exists():
            raise ValueError("У прежней фиксации есть действующая учебная бронь. Сначала отмените её.")
        active.status = "cancelled"
        active.save(update_fields=["status"])
        RegistrationAudit.objects.create(registration=active, actor=user, reason=resolution + " Прежняя фиксация отменена.")
        active = None
    if active is None:
        active = ClientRegistration.objects.create(developer_id=dispute.developer_id,
            owner=requester, agency_id=agency_id, phone_normalized=dispute.phone_normalized,
            name=requested_name, expires_at=now + timedelta(days=14))
        RegistrationAudit.objects.create(registration=active, actor=user, reason=resolution)
    dispute.resolved_at = now
    dispute.resolved_by = user
    dispute.resolution = resolution
    dispute.decision = "approved"
    dispute.approved_registration = active
    dispute.save()
    return dispute
