"""Atomic uniqueness checks for attaching a provider customer_call_id."""

from collections.abc import Callable, Iterable
from typing import Any

from django.db import connection, transaction

from simulate.models.test_execution import CallExecution

DUPLICATE_CUSTOMER_CALL_ID_ERROR = (
    "Customer call ID is already attached to another call."
)


def _customer_call_lock_name(customer_call_id: str) -> str:
    return f"voice-customer-call-id:{customer_call_id}"


def claimed_customer_call_ids(
    candidate_ids: Iterable[str | None],
    *,
    exclude_call_execution_id: Any = None,
) -> set[str]:
    """Return candidate customer_call_ids already attached to another CallExecution."""
    normalized: list[str] = []
    for cid in candidate_ids:
        if isinstance(cid, str) and cid.strip():
            normalized.append(cid.strip())
    if not normalized:
        return set()
    # Provider IDs are claimed across organizations, including soft-deleted
    # calls. Keep the same all_objects scope in the locked check below.
    queryset = CallExecution.all_objects.filter(customer_call_id__in=normalized)
    if exclude_call_execution_id is not None:
        queryset = queryset.exclude(id=exclude_call_execution_id)
    rows = queryset.values_list("customer_call_id", flat=True)
    return {str(cid) for cid in rows if cid}


def is_customer_call_id_claimed(
    customer_call_id: str | None,
    *,
    exclude_call_execution_id: Any = None,
) -> bool:
    """True when another CallExecution already holds ``customer_call_id``."""
    if not isinstance(customer_call_id, str) or not customer_call_id.strip():
        return False
    return bool(
        claimed_customer_call_ids(
            [customer_call_id.strip()],
            exclude_call_execution_id=exclude_call_execution_id,
        )
    )


def persist_claimed_customer_call(
    call_execution_id: Any,
    customer_call_id: str | None,
    apply_updates: Callable[[CallExecution], list[str]],
) -> CallExecution | None:
    """Atomically claim ``customer_call_id`` for ``call_execution_id`` and save.

    Serializes concurrent claims on the same ``customer_call_id`` using a
    PostgreSQL transaction-scoped advisory lock. Returns the saved
    ``CallExecution`` on success, or ``None`` without writing if another
    ``CallExecution`` already holds ``customer_call_id``.
    """
    if not isinstance(customer_call_id, str) or not customer_call_id.strip():
        return None
    clean_id = customer_call_id.strip()
    # Imported here: harness_agent_versions reaches this module through
    # hosted_harness at import time, so a top-level import would be circular.
    from simulate.services.harness_agent_versions import advisory_xact_lock

    with transaction.atomic():
        if connection.vendor == "postgresql":
            advisory_xact_lock(_customer_call_lock_name(clean_id))
        duplicate = (
            CallExecution.all_objects.filter(customer_call_id=clean_id)
            .exclude(id=call_execution_id)
            .exists()
        )
        if duplicate:
            return None
        locked_call = CallExecution.no_workspace_objects.select_for_update().get(
            id=call_execution_id
        )
        update_fields = list(apply_updates(locked_call))
        if "customer_call_id" not in update_fields:
            update_fields.append("customer_call_id")
        locked_call.customer_call_id = clean_id
        locked_call.save(update_fields=update_fields)
        return locked_call
