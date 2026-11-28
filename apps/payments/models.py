"""Database models for Business and Gateway payment transactions."""

from decimal import Decimal

from django.conf import settings
from django.core.exceptions import ValidationError as DjangoValidationError
from django.db import models

from apps.imports.models import ImportBatch
from apps.payments.fields import MonetaryDecimalField
from apps.payments.validators import (
    validate_import_batch_eligibility,
    validate_monetary_amount,
    validate_payment_currency,
    validate_payment_datetime,
    validate_transaction_identifier,
    validate_transaction_status,
)


class BasePaymentTransaction(models.Model):
    """Abstract base model sharing common payment transaction columns and validation."""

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

    def clean(self) -> None:
        """Run full domain validation for identifiers, amount, currency, status, date, and batch."""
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
        if import_batch is not None and self.EXPECTED_IMPORT_SOURCE_TYPE:
            try:
                validate_import_batch_eligibility(
                    import_batch,
                    expected_source_type=self.EXPECTED_IMPORT_SOURCE_TYPE,
                )
            except DjangoValidationError as exc:
                errors["import_batch"] = exc.messages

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
