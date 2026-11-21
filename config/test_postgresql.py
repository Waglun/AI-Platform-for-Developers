"""Infrastructure smoke checks, not acceptance tests for MVP scenarios."""

from django.db import IntegrityError, connection, transaction
from django.db.migrations.executor import MigrationExecutor
from django.test import TestCase

from apps.chat.models import Conversation, Message
from apps.leads.models import Contact


class PostgreSQLSmokeTests(TestCase):
    def test_isolated_postgresql_and_migrations(self):
        self.assertEqual(connection.vendor, "postgresql")
        with connection.cursor() as cursor:
            cursor.execute("SELECT current_database(), current_user")
            self.assertEqual(cursor.fetchone(), ("test_ai_sales_checks", "ai_sales_checks"))
            cursor.execute("SELECT COUNT(*) FROM django_migrations")
            self.assertGreater(cursor.fetchone()[0], 0)
        executor = MigrationExecutor(connection)
        self.assertEqual(executor.migration_plan(executor.loader.graph.leaf_nodes()), [])

    def test_json_context_and_message_foreign_key(self):
        context = {"preferences": {"rooms": 2}, "note": "Тест PostgreSQL"}
        conversation = Conversation.objects.create(context=context)
        Message.objects.create(
            conversation=conversation, role=Message.Role.VISITOR, content="Тест"
        )
        conversation.refresh_from_db()
        self.assertEqual(conversation.context, context)
        self.assertEqual(conversation.messages.get().content, "Тест")
        self.assertEqual(Conversation.objects.filter(context__preferences__rooms=2).count(), 1)

    def test_unique_constraint_and_savepoint_rollback(self):
        Contact.objects.create(name="Тест", phone="test", phone_normalized="test-only")
        with self.assertRaises(IntegrityError):
            with transaction.atomic():
                Contact.objects.create(
                    name="Повтор", phone="test", phone_normalized="test-only"
                )
        self.assertEqual(Contact.objects.filter(phone_normalized="test-only").count(), 1)
