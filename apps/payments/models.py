"""Database models for Business and Gateway payment transactions."""

from datetime import date, datetime
from decimal import Decimal

from django.conf import settings
from django.core.exceptions import ValidationError as DjangoValidationError
from django.db import models

from apps.imports.models import ImportBatch
from apps.imports.validators import CsvValidationError, validate_settlement_date
from apps.payments.fields import MonetaryDecimalField
from apps.payments.validators import (
    validate_import_batch_eligibility,
    validate_monetary_amount,
    validate_payment_currency,
    validate_payment_datetime,
    validate_transaction_identifier,
    validate_transaction_status,
)


class ImmutableSourceRecordError(DjangoValidationError):
    """Raised when attempting to update or delete a persisted source financial record."""


class ImmutableSourceQuerySet(models.QuerySet):
    """
    QuerySet blocking persisted-row mutations on immutable financial source models.

    Application-level Django ORM guard only: protects ORM, API, and Admin code paths
    without adding database triggers or tables. Raw SQL or direct privileged database
    modifications bypass Python/ORM protections (acknowledged V1 limitation).
    """

    def _raise_immutable(self, operation: str) -> None:
        raise ImmutableSourceRecordError(
            f"{self.model.__name__} records are immutable after creation; "
            f"{operation} is not permitted."
        )

    def update(self, **kwargs):
        self._raise_immutable("QuerySet.update()")

    async def aupdate(self, **kwargs):
        self._raise_immutable("QuerySet.aupdate()")

    def delete(self):
        self._raise_immutable("QuerySet.delete()")

    async def adelete(self):
        self._raise_immutable("QuerySet.adelete()")

    def bulk_update(self, objs, fields, batch_size=None):
        self._raise_immutable("QuerySet.bulk_update()")

    async def abulk_update(self, objs, fields, batch_size=None):
        self._raise_immutable("QuerySet.abulk_update()")

    def _validate_bulk_create_args(
        self,
        *,
        update_conflicts: bool,
        update_fields,
        unique_fields,
    ) -> None:
        if update_conflicts or update_fields is not None or unique_fields is not None:
            self._raise_immutable("QuerySet.bulk_create(update_conflicts=True)")

    def bulk_create(
        self,
        objs,
        batch_size=None,
        ignore_conflicts=False,
        update_conflicts=False,
        update_fields=None,
        unique_fields=None,
    ):
        self._validate_bulk_create_args(
            update_conflicts=update_conflicts,
            update_fields=update_fields,
            unique_fields=unique_fields,
        )
        return super().bulk_create(
            objs,
            batch_size=batch_size,
            ignore_conflicts=ignore_conflicts,
            update_conflicts=False,
            update_fields=None,
            unique_fields=None,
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
        self._validate_bulk_create_args(
            update_conflicts=update_conflicts,
            update_fields=update_fields,
            unique_fields=unique_fields,
        )
        return await super().abulk_create(
            objs,
            batch_size=batch_size,
            ignore_conflicts=ignore_conflicts,
            update_conflicts=False,
            update_fields=None,
            unique_fields=None,
        )


ImmutableSourceManager = models.Manager.from_queryset(ImmutableSourceQuerySet)


class ImmutableSourceModelMixin(models.Model):
    """
    Mixin enforcing creation-only persistence via Django ORM model methods.

    Permits initial inserts (`_state.adding=True`) and rejects any `save()`,
    `save(update_fields=...)`, `save(force_update=True)`, or `delete()` on already
    persisted records. Raw SQL or direct database access bypasses this ORM layer.
    """

    class Meta:
        abstract = True

    def save(self, *args, **kwargs) -> None:
        if not self._state.adding or kwargs.get("force_update", False):
            raise ImmutableSourceRecordError(
                f"{self.__class__.__name__} records are immutable after creation and "
                "cannot be updated."
            )
        if self.pk is not None:
            kwargs.setdefault("force_insert", True)
        super().save(*args, **kwargs)

    def delete(self, using=None, keep_parents=False):
        raise ImmutableSourceRecordError(
            f"{self.__class__.__name__} records are immutable after creation and "
            "cannot be deleted."
        )


class BasePaymentTransaction(ImmutableSourceModelMixin, models.Model):
    """Abstract base model sharing common payment transaction columns and validation."""

    objects = ImmutableSourceManager()

    class Currency(models.TextChoices):
        INR = "INR", "INR"
        USD = "USD", "USD"

    class PaymentStatus(models.TextChoices):
        SUCCESS = "SUCCESS", "Success"
        FAILED = "FAILED", "Failed"
        PENDING = "PENDING", "Pending"

    EXPECTED_IMPORT_SOURCE_TYPE: str = ""
    TRANSACTION_ID_FIELD_NAME: str = ""

    order_id = models.CharField(max_length=100, unique=True)
    amount = MonetaryDecimalField(max_digits=12, decimal_places=2)
    currency = models.CharField(max_length=3, choices=Currency.choices)
    payment_status = models.CharField(max_length=20, choices=PaymentStatus.choices)
    transaction_date = models.DateTimeField(db_index=True)
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="created_%(class)ss",
    )
    created_at = models.DateTimeField(auto_now_add=True, db_index=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        abstract = True

    def _validate_domain_invariants(self, *, allow_processing_batch: bool = False) -> None:
        """Validate identifiers, amount, currency, status, datetime, and batch invariants."""
        super().clean()
        errors: dict[str, list[str]] = {}

        if self.TRANSACTION_ID_FIELD_NAME:
            try:
                cleaned_txn_id = validate_transaction_identifier(
                    getattr(self, self.TRANSACTION_ID_FIELD_NAME),
                    field_name=self.TRANSACTION_ID_FIELD_NAME,
                )
                setattr(self, self.TRANSACTION_ID_FIELD_NAME, cleaned_txn_id)
            except DjangoValidationError as exc:
                errors[self.TRANSACTION_ID_FIELD_NAME] = exc.messages

        try:
            self.order_id = validate_transaction_identifier(
                self.order_id,
                field_name="order_id",
            )
        except DjangoValidationError as exc:
            errors["order_id"] = exc.messages

        try:
            self.amount = validate_monetary_amount(
                self.amount,
                field_name="amount",
                allow_zero=False,
                allow_negative=False,
            )
        except DjangoValidationError as exc:
            errors["amount"] = exc.messages

        try:
            self.currency = validate_payment_currency(self.currency)
        except DjangoValidationError as exc:
            errors["currency"] = exc.messages

        try:
            self.payment_status = validate_transaction_status(self.payment_status)
        except DjangoValidationError as exc:
            errors["payment_status"] = exc.messages

        try:
            self.transaction_date = validate_payment_datetime(
                self.transaction_date,
                field_name="transaction_date",
            )
        except DjangoValidationError as exc:
            errors["transaction_date"] = exc.messages

        import_batch = getattr(self, "import_batch", None)
        if allow_processing_batch:
            if import_batch is None:
                errors["import_batch"] = ["An active PROCESSING ImportBatch is required."]
            elif self.EXPECTED_IMPORT_SOURCE_TYPE:
                if import_batch.source_type != self.EXPECTED_IMPORT_SOURCE_TYPE:
                    errors["import_batch"] = [
                        f"ImportBatch #{import_batch.id} has source_type '{import_batch.source_type}', "
                        f"expected '{self.EXPECTED_IMPORT_SOURCE_TYPE}'."
                    ]
                elif import_batch.import_status != ImportBatch.ImportStatus.PROCESSING:
                    errors["import_batch"] = [
                        f"ImportBatch #{import_batch.id} (status={import_batch.import_status}) "
                        "must be PROCESSING for deferred-eligibility import."
                    ]
        elif import_batch is not None and self.EXPECTED_IMPORT_SOURCE_TYPE:
            try:
                validate_import_batch_eligibility(
                    import_batch,
                    expected_source_type=self.EXPECTED_IMPORT_SOURCE_TYPE,
                )
            except DjangoValidationError as exc:
                errors["import_batch"] = exc.messages

        if errors:
            raise DjangoValidationError(errors)

    def clean(self) -> None:
        """Run full domain validation for identifiers, amount, currency, status, date, and batch."""
        self._validate_domain_invariants(allow_processing_batch=False)

    def full_clean_for_processing_batch(self) -> None:
        """
        Enforce all field, required-batch, and BasePaymentTransaction.clean() domain
        invariants without redundant DB lookups while deferring COMPLETED-batch
        eligibility during active CSV import.

        Excludes FK existence queries (`import_batch`, `created_by`) and Django's SQL
        `CheckConstraint.validate()` queries (`validate_constraints()`); all DB CHECK,
        UNIQUE, and FK constraints remain enforced by PostgreSQL on `save()`.
        """
        errors: dict[str, list[str]] = {}
        try:
            self.clean_fields(exclude={"import_batch", "created_by"})
        except DjangoValidationError as exc:
            errors.update(exc.message_dict)

        if self.import_batch_id is None:
            errors["import_batch"] = ["An active PROCESSING ImportBatch is required."]

        try:
            self._validate_domain_invariants(allow_processing_batch=True)
        except DjangoValidationError as exc:
            errors.update(exc.message_dict)

        if errors:
            raise DjangoValidationError(errors)


class BusinessTransaction(BasePaymentTransaction):
    """Represents a merchant/business order payment transaction (one per order_id)."""

    EXPECTED_IMPORT_SOURCE_TYPE = ImportBatch.SourceType.BUSINESS
    TRANSACTION_ID_FIELD_NAME = "business_transaction_id"

    business_transaction_id = models.CharField(max_length=100, unique=True)
    import_batch = models.ForeignKey(
        "imports.ImportBatch",
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="business_transactions",
    )

    class Meta:
        db_table = "business_transactions"
        ordering = ["-transaction_date", "-id"]
        indexes = [
            models.Index(
                fields=["currency", "payment_status"],
                name="payments_bus_curr_status_idx",
            ),
            models.Index(
                fields=["import_batch", "payment_status"],
                name="payments_bus_batch_status_idx",
            ),
        ]
        constraints = [
            models.CheckConstraint(
                condition=models.Q(amount__gt=Decimal("0.00")),
                name="payments_bus_txn_valid_amount",
            ),
            models.CheckConstraint(
                condition=models.Q(currency__in=["INR", "USD"]),
                name="payments_bus_txn_valid_currency",
            ),
            models.CheckConstraint(
                condition=models.Q(payment_status__in=["SUCCESS", "FAILED", "PENDING"]),
                name="payments_bus_txn_valid_status",
            ),
            models.CheckConstraint(
                condition=~models.Q(order_id=""),
                name="payments_bus_txn_non_empty_order_id",
            ),
            models.CheckConstraint(
                condition=~models.Q(business_transaction_id=""),
                name="payments_bus_txn_non_empty_txn_id",
            ),
        ]

    def __str__(self) -> str:
        return (
            f"BusinessTxn {self.business_transaction_id} "
            f"(order={self.order_id}, {self.currency} {self.amount})"
        )


class GatewayTransaction(BasePaymentTransaction):
    """Represents a payment gateway transaction record (one per order_id)."""

    EXPECTED_IMPORT_SOURCE_TYPE = ImportBatch.SourceType.GATEWAY
    TRANSACTION_ID_FIELD_NAME = "gateway_transaction_id"

    gateway_transaction_id = models.CharField(max_length=100, unique=True)
    import_batch = models.ForeignKey(
        "imports.ImportBatch",
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="gateway_transactions",
    )

    class Meta:
        db_table = "gateway_transactions"
        ordering = ["-transaction_date", "-id"]
        indexes = [
            models.Index(
                fields=["currency", "payment_status"],
                name="payments_gw_curr_status_idx",
            ),
            models.Index(
                fields=["import_batch", "payment_status"],
                name="payments_gw_batch_status_idx",
            ),
        ]
        constraints = [
            models.CheckConstraint(
                condition=models.Q(amount__gt=Decimal("0.00")),
                name="payments_gw_txn_valid_amount",
            ),
            models.CheckConstraint(
                condition=models.Q(currency__in=["INR", "USD"]),
                name="payments_gw_txn_valid_currency",
            ),
            models.CheckConstraint(
                condition=models.Q(payment_status__in=["SUCCESS", "FAILED", "PENDING"]),
                name="payments_gw_txn_valid_status",
            ),
            models.CheckConstraint(
                condition=~models.Q(order_id=""),
                name="payments_gw_txn_non_empty_order_id",
            ),
            models.CheckConstraint(
                condition=~models.Q(gateway_transaction_id=""),
                name="payments_gw_txn_non_empty_txn_id",
            ),
        ]

    def __str__(self) -> str:
        return (
            f"GatewayTxn {self.gateway_transaction_id} "
            f"(order={self.order_id}, {self.currency} {self.amount})"
        )


class BankSettlement(ImmutableSourceModelMixin, models.Model):
    """Represents a bank settlement payout header grouped by unique settlement_reference."""

    objects = ImmutableSourceManager()

    settlement_reference = models.CharField(max_length=100, unique=True)
    settlement_date = models.DateField(db_index=True)
    currency = models.CharField(
        max_length=3,
        choices=BasePaymentTransaction.Currency.choices,
    )
    gross_amount = MonetaryDecimalField(max_digits=12, decimal_places=2)
    fee_amount = MonetaryDecimalField(max_digits=12, decimal_places=2, allow_zero=True)
    refund_amount = MonetaryDecimalField(max_digits=12, decimal_places=2, allow_zero=True)
    adjustment_amount = MonetaryDecimalField(
        max_digits=12,
        decimal_places=2,
        allow_zero=True,
        allow_negative=True,
    )
    net_amount = MonetaryDecimalField(
        max_digits=12,
        decimal_places=2,
        allow_zero=True,
        allow_negative=True,
    )
    import_batch = models.ForeignKey(
        "imports.ImportBatch",
        on_delete=models.PROTECT,
        related_name="bank_settlements",
    )
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        related_name="created_bank_settlements",
    )
    created_at = models.DateTimeField(auto_now_add=True, db_index=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "bank_settlements"
        ordering = ["-settlement_date", "-id"]
        indexes = [
            models.Index(
                fields=["currency", "settlement_date"],
                name="payments_bank_curr_date_idx",
            ),
            models.Index(
                fields=["import_batch", "currency"],
                name="payments_bank_batch_curr_idx",
            ),
        ]
        constraints = [
            models.CheckConstraint(
                condition=models.Q(currency__in=["INR", "USD"]),
                name="payments_bank_settle_valid_currency",
            ),
            models.CheckConstraint(
                condition=~models.Q(settlement_reference=""),
                name="payments_bank_settle_non_empty_ref",
            ),
            models.CheckConstraint(
                condition=models.Q(gross_amount__gt=Decimal("0.00")),
                name="payments_bank_settle_pos_gross",
            ),
            models.CheckConstraint(
                condition=models.Q(fee_amount__gte=Decimal("0.00")),
                name="payments_bank_settle_nonneg_fee",
            ),
            models.CheckConstraint(
                condition=models.Q(refund_amount__gte=Decimal("0.00")),
                name="payments_bank_settle_nonneg_refund",
            ),
            models.CheckConstraint(
                condition=models.Q(
                    net_amount=(
                        models.F("gross_amount")
                        - models.F("fee_amount")
                        - models.F("refund_amount")
                        + models.F("adjustment_amount")
                    )
                ),
                name="payments_bank_settle_valid_net_formula",
            ),
        ]

    def clean(self) -> None:
        """Validate reference, settlement_date, currency, amounts, formula, and BANK batch."""
        super().clean()
        errors: dict[str, list[str]] = {}

        try:
            self.settlement_reference = validate_transaction_identifier(
                self.settlement_reference,
                field_name="settlement_reference",
            )
        except DjangoValidationError as exc:
            errors["settlement_reference"] = exc.messages

        if isinstance(self.settlement_date, datetime):
            errors["settlement_date"] = ["settlement_date must be a YYYY-MM-DD date, not datetime."]
        elif isinstance(self.settlement_date, str):
            try:
                self.settlement_date = validate_settlement_date(self.settlement_date)
            except CsvValidationError as exc:
                errors["settlement_date"] = [exc.message]
        elif not isinstance(self.settlement_date, date):
            errors["settlement_date"] = ["settlement_date must be a valid YYYY-MM-DD date."]

        try:
            self.currency = validate_payment_currency(self.currency)
        except DjangoValidationError as exc:
            errors["currency"] = exc.messages

        amount_specs = (
            ("gross_amount", False, False),
            ("fee_amount", True, False),
            ("refund_amount", True, False),
            ("adjustment_amount", True, True),
            ("net_amount", True, True),
        )
        for field_name, allow_zero, allow_negative in amount_specs:
            try:
                validated = validate_monetary_amount(
                    getattr(self, field_name),
                    field_name=field_name,
                    allow_zero=allow_zero,
                    allow_negative=allow_negative,
                )
                setattr(self, field_name, validated)
            except DjangoValidationError as exc:
                errors[field_name] = exc.messages

        if not any(f in errors for f, _, _ in amount_specs):
            expected_net = (
                self.gross_amount
                - self.fee_amount
                - self.refund_amount
                + self.adjustment_amount
            )
            if self.net_amount != expected_net:
                errors["net_amount"] = [
                    f"net_amount ({self.net_amount:.2f}) does not match expected formula value "
                    f"({expected_net:.2f})."
                ]

        if self.import_batch_id is not None:
            batch = self.import_batch
            if batch.source_type != ImportBatch.SourceType.BANK:
                errors["import_batch"] = [
                    f"ImportBatch #{batch.id} has source_type '{batch.source_type}', expected 'BANK'."
                ]
            elif batch.import_status == ImportBatch.ImportStatus.FAILED:
                errors["import_batch"] = [
                    f"ImportBatch #{batch.id} is FAILED and cannot hold settlements."
                ]

        if errors:
            raise DjangoValidationError(errors)

    def full_clean_for_import(self) -> None:
        """
        Enforce all field, required-FK, and domain rules without redundant DB lookups.

        Excludes FK existence queries (`import_batch`, `created_by`), DB uniqueness
        checks, and Django's SQL `CheckConstraint.validate()` queries; all DB CHECK,
        UNIQUE, and FK constraints remain enforced by PostgreSQL on `save()`.
        """
        errors: dict[str, list[str]] = {}
        try:
            self.clean_fields(exclude={"import_batch", "created_by"})
        except DjangoValidationError as exc:
            errors.update(exc.message_dict)

        if self.import_batch_id is None:
            errors["import_batch"] = ["This field cannot be null."]
        if self.created_by_id is None:
            errors["created_by"] = ["This field cannot be null."]

        try:
            self.clean()
        except DjangoValidationError as exc:
            errors.update(exc.message_dict)

        if errors:
            raise DjangoValidationError(errors)

    def __str__(self) -> str:
        return (
            f"BankSettlement {self.settlement_reference} "
            f"({self.settlement_date}, {self.currency} net={self.net_amount})"
        )


class BankSettlementItem(ImmutableSourceModelMixin, models.Model):
    """Represents a single gateway transaction settlement line within a BankSettlement."""

    objects = ImmutableSourceManager()

    settlement = models.ForeignKey(
        BankSettlement,
        on_delete=models.PROTECT,
        related_name="items",
    )
    gateway_transaction = models.ForeignKey(
        GatewayTransaction,
        on_delete=models.PROTECT,
        related_name="settlement_items",
    )
    item_amount = MonetaryDecimalField(max_digits=12, decimal_places=2)
    row_number = models.PositiveIntegerField()
    created_at = models.DateTimeField(auto_now_add=True, db_index=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "bank_settlement_items"
        ordering = ["settlement_id", "row_number", "id"]
        indexes = [
            models.Index(
                fields=["settlement", "row_number"],
                name="payments_bank_item_row_idx",
            ),
        ]
        constraints = [
            models.UniqueConstraint(
                fields=["settlement", "gateway_transaction"],
                name="payments_bank_item_unique_settle_gw",
            ),
            models.CheckConstraint(
                condition=models.Q(item_amount__gt=Decimal("0.00")),
                name="payments_bank_item_pos_amount",
            ),
            models.CheckConstraint(
                condition=models.Q(row_number__gte=2),
                name="payments_bank_item_valid_row_num",
            ),
        ]

    def clean(self) -> None:
        """Validate positive item_amount and 1-based CSV row_number (>= 2)."""
        super().clean()
        errors: dict[str, list[str]] = {}
        try:
            self.item_amount = validate_monetary_amount(
                self.item_amount,
                field_name="item_amount",
                allow_zero=False,
                allow_negative=False,
            )
        except DjangoValidationError as exc:
            errors["item_amount"] = exc.messages

        if self.row_number is None or self.row_number < 2:
            errors["row_number"] = ["row_number must be an integer >= 2."]

        if errors:
            raise DjangoValidationError(errors)

    def full_clean_for_import(self) -> None:
        """
        Enforce all field, required-FK, and domain rules without redundant DB lookups.

        Excludes FK existence queries (`settlement`, `gateway_transaction`), DB
        uniqueness checks, and Django's SQL `CheckConstraint.validate()` queries;
        PostgreSQL CHECK, UNIQUE, and FK constraints remain enforced on `save()`.
        """
        errors: dict[str, list[str]] = {}
        try:
            self.clean_fields(exclude={"settlement", "gateway_transaction"})
        except DjangoValidationError as exc:
            errors.update(exc.message_dict)

        if self.settlement_id is None:
            errors["settlement"] = ["This field cannot be null."]
        if self.gateway_transaction_id is None:
            errors["gateway_transaction"] = ["This field cannot be null."]

        try:
            self.clean()
        except DjangoValidationError as exc:
            errors.update(exc.message_dict)

        if errors:
            raise DjangoValidationError(errors)

    def __str__(self) -> str:
        return (
            f"SettlementItem row={self.row_number} "
            f"(settlement={self.settlement_id}, gw={self.gateway_transaction_id}, amount={self.item_amount})"
        )
