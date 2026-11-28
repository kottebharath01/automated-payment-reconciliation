"""Read-only Django Admin configuration for import batches."""

from django.contrib import admin

from apps.imports.models import ImportBatch


@admin.register(ImportBatch)
class ImportBatchAdmin(admin.ModelAdmin):
    """Read-only Django Admin interface preserving import batch history."""

    list_display = (
        "id",
        "source_type",
        "file_name",
        "import_status",
        "total_records",
        "successful_records",
        "failed_records",
        "uploaded_by",
        "uploaded_at",
    )
    list_filter = ("source_type", "import_status", "uploaded_at")
    search_fields = ("file_name", "file_hash", "uploaded_by__username")
    ordering = ("-uploaded_at", "-id")
    readonly_fields = (
        "id",
        "uploaded_by",
        "source_type",
        "file_name",
        "file_hash",
        "total_records",
        "successful_records",
        "failed_records",
        "import_status",
        "uploaded_at",
    )

    def has_add_permission(self, request) -> bool:
        """Disable manually creating import batches in Django Admin."""
        return False

    def has_change_permission(self, request, obj=None) -> bool:
        """Disable editing import batches in Django Admin."""
        return False

    def has_delete_permission(self, request, obj=None) -> bool:
        """Disable deleting import batches in Django Admin."""
        return False
