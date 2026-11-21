#!/bin/sh
# Fixed live source and scratch destination. Never overwrites a working database.
set -eu
umask 077
test "$POSTGRES_DB" = ai_sales_demo
mode=${1:-backup}
case "$mode" in
  backup)
    name="live-$(date -u +%Y%m%dT%H%M%SZ).dump"
    test ! -e "/backups/$name"
    pg_dump -U "$POSTGRES_USER" -d ai_sales_live -Fc -f "/backups/$name.partial"
    mv "/backups/$name.partial" "/backups/$name"
    echo "$name"
    ;;
  verify)
    name=${2:?Provide live backup basename}
    case "$name" in live-*.dump) ;; *) exit 2;; esac
    case "$name" in *[!A-Za-z0-9._-]*|.*) exit 2;; esac
    createdb -U "$POSTGRES_USER" ai_sales_live_restore_check
    trap 'dropdb -U "$POSTGRES_USER" ai_sales_live_restore_check' EXIT
    pg_restore -U "$POSTGRES_USER" --single-transaction --exit-on-error --no-owner --no-privileges -d ai_sales_live_restore_check "/backups/$name"
    psql -U "$POSTGRES_USER" -d ai_sales_live_restore_check -v ON_ERROR_STOP=1 -c '
      SELECT count(*) AS migrations FROM django_migrations;
      SELECT count(*) AS apartments FROM catalog_apartment;
      SELECT count(*) AS conversations FROM chat_conversation;
      SELECT count(*) AS messages FROM chat_message;
      SELECT count(*) AS leads FROM leads_lead;
      SELECT count(*) AS receipts FROM leads_crmreceipt;
      SELECT count(*) AS unvalidated_constraints FROM pg_constraint WHERE NOT convalidated;
      SELECT count(*) AS approval_migration FROM django_migrations WHERE app = '\''accounts'\'' AND name = '\''0004_dispute_approval'\'';
    '
    ;;
  *) echo 'Use backup or verify live-BASENAME.dump' >&2; exit 2;;
esac
