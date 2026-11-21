from django.contrib import admin
from django.db import transaction

from .models import Document


@admin.register(Document)
class DocumentAdmin(admin.ModelAdmin):
    list_display = ('title', 'version', 'complex', 'audience', 'approved', 'active', 'valid_until')
    list_filter = ('complex', 'audience', 'approved', 'active')
    readonly_fields = tuple(f.name for f in Document._meta.fields if f.name not in {'approved', 'active'})

    def has_add_permission(self, request):
        return False

    def has_delete_permission(self, request, obj=None):
        return False

    def save_model(self, request, obj, form, change):
        with transaction.atomic():
            type(obj.complex).objects.select_for_update().get(pk=obj.complex_id)
            if obj.approved and obj.active:
                Document.objects.filter(complex_id=obj.complex_id, source_id=obj.source_id).exclude(pk=obj.pk).update(active=False)
            super().save_model(request, obj, form, change)
