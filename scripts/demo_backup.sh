#!/bin/sh
# Run inside the demo postgres container; never accepts an arbitrary target DB.
set -eu
umask 077
test "$POSTGRES_DB" = ai_sales_demo
mode=${1:-backup}
case "$mode" in
  backup)
    name="demo-$(date -u +%Y%m%dT%H%M%SZ).dump"
    pg_dump -U "$POSTGRES_USER" -d ai_sales_demo -Fc -f "/backups/$name.partial"
    mv "/backups/$name.partial" "/backups/$name"
    echo "$name"
    ;;
  verify)
    # Fixed scratch target; refuse to overwrite an existing database.
    name=${2:?Provide backup basename}
    case "$name" in *[!A-Za-z0-9._-]*|.*) echo 'Invalid basename' >&2; exit 2;; esac
    createdb -U "$POSTGRES_USER" ai_sales_restore_check
    trap 'dropdb -U "$POSTGRES_USER" ai_sales_restore_check' EXIT
    pg_restore -U "$POSTGRES_USER" --exit-on-error --no-owner --no-privileges -d ai_sales_restore_check "/backups/$name"
    psql -U "$POSTGRES_USER" -d ai_sales_restore_check -v ON_ERROR_STOP=1 -c 'SELECT count(*) AS migrations FROM django_migrations; SELECT count(*) AS users FROM accounts_user; SELECT count(*) AS apartments FROM catalog_apartment;'
    ;;
  restore)
    name=${2:?Provide backup basename}
    test "${3:-}" = ai_sales_demo
    case "$name" in *[!A-Za-z0-9._-]*|.*) echo 'Invalid basename' >&2; exit 2;; esac
    # Stop all application writers first. Atomic replacement of archived objects.
    pg_restore -U "$POSTGRES_USER" --clean --if-exists --single-transaction --exit-on-error --no-owner --no-privileges -d ai_sales_demo "/backups/$name"
    ;;
  *) echo 'Use backup, verify BASENAME, or restore BASENAME ai_sales_demo' >&2; exit 2;;
esac
