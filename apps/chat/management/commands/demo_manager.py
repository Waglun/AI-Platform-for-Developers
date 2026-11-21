"""Create a manager in the existing browser demo only, without restarting its server."""
from django.conf import settings
from django.core.management.base import BaseCommand, CommandError
from django.db import connection

from apps.chat.management.commands.demo_server import create_demo_manager


class Command(BaseCommand):
    help = 'Create/reset demo_manager only in test_ai_sales_browser_demo; preserve all demo history.'
    requires_system_checks = []

    def handle(self, *args, **options):
        if settings.SETTINGS_MODULE != 'config.settings_checks':
            raise CommandError('Use --settings=config.settings_checks only.')
        connection.close()
        connection.settings_dict['NAME'] = 'test_ai_sales_browser_demo'
        with connection.cursor() as cursor:
            cursor.execute('SELECT current_database()')
            if cursor.fetchone()[0] != 'test_ai_sales_browser_demo':
                raise CommandError('Not the browser demo database.')
        password = create_demo_manager()
        self.stdout.write('Login: demo_manager\nPassword: ' + password)
        self.stdout.write('Open: http://127.0.0.1:8000/api-auth/login/?next=/api/leads/crm/')
