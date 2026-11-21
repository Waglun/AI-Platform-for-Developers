import json
from pathlib import Path

from django.core.management.base import BaseCommand, CommandError
from django.conf import settings

from apps.catalog.models import ResidentialComplex
from apps.knowledge.ingestion import ingest


class Command(BaseCommand):
    help = 'Import one explicitly allowlisted local document as an unapproved draft.'

    def add_arguments(self, parser):
        parser.add_argument('source_id')
        parser.add_argument('--allow-network', action='store_true')

    def handle(self, *args, **options):
        if not options['allow_network']:
            raise CommandError('Local embeddings require --allow-network')
        registry = json.loads((Path(settings.BASE_DIR) / 'docs/sprint0/sources.json').read_text(encoding='utf-8'))
        sources = [s for s in registry['sources'] if s['id'] == options['source_id'] and s.get('ingestion')]
        if len(sources) != 1 or sources[0].get('status') not in {'approved', 'approved_for_ingestion'}:
            raise CommandError('Source is not explicitly approved for ingestion')
        source = sources[0]
        item = source['ingestion']
        root = Path(settings.BASE_DIR).resolve()
        path = (root / item['path']).resolve()
        if not path.is_relative_to(root) or path.is_relative_to(root / 'Documents'):
            raise CommandError('Use a dedicated allowlisted local file outside Documents')
        try:
            complex_ = ResidentialComplex.objects.get(external_id=source.get('project_external_id', registry['project_external_id']))
            document = ingest(path, {**item['metadata'], 'source_id': source['id']}, complex_)
        except Exception:
            raise CommandError('Import rejected; verify metadata, file and embeddings. No content logged.') from None
        self.stdout.write(f'Draft document {document.pk}; chunks={document.chunks.count()}; approval required in admin.')
