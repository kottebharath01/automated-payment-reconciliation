"""Automated tests for Phase 4 Business & Gateway Payment Transaction Management."""

import hashlib
import io
import json
from datetime import date, datetime, timezone
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import patch

from django.conf import settings
from django.contrib.admin.sites import AdminSite
from django.contrib.auth.models import AnonymousUser
from django.core.exceptions import ValidationError as DjangoValidationError
from django.db import IntegrityError, models as dj_models, transaction
from django.db.models.deletion import ProtectedError
from django.test import RequestFactory, TestCase, override_settings
from django.urls import reverse
from rest_framework import status
from rest_framework.authtoken.models import Token
from rest_framework.exceptions import ParseError, PermissionDenied, ValidationError as DRFValidationError
from rest_framework.test import APITestCase

from apps.imports.models import ImportBatch
from apps.payments.admin import (
    BankSettlementAdmin,
    BankSettlementItemAdmin,
    BusinessTransactionAdmin,
    GatewayTransactionAdmin,
)
from apps.payments.models import (
    BankSettlement,
    BankSettlementItem,
    BusinessTransaction,
    GatewayTransaction,
    ImmutableSourceRecordError,
)
from apps.payments.parsers import DecimalSafeJSONParser
from apps.payments.services import (
    BANK_SETTLEMENT_ITEM_UNIQUE_CONSTRAINTS,
    BANK_SETTLEMENT_REF_UNIQUE_CONSTRAINTS,
    BUSINESS_UNIQUE_CONSTRAINTS,
    DuplicateTransactionError,
    _is_expected_unique_violation,
    create_business_transaction,
    create_gateway_transaction,
    is_expected_unique_violation,
)
from apps.users.models import AuditLog, User


class PaymentModelAndOrmValidationTests(TestCase):
    """Verify MonetaryDecimalField, full_clean(), ORM prep, QuerySet.update(), and DB constraints."""

    def setUp(self) -> None:
        self.user = User.objects.create_user(
            username="pay_model_user",
            email="pay_model@example.com",
            password="StrongPassword#2026",
        )
        self.aware_dt = datetime(2026, 11, 28, 10, 30, 0, tzinfo=timezone.utc)
        self.bus_batch_ok = ImportBatch.objects.create(
            uploaded_by=self.user,
            source_type=ImportBatch.SourceType.BUSINESS,
            file_name="bus_ok.csv",
            file_hash=hashlib.sha256(b"bus-ok").hexdigest(),
            total_records=3,
            successful_records=2,
            failed_records=1,
            import_status=ImportBatch.ImportStatus.COMPLETED,
        )
        self.gw_batch_ok = ImportBatch.objects.create(
            uploaded_by=self.user,
            source_type=ImportBatch.SourceType.GATEWAY,
            file_name="gw_ok.csv",
            file_hash=hashlib.sha256(b"gw-ok").hexdigest(),
            total_records=2,
            successful_records=2,
            failed_records=0,
            import_status=ImportBatch.ImportStatus.COMPLETED,
        )

    def _make_business_txn(self, **overrides) -> BusinessTransaction:
        defaults = {
            "business_transaction_id": "BUS-MODEL-1",
            "order_id": "ORD-MODEL-1",
            "amount": Decimal("10.50"),
            "currency": BusinessTransaction.Currency.INR,
            "payment_status": BusinessTransaction.PaymentStatus.SUCCESS,
            "transaction_date": self.aware_dt,
            "created_by": self.user,
        }
        defaults.update(overrides)
        return BusinessTransaction(**defaults)

    def _make_gateway_txn(self, **overrides) -> GatewayTransaction:
        defaults = {
            "gateway_transaction_id": "GW-MODEL-1",
            "order_id": "ORD-MODEL-1",
            "amount": Decimal("10.50"),
            "currency": GatewayTransaction.Currency.INR,
            "payment_status": GatewayTransaction.PaymentStatus.SUCCESS,
            "transaction_date": self.aware_dt,
            "created_by": self.user,
        }
        defaults.update(overrides)
        return GatewayTransaction(**defaults)

    def test_full_clean_accepts_trailing_zero_10_500_and_normalizes(self) -> None:
        """full_clean() accepts 10, 10.5, 10.50, and 10.500 and normalizes to 2 decimals."""
        for idx, raw_amt in enumerate(
            (Decimal("10"), Decimal("10.5"), Decimal("10.50"), Decimal("10.500"), "10.500"),
            start=1,
        ):
            expected = Decimal("10.00") if idx == 1 else Decimal("10.50")
            bus = self._make_business_txn(
                business_transaction_id=f"BUS-NORM-{idx}",
                order_id=f"ORD-NORM-{idx}",
                amount=raw_amt,
            )
            bus.full_clean()
            bus.save()
            self.assertEqual(bus.amount, expected)
            bus.refresh_from_db()
            self.assertEqual(bus.amount, expected)

            gw = self._make_gateway_txn(
                gateway_transaction_id=f"GW-NORM-{idx}",
                order_id=f"ORD-NORM-{idx}",
                amount=raw_amt,
            )
            gw.full_clean()
            gw.save()
            self.assertEqual(gw.amount, expected)

    def test_full_clean_rejects_10_555_and_invalid_amounts_and_types(self) -> None:
        """full_clean() rejects >2 meaningful decimals, <=0, float, bool, NaN, Infinity, overflow."""
        for bad_amount in (
            Decimal("10.555"),
            "10.555",
            Decimal("0"),
            Decimal("0.00"),
            Decimal("-0.01"),
            Decimal("10000000000.00"),
            Decimal("NaN"),
            Decimal("Infinity"),
            10.5,
            10.555,
            True,
            False,
        ):
            bus = self._make_business_txn(
                business_transaction_id="BUS-BAD-AMT",
                order_id="ORD-BAD-AMT",
                amount=bad_amount,
            )
            with self.assertRaises(DjangoValidationError):
                bus.full_clean()

            gw = self._make_gateway_txn(
                gateway_transaction_id="GW-BAD-AMT",
                order_id="ORD-BAD-AMT",
                amount=bad_amount,
            )
            with self.assertRaises(DjangoValidationError):
                gw.full_clean()

    def test_orm_zero_filter_lookup_and_validate_constraints_succeed(self) -> None:
        """Query lookups and CheckConstraint validation comparing against 0.00 must work."""
        bus = self._make_business_txn(
            business_transaction_id="BUS-Q-1",
            order_id="ORD-Q-1",
            amount=Decimal("25.00"),
        )
        bus.full_clean()
        bus.save()
        self.assertEqual(
            BusinessTransaction.objects.filter(amount__gt=Decimal("0.00")).count(),
            1,
        )

    def test_ordinary_orm_create_and_save_without_full_clean_rejects_10_555(self) -> None:
        """objects.create() and save() without full_clean() reject 10.555 during ORM prep."""
        with self.assertRaises(DjangoValidationError):
            with transaction.atomic():
                BusinessTransaction.objects.create(
                    business_transaction_id="BUS-ORM-BAD",
                    order_id="ORD-ORM-BAD",
                    amount=Decimal("10.555"),
                    currency=BusinessTransaction.Currency.USD,
                    payment_status=BusinessTransaction.PaymentStatus.SUCCESS,
                    transaction_date=self.aware_dt,
                    created_by=self.user,
                )
        self.assertFalse(BusinessTransaction.objects.filter(order_id="ORD-ORM-BAD").exists())

        with self.assertRaises(DjangoValidationError):
            with transaction.atomic():
                GatewayTransaction.objects.create(
                    gateway_transaction_id="GW-ORM-BAD",
                    order_id="ORD-ORM-BAD-2",
                    amount=Decimal("10.555"),
                    currency=GatewayTransaction.Currency.USD,
                    payment_status=GatewayTransaction.PaymentStatus.SUCCESS,
                    transaction_date=self.aware_dt,
                    created_by=self.user,
                )
        self.assertFalse(GatewayTransaction.objects.filter(order_id="ORD-ORM-BAD-2").exists())

        unsaved_bus = self._make_business_txn(
            business_transaction_id="BUS-SAVE-BAD",
            order_id="ORD-SAVE-BAD",
            amount=Decimal("10.555"),
        )
        with self.assertRaises(DjangoValidationError):
            with transaction.atomic():
                unsaved_bus.save()

        unsaved_gw = self._make_gateway_txn(
            gateway_transaction_id="GW-SAVE-BAD",
            order_id="ORD-SAVE-BAD-2",
            amount=Decimal("10.555"),
        )
        with self.assertRaises(DjangoValidationError):
            with transaction.atomic():
                unsaved_gw.save()

    def test_ordinary_orm_create_and_save_without_full_clean_accepts_10_500(self) -> None:
        """objects.create() and save() without full_clean() normalize 10.500 to 10.50."""
        bus = BusinessTransaction.objects.create(
            business_transaction_id="BUS-ORM-OK",
            order_id="ORD-ORM-OK",
            amount=Decimal("10.500"),
            currency=BusinessTransaction.Currency.INR,
            payment_status=BusinessTransaction.PaymentStatus.PENDING,
            transaction_date=self.aware_dt,
            created_by=self.user,
        )
        self.assertEqual(bus.amount, Decimal("10.50"))
        bus.refresh_from_db()
        self.assertEqual(bus.amount, Decimal("10.50"))

        gw = self._make_gateway_txn(
            gateway_transaction_id="GW-ORM-OK",
            order_id="ORD-ORM-OK",
            amount=Decimal("10.500"),
        )
        gw.save()
        self.assertEqual(gw.amount, Decimal("10.50"))
        gw.refresh_from_db()
        self.assertEqual(gw.amount, Decimal("10.50"))

    def test_queryset_update_blocked_and_creation_precision_enforced(self) -> None:
        """QuerySet.update() is rejected on source models while creation enforces precision & signs."""
        bus = BusinessTransaction.objects.create(
            business_transaction_id="BUS-UPD-1",
            order_id="ORD-UPD-1",
            amount=Decimal("25.00"),
            currency=BusinessTransaction.Currency.INR,
            payment_status=BusinessTransaction.PaymentStatus.SUCCESS,
            transaction_date=self.aware_dt,
            created_by=self.user,
        )
        gw = GatewayTransaction.objects.create(
            gateway_transaction_id="GW-UPD-1",
            order_id="ORD-UPD-1",
            amount=Decimal("25.00"),
            currency=GatewayTransaction.Currency.INR,
            payment_status=GatewayTransaction.PaymentStatus.SUCCESS,
            transaction_date=self.aware_dt,
            created_by=self.user,
        )

        # QuerySet.update() must reject both valid and invalid values without altering DB
        for candidate in (Decimal("10.500"), Decimal("10.555"), 10.5, True):
            with self.assertRaises(ImmutableSourceRecordError):
                BusinessTransaction.objects.filter(pk=bus.pk).update(amount=candidate)
            with self.assertRaises(ImmutableSourceRecordError):
                GatewayTransaction.objects.filter(pk=gw.pk).update(amount=candidate)

        bus.refresh_from_db()
        gw.refresh_from_db()
        self.assertEqual(bus.amount, Decimal("25.00"))
        self.assertEqual(gw.amount, Decimal("25.00"))

        # Supported creation paths reject 10.555/float/bool, normalize 10.500 -> 10.50,
        # and hit PostgreSQL CheckConstraint (IntegrityError) for 0.00 and -5.00.
        for bad in (Decimal("10.555"), 10.5, True):
            with self.assertRaises(DjangoValidationError):
                with transaction.atomic():
                    BusinessTransaction.objects.create(
                        business_transaction_id="BUS-CRT-BAD",
                        order_id="ORD-CRT-BAD",
                        amount=bad,
                        currency=BusinessTransaction.Currency.INR,
                        payment_status=BusinessTransaction.PaymentStatus.SUCCESS,
                        transaction_date=self.aware_dt,
                        created_by=self.user,
                    )
            with self.assertRaises(DjangoValidationError):
                with transaction.atomic():
                    GatewayTransaction.objects.create(
                        gateway_transaction_id="GW-CRT-BAD",
                        order_id="ORD-CRT-BAD",
                        amount=bad,
                        currency=GatewayTransaction.Currency.INR,
                        payment_status=GatewayTransaction.PaymentStatus.SUCCESS,
                        transaction_date=self.aware_dt,
                        created_by=self.user,
                    )

        bus_norm = BusinessTransaction.objects.create(
            business_transaction_id="BUS-CRT-NORM",
            order_id="ORD-CRT-NORM",
            amount=Decimal("10.500"),
            currency=BusinessTransaction.Currency.INR,
            payment_status=BusinessTransaction.PaymentStatus.SUCCESS,
            transaction_date=self.aware_dt,
            created_by=self.user,
        )
        gw_norm = GatewayTransaction.objects.create(
            gateway_transaction_id="GW-CRT-NORM",
            order_id="ORD-CRT-NORM",
            amount=Decimal("10.500"),
            currency=GatewayTransaction.Currency.INR,
            payment_status=GatewayTransaction.PaymentStatus.SUCCESS,
            transaction_date=self.aware_dt,
            created_by=self.user,
        )
        bus_norm.refresh_from_db()
        gw_norm.refresh_from_db()
        self.assertEqual(bus_norm.amount, Decimal("10.50"))
        self.assertEqual(gw_norm.amount, Decimal("10.50"))

        for non_pos in (Decimal("0.00"), Decimal("-5.00")):
            with self.assertRaises(IntegrityError):
                with transaction.atomic():
                    BusinessTransaction.objects.create(
                        business_transaction_id="BUS-CRT-NONPOS",
                        order_id="ORD-CRT-NONPOS",
                        amount=non_pos,
                        currency=BusinessTransaction.Currency.INR,
                        payment_status=BusinessTransaction.PaymentStatus.SUCCESS,
                        transaction_date=self.aware_dt,
                        created_by=self.user,
                    )
            with self.assertRaises(IntegrityError):
                with transaction.atomic():
                    GatewayTransaction.objects.create(
                        gateway_transaction_id="GW-CRT-NONPOS",
                        order_id="ORD-CRT-NONPOS",
                        amount=non_pos,
                        currency=GatewayTransaction.Currency.INR,
                        payment_status=GatewayTransaction.PaymentStatus.SUCCESS,
                        transaction_date=self.aware_dt,
                        created_by=self.user,
                    )

    def test_db_check_constraints_reject_zero_negative_and_invalid_values(self) -> None:
        """PostgreSQL CheckConstraints block 0, negative, bad currency/status, and empty IDs."""
        for bad_amt in (Decimal("0.00"), Decimal("-1.00")):
            with self.assertRaises(IntegrityError):
                with transaction.atomic():
                    BusinessTransaction.objects.create(
                        business_transaction_id="BUS-CHK-1",
                        order_id="ORD-CHK-1",
                        amount=bad_amt,
                        currency="INR",
                        payment_status="SUCCESS",
                        transaction_date=self.aware_dt,
                    )
            with self.assertRaises(IntegrityError):
                with transaction.atomic():
                    GatewayTransaction.objects.create(
                        gateway_transaction_id="GW-CHK-1",
                        order_id="ORD-CHK-1",
                        amount=bad_amt,
                        currency="USD",
                        payment_status="PENDING",
                        transaction_date=self.aware_dt,
                    )

        with self.assertRaises(IntegrityError):
            with transaction.atomic():
                BusinessTransaction.objects.create(
                    business_transaction_id="BUS-CHK-CUR",
                    order_id="ORD-CHK-CUR",
                    amount=Decimal("10.00"),
                    currency="EUR",
                    payment_status="SUCCESS",
                    transaction_date=self.aware_dt,
                )

        with self.assertRaises(IntegrityError):
            with transaction.atomic():
                GatewayTransaction.objects.create(
                    gateway_transaction_id="GW-CHK-ST",
                    order_id="ORD-CHK-ST",
                    amount=Decimal("10.00"),
                    currency="INR",
                    payment_status="CANCELLED",
                    transaction_date=self.aware_dt,
                )

        with self.assertRaises(IntegrityError):
            with transaction.atomic():
                BusinessTransaction.objects.create(
                    business_transaction_id="BUS-EMPTY-ORD",
                    order_id="",
                    amount=Decimal("10.00"),
                    currency="INR",
                    payment_status="SUCCESS",
                    transaction_date=self.aware_dt,
                )

    def test_unique_order_id_and_different_txn_ids_and_protect_constraints(self) -> None:
        """One Business & one Gateway txn per order_id; different txn IDs allowed; PROTECT works."""
        bus = BusinessTransaction.objects.create(
            business_transaction_id="BUS-PAIR-1",
            order_id="ORD-PAIR-1",
            amount=Decimal("100.00"),
            currency="USD",
            payment_status="SUCCESS",
            transaction_date=self.aware_dt,
            import_batch=self.bus_batch_ok,
            created_by=self.user,
        )
        gw = GatewayTransaction.objects.create(
            gateway_transaction_id="GW-PAIR-999",
            order_id="ORD-PAIR-1",
            amount=Decimal("100.00"),
            currency="USD",
            payment_status="SUCCESS",
            transaction_date=self.aware_dt,
            import_batch=self.gw_batch_ok,
            created_by=self.user,
        )
        self.assertIn("BUS-PAIR-1", str(bus))
        self.assertIn("GW-PAIR-999", str(gw))

        with self.assertRaises(IntegrityError):
            with transaction.atomic():
                BusinessTransaction.objects.create(
                    business_transaction_id="BUS-PAIR-2",
                    order_id="ORD-PAIR-1",
                    amount=Decimal("100.00"),
                    currency="USD",
                    payment_status="SUCCESS",
                    transaction_date=self.aware_dt,
                )

        with self.assertRaises(IntegrityError):
            with transaction.atomic():
                GatewayTransaction.objects.create(
                    gateway_transaction_id="GW-PAIR-1000",
                    order_id="ORD-PAIR-1",
                    amount=Decimal("100.00"),
                    currency="USD",
                    payment_status="SUCCESS",
                    transaction_date=self.aware_dt,
                )

        with self.assertRaises(ProtectedError):
            self.user.delete()
        with self.assertRaises(ProtectedError):
            self.bus_batch_ok.delete()
        with self.assertRaises(ProtectedError):
            self.gw_batch_ok.delete()

    def test_full_clean_validates_import_batch_eligibility_and_aware_datetime(self) -> None:
        """full_clean() rejects naive datetimes and ineligible/wrong-source ImportBatches."""
        naive_txn = self._make_business_txn(
            business_transaction_id="BUS-NAIVE",
            order_id="ORD-NAIVE",
            transaction_date=datetime(2026, 11, 28, 10, 0, 0),
        )
        with self.assertRaises(DjangoValidationError):
            naive_txn.full_clean()

        processing_batch = ImportBatch.objects.create(
            uploaded_by=self.user,
            source_type=ImportBatch.SourceType.BUSINESS,
            file_name="proc.csv",
            file_hash=hashlib.sha256(b"proc").hexdigest(),
            import_status=ImportBatch.ImportStatus.PROCESSING,
        )
        failed_batch = ImportBatch.objects.create(
            uploaded_by=self.user,
            source_type=ImportBatch.SourceType.BUSINESS,
            file_name="fail.csv",
            file_hash=hashlib.sha256(b"fail").hexdigest(),
            import_status=ImportBatch.ImportStatus.FAILED,
        )
        zero_success_batch = ImportBatch.objects.create(
            uploaded_by=self.user,
            source_type=ImportBatch.SourceType.BUSINESS,
            file_name="empty_rows.csv",
            file_hash=hashlib.sha256(b"zero").hexdigest(),
            total_records=0,
            successful_records=0,
            failed_records=0,
            import_status=ImportBatch.ImportStatus.COMPLETED,
        )

        for bad_batch in (processing_batch, failed_batch, zero_success_batch, self.gw_batch_ok):
            txn = self._make_business_txn(
                business_transaction_id="BUS-BAD-BATCH",
                order_id="ORD-BAD-BATCH",
                import_batch=bad_batch,
            )
            with self.assertRaises(DjangoValidationError):
                txn.full_clean()

        # Partial COMPLETED batch (successful_records >= 1) is eligible
        good_partial_txn = self._make_business_txn(
            business_transaction_id="BUS-GOOD-PARTIAL",
            order_id="ORD-GOOD-PARTIAL",
            import_batch=self.bus_batch_ok,
        )
        good_partial_txn.full_clean()

        # Non-string, empty, >100 char, and control-char IDs plus bad currency/status fail full_clean
        for kwargs in (
            {"order_id": "   "},
            {"order_id": "ORD-\x00BAD"},
            {"order_id": "O" * 101},
            {"business_transaction_id": "B" * 101},
            {"currency": "EUR"},
            {"payment_status": "CANCELLED"},
            {"transaction_date": "2026-11-28"},
        ):
            bad_txn = self._make_business_txn(**kwargs)
            with self.assertRaises(DjangoValidationError):
                bad_txn.full_clean()

        from apps.payments.validators import validate_payment_datetime
        with self.assertRaises(DjangoValidationError):
            validate_payment_datetime(12345)

        # pre_save skips None / expression objects cleanly (and validate rejects None)
        from django.db.models import F
        amount_field = BusinessTransaction._meta.get_field("amount")
        self.assertIsNone(amount_field.to_python(None))
        dummy = self._make_business_txn(amount=F("amount"))
        self.assertIsNotNone(amount_field.pre_save(dummy, add=False))

    def test_full_clean_for_processing_batch_defers_only_completed_eligibility(self) -> None:
        """
        full_clean_for_processing_batch() permits an active PROCESSING batch of the expected
        source type while enforcing every other domain invariant, constraint, and normal full_clean().
        """
        processing_bus = ImportBatch.objects.create(
            uploaded_by=self.user,
            source_type=ImportBatch.SourceType.BUSINESS,
            file_name="deferred_bus.csv",
            file_hash=hashlib.sha256(b"deferred-bus").hexdigest(),
            import_status=ImportBatch.ImportStatus.PROCESSING,
        )
        processing_gw = ImportBatch.objects.create(
            uploaded_by=self.user,
            source_type=ImportBatch.SourceType.GATEWAY,
            file_name="deferred_gw.csv",
            file_hash=hashlib.sha256(b"deferred-gw").hexdigest(),
            import_status=ImportBatch.ImportStatus.PROCESSING,
        )
        failed_bus = ImportBatch.objects.create(
            uploaded_by=self.user,
            source_type=ImportBatch.SourceType.BUSINESS,
            file_name="deferred_failed.csv",
            file_hash=hashlib.sha256(b"deferred-failed").hexdigest(),
            import_status=ImportBatch.ImportStatus.FAILED,
        )

        # Ordinary full_clean() still rejects PROCESSING batch (JSON/normal ORM unchanged)
        ordinary_txn = self._make_business_txn(
            business_transaction_id="BUS-PROC-ORD",
            order_id="ORD-PROC-ORD",
            import_batch=processing_bus,
        )
        with self.assertRaises(DjangoValidationError):
            ordinary_txn.full_clean()

        # Deferred helper accepts active PROCESSING BUSINESS batch with 0 SQL queries when using
        # already-loaded User and PROCESSING ImportBatch objects, while normalizing values.
        with transaction.atomic():
            locked_bus = ImportBatch.objects.select_for_update().get(pk=processing_bus.pk)
            cached_user = User.objects.get(pk=self.user.pk)
            deferred_txn = self._make_business_txn(
                business_transaction_id="  BUS-PROC-OK  ",
                order_id="ORD-PROC-OK",
                amount=Decimal("25.500"),
                import_batch=locked_bus,
                created_by=cached_user,
            )
            with self.assertNumQueries(0):
                deferred_txn.full_clean_for_processing_batch()
        self.assertEqual(deferred_txn.business_transaction_id, "BUS-PROC-OK")
        self.assertEqual(deferred_txn.amount, Decimal("25.50"))

        # Normal full_clean() on an eligible COMPLETED batch remains unchanged and still queries DB
        eligible_ord = self._make_business_txn(
            business_transaction_id="BUS-FULL-CLN",
            order_id="ORD-FULL-CLN",
            import_batch=self.bus_batch_ok,
            created_by=self.user,
        )
        with transaction.atomic():
            with self.assertNumQueries(17):  # 2 FK SELECTs + 5 CheckConstraints (5 SELECTs + 10 savepoints)
                eligible_ord.full_clean(validate_unique=False)

        # Wrong source_type, non-PROCESSING status, missing batch, and import_batch_id=None rejected
        for bad_batch in (None, processing_gw, failed_bus, self.bus_batch_ok):
            bad_batch_txn = self._make_business_txn(
                business_transaction_id="BUS-PROC-BADB",
                order_id="ORD-PROC-BADB",
                import_batch=bad_batch,
            )
            with self.assertRaises(DjangoValidationError):
                bad_batch_txn.full_clean_for_processing_batch()

        missing_batch_id_txn = self._make_business_txn(
            business_transaction_id="BUS-PROC-NOID",
            order_id="ORD-PROC-NOID",
        )
        missing_batch_id_txn.import_batch_id = None
        with self.assertRaises(DjangoValidationError):
            missing_batch_id_txn.full_clean_for_processing_batch()

        # Field, length, monetary, currency, status, and datetime invariants remain enforced
        for bad_kwargs in (
            {"order_id": "   "},
            {"order_id": "O" * 101},
            {"business_transaction_id": "BAD\nID"},
            {"business_transaction_id": "B" * 101},
            {"amount": Decimal("0.00")},
            {"amount": Decimal("-1.00")},
            {"amount": Decimal("10.555")},
            {"currency": "EUR"},
            {"payment_status": "CANCELLED"},
            {"transaction_date": datetime(2026, 11, 28, 10, 0, 0)},
        ):
            bad_field_txn = self._make_business_txn(import_batch=processing_bus, **bad_kwargs)
            with self.assertRaises(DjangoValidationError):
                bad_field_txn.full_clean_for_processing_batch()

    def test_gateway_full_clean_for_processing_batch_defers_only_completed_eligibility(self) -> None:
        """
        GatewayTransaction.full_clean_for_processing_batch() permits an active PROCESSING GATEWAY
        batch while enforcing every other domain invariant, constraint, and normal full_clean().
        """
        processing_gw = ImportBatch.objects.create(
            uploaded_by=self.user,
            source_type=ImportBatch.SourceType.GATEWAY,
            file_name="deferred_gw_only.csv",
            file_hash=hashlib.sha256(b"deferred-gw-only").hexdigest(),
            import_status=ImportBatch.ImportStatus.PROCESSING,
        )
        processing_bus = ImportBatch.objects.create(
            uploaded_by=self.user,
            source_type=ImportBatch.SourceType.BUSINESS,
            file_name="deferred_bus_wrong.csv",
            file_hash=hashlib.sha256(b"deferred-bus-wrong").hexdigest(),
            import_status=ImportBatch.ImportStatus.PROCESSING,
        )
        failed_gw = ImportBatch.objects.create(
            uploaded_by=self.user,
            source_type=ImportBatch.SourceType.GATEWAY,
            file_name="deferred_gw_failed.csv",
            file_hash=hashlib.sha256(b"deferred-gw-failed").hexdigest(),
            import_status=ImportBatch.ImportStatus.FAILED,
        )

        # Ordinary full_clean() still rejects PROCESSING GATEWAY batch
        ordinary_gw = self._make_gateway_txn(
            gateway_transaction_id="GW-PROC-ORD",
            order_id="ORD-GW-PROC-ORD",
            import_batch=processing_gw,
        )
        with self.assertRaises(DjangoValidationError):
            ordinary_gw.full_clean()

        # Deferred helper accepts active PROCESSING GATEWAY batch with 0 SQL queries when using
        # already-loaded User and PROCESSING ImportBatch objects, while normalizing values.
        with transaction.atomic():
            locked_gw = ImportBatch.objects.select_for_update().get(pk=processing_gw.pk)
            cached_user = User.objects.get(pk=self.user.pk)
            deferred_gw = self._make_gateway_txn(
                gateway_transaction_id="  GW-PROC-OK  ",
                order_id="ORD-GW-PROC-OK",
                amount=Decimal("25.500"),
                import_batch=locked_gw,
                created_by=cached_user,
            )
            with self.assertNumQueries(0):
                deferred_gw.full_clean_for_processing_batch()
        self.assertEqual(deferred_gw.gateway_transaction_id, "GW-PROC-OK")
        self.assertEqual(deferred_gw.amount, Decimal("25.50"))

        # Normal full_clean() on an eligible COMPLETED batch remains unchanged and still queries DB
        eligible_gw = self._make_gateway_txn(
            gateway_transaction_id="GW-FULL-CLN",
            order_id="ORD-GW-FULL-CLN",
            import_batch=self.gw_batch_ok,
            created_by=self.user,
        )
        with transaction.atomic():
            with self.assertNumQueries(17):  # 2 FK SELECTs + 5 CheckConstraints (5 SELECTs + 10 savepoints)
                eligible_gw.full_clean(validate_unique=False)

        # Missing batch, import_batch_id=None, wrong source_type, FAILED, and COMPLETED rejected
        for bad_batch in (None, processing_bus, failed_gw, self.gw_batch_ok):
            bad_batch_txn = self._make_gateway_txn(
                gateway_transaction_id="GW-PROC-BADB",
                order_id="ORD-GW-PROC-BADB",
                import_batch=bad_batch,
            )
            with self.assertRaises(DjangoValidationError):
                bad_batch_txn.full_clean_for_processing_batch()

        missing_batch_id_gw = self._make_gateway_txn(
            gateway_transaction_id="GW-PROC-NOID",
            order_id="ORD-GW-PROC-NOID",
        )
        missing_batch_id_gw.import_batch_id = None
        with self.assertRaises(DjangoValidationError):
            missing_batch_id_gw.full_clean_for_processing_batch()

        # Field, length, monetary, currency, status, and datetime invariants remain enforced
        for bad_kwargs in (
            {"order_id": "   "},
            {"order_id": "O" * 101},
            {"gateway_transaction_id": "BAD\nGW"},
            {"gateway_transaction_id": "G" * 101},
            {"amount": Decimal("0.00")},
            {"amount": Decimal("-1.00")},
            {"amount": Decimal("10.555")},
            {"currency": "EUR"},
            {"payment_status": "CANCELLED"},
            {"transaction_date": datetime(2026, 11, 28, 10, 0, 0)},
        ):
            bad_field_txn = self._make_gateway_txn(import_batch=processing_gw, **bad_kwargs)
            with self.assertRaises(DjangoValidationError):
                bad_field_txn.full_clean_for_processing_batch()


class PaymentServiceAndAuditTests(TestCase):
    """Verify service-layer float rejection, atomic AuditLog, and 409 IntegrityError handling."""

    def setUp(self) -> None:
        self.user = User.objects.create_user(
            username="pay_svc_user",
            email="pay_svc@example.com",
            password="StrongPassword#2026",
        )
        self.aware_dt = "2026-11-28T10:30:00+05:30"

    def test_service_rejects_python_float_and_creates_atomic_audit_log(self) -> None:
        """Services reject raw Python float and roll back txn if AuditLog fails."""
        with self.assertRaises(DRFValidationError):
            create_business_transaction(
                user=self.user,
                business_transaction_id="BUS-FLOAT-1",
                order_id="ORD-FLOAT-1",
                amount=10.5,
                currency="INR",
                payment_status="SUCCESS",
                transaction_date=self.aware_dt,
            )

        with patch(
            "apps.payments.services.record_audit_log",
            side_effect=RuntimeError("simulated audit failure"),
        ):
            with self.assertRaises(RuntimeError):
                create_business_transaction(
                    user=self.user,
                    business_transaction_id="BUS-ATOMIC-ROLLBACK",
                    order_id="ORD-ATOMIC-ROLLBACK",
                    amount="25.50",
                    currency="USD",
                    payment_status="SUCCESS",
                    transaction_date=self.aware_dt,
                )
        self.assertFalse(
            BusinessTransaction.objects.filter(order_id="ORD-ATOMIC-ROLLBACK").exists()
        )

    def test_duplicate_rejection_persists_audit_log_on_precheck_and_integrity_error(self) -> None:
        """Duplicate 409 persists AuditLog on both pre-check and concurrent IntegrityError."""
        txn = create_gateway_transaction(
            user=self.user,
            gateway_transaction_id="GW-SVC-1",
            order_id="ORD-SVC-1",
            amount=Decimal("10.500"),
            currency="INR",
            payment_status="SUCCESS",
            transaction_date=self.aware_dt,
        )
        self.assertEqual(txn.amount, Decimal("10.50"))
        created_log = AuditLog.objects.get(
            action="GATEWAY_TRANSACTION_CREATED",
            entity_id=str(txn.id),
        )
        self.assertEqual(created_log.metadata["amount"], "10.50")

        with self.assertRaises(DuplicateTransactionError):
            create_gateway_transaction(
                user=self.user,
                gateway_transaction_id="GW-SVC-2",
                order_id="ORD-SVC-1",
                amount="10.50",
                currency="INR",
                payment_status="SUCCESS",
                transaction_date=self.aware_dt,
            )
        self.assertEqual(
            AuditLog.objects.filter(action="GATEWAY_TRANSACTION_DUPLICATE_REJECTED").count(),
            1,
        )

        # Simulate race condition bypassing .exists() precheck and hitting DB IntegrityError
        with patch.object(
            BusinessTransaction.objects,
            "filter",
            return_value=BusinessTransaction.objects.none(),
        ):
            create_business_transaction(
                user=self.user,
                business_transaction_id="BUS-RACE-1",
                order_id="ORD-RACE-1",
                amount="50.00",
                currency="USD",
                payment_status="PENDING",
                transaction_date=self.aware_dt,
            )
            with self.assertRaises(DuplicateTransactionError):
                create_business_transaction(
                    user=self.user,
                    business_transaction_id="BUS-RACE-2",
                    order_id="ORD-RACE-1",
                    amount="50.00",
                    currency="USD",
                    payment_status="PENDING",
                    transaction_date=self.aware_dt,
                )

        self.assertEqual(
            AuditLog.objects.filter(action="BUSINESS_TRANSACTION_DUPLICATE_REJECTED").count(),
            1,
        )

        # Concurrent GatewayTransaction race on gateway_transaction_id unique constraint -> 409
        with patch.object(
            GatewayTransaction.objects,
            "filter",
            return_value=GatewayTransaction.objects.none(),
        ):
            with self.assertRaises(DuplicateTransactionError):
                create_gateway_transaction(
                    user=self.user,
                    gateway_transaction_id="GW-SVC-1",
                    order_id="ORD-GW-RACE-NEW",
                    amount="10.50",
                    currency="INR",
                    payment_status="SUCCESS",
                    transaction_date=self.aware_dt,
                )

        self.assertEqual(
            AuditLog.objects.filter(action="GATEWAY_TRANSACTION_DUPLICATE_REJECTED").count(),
            2,
        )

    def test_unrelated_integrity_errors_propagate_and_do_not_become_duplicate_409(self) -> None:
        """Non-unique IntegrityErrors and unrelated table UniqueViolations must propagate."""
        existing_log = AuditLog.objects.create(
            user=self.user,
            action="SEED_EVENT",
            entity_type="SYSTEM",
            entity_id="1",
            description="Seed audit record for unrelated PK conflict test.",
        )

        # 1) Real PostgreSQL NotNullViolation (sqlstate 23502) from AuditLog failure
        def _trigger_not_null(**_kwargs):
            AuditLog.objects.create(
                user=self.user,
                action=None,
                entity_type="BUSINESS_TRANSACTION",
                description="broken",
            )

        with patch("apps.payments.services.record_audit_log", side_effect=_trigger_not_null):
            with self.assertRaises(IntegrityError):
                create_business_transaction(
                    user=self.user,
                    business_transaction_id="BUS-NOTNULL-1",
                    order_id="ORD-NOTNULL-1",
                    amount="15.00",
                    currency="INR",
                    payment_status="SUCCESS",
                    transaction_date=self.aware_dt,
                )
        self.assertFalse(BusinessTransaction.objects.filter(order_id="ORD-NOTNULL-1").exists())

        # 2) Real PostgreSQL UniqueViolation (23505) on unrelated audit_logs_pkey constraint
        def _trigger_audit_pkey_collision(**_kwargs):
            AuditLog.objects.create(
                id=existing_log.id,
                user=self.user,
                action="COLLISION",
                entity_type="GATEWAY_TRANSACTION",
                description="duplicate audit_logs PK",
            )

        with patch(
            "apps.payments.services.record_audit_log",
            side_effect=_trigger_audit_pkey_collision,
        ):
            with self.assertRaises(IntegrityError):
                create_gateway_transaction(
                    user=self.user,
                    gateway_transaction_id="GW-UNREL-UV-1",
                    order_id="ORD-UNREL-UV-1",
                    amount="20.00",
                    currency="USD",
                    payment_status="SUCCESS",
                    transaction_date=self.aware_dt,
                )
        self.assertFalse(GatewayTransaction.objects.filter(order_id="ORD-UNREL-UV-1").exists())

        # 3) Generic/synthetic IntegrityError without expected unique constraint metadata
        with patch(
            "apps.payments.services.record_audit_log",
            side_effect=IntegrityError("unrelated check or foreign key constraint failed"),
        ):
            with self.assertRaises(IntegrityError):
                create_business_transaction(
                    user=self.user,
                    business_transaction_id="BUS-SYNTH-IE-1",
                    order_id="ORD-SYNTH-IE-1",
                    amount="30.00",
                    currency="INR",
                    payment_status="PENDING",
                    transaction_date=self.aware_dt,
                )
        self.assertFalse(BusinessTransaction.objects.filter(order_id="ORD-SYNTH-IE-1").exists())
        self.assertEqual(
            AuditLog.objects.filter(
                action__in=[
                    "BUSINESS_TRANSACTION_DUPLICATE_REJECTED",
                    "GATEWAY_TRANSACTION_DUPLICATE_REJECTED",
                ]
            ).count(),
            0,
        )

    def test_is_expected_unique_violation_requires_both_class_and_sqlstate(self) -> None:
        """Both psycopg.errors.UniqueViolation AND sqlstate=='23505' AND expected constraint are required."""
        from types import SimpleNamespace
        from psycopg import errors as psycopg_errors

        class _NonUniqueWith23505(Exception):
            sqlstate = "23505"
            diag = SimpleNamespace(constraint_name="business_transactions_order_id_key")

        class _WrongSqlstateUniqueViolation(psycopg_errors.UniqueViolation):
            sqlstate = "23503"
            diag = SimpleNamespace(constraint_name="business_transactions_order_id_key")

        # 1) Wrong exception class even with matching sqlstate='23505' and expected constraint name -> False
        err_non_uv = IntegrityError("not a UniqueViolation")
        err_non_uv.__cause__ = _NonUniqueWith23505("non-UniqueViolation cause")
        self.assertFalse(
            _is_expected_unique_violation(
                err_non_uv,
                expected_constraints=BUSINESS_UNIQUE_CONSTRAINTS,
            )
        )

        # 2) UniqueViolation instance with mismatched sqlstate != '23505' and expected constraint -> False
        err_wrong_state = IntegrityError("wrong sqlstate")
        err_wrong_state.__cause__ = _WrongSqlstateUniqueViolation("mismatched sqlstate")
        self.assertFalse(
            _is_expected_unique_violation(
                err_wrong_state,
                expected_constraints=BUSINESS_UNIQUE_CONSTRAINTS,
            )
        )

        # Propagates through create_business_transaction instead of returning 409
        with patch("apps.payments.services.record_audit_log", side_effect=err_non_uv):
            with self.assertRaises(IntegrityError):
                create_business_transaction(
                    user=self.user,
                    business_transaction_id="BUS-PARTIAL-IE",
                    order_id="ORD-PARTIAL-IE",
                    amount="40.00",
                    currency="INR",
                    payment_status="SUCCESS",
                    transaction_date=self.aware_dt,
                )

    def test_payment_creation_services_actor_validation_and_attribution(self) -> None:
        """
        Verify create_business_transaction and create_gateway_transaction enforce DB-backed
        ADMIN/FINANCE actor validation before duplicate checks/logging and use fresh DB attribution.
        """
        admin_actor = User.objects.create_user(
            username="pay_svc_admin",
            email="pay_svc_admin@example.com",
            password="StrongPassword#2026",
            role=User.Role.ADMIN,
        )
        # Seed one existing record per model to verify rejected actors do not trigger duplicate logs.
        existing_bus = create_business_transaction(
            user=self.user,
            business_transaction_id="BUS-ACT-EXIST",
            order_id="ORD-ACT-EXIST",
            amount="100.00",
            currency="INR",
            payment_status="SUCCESS",
            transaction_date=self.aware_dt,
        )
        existing_gw = create_gateway_transaction(
            user=self.user,
            gateway_transaction_id="GW-ACT-EXIST",
            order_id="ORD-ACT-EXIST",
            amount="100.00",
            currency="INR",
            payment_status="SUCCESS",
            transaction_date=self.aware_dt,
        )
        self.assertEqual(existing_bus.created_by_id, self.user.id)
        self.assertEqual(existing_gw.created_by_id, self.user.id)

        inactive_user = User.objects.create_user(
            username="pay_svc_inactive",
            email="pay_svc_inactive@example.com",
            password="StrongPassword#2026",
            role=User.Role.FINANCE,
            is_active=False,
        )
        to_deactivate = User.objects.create_user(
            username="pay_svc_stale_inactive",
            email="pay_svc_stale_inactive@example.com",
            password="StrongPassword#2026",
            role=User.Role.ADMIN,
        )
        stale_inactive = User.objects.get(pk=to_deactivate.pk)
        User.objects.filter(pk=to_deactivate.pk).update(is_active=False)

        to_delete = User.objects.create_user(
            username="pay_svc_deleted",
            email="pay_svc_deleted@example.com",
            password="StrongPassword#2026",
            role=User.Role.FINANCE,
        )
        stale_deleted = User.objects.get(pk=to_delete.pk)
        to_delete.delete()

        unsaved_user = User(
            username="pay_svc_unsaved",
            email="pay_svc_unsaved@example.com",
            role=User.Role.ADMIN,
            is_active=True,
        )
        spoofed_actor = SimpleNamespace(
            pk=admin_actor.pk,
            id=admin_actor.id,
            username="spoofed_pay_admin",
            is_authenticated=True,
            is_active=True,
            role=User.Role.ADMIN,
        )

        baseline_bus_count = BusinessTransaction.objects.count()
        baseline_gw_count = GatewayTransaction.objects.count()
        baseline_audit_count = AuditLog.objects.count()

        invalid_actors = (
            None,
            AnonymousUser(),
            inactive_user,
            stale_inactive,
            stale_deleted,
            unsaved_user,
            spoofed_actor,
        )
        for bad_actor in invalid_actors:
            for order_candidate in ("ORD-ACT-NEW", "ORD-ACT-EXIST"):
                with self.assertRaises(PermissionDenied):
                    create_business_transaction(
                        user=bad_actor,
                        business_transaction_id=f"BUS-REJ-{order_candidate}",
                        order_id=order_candidate,
                        amount="50.00",
                        currency="INR",
                        payment_status="SUCCESS",
                        transaction_date=self.aware_dt,
                    )
                with self.assertRaises(PermissionDenied):
                    create_gateway_transaction(
                        user=bad_actor,
                        gateway_transaction_id=f"GW-REJ-{order_candidate}",
                        order_id=order_candidate,
                        amount="50.00",
                        currency="INR",
                        payment_status="SUCCESS",
                        transaction_date=self.aware_dt,
                    )

        viewer_db_record = User(
            pk=self.user.pk,
            username="pay_db_viewer",
            email="pay_db_viewer@example.com",
            role="VIEWER",
            is_active=True,
        )
        with patch("apps.users.permissions.User.objects.filter") as mock_filter:
            mock_filter.return_value.first.return_value = viewer_db_record
            with self.assertRaises(PermissionDenied):
                create_business_transaction(
                    user=self.user,
                    business_transaction_id="BUS-VIEWER-1",
                    order_id="ORD-VIEWER-1",
                    amount="50.00",
                    currency="INR",
                    payment_status="SUCCESS",
                    transaction_date=self.aware_dt,
                )
            with self.assertRaises(PermissionDenied):
                create_gateway_transaction(
                    user=self.user,
                    gateway_transaction_id="GW-VIEWER-1",
                    order_id="ORD-VIEWER-2",
                    amount="50.00",
                    currency="INR",
                    payment_status="SUCCESS",
                    transaction_date=self.aware_dt,
                )

        self.assertEqual(BusinessTransaction.objects.count(), baseline_bus_count)
        self.assertEqual(GatewayTransaction.objects.count(), baseline_gw_count)
        self.assertEqual(AuditLog.objects.count(), baseline_audit_count)

        # Active ADMIN succeeds independently for both services using fresh DB attribution
        stale_admin_ref = User.objects.get(pk=admin_actor.pk)
        User.objects.filter(pk=admin_actor.pk).update(username="pay_svc_admin_renamed")
        bus_admin = create_business_transaction(
            user=stale_admin_ref,
            business_transaction_id="BUS-ACT-ADM",
            order_id="ORD-ACT-ADM",
            amount="75.00",
            currency="USD",
            payment_status="SUCCESS",
            transaction_date=self.aware_dt,
        )
        gw_admin = create_gateway_transaction(
            user=stale_admin_ref,
            gateway_transaction_id="GW-ACT-ADM",
            order_id="ORD-ACT-ADM",
            amount="75.00",
            currency="USD",
            payment_status="SUCCESS",
            transaction_date=self.aware_dt,
        )
        self.assertEqual(bus_admin.created_by_id, admin_actor.id)
        self.assertEqual(gw_admin.created_by_id, admin_actor.id)
        self.assertTrue(
            AuditLog.objects.filter(
                action="BUSINESS_TRANSACTION_CREATED",
                entity_id=str(bus_admin.id),
                user_id=admin_actor.id,
            ).exists()
        )
        self.assertTrue(
            AuditLog.objects.filter(
                action="GATEWAY_TRANSACTION_CREATED",
                entity_id=str(gw_admin.id),
                user_id=admin_actor.id,
            ).exists()
        )

        # Active FINANCE succeeds independently for both services using fresh DB attribution
        finance_actor = User.objects.create_user(
            username="pay_svc_finance_actor",
            email="pay_svc_finance_actor@example.com",
            password="StrongPassword#2026",
            role=User.Role.FINANCE,
        )
        stale_finance_ref = User.objects.get(pk=finance_actor.pk)
        User.objects.filter(pk=finance_actor.pk).update(username="pay_svc_finance_renamed")
        bus_fin = create_business_transaction(
            user=stale_finance_ref,
            business_transaction_id="BUS-ACT-FIN",
            order_id="ORD-ACT-FIN",
            amount="85.00",
            currency="INR",
            payment_status="SUCCESS",
            transaction_date=self.aware_dt,
        )
        gw_fin = create_gateway_transaction(
            user=stale_finance_ref,
            gateway_transaction_id="GW-ACT-FIN",
            order_id="ORD-ACT-FIN",
            amount="85.00",
            currency="INR",
            payment_status="SUCCESS",
            transaction_date=self.aware_dt,
        )
        self.assertEqual(bus_fin.created_by_id, finance_actor.id)
        self.assertEqual(gw_fin.created_by_id, finance_actor.id)
        self.assertTrue(
            AuditLog.objects.filter(
                action="BUSINESS_TRANSACTION_CREATED",
                entity_id=str(bus_fin.id),
                user_id=finance_actor.id,
            ).exists()
        )
        self.assertTrue(
            AuditLog.objects.filter(
                action="GATEWAY_TRANSACTION_CREATED",
                entity_id=str(gw_fin.id),
                user_id=finance_actor.id,
            ).exists()
        )


class PaymentAdminTests(TestCase):
    """Verify BusinessTransactionAdmin and GatewayTransactionAdmin are strictly read-only."""

    def test_payment_admins_disallow_add_change_delete(self) -> None:
        admin_user = User.objects.create_superuser(
            username="pay_admin_view",
            email="pay_admin_view@example.com",
            password="StrongPassword#2026",
        )
        factory = RequestFactory()
        site = AdminSite()

        for model_cls, admin_cls in (
            (BusinessTransaction, BusinessTransactionAdmin),
            (GatewayTransaction, GatewayTransactionAdmin),
        ):
            model_admin = admin_cls(model_cls, site)
            req = factory.get("/admin/payments/")
            req.user = admin_user
            self.assertTrue(model_admin.has_view_permission(req))
            self.assertFalse(model_admin.has_add_permission(req))
            self.assertFalse(model_admin.has_change_permission(req))
            self.assertFalse(model_admin.has_delete_permission(req))


class PaymentApiAndIntegrationTests(APITestCase):
    """Verify Phase 4 endpoints, DecimalSafeJSONParser, 409 conflicts, RBAC, filters, and lookup."""

    def setUp(self) -> None:
        self.admin = User.objects.create_superuser(
            username="pay_api_admin",
            email="pay_api_admin@example.com",
            password="StrongPassword#2026",
        )
        self.finance = User.objects.create_user(
            username="pay_api_finance",
            email="pay_api_finance@example.com",
            password="StrongPassword#2026",
            role=User.Role.FINANCE,
        )
        self.inactive_finance = User.objects.create_user(
            username="pay_api_inactive",
            email="pay_api_inactive@example.com",
            password="StrongPassword#2026",
            is_active=False,
        )
        self.admin_token = Token.objects.create(user=self.admin)
        self.finance_token = Token.objects.create(user=self.finance)
        self.inactive_token = Token.objects.create(user=self.inactive_finance)

        self.business_list_url = reverse("business-transaction-list-create")
        self.gateway_list_url = reverse("gateway-transaction-list-create")
        self.order_lookup_url = reverse("payment-order-lookup")

    def _auth_as(self, token: Token | None) -> None:
        if token is None:
            self.client.credentials()
        else:
            self.client.credentials(HTTP_AUTHORIZATION=f"Token {token.key}")

    def test_permissions_enforce_active_admin_or_finance_only(self) -> None:
        """Unauthenticated -> 401, inactive -> 401, active ADMIN/FINANCE -> 200."""
        self._auth_as(None)
        self.assertEqual(self.client.get(self.business_list_url).status_code, status.HTTP_401_UNAUTHORIZED)
        self.assertEqual(self.client.get(self.gateway_list_url).status_code, status.HTTP_401_UNAUTHORIZED)
        self.assertEqual(
            self.client.get(f"{self.order_lookup_url}?order_id=ORD-1").status_code,
            status.HTTP_401_UNAUTHORIZED,
        )

        self._auth_as(self.inactive_token)
        self.assertEqual(self.client.get(self.business_list_url).status_code, status.HTTP_401_UNAUTHORIZED)

        self._auth_as(self.finance_token)
        self.assertEqual(self.client.get(self.business_list_url).status_code, status.HTTP_200_OK)

        self._auth_as(self.admin_token)
        self.assertEqual(self.client.get(self.gateway_list_url).status_code, status.HTTP_200_OK)

    def test_json_decimal_safe_parser_precision_and_booleans(self) -> None:
        """JSON 10/10.5/10.50/10.500 return 201 formatted Decimal strings; 10.555/bool/NaN return 400."""
        self._auth_as(self.finance_token)

        valid_raw_amounts = [
            ("10", "10.00"),
            ("10.5", "10.50"),
            ("10.50", "10.50"),
            ("10.500", "10.50"),
            ('"10.50"', "10.50"),
            ('"10.500"', "10.50"),
        ]
        for idx, (raw_json_num, expected_str) in enumerate(valid_raw_amounts, start=1):
            body = (
                '{"business_transaction_id": "BUS-JS-' + str(idx) + '", '
                '"order_id": "ORD-JS-' + str(idx) + '", '
                '"amount": ' + raw_json_num + ', '
                '"currency": "INR", '
                '"payment_status": "SUCCESS", '
                '"transaction_date": "2026-11-28T10:15:00+05:30"}'
            )
            res = self.client.post(self.business_list_url, data=body, content_type="application/json")
            self.assertEqual(res.status_code, status.HTTP_201_CREATED, res.data)
            self.assertEqual(res.data["amount"], expected_str)

        invalid_raw_amounts = [
            "10.555",
            '"10.555"',
            "true",
            "false",
            "NaN",
            "Infinity",
            '"NaN"',
            '"Infinity"',
            "0",
            "-1.00",
            "10000000000.00",
            "1e50",
        ]
        for idx, bad_json_num in enumerate(invalid_raw_amounts, start=1):
            body = (
                '{"business_transaction_id": "BUS-BADJS-' + str(idx) + '", '
                '"order_id": "ORD-BADJS-' + str(idx) + '", '
                '"amount": ' + bad_json_num + ', '
                '"currency": "INR", '
                '"payment_status": "SUCCESS", '
                '"transaction_date": "2026-11-28T10:15:00+05:30"}'
            )
            res = self.client.post(self.business_list_url, data=body, content_type="application/json")
            self.assertEqual(res.status_code, status.HTTP_400_BAD_REQUEST, (bad_json_num, res.data))

        bad_json_res = self.client.post(
            self.business_list_url,
            data="{not-json",
            content_type="application/json",
        )
        self.assertEqual(bad_json_res.status_code, status.HTTP_400_BAD_REQUEST)

    def test_duplicate_conflicts_return_409_and_persist_audit_log(self) -> None:
        """Duplicate order_id or transaction_id returns HTTP 409 and records AuditLog."""
        self._auth_as(self.admin_token)
        payload = {
            "gateway_transaction_id": "GW-DUP-1",
            "order_id": "ORD-DUP-1",
            "amount": "250.00",
            "currency": "USD",
            "payment_status": "PENDING",
            "transaction_date": "2026-11-28T10:00:00Z",
        }
        first = self.client.post(self.gateway_list_url, data=json.dumps(payload), content_type="application/json")
        self.assertEqual(first.status_code, status.HTTP_201_CREATED)

        # Duplicate order_id with different gateway_transaction_id -> 409
        dup_order = {**payload, "gateway_transaction_id": "GW-DUP-2"}
        second = self.client.post(self.gateway_list_url, data=json.dumps(dup_order), content_type="application/json")
        self.assertEqual(second.status_code, status.HTTP_409_CONFLICT)

        # Duplicate gateway_transaction_id with different order_id -> 409
        dup_txn_id = {**payload, "order_id": "ORD-DUP-2"}
        third = self.client.post(self.gateway_list_url, data=json.dumps(dup_txn_id), content_type="application/json")
        self.assertEqual(third.status_code, status.HTTP_409_CONFLICT)

        self.assertEqual(
            AuditLog.objects.filter(action="GATEWAY_TRANSACTION_DUPLICATE_REJECTED").count(),
            2,
        )

        # Unrelated DB IntegrityError during API POST must NOT be converted to HTTP 409
        def _trigger_unrelated_db_error(**_kwargs):
            AuditLog.objects.create(
                user=self.admin,
                action=None,
                entity_type="BUSINESS_TRANSACTION",
                description="unrelated integrity failure",
            )

        with patch(
            "apps.payments.services.record_audit_log",
            side_effect=_trigger_unrelated_db_error,
        ):
            with self.assertRaises(IntegrityError):
                self.client.post(
                    self.business_list_url,
                    data=json.dumps(
                        {
                            "business_transaction_id": "BUS-API-UNREL-IE",
                            "order_id": "ORD-API-UNREL-IE",
                            "amount": "55.00",
                            "currency": "INR",
                            "payment_status": "SUCCESS",
                            "transaction_date": "2026-11-28T10:00:00Z",
                        }
                    ),
                    content_type="application/json",
                )
        self.assertFalse(
            BusinessTransaction.objects.filter(order_id="ORD-API-UNREL-IE").exists()
        )
        self.assertEqual(
            AuditLog.objects.filter(action="BUSINESS_TRANSACTION_DUPLICATE_REJECTED").count(),
            0,
        )

    def test_order_lookup_case_sensitivity_and_missing_cases(self) -> None:
        """Order lookup matches via exact case-sensitive order_id and handles partial/missing orders."""
        self._auth_as(self.finance_token)
        create_business_transaction(
            user=self.finance,
            business_transaction_id="BUS-UPPER",
            order_id="ORD-Case-1",
            amount="120.00",
            currency="INR",
            payment_status="SUCCESS",
            transaction_date="2026-11-28T10:00:00+05:30",
        )
        create_gateway_transaction(
            user=self.finance,
            gateway_transaction_id="GW-UPPER",
            order_id="ORD-Case-1",
            amount="120.00",
            currency="INR",
            payment_status="SUCCESS",
            transaction_date="2026-11-28T10:00:05+05:30",
        )
        create_business_transaction(
            user=self.finance,
            business_transaction_id="BUS-LOWER",
            order_id="ord-case-1",
            amount="99.00",
            currency="USD",
            payment_status="FAILED",
            transaction_date="2026-11-28T10:01:00+05:30",
        )

        # Exact uppercase/mixed match returns both
        res_upper = self.client.get(f"{self.order_lookup_url}?order_id=ORD-Case-1")
        self.assertEqual(res_upper.status_code, status.HTTP_200_OK)
        self.assertTrue(res_upper.data["has_business_transaction"])
        self.assertTrue(res_upper.data["has_gateway_transaction"])
        self.assertEqual(res_upper.data["business_transaction"]["business_transaction_id"], "BUS-UPPER")
        self.assertEqual(res_upper.data["gateway_transaction"]["gateway_transaction_id"], "GW-UPPER")

        # Lowercase variant does NOT collide or silently uppercase
        res_lower = self.client.get(f"{self.order_lookup_url}?order_id=ord-case-1")
        self.assertEqual(res_lower.status_code, status.HTTP_200_OK)
        self.assertTrue(res_lower.data["has_business_transaction"])
        self.assertFalse(res_lower.data["has_gateway_transaction"])
        self.assertIsNone(res_lower.data["gateway_transaction"])

        # Missing or blank order_id -> 400; unknown order_id -> 404
        self.assertEqual(self.client.get(self.order_lookup_url).status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(
            self.client.get(f"{self.order_lookup_url}?order_id=%20%20").status_code,
            status.HTTP_400_BAD_REQUEST,
        )
        self.assertEqual(
            self.client.get(f"{self.order_lookup_url}?order_id=DOES-NOT-EXIST").status_code,
            status.HTTP_404_NOT_FOUND,
        )

    def test_date_filters_and_query_parameter_validation(self) -> None:
        """Filters require aware ISO-8601 timestamps, reject date-only/naive/inverted ranges."""
        self._auth_as(self.finance_token)
        create_business_transaction(
            user=self.finance,
            business_transaction_id="BUS-DT-1",
            order_id="ORD-DT-1",
            amount="10.00",
            currency="INR",
            payment_status="SUCCESS",
            transaction_date="2026-11-28T09:00:00Z",
        )
        create_business_transaction(
            user=self.finance,
            business_transaction_id="BUS-DT-2",
            order_id="ORD-DT-2",
            amount="20.00",
            currency="USD",
            payment_status="FAILED",
            transaction_date="2026-11-28T12:00:00Z",
        )

        # Valid range + currency filter
        res = self.client.get(
            f"{self.business_list_url}?currency=USD&date_from=2026-11-28T11:00:00Z&date_to=2026-11-28T13:00:00Z"
        )
        self.assertEqual(res.status_code, status.HTTP_200_OK)
        self.assertEqual(res.data["count"], 1)
        self.assertEqual(res.data["results"][0]["order_id"], "ORD-DT-2")

        # Equal boundary date_from == date_to returns exact timestamp match
        eq_res = self.client.get(
            f"{self.business_list_url}?date_from=2026-11-28T09:00:00Z&date_to=2026-11-28T09:00:00Z"
        )
        self.assertEqual(eq_res.status_code, status.HTTP_200_OK)
        self.assertEqual(eq_res.data["count"], 1)

        # Invalid filters & unsupported query params -> 400
        for bad_query in (
            "?date_from=2026-11-28T10:00:00",  # naive
            "?date_from=2026-11-28",  # date-only
            "?date_to=2026-11-28",  # date-only
            "?date_from=2026-11-28T15:00:00Z&date_to=2026-11-28T10:00:00Z",  # date_from > date_to
            "?currency=EUR",
            "?currency=inr",
            "?payment_status=CANCELLED",
            "?import_batch=abc",
            "?import_batch=0",
            "?order_id=%20",
            "?gateway_transaction_id=GW-1",
            "?unknown_param=1",
        ):
            bad_res = self.client.get(f"{self.business_list_url}{bad_query}")
            self.assertEqual(bad_res.status_code, status.HTTP_400_BAD_REQUEST, bad_query)

        # Unsupported params rejected on gateway list and order lookup endpoints too
        for bad_gw_query in ("?business_transaction_id=BUS-1", "?unknown_param=1"):
            self.assertEqual(
                self.client.get(f"{self.gateway_list_url}{bad_gw_query}").status_code,
                status.HTTP_400_BAD_REQUEST,
                bad_gw_query,
            )

        for bad_order_query in ("?order_id=ORD-DT-1&page=1", "?order_id=ORD-DT-1&currency=INR"):
            self.assertEqual(
                self.client.get(f"{self.order_lookup_url}{bad_order_query}").status_code,
                status.HTTP_400_BAD_REQUEST,
                bad_order_query,
            )

    def test_import_batch_linkage_mass_assignment_immutability_and_pagination(self) -> None:
        """Verify batch eligibility enforcement, immutability (405), mass assignment (400), and pagination."""
        self._auth_as(self.admin_token)

        eligible_bus_batch = ImportBatch.objects.create(
            uploaded_by=self.admin,
            source_type=ImportBatch.SourceType.BUSINESS,
            file_name="eligible_partial.csv",
            file_hash=hashlib.sha256(b"eligible-partial").hexdigest(),
            total_records=3,
            successful_records=2,
            failed_records=1,
            import_status=ImportBatch.ImportStatus.COMPLETED,
        )
        ineligible_zero_batch = ImportBatch.objects.create(
            uploaded_by=self.admin,
            source_type=ImportBatch.SourceType.BUSINESS,
            file_name="zero_rows.csv",
            file_hash=hashlib.sha256(b"zero-rows").hexdigest(),
            total_records=0,
            successful_records=0,
            failed_records=0,
            import_status=ImportBatch.ImportStatus.COMPLETED,
        )
        wrong_source_batch = ImportBatch.objects.create(
            uploaded_by=self.admin,
            source_type=ImportBatch.SourceType.GATEWAY,
            file_name="gw.csv",
            file_hash=hashlib.sha256(b"wrong-src").hexdigest(),
            total_records=1,
            successful_records=1,
            failed_records=0,
            import_status=ImportBatch.ImportStatus.COMPLETED,
        )

        # Ineligible batch -> 400; wrong source -> 400; non-existent -> 400
        for bad_batch_id in (ineligible_zero_batch.id, wrong_source_batch.id, 999999):
            res = self.client.post(
                self.business_list_url,
                data=json.dumps(
                    {
                        "business_transaction_id": f"BUS-B-{bad_batch_id}",
                        "order_id": f"ORD-B-{bad_batch_id}",
                        "amount": "15.00",
                        "currency": "INR",
                        "payment_status": "SUCCESS",
                        "transaction_date": "2026-11-28T10:00:00Z",
                        "import_batch_id": bad_batch_id,
                    }
                ),
                content_type="application/json",
            )
            self.assertEqual(res.status_code, status.HTTP_400_BAD_REQUEST)

        # Mass assignment blocked
        mass_res = self.client.post(
            self.business_list_url,
            data=json.dumps(
                {
                    "business_transaction_id": "BUS-MASS",
                    "order_id": "ORD-MASS",
                    "amount": "15.00",
                    "currency": "INR",
                    "payment_status": "SUCCESS",
                    "transaction_date": "2026-11-28T10:00:00Z",
                    "created_by": 999,
                }
            ),
            content_type="application/json",
        )
        self.assertEqual(mass_res.status_code, status.HTTP_400_BAD_REQUEST)

        # Valid eligible partial batch link -> 201 + detail view + immutability 405
        created = self.client.post(
            self.business_list_url,
            data=json.dumps(
                {
                    "business_transaction_id": "BUS-ELIG-1",
                    "order_id": "ORD-ELIG-1",
                    "amount": "15.00",
                    "currency": "INR",
                    "payment_status": "SUCCESS",
                    "transaction_date": "2026-11-28T10:00:00Z",
                    "import_batch_id": eligible_bus_batch.id,
                }
            ),
            content_type="application/json",
        )
        self.assertEqual(created.status_code, status.HTTP_201_CREATED)
        self.assertEqual(created.data["import_batch"]["id"], eligible_bus_batch.id)

        detail_url = reverse("business-transaction-detail", kwargs={"pk": created.data["id"]})
        self.assertEqual(self.client.get(detail_url).status_code, status.HTTP_200_OK)
        self.assertEqual(self.client.patch(detail_url, {}).status_code, status.HTTP_405_METHOD_NOT_ALLOWED)
        self.assertEqual(self.client.delete(detail_url).status_code, status.HTTP_405_METHOD_NOT_ALLOWED)

        # Pagination check (create 54 more records = 55 total; PAGE_SIZE=50)
        for i in range(2, 56):
            BusinessTransaction.objects.create(
                business_transaction_id=f"BUS-PG-{i}",
                order_id=f"ORD-PG-{i}",
                amount=Decimal("10.00"),
                currency="INR",
                payment_status="SUCCESS",
                transaction_date=datetime(2026, 11, 28, 10, 0, i % 60, tzinfo=timezone.utc),
                import_batch=eligible_bus_batch,
                created_by=self.admin,
            )

        page1 = self.client.get(self.business_list_url)
        self.assertEqual(page1.status_code, status.HTTP_200_OK)
        self.assertEqual(page1.data["count"], 55)
        self.assertEqual(len(page1.data["results"]), 50)
        self.assertIsNotNone(page1.data["next"])

        page2 = self.client.get(f"{self.business_list_url}?page=2")
        self.assertEqual(page2.status_code, status.HTTP_200_OK)
        self.assertEqual(len(page2.data["results"]), 5)

        # Bounded queries (no N+1): 1 count + 1 select_related list query (+ 1 auth token query)
        with self.assertNumQueries(3):
            self.client.get(f"{self.business_list_url}?import_batch={eligible_bus_batch.id}")

        # Filter by business_transaction_id
        by_bus_id = self.client.get(f"{self.business_list_url}?business_transaction_id=BUS-ELIG-1")
        self.assertEqual(by_bus_id.status_code, status.HTTP_200_OK)
        self.assertEqual(by_bus_id.data["count"], 1)

    def test_gateway_api_list_detail_filters_validation_and_empty_json(self) -> None:
        """Verify Gateway list/detail/filters, 405 immutability, empty JSON, and invalid fields."""
        self._auth_as(self.finance_token)
        gw_batch = ImportBatch.objects.create(
            uploaded_by=self.finance,
            source_type=ImportBatch.SourceType.GATEWAY,
            file_name="gw_elig.csv",
            file_hash=hashlib.sha256(b"gw-elig").hexdigest(),
            total_records=1,
            successful_records=1,
            failed_records=0,
            import_status=ImportBatch.ImportStatus.COMPLETED,
        )

        # Empty JSON body -> 400 (required fields validation)
        empty_res = self.client.post(self.gateway_list_url, data="", content_type="application/json")
        self.assertEqual(empty_res.status_code, status.HTTP_400_BAD_REQUEST)

        # Invalid field payloads return 400 on both Business and Gateway APIs
        bad_payloads = [
            {"order_id": "   "},
            {"currency": "inr"},
            {"payment_status": "success"},
            {"transaction_date": "2026-11-28"},
            {"transaction_date": "2026-11-28T10:00:00"},
            {"transaction_date": 12345},
        ]
        for override in bad_payloads:
            payload = {
                "gateway_transaction_id": "GW-INV-1",
                "order_id": "ORD-INV-1",
                "amount": "10.00",
                "currency": "INR",
                "payment_status": "SUCCESS",
                "transaction_date": "2026-11-28T10:00:00Z",
                **override,
            }
            res = self.client.post(
                self.gateway_list_url,
                data=json.dumps(payload),
                content_type="application/json",
            )
            self.assertEqual(res.status_code, status.HTTP_400_BAD_REQUEST, override)

        # Blank business_transaction_id / gateway_transaction_id -> 400
        self.assertEqual(
            self.client.post(
                self.business_list_url,
                data=json.dumps(
                    {
                        "business_transaction_id": "   ",
                        "order_id": "ORD-INV-BID",
                        "amount": "10.00",
                        "currency": "INR",
                        "payment_status": "SUCCESS",
                        "transaction_date": "2026-11-28T10:00:00Z",
                    }
                ),
                content_type="application/json",
            ).status_code,
            status.HTTP_400_BAD_REQUEST,
        )
        self.assertEqual(
            self.client.post(
                self.gateway_list_url,
                data=json.dumps(
                    {
                        "gateway_transaction_id": "   ",
                        "order_id": "ORD-INV-GID",
                        "amount": "10.00",
                        "currency": "INR",
                        "payment_status": "SUCCESS",
                        "transaction_date": "2026-11-28T10:00:00Z",
                    }
                ),
                content_type="application/json",
            ).status_code,
            status.HTTP_400_BAD_REQUEST,
        )

        # Valid Gateway create + detail + list filters + 405 immutability
        created = self.client.post(
            self.gateway_list_url,
            data=json.dumps(
                {
                    "gateway_transaction_id": "GW-DETAIL-1",
                    "order_id": "ORD-GW-DETAIL-1",
                    "amount": "75.50",
                    "currency": "USD",
                    "payment_status": "SUCCESS",
                    "transaction_date": "2026-11-28T11:00:00Z",
                    "import_batch_id": gw_batch.id,
                }
            ),
            content_type="application/json",
        )
        self.assertEqual(created.status_code, status.HTTP_201_CREATED)
        gw_id = created.data["id"]

        detail_url = reverse("gateway-transaction-detail", kwargs={"pk": gw_id})
        detail_res = self.client.get(detail_url)
        self.assertEqual(detail_res.status_code, status.HTTP_200_OK)
        self.assertEqual(detail_res.data["gateway_transaction_id"], "GW-DETAIL-1")
        self.assertEqual(self.client.patch(detail_url, {}).status_code, status.HTTP_405_METHOD_NOT_ALLOWED)
        self.assertEqual(self.client.delete(detail_url).status_code, status.HTTP_405_METHOD_NOT_ALLOWED)

        filtered = self.client.get(
            f"{self.gateway_list_url}?gateway_transaction_id=GW-DETAIL-1&payment_status=SUCCESS"
        )
        self.assertEqual(filtered.status_code, status.HTTP_200_OK)
        self.assertEqual(filtered.data["count"], 1)

        # Service-layer validation checks for non-amount fields
        for bad_kwargs in (
            {"business_transaction_id": 123},
            {"order_id": 123},
            {"currency": "EUR"},
            {"payment_status": "BAD"},
            {"transaction_date": "2026-11-28"},
            {"import_batch": gw_batch},
        ):
            svc_args = {
                "user": self.finance,
                "business_transaction_id": "BUS-SVC-VAL",
                "order_id": "ORD-SVC-VAL",
                "amount": "10.00",
                "currency": "INR",
                "payment_status": "SUCCESS",
                "transaction_date": "2026-11-28T10:00:00Z",
                **bad_kwargs,
            }
            with self.assertRaises(DRFValidationError):
                create_business_transaction(**svc_args)


class BankSettlementModelAndOrmTests(TestCase):
    """Verify BankSettlement & BankSettlementItem constraints, MonetaryDecimalField options, and Admin."""

    def setUp(self) -> None:
        self.user = User.objects.create_user(
            username="settle_model_user",
            email="settle_model@example.com",
            password="StrongPassword#2026",
        )
        self.bank_batch = ImportBatch.objects.create(
            uploaded_by=self.user,
            source_type=ImportBatch.SourceType.BANK,
            file_name="bank_model.csv",
            file_hash=hashlib.sha256(b"bank-model").hexdigest(),
            import_status=ImportBatch.ImportStatus.PROCESSING,
        )
        self.gw_txn = GatewayTransaction.objects.create(
            gateway_transaction_id="GW-STL-1",
            order_id="ORD-STL-1",
            amount=Decimal("100.00"),
            currency="USD",
            payment_status="SUCCESS",
            transaction_date=datetime(2026, 11, 28, 10, 0, tzinfo=timezone.utc),
            created_by=self.user,
        )

    def _make_settlement(self, **overrides) -> BankSettlement:
        defaults = {
            "settlement_reference": "STL-REF-1",
            "settlement_date": date(2026, 11, 28),
            "currency": "INR",
            "gross_amount": Decimal("100.00"),
            "fee_amount": Decimal("5.00"),
            "refund_amount": Decimal("0.00"),
            "adjustment_amount": Decimal("0.00"),
            "net_amount": Decimal("95.00"),
            "import_batch": self.bank_batch,
            "created_by": self.user,
        }
        defaults.update(overrides)
        return BankSettlement(**defaults)

    def test_monetary_decimal_field_deconstruct_and_settlement_sign_rules(self) -> None:
        """MonetaryDecimalField preserves custom flags on deconstruct and keeps Phase 4 untouched."""
        bus_field = BusinessTransaction._meta.get_field("amount")
        _, _, _, bus_kwargs = bus_field.deconstruct()
        self.assertNotIn("allow_zero", bus_kwargs)
        self.assertNotIn("allow_negative", bus_kwargs)

        fee_field = BankSettlement._meta.get_field("fee_amount")
        _, _, _, fee_kwargs = fee_field.deconstruct()
        self.assertTrue(fee_kwargs["allow_zero"])
        self.assertNotIn("allow_negative", fee_kwargs)

        adj_field = BankSettlement._meta.get_field("adjustment_amount")
        _, _, _, adj_kwargs = adj_field.deconstruct()
        self.assertTrue(adj_kwargs["allow_zero"])
        self.assertTrue(adj_kwargs["allow_negative"])

        # Accept 10.500 trailing zero and signed adjustment / zero & negative net_amount per formula
        stl_neg_net = self._make_settlement(
            settlement_reference="STL-NEG-NET",
            gross_amount=Decimal("100.500"),
            fee_amount=Decimal("0.00"),
            refund_amount=Decimal("120.500"),
            adjustment_amount=Decimal("-10.500"),
            net_amount=Decimal("-30.500"),
        )
        stl_neg_net.full_clean()
        stl_neg_net.save()
        self.assertEqual(stl_neg_net.gross_amount, Decimal("100.50"))
        self.assertEqual(stl_neg_net.net_amount, Decimal("-30.50"))

        stl_zero_net = self._make_settlement(
            settlement_reference="STL-ZERO-NET",
            gross_amount=Decimal("10"),
            fee_amount=Decimal("10.5"),
            refund_amount=Decimal("0.00"),
            adjustment_amount=Decimal("0.50"),
            net_amount=Decimal("0.00"),
        )
        stl_zero_net.full_clean()
        stl_zero_net.save()
        self.assertEqual(stl_zero_net.net_amount, Decimal("0.00"))

        # Query lookups with 0 and negative operands succeed
        self.assertEqual(BankSettlement.objects.filter(fee_amount__gte=Decimal("0.00")).count(), 2)
        self.assertEqual(BankSettlement.objects.filter(adjustment_amount__lt=Decimal("0.00")).count(), 1)

    def test_settlement_precision_formula_sign_and_db_constraints(self) -> None:
        """All 6 settlement monetary fields enforce precision, signs, and formula across ORM paths."""
        # full_clean rejects 10.555, float, bool, negative fee/refund, non-positive gross, wrong net
        for bad_kwargs in (
            {"gross_amount": Decimal("10.555")},
            {"fee_amount": Decimal("10.555")},
            {"refund_amount": Decimal("10.555")},
            {"adjustment_amount": Decimal("10.555")},
            {"net_amount": Decimal("10.555")},
            {"gross_amount": Decimal("0.00")},
            {"fee_amount": Decimal("-0.01")},
            {"refund_amount": Decimal("-1.00")},
            {"net_amount": Decimal("99.00")},
            {"fee_amount": 5.0},
            {"adjustment_amount": True},
        ):
            stl = self._make_settlement(**bad_kwargs)
            with self.assertRaises(DjangoValidationError):
                stl.full_clean()

        # objects.create() and QuerySet.update() reject 10.555 and enforce DB CheckConstraints
        with self.assertRaises(DjangoValidationError):
            with transaction.atomic():
                BankSettlement.objects.create(
                    settlement_reference="STL-ORM-555",
                    settlement_date=date(2026, 11, 28),
                    currency="INR",
                    gross_amount=Decimal("10.555"),
                    fee_amount=Decimal("0.00"),
                    refund_amount=Decimal("0.00"),
                    adjustment_amount=Decimal("0.00"),
                    net_amount=Decimal("10.555"),
                    import_batch=self.bank_batch,
                    created_by=self.user,
                )

        with self.assertRaises(IntegrityError):
            with transaction.atomic():
                BankSettlement.objects.create(
                    settlement_reference="STL-DB-FORMULA",
                    settlement_date=date(2026, 11, 28),
                    currency="INR",
                    gross_amount=Decimal("100.00"),
                    fee_amount=Decimal("5.00"),
                    refund_amount=Decimal("0.00"),
                    adjustment_amount=Decimal("0.00"),
                    net_amount=Decimal("80.00"),
                    import_batch=self.bank_batch,
                    created_by=self.user,
                )

        with self.assertRaises(IntegrityError):
            with transaction.atomic():
                BankSettlement.objects.create(
                    settlement_reference="STL-DB-NEGFEE",
                    settlement_date=date(2026, 11, 28),
                    currency="INR",
                    gross_amount=Decimal("100.00"),
                    fee_amount=Decimal("-1.00"),
                    refund_amount=Decimal("0.00"),
                    adjustment_amount=Decimal("0.00"),
                    net_amount=Decimal("101.00"),
                    import_batch=self.bank_batch,
                    created_by=self.user,
                )

        # Valid settlement + item precision & UniqueConstraint + QuerySet.update()
        stl_ok = self._make_settlement(settlement_reference="STL-ITEM-TEST")
        stl_ok.full_clean()
        stl_ok.save()

        item = BankSettlementItem.objects.create(
            settlement=stl_ok,
            gateway_transaction=self.gw_txn,
            item_amount=Decimal("10.500"),
            row_number=2,
        )
        self.assertEqual(item.item_amount, Decimal("10.50"))
        self.assertEqual(item.settlement.import_batch_id, self.bank_batch.id)
        self.assertEqual(item.settlement.created_by_id, self.user.id)

        # Creation path rejects 10.555 and QuerySet.update() is blocked by immutability
        with self.assertRaises(DjangoValidationError):
            with transaction.atomic():
                BankSettlementItem.objects.create(
                    settlement=stl_ok,
                    gateway_transaction=GatewayTransaction.objects.create(
                        gateway_transaction_id="GW-ITEM-BAD-555",
                        order_id="ORD-ITEM-BAD-555",
                        amount=Decimal("20.00"),
                        currency="INR",
                        payment_status="SUCCESS",
                        transaction_date=self.gw_txn.transaction_date,
                        created_by=self.user,
                    ),
                    item_amount=Decimal("10.555"),
                    row_number=3,
                )

        with self.assertRaises(ImmutableSourceRecordError):
            BankSettlementItem.objects.filter(pk=item.pk).update(item_amount=Decimal("15.500"))
        item.refresh_from_db()
        self.assertEqual(item.item_amount, Decimal("10.50"))

        with self.assertRaises(IntegrityError):
            with transaction.atomic():
                BankSettlementItem.objects.create(
                    settlement=stl_ok,
                    gateway_transaction=self.gw_txn,
                    item_amount=Decimal("20.00"),
                    row_number=3,
                )

        for non_pos in (Decimal("0.00"), Decimal("-5.00")):
            with self.assertRaises(IntegrityError):
                with transaction.atomic():
                    BankSettlementItem.objects.create(
                        settlement=stl_ok,
                        gateway_transaction=GatewayTransaction.objects.create(
                            gateway_transaction_id=f"GW-ITEM-NP-{non_pos}",
                            order_id=f"ORD-ITEM-NP-{non_pos}",
                            amount=Decimal("20.00"),
                            currency="INR",
                            payment_status="SUCCESS",
                            transaction_date=self.gw_txn.transaction_date,
                            created_by=self.user,
                        ),
                        item_amount=non_pos,
                        row_number=4,
                    )

        # Same GatewayTransaction allowed in a DIFFERENT BankSettlement
        stl_other = self._make_settlement(settlement_reference="STL-OTHER")
        stl_other.save()
        item2 = BankSettlementItem.objects.create(
            settlement=stl_other,
            gateway_transaction=self.gw_txn,
            item_amount=Decimal("30.00"),
            row_number=2,
        )
        self.assertIn("STL-ITEM-TEST", str(stl_ok))
        self.assertIn("row=2", str(item2))

        # Normal instance deletion is blocked by source immutability
        with self.assertRaises(ImmutableSourceRecordError):
            self.gw_txn.delete()
        with self.assertRaises(ImmutableSourceRecordError):
            stl_ok.delete()
        self.assertTrue(GatewayTransaction.objects.filter(pk=self.gw_txn.pk).exists())
        self.assertTrue(BankSettlement.objects.filter(pk=stl_ok.pk).exists())

        # Underlying Django foreign-key PROTECT collector behavior remains intact
        with self.assertRaises(ProtectedError):
            dj_models.Model.delete(self.gw_txn)
        with self.assertRaises(ProtectedError):
            dj_models.Model.delete(stl_ok)

    def test_settlement_admins_are_strictly_read_only(self) -> None:
        """BankSettlementAdmin and BankSettlementItemAdmin disable add, change, delete."""
        admin_user = User.objects.create_superuser(
            username="stl_admin_view",
            email="stl_admin_view@example.com",
            password="StrongPassword#2026",
        )
        factory = RequestFactory()
        site = AdminSite()
        for model_cls, admin_cls in (
            (BankSettlement, BankSettlementAdmin),
            (BankSettlementItem, BankSettlementItemAdmin),
        ):
            ma = admin_cls(model_cls, site)
            req = factory.get("/admin/payments/")
            req.user = admin_user
            self.assertTrue(ma.has_view_permission(req))
            self.assertFalse(ma.has_add_permission(req))
            self.assertFalse(ma.has_change_permission(req))
            self.assertFalse(ma.has_delete_permission(req))

    def test_full_clean_for_import_preserves_invariants_and_executes_zero_queries(self) -> None:
        """
        full_clean_for_import() enforces all field, required-FK, monetary, precision,
        formula, batch, and row_number invariants with 0 SQL queries when using the
        importer's locked ImportBatch and validated User objects, leaving full_clean() unchanged.
        """
        with transaction.atomic():
            locked_batch = ImportBatch.objects.select_for_update().get(pk=self.bank_batch.pk)
            validated_user = User.objects.get(pk=self.user.pk)

            stl = BankSettlement(
                settlement_reference="STL-IMPORT-CLEAN-1",
                settlement_date=date(2026, 11, 28),
                currency="INR",
                gross_amount=Decimal("100.00"),
                fee_amount=Decimal("5.00"),
                refund_amount=Decimal("0.00"),
                adjustment_amount=Decimal("0.00"),
                net_amount=Decimal("95.00"),
                import_batch=locked_batch,
                created_by=validated_user,
            )
            with self.assertNumQueries(0):
                stl.full_clean_for_import()
            stl.save()

            # Ordinary full_clean() remains unchanged and still runs DB checks (FKs, unique, CheckConstraints)
            stl_full = self._make_settlement(
                settlement_reference="STL-FULL-CLEAN-UNCHANGED",
                import_batch=locked_batch,
                created_by=validated_user,
            )
            with self.assertNumQueries(21):  # 9 SELECTs (FKs + unique + 6 CheckConstraints) + 12 savepoints inside atomic()
                stl_full.full_clean()

            # Item exact importer construction runs 0 queries under full_clean_for_import()
            item = BankSettlementItem(
                settlement=stl,
                gateway_transaction=self.gw_txn,
                item_amount=Decimal("10.500"),
                row_number=2,
            )
            with self.assertNumQueries(0):
                item.full_clean_for_import()
            self.assertEqual(item.item_amount, Decimal("10.50"))
            with self.assertNumQueries(9):  # 5 SELECTs (FKs + UniqueConstraint + 2 CheckConstraints) + 4 savepoints
                item.full_clean()

        # Required FK IDs cannot be None
        for missing_fk in ({"import_batch": None}, {"created_by": None}):
            bad_stl = self._make_settlement(settlement_reference="STL-MISS-FK", **missing_fk)
            with self.assertRaises(DjangoValidationError):
                bad_stl.full_clean_for_import()

        for missing_item_fk in ({"settlement": None}, {"gateway_transaction": None}):
            bad_item_kwargs = {
                "settlement": stl,
                "gateway_transaction": self.gw_txn,
                "item_amount": Decimal("10.00"),
                "row_number": 2,
                **missing_item_fk,
            }
            with self.assertRaises(DjangoValidationError):
                BankSettlementItem(**bad_item_kwargs).full_clean_for_import()

        # Field, currency, precision, sign, formula, batch source/status, and row_number invariants
        wrong_source_batch = ImportBatch.objects.create(
            uploaded_by=self.user,
            source_type=ImportBatch.SourceType.BUSINESS,
            file_name="wrong_src.csv",
            file_hash=hashlib.sha256(b"wrong-src-bank-clean").hexdigest(),
            import_status=ImportBatch.ImportStatus.COMPLETED,
            total_records=1,
            successful_records=1,
            failed_records=0,
        )
        failed_bank_batch = ImportBatch.objects.create(
            uploaded_by=self.user,
            source_type=ImportBatch.SourceType.BANK,
            file_name="failed_src.csv",
            file_hash=hashlib.sha256(b"failed-src-bank-clean").hexdigest(),
            import_status=ImportBatch.ImportStatus.FAILED,
        )

        for bad_kwargs in (
            {"settlement_reference": ""},
            {"settlement_reference": "   "},
            {"settlement_reference": "S" * 101},
            {"currency": "EUR"},
            {"currency": "inr"},
            {"settlement_date": "28-11-2026"},
            {"settlement_date": None},
            {"gross_amount": Decimal("0.00")},
            {"gross_amount": Decimal("-1.00")},
            {"fee_amount": Decimal("-0.01")},
            {"refund_amount": Decimal("-0.01")},
            {"gross_amount": Decimal("10.555"), "net_amount": Decimal("5.555")},
            {"adjustment_amount": 5.0},
            {"adjustment_amount": True},
            {"net_amount": Decimal("90.00")},
            {"import_batch": wrong_source_batch},
            {"import_batch": failed_bank_batch},
        ):
            with self.subTest(bad_kwargs=bad_kwargs):
                with self.assertRaises(DjangoValidationError):
                    self._make_settlement(**bad_kwargs).full_clean_for_import()

        for bad_item_kwargs in (
            {"item_amount": Decimal("0.00")},
            {"item_amount": Decimal("-1.00")},
            {"item_amount": Decimal("10.555")},
            {"item_amount": 10.0},
            {"item_amount": True},
            {"row_number": 1},
            {"row_number": 0},
        ):
            kwargs = {
                "settlement": stl,
                "gateway_transaction": self.gw_txn,
                "item_amount": Decimal("10.00"),
                "row_number": 2,
                **bad_item_kwargs,
            }
            with self.assertRaises(DjangoValidationError):
                BankSettlementItem(**kwargs).full_clean_for_import()

    def test_bank_unique_constraint_detection_is_narrowly_scoped(self) -> None:
        """is_expected_unique_violation() matches only exact bank settlement/item unique constraints."""
        from types import SimpleNamespace
        from psycopg import errors as psycopg_errors

        class _RefUnique(psycopg_errors.UniqueViolation):
            sqlstate = "23505"
            diag = SimpleNamespace(constraint_name="bank_settlements_settlement_reference_key")

        class _ItemUnique(psycopg_errors.UniqueViolation):
            sqlstate = "23505"
            diag = SimpleNamespace(constraint_name="payments_bank_item_unique_settle_gw")

        class _OtherUnique(psycopg_errors.UniqueViolation):
            sqlstate = "23505"
            diag = SimpleNamespace(constraint_name="audit_logs_pkey")

        ref_err = IntegrityError("ref dup")
        ref_err.__cause__ = _RefUnique("dup")
        self.assertTrue(
            is_expected_unique_violation(
                ref_err,
                expected_constraints=BANK_SETTLEMENT_REF_UNIQUE_CONSTRAINTS,
            )
        )
        self.assertFalse(
            is_expected_unique_violation(
                ref_err,
                expected_constraints=BANK_SETTLEMENT_ITEM_UNIQUE_CONSTRAINTS,
            )
        )

        item_err = IntegrityError("item dup")
        item_err.__cause__ = _ItemUnique("dup")
        self.assertTrue(
            is_expected_unique_violation(
                item_err,
                expected_constraints=BANK_SETTLEMENT_ITEM_UNIQUE_CONSTRAINTS,
            )
        )
        self.assertFalse(
            is_expected_unique_violation(
                item_err,
                expected_constraints=BANK_SETTLEMENT_REF_UNIQUE_CONSTRAINTS,
            )
        )

        other_unique = IntegrityError("other unique")
        other_unique.__cause__ = _OtherUnique("dup")
        self.assertFalse(
            is_expected_unique_violation(
                other_unique,
                expected_constraints=BANK_SETTLEMENT_REF_UNIQUE_CONSTRAINTS
                | BANK_SETTLEMENT_ITEM_UNIQUE_CONSTRAINTS,
            )
        )


class BankSettlementReadApiTests(APITestCase):
    """Verify GET settlement & settlement-item listing, details, filters, RBAC, and pagination."""

    def setUp(self) -> None:
        self.finance = User.objects.create_user(
            username="stl_api_fin",
            email="stl_api_fin@example.com",
            password="StrongPassword#2026",
            role=User.Role.FINANCE,
        )
        self.fin_token = Token.objects.create(user=self.finance)
        self.batch = ImportBatch.objects.create(
            uploaded_by=self.finance,
            source_type=ImportBatch.SourceType.BANK,
            file_name="stl_api.csv",
            file_hash=hashlib.sha256(b"stl-api").hexdigest(),
            total_records=2,
            successful_records=2,
            failed_records=0,
            import_status=ImportBatch.ImportStatus.COMPLETED,
        )
        self.gw1 = GatewayTransaction.objects.create(
            gateway_transaction_id="GW-API-STL-1",
            order_id="ORD-API-STL-1",
            amount=Decimal("100.00"),
            currency="USD",
            payment_status="SUCCESS",
            transaction_date=datetime(2026, 11, 28, 9, 0, tzinfo=timezone.utc),
            created_by=self.finance,
        )
        self.stl1 = BankSettlement.objects.create(
            settlement_reference="STL-API-1",
            settlement_date=date(2026, 11, 27),
            currency="INR",
            gross_amount=Decimal("200.00"),
            fee_amount=Decimal("10.00"),
            refund_amount=Decimal("0.00"),
            adjustment_amount=Decimal("5.00"),
            net_amount=Decimal("195.00"),
            import_batch=self.batch,
            created_by=self.finance,
        )
        self.stl2 = BankSettlement.objects.create(
            settlement_reference="STL-API-2",
            settlement_date=date(2026, 11, 28),
            currency="USD",
            gross_amount=Decimal("100.00"),
            fee_amount=Decimal("2.00"),
            refund_amount=Decimal("0.00"),
            adjustment_amount=Decimal("0.00"),
            net_amount=Decimal("98.00"),
            import_batch=self.batch,
            created_by=self.finance,
        )
        BankSettlementItem.objects.create(
            settlement=self.stl1,
            gateway_transaction=self.gw1,
            item_amount=Decimal("190.00"),
            row_number=2,
        )

    def test_settlement_list_detail_items_filters_rbac_and_errors(self) -> None:
        """Verify RBAC, filters, invalid filter 400s, detail nested items, 405 immutability."""
        list_url = reverse("bank-settlement-list")
        items_url = reverse("bank-settlement-item-list")
        detail_url = reverse("bank-settlement-detail", args=[self.stl1.id])

        self.assertEqual(self.client.get(list_url).status_code, status.HTTP_401_UNAUTHORIZED)
        self.assertEqual(self.client.get(items_url).status_code, status.HTTP_401_UNAUTHORIZED)

        self.client.credentials(HTTP_AUTHORIZATION=f"Token {self.fin_token.key}")
        self.assertEqual(self.client.post(list_url, {}).status_code, status.HTTP_405_METHOD_NOT_ALLOWED)
        self.assertEqual(self.client.delete(detail_url).status_code, status.HTTP_405_METHOD_NOT_ALLOWED)

        # Filters on settlements
        res = self.client.get(
            f"{list_url}?settlement_reference=STL-API-1&currency=INR"
            f"&settlement_date=2026-11-27&date_from=2026-11-27&date_to=2026-11-28"
            f"&import_batch={self.batch.id}"
        )
        self.assertEqual(res.status_code, status.HTTP_200_OK)
        self.assertEqual(res.data["count"], 1)
        self.assertEqual(res.data["results"][0]["item_count"], 1)
        self.assertEqual(res.data["results"][0]["computed_items_total"], "190.00")

        # Detail endpoint includes ordered items & cross-currency gateway metadata
        d_res = self.client.get(detail_url)
        self.assertEqual(d_res.status_code, status.HTTP_200_OK)
        self.assertEqual(len(d_res.data["items"]), 1)
        self.assertEqual(d_res.data["items"][0]["gateway_transaction_id"], "GW-API-STL-1")
        self.assertEqual(d_res.data["items"][0]["gateway_currency"], "USD")
        self.assertEqual(d_res.data["currency"], "INR")

        # Settlement items filters + derived batch/creator
        i_res = self.client.get(
            f"{items_url}?settlement_reference=STL-API-1&gateway_transaction_id=GW-API-STL-1"
            f"&currency=INR&settlement_date=2026-11-27&date_from=2026-11-27&date_to=2026-11-28"
            f"&import_batch={self.batch.id}"
        )
        self.assertEqual(i_res.status_code, status.HTTP_200_OK)
        self.assertEqual(i_res.data["count"], 1)
        self.assertEqual(i_res.data["results"][0]["import_batch"]["id"], self.batch.id)
        self.assertEqual(i_res.data["results"][0]["created_by"]["username"], "stl_api_fin")

        # Invalid filters & unsupported query params -> 400
        for bad_q in (
            "?date_from=2026-11-29&date_to=2026-11-27",
            "?settlement_date=28-11-2026",
            "?currency=EUR",
            "?import_batch=0",
            "?settlement_reference=%20",
            "?unknown_param=1",
        ):
            self.assertEqual(self.client.get(f"{list_url}{bad_q}").status_code, status.HTTP_400_BAD_REQUEST)
            self.assertEqual(self.client.get(f"{items_url}{bad_q}").status_code, status.HTTP_400_BAD_REQUEST)

        self.assertEqual(
            self.client.get(f"{list_url}?gateway_transaction_id=GW-API-STL-1").status_code,
            status.HTTP_400_BAD_REQUEST,
        )
        self.assertEqual(
            self.client.get(f"{items_url}?gateway_transaction_id=%20").status_code,
            status.HTTP_400_BAD_REQUEST,
        )


class SourceRecordImmutabilityTests(TestCase):
    """Comprehensive ORM immutability tests across all four financial source models."""

    def setUp(self) -> None:
        self.user = User.objects.create_user(
            username="immut_user",
            email="immut@example.com",
            password="StrongPassword#2026",
        )
        self.aware_dt = datetime(2026, 11, 28, 12, 0, 0, tzinfo=timezone.utc)
        self.bus_batch = ImportBatch.objects.create(
            uploaded_by=self.user,
            source_type=ImportBatch.SourceType.BUSINESS,
            file_name="immut_bus.csv",
            file_hash=hashlib.sha256(b"immut-bus").hexdigest(),
            total_records=2,
            successful_records=2,
            failed_records=0,
            import_status=ImportBatch.ImportStatus.COMPLETED,
        )
        self.gw_batch = ImportBatch.objects.create(
            uploaded_by=self.user,
            source_type=ImportBatch.SourceType.GATEWAY,
            file_name="immut_gw.csv",
            file_hash=hashlib.sha256(b"immut-gw").hexdigest(),
            total_records=2,
            successful_records=2,
            failed_records=0,
            import_status=ImportBatch.ImportStatus.COMPLETED,
        )
        self.bank_batch = ImportBatch.objects.create(
            uploaded_by=self.user,
            source_type=ImportBatch.SourceType.BANK,
            file_name="immut_bank.csv",
            file_hash=hashlib.sha256(b"immut-bank").hexdigest(),
            total_records=2,
            successful_records=2,
            failed_records=0,
            import_status=ImportBatch.ImportStatus.COMPLETED,
        )

    def _create_source_fixtures(self) -> dict:
        """Create one initial persisted record for each of the four immutable models."""
        bus = BusinessTransaction.objects.create(
            business_transaction_id="BUS-IMM-1",
            order_id="ORD-IMM-1",
            amount=Decimal("100.00"),
            currency="INR",
            payment_status="SUCCESS",
            transaction_date=self.aware_dt,
            import_batch=self.bus_batch,
            created_by=self.user,
        )
        gw = GatewayTransaction.objects.create(
            gateway_transaction_id="GW-IMM-1",
            order_id="ORD-IMM-1",
            amount=Decimal("100.00"),
            currency="INR",
            payment_status="SUCCESS",
            transaction_date=self.aware_dt,
            import_batch=self.gw_batch,
            created_by=self.user,
        )
        stl = BankSettlement(
            settlement_reference="STL-IMM-1",
            settlement_date=date(2026, 11, 28),
            currency="INR",
            gross_amount=Decimal("100.00"),
            fee_amount=Decimal("2.00"),
            refund_amount=Decimal("0.00"),
            adjustment_amount=Decimal("0.00"),
            net_amount=Decimal("98.00"),
            import_batch=self.bank_batch,
            created_by=self.user,
        )
        stl.save()
        item = BankSettlementItem(
            settlement=stl,
            gateway_transaction=gw,
            item_amount=Decimal("100.00"),
            row_number=2,
        )
        item.save()
        return {
            "bus": bus,
            "gw": gw,
            "stl": stl,
            "item": item,
        }

    def test_all_four_source_models_block_save_delete_and_queryset_mutations(self) -> None:
        """All 4 source models block save variations, delete, update, bulk_update, and conflict upserts."""
        records = self._create_source_fixtures()
        bus = records["bus"]
        gw = records["gw"]
        stl = records["stl"]
        item = records["item"]

        specs = [
            (
                BusinessTransaction,
                bus,
                "amount",
                Decimal("100.00"),
                Decimal("999.00"),
                BusinessTransaction(
                    business_transaction_id="BUS-IMM-1",
                    order_id="ORD-IMM-CONFLICT",
                    amount=Decimal("777.00"),
                    currency="INR",
                    payment_status="SUCCESS",
                    transaction_date=self.aware_dt,
                    import_batch=self.bus_batch,
                    created_by=self.user,
                ),
                ["business_transaction_id"],
            ),
            (
                GatewayTransaction,
                gw,
                "amount",
                Decimal("100.00"),
                Decimal("999.00"),
                GatewayTransaction(
                    gateway_transaction_id="GW-IMM-1",
                    order_id="ORD-IMM-CONFLICT",
                    amount=Decimal("777.00"),
                    currency="INR",
                    payment_status="SUCCESS",
                    transaction_date=self.aware_dt,
                    import_batch=self.gw_batch,
                    created_by=self.user,
                ),
                ["gateway_transaction_id"],
            ),
            (
                BankSettlement,
                stl,
                "gross_amount",
                Decimal("100.00"),
                Decimal("999.00"),
                BankSettlement(
                    settlement_reference="STL-IMM-1",
                    settlement_date=date(2026, 11, 28),
                    currency="INR",
                    gross_amount=Decimal("777.00"),
                    fee_amount=Decimal("0.00"),
                    refund_amount=Decimal("0.00"),
                    adjustment_amount=Decimal("0.00"),
                    net_amount=Decimal("777.00"),
                    import_batch=self.bank_batch,
                    created_by=self.user,
                ),
                ["settlement_reference"],
            ),
            (
                BankSettlementItem,
                item,
                "item_amount",
                Decimal("100.00"),
                Decimal("999.00"),
                BankSettlementItem(
                    settlement=stl,
                    gateway_transaction=gw,
                    item_amount=Decimal("777.00"),
                    row_number=2,
                ),
                ["settlement", "gateway_transaction"],
            ),
        ]

        for model_cls, obj, field_name, orig_val, new_val, conflict_obj, unique_fields in specs:
            # 1. Saving existing persisted record with NO changes fails
            with self.assertRaises(ImmutableSourceRecordError):
                obj.save()

            # 2. Updating persisted record via save(), save(update_fields=...), save(force_update=True) fails
            setattr(obj, field_name, new_val)
            with self.assertRaises(ImmutableSourceRecordError):
                obj.save()
            with self.assertRaises(ImmutableSourceRecordError):
                obj.save(update_fields=[field_name])
            with self.assertRaises(ImmutableSourceRecordError):
                obj.save(force_update=True)
            with self.assertRaises(ImmutableSourceRecordError):
                obj.save(force_insert=True)

            # 3. Deleting existing persisted record via instance delete() fails
            with self.assertRaises(ImmutableSourceRecordError):
                obj.delete()

            # 4. QuerySet.update() fails (manager & filtered queryset)
            with self.assertRaises(ImmutableSourceRecordError):
                model_cls.objects.filter(pk=obj.pk).update(**{field_name: new_val})
            with self.assertRaises(ImmutableSourceRecordError):
                model_cls.objects.update(**{field_name: new_val})

            # 5. QuerySet.delete() fails
            with self.assertRaises(ImmutableSourceRecordError):
                model_cls.objects.filter(pk=obj.pk).delete()
            with self.assertRaises(ImmutableSourceRecordError):
                model_cls.objects.all().delete()

            # 6. QuerySet.bulk_update() fails
            with self.assertRaises(ImmutableSourceRecordError):
                model_cls.objects.bulk_update([obj], [field_name])
            with self.assertRaises(ImmutableSourceRecordError):
                model_cls.objects.filter(pk=obj.pk).bulk_update([obj], [field_name])

            # 7. bulk_create(update_conflicts=True) fails
            with self.assertRaises(ImmutableSourceRecordError):
                model_cls.objects.bulk_create(
                    [conflict_obj],
                    update_conflicts=True,
                    update_fields=[field_name],
                    unique_fields=unique_fields,
                )

            # 8. DB record still exists with exact original values untouched
            fresh = model_cls.objects.get(pk=obj.pk)
            self.assertEqual(getattr(fresh, field_name), orig_val)
            self.assertEqual(model_cls.objects.count(), 1)

        # Reverse related manager mutations are also blocked
        with self.assertRaises(ImmutableSourceRecordError):
            self.bus_batch.business_transactions.update(amount=Decimal("555.00"))
        with self.assertRaises(ImmutableSourceRecordError):
            stl.items.all().delete()
        bus.refresh_from_db()
        item.refresh_from_db()
        self.assertEqual(bus.amount, Decimal("100.00"))
        self.assertEqual(item.item_amount, Decimal("100.00"))

        # Explicit PK construction cannot overwrite an existing row via UPDATE (hits PK IntegrityError)
        with self.assertRaises(IntegrityError):
            with transaction.atomic():
                BusinessTransaction(
                    id=bus.pk,
                    business_transaction_id="BUS-IMM-PK-OVERWRITE",
                    order_id="ORD-IMM-PK-OVERWRITE",
                    amount=Decimal("888.00"),
                    currency="INR",
                    payment_status="SUCCESS",
                    transaction_date=self.aware_dt,
                    created_by=self.user,
                ).save()
        bus.refresh_from_db()
        self.assertEqual(bus.business_transaction_id, "BUS-IMM-1")
        self.assertEqual(bus.amount, Decimal("100.00"))

    def test_normal_bulk_create_inserts_remain_supported_across_all_source_models(self) -> None:
        """Normal bulk_create() without update_conflicts continues working across all 4 models."""
        bus_rows = BusinessTransaction.objects.bulk_create(
            [
                BusinessTransaction(
                    business_transaction_id="BUS-BC-1",
                    order_id="ORD-BC-1",
                    amount=Decimal("50.00"),
                    currency="INR",
                    payment_status="SUCCESS",
                    transaction_date=self.aware_dt,
                    import_batch=self.bus_batch,
                    created_by=self.user,
                ),
                BusinessTransaction(
                    business_transaction_id="BUS-BC-2",
                    order_id="ORD-BC-2",
                    amount=Decimal("60.00"),
                    currency="USD",
                    payment_status="PENDING",
                    transaction_date=self.aware_dt,
                    import_batch=self.bus_batch,
                    created_by=self.user,
                ),
            ]
        )
        gw_rows = GatewayTransaction.objects.bulk_create(
            [
                GatewayTransaction(
                    gateway_transaction_id="GW-BC-1",
                    order_id="ORD-BC-1",
                    amount=Decimal("50.00"),
                    currency="INR",
                    payment_status="SUCCESS",
                    transaction_date=self.aware_dt,
                    import_batch=self.gw_batch,
                    created_by=self.user,
                ),
                GatewayTransaction(
                    gateway_transaction_id="GW-BC-2",
                    order_id="ORD-BC-2",
                    amount=Decimal("60.00"),
                    currency="USD",
                    payment_status="PENDING",
                    transaction_date=self.aware_dt,
                    import_batch=self.gw_batch,
                    created_by=self.user,
                ),
            ]
        )
        stl_rows = BankSettlement.objects.bulk_create(
            [
                BankSettlement(
                    settlement_reference="STL-BC-1",
                    settlement_date=date(2026, 11, 28),
                    currency="INR",
                    gross_amount=Decimal("50.00"),
                    fee_amount=Decimal("0.00"),
                    refund_amount=Decimal("0.00"),
                    adjustment_amount=Decimal("0.00"),
                    net_amount=Decimal("50.00"),
                    import_batch=self.bank_batch,
                    created_by=self.user,
                )
            ]
        )
        item_rows = BankSettlementItem.objects.bulk_create(
            [
                BankSettlementItem(
                    settlement=stl_rows[0],
                    gateway_transaction=gw_rows[0],
                    item_amount=Decimal("50.00"),
                    row_number=2,
                )
            ]
        )

        self.assertEqual(len(bus_rows), 2)
        self.assertEqual(len(gw_rows), 2)
        self.assertEqual(len(stl_rows), 1)
        self.assertEqual(len(item_rows), 1)
        self.assertEqual(BusinessTransaction.objects.count(), 2)
        self.assertEqual(GatewayTransaction.objects.count(), 2)
        self.assertEqual(BankSettlement.objects.count(), 1)
        self.assertEqual(BankSettlementItem.objects.count(), 1)


@override_settings(
    SECURE_SSL_REDIRECT=False,
    SESSION_COOKIE_SECURE=False,
    CSRF_COOKIE_SECURE=False,
)
class DecimalSafeJSONParserSizeSecurityTests(APITestCase):
    """Verify DecimalSafeJSONParser enforces 1 MB body caps while preserving decimal/NaN checks."""

    def setUp(self) -> None:
        self.finance = User.objects.create_user(
            username="parser_sec_fin",
            email="parser_sec_fin@example.com",
            password="FinanceStrongPassword#2026",
            role=User.Role.FINANCE,
        )
        self.fin_token = Token.objects.create(user=self.finance)
        self.business_url = reverse("business-transaction-list-create")

    def test_decimal_safe_parser_enforces_1mb_limit_with_token_auth_and_preserves_precision(
        self,
    ) -> None:
        """Accept <= 1 MB valid Decimal JSON, reject > 1 MB (chunked & Content-Length), preserve NaN/Inf."""
        self.client.credentials(HTTP_AUTHORIZATION=f"Token {self.fin_token.key}")

        # 1. Under 1 MB (~950 KB with whitespace) accepted and decimal precision preserved
        base = (
            '{"business_transaction_id": "BUS-SIZE-OK", '
            '"order_id": "ORD-SIZE-OK", '
            '"amount": 10.500, '
            '"currency": "INR", '
            '"payment_status": "SUCCESS", '
            '"transaction_date": "2026-11-28T10:15:00+05:30"}'
        )
        pad = " " * ((950 * 1024) - len(base))
        under_body = base[:-1] + pad + "}"
        ok_res = self.client.post(self.business_url, data=under_body, content_type="application/json")
        self.assertEqual(ok_res.status_code, status.HTTP_201_CREATED, ok_res.data)
        self.assertEqual(ok_res.data["amount"], "10.50")

        # 2. Over 1 MB with TokenAuth rejected with HTTP 400 and persists nothing
        huge_id = "X" * ((1024 * 1024) + 100)
        over_body = (
            f'{{"business_transaction_id": "{huge_id}", '
            '"order_id": "ORD-SIZE-BIG", '
            '"amount": 25.00, '
            '"currency": "INR", '
            '"payment_status": "SUCCESS", '
            '"transaction_date": "2026-11-28T10:15:00+05:30"}'
        )
        big_res = self.client.post(self.business_url, data=over_body, content_type="application/json")
        self.assertEqual(big_res.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("1 MB", str(big_res.data))
        self.assertFalse(BusinessTransaction.objects.filter(order_id="ORD-SIZE-BIG").exists())

        # 3. Direct chunked stream without Content-Length stops strictly at <= max_bytes + 1
        parser = DecimalSafeJSONParser()
        five_mb = b'{"x":"' + (b"a" * (5 * 1024 * 1024)) + b'"}'

        class _SpyBoundedStream:
            def __init__(self, payload: bytes) -> None:
                self._buf = io.BytesIO(payload)
                self.read_args: list[int] = []

            def read(self, size: int) -> bytes:
                self.read_args.append(size)
                return self._buf.read(size)

        spy_stream = _SpyBoundedStream(five_mb)
        req = RequestFactory().post(self.business_url, data=b"", content_type="application/json")
        req.META.pop("CONTENT_LENGTH", None)
        with self.assertRaises(ParseError):
            parser.parse(spy_stream, parser_context={"request": req})
        self.assertTrue(spy_stream.read_args)
        self.assertTrue(all(isinstance(arg, int) and arg > 0 for arg in spy_stream.read_args))
        self.assertLessEqual(sum(spy_stream.read_args), settings.MAX_JSON_BODY_SIZE_BYTES + 1)
        self.assertEqual(spy_stream._buf.tell(), settings.MAX_JSON_BODY_SIZE_BYTES + 1)

        # 3b. Unbounded-only stream (read() taking 0 args) is rejected cleanly with ParseError
        class _UnboundedOnlyStream:
            def __init__(self) -> None:
                self.unbounded_called = False

            def read(self) -> bytes:
                self.unbounded_called = True
                return b"{}"

        bad_stream = _UnboundedOnlyStream()
        with self.assertRaises(ParseError):
            parser.parse(bad_stream, parser_context={"request": req})
        self.assertFalse(bad_stream.unbounded_called)

        class _NoReadStream:
            pass

        with self.assertRaises(ParseError):
            parser.parse(_NoReadStream(), parser_context={"request": req})

        # 4. NaN / Infinity / -Infinity and >2 decimal precision still fail cleanly with 400
        for bad_num in ("NaN", "Infinity", "-Infinity", "12.345"):
            bad_body = (
                '{"business_transaction_id": "BUS-NAN-1", '
                '"order_id": "ORD-NAN-1", '
                f'"amount": {bad_num}, '
                '"currency": "INR", '
                '"payment_status": "SUCCESS", '
                '"transaction_date": "2026-11-28T10:15:00+05:30"}'
            )
            bad_res = self.client.post(self.business_url, data=bad_body, content_type="application/json")
            self.assertEqual(bad_res.status_code, status.HTTP_400_BAD_REQUEST)
