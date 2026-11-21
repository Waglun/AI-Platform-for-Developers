"""Explicitly create/migrate ai_sales_live; retain only manager login hashes from demo."""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import django  # noqa: E402
import psycopg  # noqa: E402
from psycopg import sql  # noqa: E402

django.setup()
from django.conf import settings  # noqa: E402
from django.core.management import call_command  # noqa: E402
from django.db import connections  # noqa: E402
from apps.accounts.models import User  # noqa: E402


def main():
    if (sys.argv[1:] != ["--confirm-database", "ai_sales_live"]
            or settings.SETTINGS_MODULE != "config.settings_deploy"
            or connections["default"].settings_dict["NAME"] != "ai_sales_demo"):
        raise ValueError("Requires the synthetic deployment profile and explicit live database confirmation")
    params = connections["default"].get_connection_params()
    params["dbname"] = "postgres"
    with psycopg.connect(**params, autocommit=True) as admin:
        exists = admin.execute("SELECT 1 FROM pg_database WHERE datname=%s", ["ai_sales_live"]).fetchone()
        if exists:
            raise ValueError("ai_sales_live already exists; refusing bootstrap over existing data")
        admin.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier("ai_sales_live")))
    config = dict(connections["default"].settings_dict)
    config["NAME"] = "ai_sales_live"
    connections.databases["live"] = config
    call_command("migrate", database="live", interactive=False, verbosity=0)
    fields = ["username", "password", "role", "is_active", "is_staff", "is_superuser"]
    count = 0
    for record in User.objects.filter(role__in=["manager", "admin"]).values(*fields):
        User.objects.using("live").create(**record)
        count += 1
    print(f"Live database migrated; manager accounts retained: {count}; no contacts/history/demo catalog copied.")


if __name__ == "__main__":
    try:
        main()
    except Exception as error:
        print(f"Live bootstrap stopped ({type(error).__name__}); access details withheld.", file=sys.stderr)
        raise SystemExit(1) from None
