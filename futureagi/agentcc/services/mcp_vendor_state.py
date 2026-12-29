"""Short binding locks and optimistic snapshots; never call a vendor here."""

from __future__ import annotations

from datetime import datetime
from uuid import UUID

from django.db.models import QuerySet

from agentcc.models.mcp_vendor import AgentccMCPVendorBinding as Binding


def locked_bindings() -> QuerySet[Binding]:
    """Return a row-locked binding queryset without locking shared org/vault rows."""
    return Binding.objects.select_for_update(of=("self",)).select_related(
        "organization", "credential"
    )


def revision(binding: Binding) -> tuple[int, UUID, int, str, datetime | None]:
    """Return the optimistic concurrency revision tuple for a vendor binding."""
    return (
        binding.version,
        binding.credential_id,
        binding.credential.version,
        binding.credential.status,
        binding.credential.token_expires_at,
    )


def current(binding: Binding, snapshot: Binding) -> bool:
    """Return whether ``binding`` is still enabled and matches ``snapshot``."""
    return binding.enabled and revision(binding) == revision(snapshot)
