"""Database models for CSV import batch tracking."""

from django.conf import settings
from django.db import models


class ImportBatch(models.Model):
    """Tracks metadata, counts, and status for each CSV import upload."""

    class SourceType(models.TextChoices):
        BUSINESS = "BUSINESS", "Business"
        GATEWAY = "GATEWAY", "Gateway"
        BANK = "BANK", "Bank"

    class ImportStatus(models.TextChoices):
        PROCESSING = "PROCESSING", "Processing"
        COMPLETED = "COMPLETED", "Completed"
        FAILED = "FAILED", "Failed"

    uploaded_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        related_name="import_batches",
    )
    source_type = models.CharField(
        max_length=20,
        choices=SourceType.choices,
    )
    file_name = models.CharField(max_length=255)
    file_hash = models.CharField(max_length=64, db_index=True)
    total_records = models.PositiveIntegerField(default=0)
    successful_records = models.PositiveIntegerField(default=0)
    failed_records = models.PositiveIntegerField(default=0)
    import_status = models.CharField(
        max_length=20,
        choices=ImportStatus.choices,
        default=ImportStatus.PROCESSING,
    )
    uploaded_at = models.DateTimeField(auto_now_add=True, db_index=True)

    class Meta:
        db_table = "import_batches"
        ordering = ["-uploaded_at", "-id"]
        indexes = [
            models.Index(
                fields=["source_type", "import_status"],
                name="imports_source_status_idx",
            ),
        ]
        constraints = [
            models.UniqueConstraint(
                fields=["source_type", "file_hash"],
                condition=models.Q(import_status__in=["PROCESSING", "COMPLETED"]),
                name="imports_unique_active_or_completed_file",
            ),
            models.CheckConstraint(
                condition=models.Q(source_type__in=["BUSINESS", "GATEWAY", "BANK"]),
                name="imports_valid_source_type",
            ),
            models.CheckConstraint(
                condition=models.Q(import_status__in=["PROCESSING", "COMPLETED", "FAILED"]),
                name="imports_valid_import_status",
            ),
            models.CheckConstraint(
                condition=models.Q(
                    total_records__gte=(
                        models.F("successful_records") + models.F("failed_records")
                    )
                ),
                name="imports_valid_record_totals",
            ),
        ]

    @property
    def is_eligible_for_reconciliation(self) -> bool:
        """Return True only when processing finished and at least one record succeeded."""
        return (
            self.import_status == self.ImportStatus.COMPLETED
            and self.successful_records >= 1
        )

    def __str__(self) -> str:
        return f"Batch #{self.id} ({self.source_type} - {self.import_status})"
