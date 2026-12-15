"""Lookup helpers for org-shared gateway keys created by a member."""

from __future__ import annotations

from django.db.models import Q
from django.utils import timezone


def list_member_created_gateway_keys(organization, user_id) -> list[dict[str, str]]:
    """Return active org-shared gateway keys created by ``user_id`` in ``organization``.

    Only ``id`` and ``name`` are projected so key prefixes, hashes, and
    underlying gateway key identifiers are never fetched or returned.
    """
    if organization is None or user_id is None:
        return []

    try:
        from agentcc.models import AgentccAPIKey
    except ImportError:
        return []

    now = timezone.now()
    rows = (
        AgentccAPIKey.no_workspace_objects.filter(
            organization=organization,
            user_id=user_id,
            status=AgentccAPIKey.ACTIVE,
            deleted=False,
        )
        .filter(Q(expires_at__isnull=True) | Q(expires_at__gt=now))
        .order_by("name", "id")
        .values_list("id", "name")
    )
    return [{"id": str(key_id), "name": name} for key_id, name in rows]
