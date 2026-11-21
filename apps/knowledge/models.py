from django.db import models
from pgvector.django import VectorField


class Document(models.Model):
    source_id = models.CharField(max_length=150)
    version = models.CharField(max_length=100)
    title = models.CharField(max_length=250)
    locator = models.CharField(max_length=500)
    complex = models.ForeignKey('catalog.ResidentialComplex', on_delete=models.PROTECT)
    audience = models.CharField(max_length=20, choices=[('public', 'Public'), ('realtor', 'Realtor'), ('internal', 'Internal')])
    topic = models.CharField(max_length=30, choices=[('complex_info', 'Complex'), ('purchase_terms', 'Terms')])
    published_at = models.DateTimeField()
    valid_from = models.DateTimeField()
    valid_until = models.DateTimeField()
    approved_by = models.CharField(max_length=150)
    approved = models.BooleanField(default=False)
    active = models.BooleanField(default=True)
    checksum = models.CharField(max_length=64)
    embedding_model = models.CharField(max_length=150)
    imported_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=['complex', 'source_id', 'version'], name='knowledge_source_version'),
            models.CheckConstraint(condition=models.Q(valid_until__gt=models.F('valid_from')), name='knowledge_valid_interval'),
        ]


class Chunk(models.Model):
    document = models.ForeignKey(Document, on_delete=models.CASCADE, related_name='chunks')
    position = models.PositiveIntegerField()
    page = models.PositiveIntegerField(null=True)
    content = models.TextField()
    embedding = VectorField(dimensions=768)

    class Meta:
        constraints = [models.UniqueConstraint(fields=['document', 'position'], name='knowledge_chunk_position')]
