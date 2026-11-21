"""Explicit whole-database reset, restricted to a dedicated synthetic database."""
from django.conf import settings
from django.core.management import BaseCommand, CommandError, call_command
from django.db import connection, transaction

from apps.accounts.management.commands.realtor_demo import seed_realtors
from apps.chat.management.commands.demo_server import prepare_demo_data


class Command(BaseCommand):
    help = "Reset ONLY ai_sales_demo; stop web/worker/beat first. Prints new demo passwords."

    def add_arguments(self, parser):
        parser.add_argument("--confirm-database", required=True)

    def handle(self, *args, **options):
        if (settings.SETTINGS_MODULE != "config.settings_deploy"
                or options["confirm_database"] != "ai_sales_demo"
                or connection.settings_dict["NAME"] != "ai_sales_demo"):
            raise CommandError("Only config.settings_deploy / ai_sales_demo is permitted")
        with connection.cursor() as cursor:
            cursor.execute("SELECT current_database()")
            if cursor.fetchone()[0] != "ai_sales_demo":
                raise CommandError("Database identity mismatch")
        # One transaction: a seed failure rolls back the reset as well.
        with transaction.atomic():
            call_command("flush", interactive=False, verbosity=0)
            manager_password = prepare_demo_data(False)
            credentials = seed_realtors()
        self.stdout.write("Synthetic database restored. Save passwords privately; not in application logs.")
        self.stdout.write(f"demo_manager: {manager_password}")
        for username, password in credentials:
            self.stdout.write(f"{username}: {password}")
