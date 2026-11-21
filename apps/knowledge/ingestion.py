"""Explicit local file ingestion. No directory traversal, HTTP fetch, macros or OCR."""
import hashlib
from io import BytesIO
from pathlib import Path
import re
from zipfile import ZipFile
from xml.etree import ElementTree

from django.db import transaction
from django.utils.dateparse import parse_datetime
from django.utils.timezone import is_aware
from pypdf import PdfReader

from .embeddings import KnowledgeError, embed
from .models import Chunk, Document

MAX_BYTES = 5 * 1024 * 1024
MAX_CHARS = 150000


def extract(path):
    path = Path(path)
    if not path.is_file() or path.stat().st_size > MAX_BYTES:
        raise KnowledgeError('Invalid file or file too large')
    data = path.read_bytes()
    suffix = path.suffix.lower()
    if suffix in {'.txt', '.md'}:
        pages = [(None, data.decode('utf-8-sig'))]
    elif suffix == '.docx':
        with ZipFile(BytesIO(data)) as archive:
            info = archive.getinfo('word/document.xml')
            if info.file_size > MAX_BYTES:
                raise KnowledgeError('DOCX too large')
            root = ElementTree.fromstring(archive.read(info))
        ns = '{http://schemas.openxmlformats.org/wordprocessingml/2006/main}'
        pages = [(None, '\n'.join(''.join(p.itertext()) for p in root.iter(ns + 'p')))]
    elif suffix == '.pdf':
        reader = PdfReader(BytesIO(data))
        if reader.is_encrypted or len(reader.pages) > 100:
            raise KnowledgeError('Encrypted PDF or too many pages')
        pages = [(i + 1, page.extract_text() or '') for i, page in enumerate(reader.pages)]
    else:
        raise KnowledgeError('Supported formats: UTF-8 txt/md, docx, text PDF')
    if sum(len(text) for _, text in pages) > MAX_CHARS or not any(text.strip() for _, text in pages):
        raise KnowledgeError('Empty text/OCR required or text too large')
    return data, pages


def split(pages):
    chunks = []
    for page, text in pages:
        text = re.sub(r'[ \t]+', ' ', text).strip()
        offset = 0
        while offset < len(text):
            end = min(offset + 650, len(text))
            if end < len(text):
                boundary = text.rfind(' ', offset + 400, end)
                if boundary > offset:
                    end = boundary
            chunks.append((page, text[offset:end]))
            if end == len(text):
                break
            offset = end - 80
    return chunks


def ingest(path, metadata, complex_):
    required = {'source_id', 'version', 'title', 'locator', 'audience', 'topic',
                'published_at', 'valid_from', 'valid_until', 'approved_by'}
    if set(metadata) != required:
        raise KnowledgeError('Metadata fields missing or unknown')
    values = dict(metadata)
    for field in ('published_at', 'valid_from', 'valid_until'):
        value = parse_datetime(values[field])
        if value is None or not is_aware(value):
            raise KnowledgeError('Timezone-aware dates required')
        values[field] = value
    data, pages = extract(path)
    values.update(complex=complex_, checksum=hashlib.sha256(data).hexdigest(),
                  embedding_model=settings_model())
    document = Document(**values)
    document.full_clean(validate_unique=False, validate_constraints=False)
    if document.valid_from >= document.valid_until:
        raise KnowledgeError('Invalid validity interval')
    existing = Document.objects.filter(complex=complex_, source_id=document.source_id, version=document.version).first()
    if existing:
        for field in (*required, 'checksum', 'embedding_model'):
            if getattr(existing, field) != getattr(document, field):
                raise KnowledgeError('Immutable version conflict; use a new version')
        return existing
    # All extraction and network work precedes the write transaction.
    pieces = [(page, text, embed(text)) for page, text in split(pages)]
    with transaction.atomic():
        # Serialize versions of a complex; never activate a document automatically.
        type(complex_).objects.select_for_update().get(pk=complex_.pk)
        if Document.objects.filter(complex=complex_, source_id=document.source_id, version=document.version).exists():
            raise KnowledgeError('Concurrent import; retry')
        document.save()
        Chunk.objects.bulk_create([Chunk(document=document, position=i, page=page, content=text, embedding=vector)
                                   for i, (page, text, vector) in enumerate(pieces)])
    return document


def settings_model():
    from django.conf import settings
    return settings.KNOWLEDGE_EMBEDDING_MODEL
