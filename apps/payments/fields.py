"""Custom Django model fields for strict financial Decimal handling."""

from decimal import Decimal

from django.db import models

from apps.payments.validators import validate_monetary_amount


class MonetaryDecimalField(models.DecimalField):
    """
    DecimalField storing PostgreSQL NUMERIC(12, 2) with strict precision validation.

    Rejects Python float, bool, non-finite values, and >2 meaningful decimal places
    during ORM preparation (`to_python`, `objects.create()`, `save()`, and
    `QuerySet.update()`), while normalizing valid trailing fractional zeros such as
    `Decimal("10.500")` to `Decimal("10.50")` before Django's DecimalValidator runs.
    """

    def __init__(
        self,
        verbose_name=None,
        name=None,
        max_digits: int = 12,
        decimal_places: int = 2,
        **kwargs,
    ) -> None:
        super().__init__(
            verbose_name=verbose_name,
            name=name,
            max_digits=max_digits,
            decimal_places=decimal_places,
            **kwargs,
        )

    def to_python(self, value) -> Decimal | None:
        """Normalize valid trailing-zero decimals and reject invalid precision or float."""
        if value is None:
            return None
        field_name = self.name or "amount"
        # Allow 0 and negative values here so ORM query lookups and CheckConstraint
        # evaluations against 0.00 succeed; validate() enforces amount > 0.00.
        return validate_monetary_amount(
            value,
            field_name=field_name,
            allow_zero=True,
            allow_negative=True,
        )

    def validate(self, value, model_instance) -> None:
        """Enforce positive amount (> 0.00) alongside base DecimalField checks."""
        super().validate(value, model_instance)
        validate_monetary_amount(
            value,
            field_name=self.name or "amount",
            allow_zero=False,
            allow_negative=False,
        )

    def pre_save(self, model_instance, add):
        """Normalize the in-memory attribute on save()/create() for non-expression values."""
        value = getattr(model_instance, self.attname)
        if value is None or hasattr(value, "resolve_expression") or hasattr(value, "as_sql"):
            return value
        cleaned = self.to_python(value)
        setattr(model_instance, self.attname, cleaned)
        return cleaned
