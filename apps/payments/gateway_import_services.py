"""Service layer for Gateway Transaction CSV import (two-tier atomic batch strategy)."""

from typing import Any

from apps.imports.models import ImportBatch
from apps.payments.models import GatewayTransaction
from apps.payments.services import GATEWAY_UNIQUE_CONSTRAINTS
from apps.payments.transaction_import_services import (
    fetch_existing_transaction_values,
    import_payment_transactions_csv,
)

GATEWAY_CSV_HEADERS = (
    "gateway_transaction_id",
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
    """Fetch existing GatewayTransaction identifiers in bounded chunks."""
    return fetch_existing_transaction_values(
        model_class=GatewayTransaction,
        field_name=field_name,
        candidates=candidates,
    )


def import_gateway_transactions_csv(*, user, uploaded_file, **worker_kwargs) -> dict[str, Any]:
    """Validate and ingest a Gateway Transactions CSV file."""
    return import_payment_transactions_csv(
        user=user,
        uploaded_file=uploaded_file,
        model_class=GatewayTransaction,
        source_type=ImportBatch.SourceType.GATEWAY,
        csv_headers=GATEWAY_CSV_HEADERS,
        txn_id_field="gateway_transaction_id",
        unique_constraints=GATEWAY_UNIQUE_CONSTRAINTS,
        created_action="GATEWAY_TRANSACTION_CREATED",
        batch_imported_action="GATEWAY_TRANSACTION_IMPORTED",
        entity_type="GATEWAY_TRANSACTION",
        entity_label="GatewayTransaction",
        resource_label="gateway transaction",
        fetch_existing_fn=_fetch_existing_field_values,
        **worker_kwargs,
    )
