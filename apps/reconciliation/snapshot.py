"""Consistent REPEATABLE READ snapshot capture and canonical SHA-256 scope hashing."""

import hashlib
import json
from dataclasses import dataclass

from django.db import connection
from django.db.models import Q

from apps.imports.models import ImportBatch
from apps.payments.models import (
    BankSettlement,
    BankSettlementItem,
    BusinessTransaction,
    GatewayTransaction,
)
from apps.reconciliation.exceptions import (
    EmptyReconciliationScopeError,
    ReconciliationIsolationError,
)


_NON_BANK_PARTIAL_SOURCE_LABELS = {
    ImportBatch.SourceType.BUSINESS: "Business",
    ImportBatch.SourceType.GATEWAY: "Gateway",
}


def _format_partial_import_warning(batch: dict) -> str:
    """
    Format a deterministic run-level warning string for a partial import batch.

    Preserves the historical Bank warning message format intact while reporting
    status and row counters for Business and Gateway partial imports.
    """
    source_type = batch["source_type"]
    batch_id = int(batch["id"])
    if source_type == ImportBatch.SourceType.BANK:
        return (
            f"Bank import batch #{batch_id} ('{batch['file_name']}') completed "
            f"with {batch['failed_records']} failed row(s)."
        )
    source_label = _NON_BANK_PARTIAL_SOURCE_LABELS[source_type]
    return (
        f"{source_label} import batch #{batch_id} "
        f"({source_type}, file '{batch['file_name']}', status={batch['import_status']}) "
        f"completed with {batch['successful_records']} succeeded, "
        f"{batch['failed_records']} failed, {batch['total_records']} total row(s)."
    )


@dataclass(frozen=True)
class ReconciliationSnapshot:
    """Immutable in-memory container holding the exact 7-list snapshot and warnings."""

    snapshot_scope: dict[str, list[int]]
    scope_hash: str
    has_partial_bank_import: bool
    partial_import_warnings: list[str]
    partial_bank_batch_ids: frozenset[int]
    has_partial_business_import: bool = False
    has_partial_gateway_import: bool = False
    partial_business_batch_ids: frozenset[int] = frozenset()
    partial_gateway_batch_ids: frozenset[int] = frozenset()


def set_repeatable_read_isolation() -> None:
    """
    Set PostgreSQL REPEATABLE READ isolation before the first query in Tier 1.

    Raises `ReconciliationIsolationError` if the isolation statement cannot be applied.
    """
    try:
        with connection.cursor() as cursor:
            cursor.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ")
    except Exception as exc:
        raise ReconciliationIsolationError(
            "Failed to establish PostgreSQL REPEATABLE READ isolation level."
        ) from exc


def compute_scope_hash(snapshot_scope: dict[str, list[int]]) -> str:
    """Compute canonical UTF-8 SHA-256 hex digest from the exact 7 sorted ID lists."""
    canonical_json = json.dumps(snapshot_scope, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical_json.encode("utf-8")).hexdigest()


def capture_reconciliation_snapshot() -> ReconciliationSnapshot:
    """
    Capture all 7 eligible sorted source ID lists from the active database snapshot.

    Must execute inside an active Tier 1 `REPEATABLE READ` transaction so all 7 queries
    observe the exact same PostgreSQL MVCC snapshot.
    """
    eligible_batches = list(
        ImportBatch.objects.filter(
            import_status=ImportBatch.ImportStatus.COMPLETED,
            successful_records__gte=1,
        )
        .values(
            "id",
            "source_type",
            "file_name",
            "import_status",
            "total_records",
            "successful_records",
            "failed_records",
        )
        .order_by("id")
    )

    business_batch_ids: list[int] = []
    gateway_batch_ids: list[int] = []
    bank_batch_ids: list[int] = []
    partial_business_ids: set[int] = set()
    partial_gateway_ids: set[int] = set()
    partial_bank_ids: set[int] = set()
    partial_import_warnings: list[str] = []

    batch_buckets = {
        ImportBatch.SourceType.BUSINESS: (business_batch_ids, partial_business_ids),
        ImportBatch.SourceType.GATEWAY: (gateway_batch_ids, partial_gateway_ids),
        ImportBatch.SourceType.BANK: (bank_batch_ids, partial_bank_ids),
    }

    for batch in eligible_batches:
        source_type = batch["source_type"]
        bucket = batch_buckets.get(source_type)
        if bucket is None:
            continue
        batch_id = int(batch["id"])
        target_ids, target_partial_ids = bucket
        target_ids.append(batch_id)
        if batch["failed_records"] > 0:
            target_partial_ids.add(batch_id)
            partial_import_warnings.append(_format_partial_import_warning(batch))

    business_transaction_ids = list(
        BusinessTransaction.objects.filter(
            Q(import_batch_id__in=business_batch_ids) | Q(import_batch_id__isnull=True)
        )
        .order_by("id")
        .values_list("id", flat=True)
    )
    gateway_transaction_ids = list(
        GatewayTransaction.objects.filter(
            Q(import_batch_id__in=gateway_batch_ids) | Q(import_batch_id__isnull=True)
        )
        .order_by("id")
        .values_list("id", flat=True)
    )
    bank_settlement_ids = list(
        BankSettlement.objects.filter(import_batch_id__in=bank_batch_ids)
        .order_by("id")
        .values_list("id", flat=True)
    )
    bank_settlement_item_ids = list(
        BankSettlementItem.objects.filter(settlement_id__in=bank_settlement_ids)
        .order_by("id")
        .values_list("id", flat=True)
    )

    if (
        not business_transaction_ids
        and not gateway_transaction_ids
        and not bank_settlement_ids
    ):
        raise EmptyReconciliationScopeError()

    snapshot_scope: dict[str, list[int]] = {
        "business_batch_ids": sorted(business_batch_ids),
        "gateway_batch_ids": sorted(gateway_batch_ids),
        "bank_batch_ids": sorted(bank_batch_ids),
        "business_transaction_ids": sorted(business_transaction_ids),
        "gateway_transaction_ids": sorted(gateway_transaction_ids),
        "bank_settlement_ids": sorted(bank_settlement_ids),
        "bank_settlement_item_ids": sorted(bank_settlement_item_ids),
    }
    return ReconciliationSnapshot(
        snapshot_scope=snapshot_scope,
        scope_hash=compute_scope_hash(snapshot_scope),
        has_partial_bank_import=bool(partial_bank_ids),
        partial_import_warnings=partial_import_warnings,
        partial_bank_batch_ids=frozenset(partial_bank_ids),
        has_partial_business_import=bool(partial_business_ids),
        has_partial_gateway_import=bool(partial_gateway_ids),
        partial_business_batch_ids=frozenset(partial_business_ids),
        partial_gateway_batch_ids=frozenset(partial_gateway_ids),
    )
