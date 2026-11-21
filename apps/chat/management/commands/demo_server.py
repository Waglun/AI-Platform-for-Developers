"""Disposable browser evaluation environment; never serves the working database."""
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Thread
import secrets

from django.conf import settings
from django.contrib.auth import get_user_model
from django.core.management import call_command
from django.core.management.base import BaseCommand, CommandError
from django.db import connection
from django.test import override_settings
from django.test.runner import DiscoverRunner

from apps.chat.test_tools import seed


def prepare_demo_data(keep_data):
    from apps.catalog.models import ResidentialComplex
    if not keep_data or not ResidentialComplex.objects.exists():
        seed()
    return create_demo_manager()


def create_demo_manager():
    manager, _ = get_user_model().objects.get_or_create(username='demo_manager')
    manager.role = 'manager'
    manager.is_active = True
    manager.is_staff = False
    manager.is_superuser = False
    password = secrets.token_urlsafe(16)
    manager.set_password(password)
    manager.save()
    return password


class HostPage(BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(200)
        self.send_header('Content-Type', 'text/html; charset=utf-8')
        self.end_headers()
        self.wfile.write(('''<!doctype html><html lang="ru"><meta charset="utf-8">
        <title>Другой origin — проверка iframe</title><h1>Демонстрационный сайт</h1>
        <meta name="viewport" content="width=device-width,initial-scale=1">
        <p>Синтетический каталог. Откройте чат справа внизу.</p>
        <script src="http://127.0.0.1:8000/static/chat/widget.js" defer></script></html>''').encode())


class Command(BaseCommand):
    help = 'Browser demo on 127.0.0.1:8000, other-origin host on :8001; disposable PostgreSQL.'
    requires_system_checks = []

    def add_arguments(self, parser):
        parser.add_argument('--allow-network', action='store_true')
        parser.add_argument('--keep-data', action='store_true', help='Preserve the existing browser demo database and history.')

    def handle(self, *args, **options):
        if settings.SETTINGS_MODULE != 'config.settings_checks':
            raise CommandError('Use --settings=config.settings_checks only.')
        runner = DiscoverRunner(verbosity=0, interactive=False, keepdb=options['keep_data'])
        connection.settings_dict['TEST']['NAME'] = 'test_ai_sales_browser_demo'
        config = runner.setup_databases()
        host = None
        try:
            with override_settings(DEBUG=True, ALLOWED_HOSTS=['127.0.0.1', 'localhost'],
                                   CHAT_SYNTHETIC_DEMO=True,
                                   LLM_ENABLED=options['allow_network'], LLM_ALLOW_LOOPBACK_HTTP=True,
                                   CATALOG_COMPLEX_EXTERNAL_ID='1368'):
                password = prepare_demo_data(options['keep_data'])
                self.stdout.write(f'CRM: http://127.0.0.1:8000/api/leads/crm/\nLogin: demo_manager\nPassword: {password}')
                host = ThreadingHTTPServer(('127.0.0.1', 8001), HostPage)
                Thread(target=host.serve_forever, daemon=True).start()
                self.stdout.write('Synthetic catalogue only; browser database test_ai_sales_browser_demo.')
                call_command('runserver', '127.0.0.1:8000', use_reloader=False, insecure=True)
        finally:
            if host:
                host.shutdown()
                host.server_close()
            runner.teardown_databases(config)
