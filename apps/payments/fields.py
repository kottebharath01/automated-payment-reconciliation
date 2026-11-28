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
        allow_zero: bool = False,
        allow_negative: bool = False,
        **kwargs,
    ) -> None:
        self.allow_zero = allow_zero
        self.allow_negative = allow_negative
        super().__init__(
            verbose_name=verbose_name,
            name=name,
            max_digits=max_digits,
            decimal_places=decimal_places,
            **kwargs,
        )

    def deconstruct(self):
        """Preserve non-default allow_zero/allow_negative options without altering Phase 4 migrations."""
        name, path, args, kwargs = super().deconstruct()
        if self.allow_zero:
            kwargs["allow_zero"] = True
        if self.allow_negative:
            kwargs["allow_negative"] = True
        return name, path, args, kwargs

    def to_python(self, value) -> Decimal | None:
        """Normalize valid trailing-zero decimals and reject invalid precision or float."""
        if value is None:
            return None
        field_name = self.name or "amount"
        # Allow 0 and negative values here so ORM query lookups and CheckConstraint
        # evaluations succeed; validate() enforces field-specific sign rules.
        return validate_monetary_amount(
            value,
            field_name=field_name,
            allow_zero=True,
            allow_negative=True,
        )

    def validate(self, value, model_instance) -> None:
        """Enforce field-configured sign rules alongside base DecimalField checks."""
        super().validate(value, model_instance)
        validate_monetary_amount(
            value,
            field_name=self.name or "amount",
            allow_zero=self.allow_zero,
            allow_negative=self.allow_negative,
        )

    def pre_save(self, model_instance, add):
        """Normalize the in-memory attribute on save()/create() for non-expression values."""
        value = getattr(model_instance, self.attname)
        if value is None or hasattr(value, "resolve_expression") or hasattr(value, "as_sql"):
            return value
        cleaned = self.to_python(value)
        setattr(model_instance, self.attname, cleaned)
        return cleaned
