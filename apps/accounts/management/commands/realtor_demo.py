"""Dedicated disposable B2B demonstration; no real catalogue or CRM contacts."""
import secrets

from django.conf import settings
from django.core.management import call_command
from django.core.management.base import BaseCommand, CommandError
from django.db import connection
from django.test import override_settings
from django.test.runner import DiscoverRunner
from django.utils import timezone
from datetime import timedelta

from apps.accounts.models import Agency, User
from apps.catalog.models import Apartment, Building, ConstructionStage, Developer, Floor, ResidentialComplex, Section
from apps.knowledge.models import Chunk, Document


def seed_realtors():
    developer = Developer.objects.create(name="Тестовый застройщик B2B", is_demo=True)
    complex = ResidentialComplex.objects.create(developer=developer, name="Учебный ЖК B2B", external_id="b2b-demo")
    complex.catalog_synced_at = timezone.now()
    complex.save(update_fields=["catalog_synced_at"])
    stage = ConstructionStage.objects.create(complex=complex, external_id="demo-stage", name="Учебный этап")
    building = Building.objects.create(stage=stage, external_id="demo-building", name="Учебный дом")
    section = Section.objects.create(building=building, external_id="demo-section", name="1")
    floor = Floor.objects.create(section=section, external_id="demo-floor", number=1)
    for number in (1, 2):
        Apartment.objects.create(floor=floor, external_id=f"demo-{number}", number=str(number),
            source_type=0, source_status=0, source_present=True, price_rub=100, area_m2=40)
    credentials = []
    for index in (1, 2):
        agency = Agency.objects.create(name=f"Тестовое агентство {index}")
        agency.developers.add(developer)
        password = secrets.token_urlsafe(16)
        user = User.objects.create_user(username=f"demo_realtor_{index}", password=password, agency=agency, role="realtor")
        credentials.append((user.username, password))
    password = secrets.token_urlsafe(16)
    User.objects.create_user(username="b2b_manager", password=password, role="manager")
    credentials.append(("b2b_manager", password))
    now = timezone.now()
    document = Document.objects.create(source_id="b2b-synthetic", version="1", title="Учебная комиссия и акция — вымышленный пример",
        locator="synthetic:b2b", complex=complex, audience="realtor", topic="purchase_terms",
        published_at=now, valid_from=now, valid_until=now + timedelta(days=14), approved_by="synthetic-demo",
        approved=True, checksum="synthetic", embedding_model="synthetic")
    Chunk.objects.create(document=document, position=0, content="Только учебный пример: комиссия 1%, акция для тестовых агентов. Не условия реального застройщика.", embedding=[0.0] * 768)
    return credentials


class Command(BaseCommand):
    help = "Изолированный B2B-стенд на 127.0.0.1:8002; случайные пароли в терминале."
    requires_system_checks = []

    def handle(self, *args, **options):
        if settings.SETTINGS_MODULE != "config.settings_checks":
            raise CommandError("Use --settings=config.settings_checks only.")
        connection.settings_dict["TEST"]["NAME"] = "test_ai_sales_realtor_demo"
        runner = DiscoverRunner(verbosity=0, interactive=False)
        config = runner.setup_databases()
        try:
            for username, password in seed_realtors():
                self.stdout.write(f"{username}: {password}")
            self.stdout.write("http://127.0.0.1:8002/realtor/ · manager: /realtor/disputes/")
            with override_settings(DEBUG=True, ALLOWED_HOSTS=["localhost", "127.0.0.1"], LLM_ENABLED=False):
                call_command("runserver", "127.0.0.1:8002", use_reloader=False, insecure=True)
        finally:
            runner.teardown_databases(config)
