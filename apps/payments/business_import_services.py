"""Service layer for Business Transaction CSV import (two-tier atomic batch strategy)."""

from typing import Any

from apps.imports.models import ImportBatch
from apps.payments.models import BusinessTransaction
from apps.payments.services import BUSINESS_UNIQUE_CONSTRAINTS
from apps.payments.transaction_import_services import (
    fetch_existing_transaction_values,
    import_payment_transactions_csv,
)

BUSINESS_CSV_HEADERS = (
    "business_transaction_id",
    "order_id",
    "amount",
    "currency",
    "payment_status",
    "transaction_date",
)


def _fetch_existing_field_values(
    *,
    field_name: str,
    candidates: set[str],
) -> set[str]:
    """Fetch existing BusinessTransaction identifiers in bounded chunks."""
    return fetch_existing_transaction_values(
        model_class=BusinessTransaction,
        field_name=field_name,
        candidates=candidates,
    )


def import_business_transactions_csv(*, user, uploaded_file, **worker_kwargs) -> dict[str, Any]:
    """Validate and ingest a Business Transactions CSV file."""
    return import_payment_transactions_csv(
        user=user,
        uploaded_file=uploaded_file,
        model_class=BusinessTransaction,
        source_type=ImportBatch.SourceType.BUSINESS,
        csv_headers=BUSINESS_CSV_HEADERS,
        txn_id_field="business_transaction_id",
        unique_constraints=BUSINESS_UNIQUE_CONSTRAINTS,
        created_action="BUSINESS_TRANSACTION_CREATED",
        batch_imported_action="BUSINESS_TRANSACTION_IMPORTED",
        entity_type="BUSINESS_TRANSACTION",
        entity_label="BusinessTransaction",
        resource_label="business transaction",
        fetch_existing_fn=_fetch_existing_field_values,
        **worker_kwargs,
    )
