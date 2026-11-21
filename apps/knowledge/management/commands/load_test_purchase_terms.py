from django.core.management.base import BaseCommand

from apps.knowledge.test_terms import load


class Command(BaseCommand):
    help = 'Load immutable test offers ONLY into the exact synthetic database/fixture; no reset.'

    def handle(self, *args, **options):
        count = load()
        self.stdout.write(f'Test purchase sources ready: {count}; history/catalogue unchanged.')
