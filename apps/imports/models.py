"""Database models for CSV import batch tracking, queued jobs, and staged payloads."""

import re

from django.conf import settings
from django.core.exceptions import ValidationError as DjangoValidationError
from django.db import models, router
from django.utils import timezone

DEFAULT_IMPORT_JOB_MAX_ATTEMPTS = 3
MAX_IMPORT_STAGED_FILE_SIZE_BYTES = 10 * 1024 * 1024  # 10 MB
SHA256_HEX_PATTERN = re.compile(r"^[0-9a-f]{64}$")
_DEFERRED_MAX_ATTEMPTS = object()


class ImmutableJobConfigurationError(DjangoValidationError):
    """Raised when attempting to modify immutable ImportJob configuration fields."""


def get_default_import_job_max_attempts() -> int:
    """Return validated initial retry attempt ceiling from runtime settings."""
    configured = int(
        getattr(settings, "IMPORT_JOB_MAX_ATTEMPTS", DEFAULT_IMPORT_JOB_MAX_ATTEMPTS)
    )
    if configured < 1:
        raise ValueError("IMPORT_JOB_MAX_ATTEMPTS must be at least 1.")
    return configured


class ImportBatch(models.Model):
    """Tracks metadata, counts, and status for each CSV import upload."""

    class SourceType(models.TextChoices):
        BUSINESS = "BUSINESS", "Business"
        GATEWAY = "GATEWAY", "Gateway"
        BANK = "BANK", "Bank"

    class ImportStatus(models.TextChoices):
        QUEUED = "QUEUED", "Queued"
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
    settlements_created = models.PositiveIntegerField(default=0)
    error_summary = models.JSONField(default=list, blank=True)
    failure_reason = models.CharField(max_length=500, blank=True, default="")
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
                condition=models.Q(
                    import_status__in=["QUEUED", "PROCESSING", "COMPLETED"]
                ),
                name="imports_unique_active_or_completed_file",
            ),
            models.CheckConstraint(
                condition=models.Q(source_type__in=["BUSINESS", "GATEWAY", "BANK"]),
                name="imports_valid_source_type",
            ),
            models.CheckConstraint(
                condition=models.Q(
                    import_status__in=["QUEUED", "PROCESSING", "COMPLETED", "FAILED"]
                ),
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


class ImportJobQuerySet(models.QuerySet):
    """QuerySet enforcing immutability of ImportJob.max_attempts across bulk ORM paths."""

    def _reject_max_attempts_mutation(self, *, operation: str) -> None:
        raise ImmutableJobConfigurationError(
            f"ImportJob.max_attempts is immutable after creation; {operation} cannot modify it."
        )

    def update(self, **kwargs):
        if "max_attempts" in kwargs:
            self._reject_max_attempts_mutation(operation="QuerySet.update()")
        return super().update(**kwargs)

    async def aupdate(self, **kwargs):
        if "max_attempts" in kwargs:
            self._reject_max_attempts_mutation(operation="QuerySet.aupdate()")
        return await super().aupdate(**kwargs)

    def bulk_update(self, objs, fields, batch_size=None):
        if fields is not None and "max_attempts" in set(fields):
            self._reject_max_attempts_mutation(operation="QuerySet.bulk_update()")
        return super().bulk_update(objs, fields, batch_size=batch_size)

    async def abulk_update(self, objs, fields, batch_size=None):
        if fields is not None and "max_attempts" in set(fields):
            self._reject_max_attempts_mutation(operation="QuerySet.abulk_update()")
        return await super().abulk_update(objs, fields, batch_size=batch_size)

    def bulk_create(
        self,
        objs,
        batch_size=None,
        ignore_conflicts=False,
        update_conflicts=False,
        update_fields=None,
        unique_fields=None,
    ):
        if update_fields is not None and "max_attempts" in set(update_fields):
            self._reject_max_attempts_mutation(
                operation="QuerySet.bulk_create(update_conflicts=True)"
            )
        return super().bulk_create(
            objs,
            batch_size=batch_size,
            ignore_conflicts=ignore_conflicts,
            update_conflicts=update_conflicts,
            update_fields=update_fields,
            unique_fields=unique_fields,
        )

    async def abulk_create(
        self,
        objs,
        batch_size=None,
        ignore_conflicts=False,
        update_conflicts=False,
        update_fields=None,
        unique_fields=None,
    ):
        if update_fields is not None and "max_attempts" in set(update_fields):
            self._reject_max_attempts_mutation(
                operation="QuerySet.abulk_create(update_conflicts=True)"
            )
        return await super().abulk_create(
            objs,
            batch_size=batch_size,
            ignore_conflicts=ignore_conflicts,
            update_conflicts=update_conflicts,
            update_fields=update_fields,
            unique_fields=unique_fields,
        )


ImportJobManager = models.Manager.from_queryset(ImportJobQuerySet)


class ImportJob(models.Model):
    """Execution queue, lease, heartbeat, and retry state for an ImportBatch."""

    objects = ImportJobManager()

    class JobStatus(models.TextChoices):
        QUEUED = "QUEUED", "Queued"
        PROCESSING = "PROCESSING", "Processing"
        COMPLETED = "COMPLETED", "Completed"
        FAILED = "FAILED", "Failed"

    class Phase(models.TextChoices):
        QUEUED = "QUEUED", "Queued"
        VALIDATING_PAYLOAD = "VALIDATING_PAYLOAD", "Validating payload"
        PARSING_AND_INGESTING = "PARSING_AND_INGESTING", "Parsing and ingesting"
        FINALIZING = "FINALIZING", "Finalizing"
        COMPLETED = "COMPLETED", "Completed"
        FAILED = "FAILED", "Failed"

    import_batch = models.OneToOneField(
        ImportBatch,
        on_delete=models.PROTECT,
        related_name="job",
    )
    status = models.CharField(
        max_length=20,
        choices=JobStatus.choices,
        default=JobStatus.QUEUED,
    )
    attempt_count = models.PositiveIntegerField(default=0)
    retry_count = models.PositiveIntegerField(default=0)
    max_attempts = models.PositiveIntegerField(default=get_default_import_job_max_attempts)
    execution_token = models.UUIDField(null=True, blank=True)
    worker_id = models.CharField(max_length=128, blank=True, default="")
    worker_db_pid = models.IntegerField(null=True, blank=True)
    worker_db_session_start = models.DateTimeField(null=True, blank=True)
    current_phase = models.CharField(
        max_length=32,
        choices=Phase.choices,
        default=Phase.QUEUED,
    )
    processed_records = models.PositiveIntegerField(default=0)
    bytes_processed = models.BigIntegerField(default=0)
    available_at = models.DateTimeField(default=timezone.now, db_index=True)
    heartbeat_at = models.DateTimeField(null=True, blank=True)
    lease_expires_at = models.DateTimeField(null=True, blank=True, db_index=True)
    started_at = models.DateTimeField(null=True, blank=True)
    completed_at = models.DateTimeField(null=True, blank=True)
    failure_reason = models.CharField(max_length=500, blank=True, default="")
    last_error_code = models.CharField(max_length=64, blank=True, default="")
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "import_jobs"
        ordering = ["available_at", "id"]
        indexes = [
            models.Index(
                fields=["available_at", "id"],
                condition=models.Q(status="QUEUED"),
                name="import_jobs_claimable_idx",
            ),
            models.Index(
                fields=["lease_expires_at", "id"],
                condition=models.Q(status="PROCESSING"),
                name="import_jobs_expired_lease_idx",
            ),
        ]
        constraints = [
            models.CheckConstraint(
                condition=models.Q(
                    status__in=["QUEUED", "PROCESSING", "COMPLETED", "FAILED"]
                ),
                name="import_jobs_valid_status",
            ),
            models.CheckConstraint(
                condition=models.Q(
                    current_phase__in=[
                        "QUEUED",
                        "VALIDATING_PAYLOAD",
                        "PARSING_AND_INGESTING",
                        "FINALIZING",
                        "COMPLETED",
                        "FAILED",
                    ]
                ),
                name="import_jobs_valid_phase",
            ),
            models.CheckConstraint(
                condition=models.Q(max_attempts__gte=1),
                name="import_jobs_valid_max_attempts",
            ),
            models.CheckConstraint(
                condition=models.Q(attempt_count__lte=models.F("max_attempts")),
                name="import_jobs_attempt_within_max",
            ),
            models.CheckConstraint(
                condition=models.Q(bytes_processed__gte=0),
                name="import_jobs_nonneg_bytes",
            ),
            models.CheckConstraint(
                condition=(
                    models.Q(
                        status="QUEUED",
                        attempt_count=models.F("retry_count"),
                        retry_count__lt=models.F("max_attempts"),
                    )
                    | models.Q(
                        status__in=["PROCESSING", "COMPLETED"],
                        attempt_count__gte=1,
                        attempt_count=models.F("retry_count") + 1,
                    )
                    | models.Q(
                        status="FAILED",
                        attempt_count=models.F("retry_count"),
                        retry_count__lt=models.F("max_attempts"),
                    )
                    | models.Q(
                        status="FAILED",
                        attempt_count__gte=1,
                        attempt_count=models.F("retry_count") + 1,
                    )
                ),
                name="import_jobs_valid_retry_counters",
            ),
            models.CheckConstraint(
                condition=(
                    ~models.Q(status="PROCESSING")
                    | (
                        models.Q(execution_token__isnull=False)
                        & models.Q(lease_expires_at__isnull=False)
                    )
                ),
                name="import_jobs_processing_has_token",
            ),
        ]

    def __init__(self, *args, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        if not hasattr(self, "_persisted_max_attempts"):
            self._persisted_max_attempts = (
                None if self._state.adding else self.max_attempts
            )

    @classmethod
    def from_db(cls, db, field_names, values):
        instance = super().from_db(db, field_names, values)
        if "max_attempts" in field_names:
            instance._persisted_max_attempts = values[field_names.index("max_attempts")]
        else:
            instance._persisted_max_attempts = _DEFERRED_MAX_ATTEMPTS
        return instance

    def refresh_from_db(self, using=None, fields=None, from_queryset=None) -> None:
        super().refresh_from_db(using=using, fields=fields, from_queryset=from_queryset)
        if fields is None or "max_attempts" in fields:
            self._persisted_max_attempts = self.max_attempts

    def save(self, *args, **kwargs) -> None:
        was_adding = self._state.adding
        force_update = bool(kwargs.get("force_update", False))
        force_insert = bool(kwargs.get("force_insert", False))
        update_fields = kwargs.get("update_fields")
        update_field_set = set(update_fields) if update_fields is not None else None

        if update_field_set is not None and "max_attempts" in update_field_set:
            if not was_adding or force_update:
                raise ImmutableJobConfigurationError(
                    "ImportJob.max_attempts is immutable after creation and cannot be included in update_fields."
                )

        existing_max = None
        if not was_adding:
            persisted_max = getattr(self, "_persisted_max_attempts", _DEFERRED_MAX_ATTEMPTS)
            if persisted_max is _DEFERRED_MAX_ATTEMPTS:
                if (
                    "max_attempts" not in self.get_deferred_fields()
                    and update_field_set is None
                ):
                    raise ImmutableJobConfigurationError(
                        "ImportJob.max_attempts is immutable after creation and cannot be saved from a deferred state without explicit update_fields."
                    )
            elif persisted_max is not None and self.max_attempts != persisted_max:
                raise ImmutableJobConfigurationError(
                    "ImportJob.max_attempts is immutable after creation and cannot be modified."
                )
        elif force_update or (self.pk is not None and not force_insert):
            # A newly constructed instance with an existing PK can update an existing DB row via
            # force_update=True or Django's pk_set UPDATE fallback unless force_insert=True.
            using = (
                kwargs.get("using")
                or (args[2] if len(args) > 2 else None)
                or router.db_for_write(self.__class__, instance=self)
            )
            existing_max = (
                ImportJob.objects.using(using)
                .filter(pk=self.pk)
                .values_list("max_attempts", flat=True)
                .first()
            )
            if existing_max is not None:
                self._persisted_max_attempts = existing_max
                if update_field_set is None or "max_attempts" in update_field_set:
                    raise ImmutableJobConfigurationError(
                        "ImportJob.max_attempts is immutable after creation; cannot update an existing ImportJob row via an unpersisted instance without explicit update_fields excluding max_attempts."
                    )

        super().save(*args, **kwargs)
        if was_adding:
            self._persisted_max_attempts = (
                existing_max if existing_max is not None else self.max_attempts
            )

    def __str__(self) -> str:
        return (
            f"ImportJob #{self.id} (batch={self.import_batch_id}, "
            f"status={self.status}, attempt={self.attempt_count}/{self.max_attempts})"
        )


class ImportStagedFile(models.Model):
    """Stores validated UTF-8 CSV bytes for asynchronous worker processing."""

    import_batch = models.OneToOneField(
        ImportBatch,
        on_delete=models.PROTECT,
        related_name="staged_file",
    )
    file = models.BinaryField()
    file_hash = models.CharField(max_length=64)
    file_size = models.PositiveIntegerField()
    created_at = models.DateTimeField(auto_now_add=True)
    expires_at = models.DateTimeField(db_index=True)

    class Meta:
        db_table = "import_staged_files"
        ordering = ["created_at", "id"]
        constraints = [
            models.CheckConstraint(
                condition=models.Q(
                    file_size__gte=1,
                    file_size__lte=MAX_IMPORT_STAGED_FILE_SIZE_BYTES,
                ),
                name="import_staged_valid_size",
            ),
            models.CheckConstraint(
                condition=models.Q(
                    file_size=models.Func(
                        models.F("file"),
                        function="octet_length",
                        output_field=models.PositiveIntegerField(),
                    )
                ),
                name="import_staged_size_matches_payload",
            ),
            models.CheckConstraint(
                condition=models.Q(file_hash__regex=r"^[0-9a-f]{64}$"),
                name="import_staged_valid_hash",
            ),
        ]

    def clean(self) -> None:
        """
        Validate staged file size, hex SHA-256 format, and stored payload length.

        Note: Validating SHA-256 format and byte length does not verify that `file_hash`
        matches the cryptographic digest of `file`; worker execution must perform full
        SHA-256 verification before parsing.
        """
        super().clean()
        errors: dict[str, list[str]] = {}
        payload_bytes = bytes(self.file) if self.file is not None else b""
        if self.file_size is None or self.file_size < 1 or self.file_size > MAX_IMPORT_STAGED_FILE_SIZE_BYTES:
            errors["file_size"] = [
                f"file_size must be between 1 and {MAX_IMPORT_STAGED_FILE_SIZE_BYTES} bytes."
            ]
        elif len(payload_bytes) != self.file_size:
            errors["file_size"] = [
                f"file_size ({self.file_size}) does not match payload byte length ({len(payload_bytes)})."
            ]

        if not isinstance(self.file_hash, str) or not SHA256_HEX_PATTERN.fullmatch(self.file_hash):
            errors["file_hash"] = ["file_hash must be a valid 64-character lowercase hexadecimal SHA-256 digest."]

        if errors:
            raise DjangoValidationError(errors)

    def __str__(self) -> str:
        return f"StagedFile #{self.id} (batch={self.import_batch_id}, bytes={self.file_size})"
