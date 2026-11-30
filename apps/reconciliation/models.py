"""Database models for reconciliation runs and reconciliation result records."""

from decimal import Decimal

from django.conf import settings
from django.db import models

from apps.payments.fields import MonetaryDecimalField
from apps.payments.models import BasePaymentTransaction


class ReconciliationRun(models.Model):
    """Represents a single snapshot-consistent reconciliation execution."""

    class RunStatus(models.TextChoices):
        RUNNING = "RUNNING", "Running"
        COMPLETED = "COMPLETED", "Completed"
        FAILED = "FAILED", "Failed"

    run_status = models.CharField(
        max_length=16,
        choices=RunStatus.choices,
        db_index=True,
    )
    # Indexed via composite ("scope_hash", "run_status") index below; no redundant single-column index.
    scope_hash = models.CharField(max_length=64)
    snapshot_scope = models.JSONField(default=dict)
    is_rerun = models.BooleanField(default=False)
    has_partial_bank_import = models.BooleanField(default=False)
    partial_import_warnings = models.JSONField(default=list, blank=True)
    total_records = models.PositiveIntegerField(default=0)
    matched_count = models.PositiveIntegerField(default=0)
    mismatched_count = models.PositiveIntegerField(default=0)
    business_batch_count = models.PositiveIntegerField(default=0)
    gateway_batch_count = models.PositiveIntegerField(default=0)
    bank_batch_count = models.PositiveIntegerField(default=0)
    error_message = models.TextField(blank=True, default="")
    triggered_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        related_name="reconciliation_runs",
    )
    started_at = models.DateTimeField(auto_now_add=True)
    completed_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        db_table = "reconciliation_runs"
        ordering = ["-started_at", "-id"]
        indexes = [
            models.Index(
                fields=["scope_hash", "run_status"],
                name="recon_run_scope_status_idx",
            ),
            models.Index(
                fields=["-started_at"],
                name="recon_run_started_idx",
            ),
        ]
        constraints = [
            models.UniqueConstraint(
                fields=["run_status"],
                condition=models.Q(run_status="RUNNING"),
                name="uniq_single_active_reconciliation_run",
            ),
            models.CheckConstraint(
                condition=models.Q(run_status__in=["RUNNING", "COMPLETED", "FAILED"]),
                name="chk_recon_run_valid_status",
            ),
            # Arithmetic consistency guard only: actual counter accuracy must be calculated
            # directly from ReconciliationResult rows inside Step 3's atomic transaction.
            models.CheckConstraint(
                condition=models.Q(
                    total_records=models.F("matched_count") + models.F("mismatched_count")
                ),
                name="chk_recon_run_total_equals_sum",
            ),
        ]

    def __str__(self) -> str:
        return f"ReconciliationRun #{self.id} ({self.run_status}, total={self.total_records})"


class ReconciliationResult(models.Model):
    """Stores the per-order or per-settlement output of a ReconciliationRun."""

    class RecordType(models.TextChoices):
        ORDER_TRANSACTION = "ORDER_TRANSACTION", "Order Transaction"
        SETTLEMENT_GROSS = "SETTLEMENT_GROSS", "Settlement Gross"

    class PaymentMatchStatus(models.TextChoices):
        MATCHED = "MATCHED", "Matched"
        AMOUNT_MISMATCH = "AMOUNT_MISMATCH", "Amount Mismatch"
        STATUS_MISMATCH = "STATUS_MISMATCH", "Status Mismatch"
        CURRENCY_MISMATCH = "CURRENCY_MISMATCH", "Currency Mismatch"
        MISSING_IN_BUSINESS = "MISSING_IN_BUSINESS", "Missing in Business"
        MISSING_IN_GATEWAY = "MISSING_IN_GATEWAY", "Missing in Gateway"

    class SettlementMatchStatus(models.TextChoices):
        INCLUDED = "INCLUDED", "Included"
        MISSING_FROM_SETTLEMENT = "MISSING_FROM_SETTLEMENT", "Missing from Settlement"
        SETTLEMENT_AMOUNT_MISMATCH = "SETTLEMENT_AMOUNT_MISMATCH", "Settlement Amount Mismatch"
        SETTLEMENT_CURRENCY_MISMATCH = (
            "SETTLEMENT_CURRENCY_MISMATCH",
            "Settlement Currency Mismatch",
        )
        NOT_CHECKED = "NOT_CHECKED", "Not Checked"

    class ReviewStatus(models.TextChoices):
        NOT_REQUIRED = "NOT_REQUIRED", "Not Required"
        OPEN = "OPEN", "Open"
        INVESTIGATING = "INVESTIGATING", "Investigating"
        RESOLVED = "RESOLVED", "Resolved"

    class ComparisonStage(models.TextChoices):
        PAYMENT = "PAYMENT", "Payment"
        SETTLEMENT = "SETTLEMENT", "Settlement"

    reconciliation_run = models.ForeignKey(
        ReconciliationRun,
        on_delete=models.PROTECT,
        related_name="results",
    )
    record_type = models.CharField(
        max_length=24,
        choices=RecordType.choices,
    )
    order_id = models.CharField(
        max_length=100,
        null=True,
        blank=True,
        db_index=True,
    )
    business_transaction = models.ForeignKey(
        "payments.BusinessTransaction",
        null=True,
        blank=True,
        on_delete=models.PROTECT,
        related_name="reconciliation_results",
    )
    gateway_transaction = models.ForeignKey(
        "payments.GatewayTransaction",
        null=True,
        blank=True,
        on_delete=models.PROTECT,
        related_name="reconciliation_results",
    )
    bank_settlement = models.ForeignKey(
        "payments.BankSettlement",
        null=True,
        blank=True,
        on_delete=models.PROTECT,
        related_name="reconciliation_results",
    )
    payment_match_status = models.CharField(
        max_length=32,
        choices=PaymentMatchStatus.choices,
        null=True,
        blank=True,
    )
    settlement_match_status = models.CharField(
        max_length=36,
        choices=SettlementMatchStatus.choices,
    )
    review_status = models.CharField(
        max_length=16,
        choices=ReviewStatus.choices,
        default=ReviewStatus.NOT_REQUIRED,
        db_index=True,
    )
    comparison_stage = models.CharField(
        max_length=16,
        choices=ComparisonStage.choices,
        null=True,
        blank=True,
    )
    business_amount = MonetaryDecimalField(
        max_digits=12,
        decimal_places=2,
        null=True,
        blank=True,
        allow_zero=True,
        allow_negative=False,
    )
    business_currency = models.CharField(
        max_length=3,
        choices=BasePaymentTransaction.Currency.choices,
        null=True,
        blank=True,
        db_index=True,
    )
    gateway_amount = MonetaryDecimalField(
        max_digits=12,
        decimal_places=2,
        null=True,
        blank=True,
        allow_zero=True,
        allow_negative=False,
    )
    gateway_currency = models.CharField(
        max_length=3,
        choices=BasePaymentTransaction.Currency.choices,
        null=True,
        blank=True,
        db_index=True,
    )
    settlement_item_amount = MonetaryDecimalField(
        max_digits=18,
        decimal_places=2,
        null=True,
        blank=True,
        allow_zero=True,
        allow_negative=False,
    )
    settlement_currency = models.CharField(
        max_length=3,
        choices=BasePaymentTransaction.Currency.choices,
        null=True,
        blank=True,
        db_index=True,
    )
    stage1_amount_difference = MonetaryDecimalField(
        max_digits=12,
        decimal_places=2,
        null=True,
        blank=True,
        allow_zero=True,
        allow_negative=True,
    )
    stage2_amount_difference = MonetaryDecimalField(
        max_digits=18,
        decimal_places=2,
        null=True,
        blank=True,
        allow_zero=True,
        allow_negative=True,
    )
    amount_difference = MonetaryDecimalField(
        max_digits=18,
        decimal_places=2,
        null=True,
        blank=True,
        allow_zero=True,
        allow_negative=True,
    )
    has_partial_bank_import_warning = models.BooleanField(default=False)
    mismatch_reasons = models.JSONField(default=list, blank=True)
    investigation_notes = models.TextField(blank=True, default="")
    investigated_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        on_delete=models.PROTECT,
        related_name="investigated_reconciliation_results",
    )
    investigated_at = models.DateTimeField(null=True, blank=True)
    resolution_notes = models.TextField(blank=True, default="")
    resolved_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        on_delete=models.PROTECT,
        related_name="resolved_reconciliation_results",
    )
    resolved_at = models.DateTimeField(null=True, blank=True)
    reopen_reason = models.TextField(blank=True, default="")
    reopened_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        on_delete=models.PROTECT,
        related_name="reopened_reconciliation_results",
    )
    reopened_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = "reconciliation_results"
        ordering = ["reconciliation_run_id", "id"]
        indexes = [
            models.Index(
                fields=["reconciliation_run", "review_status"],
                name="recon_res_run_review_idx",
            ),
            models.Index(
                fields=["reconciliation_run", "payment_match_status"],
                name="recon_res_run_pay_idx",
            ),
            models.Index(
                fields=["reconciliation_run", "settlement_match_status"],
                name="recon_res_run_stl_idx",
            ),
        ]
        constraints = [
            models.UniqueConstraint(
                fields=["reconciliation_run", "order_id"],
                condition=models.Q(record_type="ORDER_TRANSACTION"),
                name="uniq_recon_result_run_order",
            ),
            models.UniqueConstraint(
                fields=["reconciliation_run", "bank_settlement"],
                condition=models.Q(record_type="SETTLEMENT_GROSS"),
                name="uniq_recon_result_run_settlement",
            ),
            models.CheckConstraint(
                condition=models.Q(record_type__in=["ORDER_TRANSACTION", "SETTLEMENT_GROSS"]),
                name="chk_recon_result_valid_record_type",
            ),
            models.CheckConstraint(
                condition=(
                    models.Q(payment_match_status__isnull=True)
                    | models.Q(
                        payment_match_status__in=[
                            "MATCHED",
                            "AMOUNT_MISMATCH",
                            "STATUS_MISMATCH",
                            "CURRENCY_MISMATCH",
                            "MISSING_IN_BUSINESS",
                            "MISSING_IN_GATEWAY",
                        ]
                    )
                ),
                name="chk_recon_result_valid_pay_status",
            ),
            models.CheckConstraint(
                condition=models.Q(
                    settlement_match_status__in=[
                        "INCLUDED",
                        "MISSING_FROM_SETTLEMENT",
                        "SETTLEMENT_AMOUNT_MISMATCH",
                        "SETTLEMENT_CURRENCY_MISMATCH",
                        "NOT_CHECKED",
                    ]
                ),
                name="chk_recon_result_valid_stl_status",
            ),
            models.CheckConstraint(
                condition=(
                    models.Q(comparison_stage__isnull=True)
                    | models.Q(comparison_stage__in=["PAYMENT", "SETTLEMENT"])
                ),
                name="chk_recon_result_valid_stage",
            ),
            models.CheckConstraint(
                condition=(
                    (
                        models.Q(business_currency__isnull=True)
                        | models.Q(business_currency__in=["INR", "USD"])
                    )
                    & (
                        models.Q(gateway_currency__isnull=True)
                        | models.Q(gateway_currency__in=["INR", "USD"])
                    )
                    & (
                        models.Q(settlement_currency__isnull=True)
                        | models.Q(settlement_currency__in=["INR", "USD"])
                    )
                ),
                name="chk_recon_result_valid_currencies",
            ),
            models.CheckConstraint(
                condition=(
                    (
                        models.Q(business_amount__isnull=True)
                        | models.Q(business_amount__gte=Decimal("0.00"))
                    )
                    & (
                        models.Q(gateway_amount__isnull=True)
                        | models.Q(gateway_amount__gte=Decimal("0.00"))
                    )
                    & (
                        models.Q(settlement_item_amount__isnull=True)
                        | models.Q(settlement_item_amount__gte=Decimal("0.00"))
                    )
                ),
                name="chk_recon_result_nonneg_amounts",
            ),
            models.CheckConstraint(
                condition=(
                    (
                        models.Q(
                            record_type="ORDER_TRANSACTION",
                            order_id__isnull=False,
                            payment_match_status__isnull=False,
                            bank_settlement__isnull=True,
                        )
                        & ~models.Q(order_id="")
                    )
                    | models.Q(
                        record_type="SETTLEMENT_GROSS",
                        bank_settlement__isnull=False,
                        order_id__isnull=True,
                        payment_match_status__isnull=True,
                        business_transaction__isnull=True,
                        gateway_transaction__isnull=True,
                    )
                ),
                name="chk_recon_result_structure",
            ),
            # Strict bidirectional iff equivalence for ORDER_TRANSACTION and SETTLEMENT_GROSS.
            models.CheckConstraint(
                condition=(
                    (
                        models.Q(record_type="ORDER_TRANSACTION", review_status="NOT_REQUIRED")
                        & models.Q(
                            payment_match_status="MATCHED",
                            settlement_match_status__in=["INCLUDED", "NOT_CHECKED"],
                        )
                    )
                    | (
                        models.Q(
                            record_type="ORDER_TRANSACTION",
                            review_status__in=["OPEN", "INVESTIGATING", "RESOLVED"],
                        )
                        & ~models.Q(
                            payment_match_status="MATCHED",
                            settlement_match_status__in=["INCLUDED", "NOT_CHECKED"],
                        )
                    )
                    | (
                        models.Q(record_type="SETTLEMENT_GROSS", review_status="NOT_REQUIRED")
                        & models.Q(settlement_match_status="INCLUDED")
                    )
                    | (
                        models.Q(
                            record_type="SETTLEMENT_GROSS",
                            review_status__in=["OPEN", "INVESTIGATING", "RESOLVED"],
                        )
                        & ~models.Q(settlement_match_status="INCLUDED")
                    )
                ),
                name="chk_recon_result_review_status_equiv",
            ),
            # Constraint 2: Non-exception (NOT_REQUIRED) records must contain zero workflow metadata.
            models.CheckConstraint(
                condition=(
                    ~models.Q(review_status="NOT_REQUIRED")
                    | models.Q(
                        investigated_by__isnull=True,
                        investigated_at__isnull=True,
                        investigation_notes="",
                        resolved_by__isnull=True,
                        resolved_at__isnull=True,
                        resolution_notes="",
                        reopened_by__isnull=True,
                        reopened_at__isnull=True,
                        reopen_reason="",
                    )
                ),
                name="chk_recon_result_not_req_no_workflow",
            ),
            # Constraint 3: Enforce paired actor/timestamp/notes integrity and causal prerequisites.
            models.CheckConstraint(
                condition=(
                    (
                        models.Q(
                            investigated_by__isnull=True,
                            investigated_at__isnull=True,
                            investigation_notes="",
                        )
                        | models.Q(
                            investigated_by__isnull=False,
                            investigated_at__isnull=False,
                        )
                    )
                    & (
                        models.Q(
                            resolved_by__isnull=True,
                            resolved_at__isnull=True,
                            resolution_notes="",
                        )
                        | (
                            models.Q(
                                resolved_by__isnull=False,
                                resolved_at__isnull=False,
                                investigated_by__isnull=False,
                            )
                            & ~models.Q(resolution_notes="")
                        )
                    )
                    & (
                        models.Q(
                            reopened_by__isnull=True,
                            reopened_at__isnull=True,
                            reopen_reason="",
                        )
                        | (
                            models.Q(
                                reopened_by__isnull=False,
                                reopened_at__isnull=False,
                                resolved_by__isnull=False,
                            )
                            & ~models.Q(reopen_reason="")
                        )
                    )
                ),
                name="chk_recon_result_workflow_field_pairs",
            ),
            # Constraint 4: Each ReviewStatus requires its mandatory workflow state; whenever
            # resolved_by IS NOT NULL and review_status != RESOLVED, reopened_by MUST be non-NULL.
            models.CheckConstraint(
                condition=(
                    models.Q(review_status="NOT_REQUIRED")
                    | (
                        models.Q(review_status="OPEN")
                        & (
                            models.Q(investigated_by__isnull=True, resolved_by__isnull=True)
                            | models.Q(reopened_by__isnull=False)
                        )
                    )
                    | (
                        models.Q(review_status="INVESTIGATING", investigated_by__isnull=False)
                        & (
                            models.Q(resolved_by__isnull=True)
                            | models.Q(reopened_by__isnull=False)
                        )
                    )
                    | models.Q(review_status="RESOLVED", resolved_by__isnull=False)
                ),
                name="chk_recon_result_status_requires_metadata",
            ),
        ]

    def __str__(self) -> str:
        target = (
            f"order={self.order_id}"
            if self.record_type == self.RecordType.ORDER_TRANSACTION
            else f"settlement_id={self.bank_settlement_id}"
        )
        return (
            f"ReconciliationResult #{self.id} ({self.record_type}, {target}, "
            f"review={self.review_status})"
        )
