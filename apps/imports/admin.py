"""Read-only Django Admin configuration for import batches, jobs, and staged payloads."""

from django.contrib import admin

from apps.imports.models import ImportBatch, ImportJob, ImportStagedFile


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
        "settlements_created",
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
        "settlements_created",
        "error_summary",
        "failure_reason",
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


@admin.register(ImportJob)
class ImportJobAdmin(admin.ModelAdmin):
    """Read-only Django Admin interface inspecting background import jobs."""

    list_display = (
        "id",
        "import_batch",
        "status",
        "current_phase",
        "attempt_count",
        "retry_count",
        "max_attempts",
        "processed_records",
        "worker_id",
        "heartbeat_at",
        "lease_expires_at",
        "created_at",
    )
    list_filter = ("status", "current_phase", "created_at")
    list_select_related = ("import_batch",)
    search_fields = (
        "import_batch__file_name",
        "import_batch__file_hash",
        "worker_id",
        "last_error_code",
    )
    ordering = ("-created_at", "-id")
    readonly_fields = (
        "id",
        "import_batch",
        "status",
        "current_phase",
        "attempt_count",
        "retry_count",
        "max_attempts",
        "execution_token",
        "worker_id",
        "worker_db_pid",
        "worker_db_session_start",
        "processed_records",
        "bytes_processed",
        "available_at",
        "heartbeat_at",
        "lease_expires_at",
        "started_at",
        "completed_at",
        "failure_reason",
        "last_error_code",
        "created_at",
        "updated_at",
    )

    def has_add_permission(self, request) -> bool:
        """Disable manually creating import jobs in Django Admin."""
        return False

    def has_change_permission(self, request, obj=None) -> bool:
        """Disable editing import jobs (including immutable max_attempts) in Django Admin."""
        return False

    def has_delete_permission(self, request, obj=None) -> bool:
        """Disable deleting import jobs in Django Admin."""
        return False


@admin.register(ImportStagedFile)
class ImportStagedFileAdmin(admin.ModelAdmin):
    """Read-only metadata view for staged CSV payloads (never loads binary BYTEA)."""

    list_display = (
        "id",
        "import_batch",
        "file_size",
        "file_hash",
        "created_at",
        "expires_at",
    )
    list_filter = ("created_at", "expires_at")
    list_select_related = ("import_batch",)
    search_fields = ("import_batch__file_name", "file_hash")
    ordering = ("-created_at", "-id")
    exclude = ("file",)
    readonly_fields = (
        "id",
        "import_batch",
        "file_hash",
        "file_size",
        "created_at",
        "expires_at",
    )

    def get_queryset(self, request):
        return super().get_queryset(request).defer("file").select_related("import_batch")

    def has_add_permission(self, request) -> bool:
        """Disable manually creating staged files in Django Admin."""
        return False

    def has_change_permission(self, request, obj=None) -> bool:
        """Disable editing staged files in Django Admin."""
        return False

    def has_delete_permission(self, request, obj=None) -> bool:
        """Disable deleting staged files in Django Admin."""
        return False
