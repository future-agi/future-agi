"""Lookup and revocation helpers for gateway API keys and grants on member removal."""

from __future__ import annotations

from functools import partial

from django.db import transaction
from django.db.models import Q
from django.utils import timezone

from tfc.utils.audit import get_current_actor, log_audit

_CURRENT_ACTOR = object()


def list_member_created_gateway_keys(organization, user_id) -> list[dict[str, str]]:
    """Return active gateway keys created by ``user_id`` in ``organization``.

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


def revoke_member_gateway_keys_in_atomic(
    organization,
    user_id,
    *,
    report_organization=None,
    actor=_CURRENT_ACTOR,
) -> list[dict[str, str]]:
    """Lock and mark REVOKED every active ``AgentccAPIKey`` for ``user_id``
    inside the caller's ``transaction.atomic()`` block, write one audit entry
    per revoked key, and schedule best-effort gateway revocation on commit.

    When ``organization`` is provided, only keys in that organization are
    revoked (preserving keys in other organizations). When ``organization`` is
    ``None`` (full account deletion/global deactivation), active keys across
    all organizations are revoked.

    Returns the non-secret ``[{"id", "name"}]`` list of active, non-deleted,
    non-expired keys that were revoked in ``report_organization`` (defaulting
    to ``organization``), preserving the existing member-removal response
    contract without exposing secrets, prefixes, hashes, or gateway key IDs.
    Safe and idempotent when called repeatedly or when no active keys exist.

    ``actor`` is who ended the member's access; without it the audit entries
    name the current request's user.
    """
    if user_id is None:
        return []

    try:
        from agentcc.models.api_key import AgentccAPIKey
        from agentcc.services.auth_bridge import revoke_gateway_key_best_effort
    except ImportError:
        return []

    qs = AgentccAPIKey._base_manager.select_for_update().filter(
        user_id=user_id,
        status=AgentccAPIKey.ACTIVE,
    )
    if organization is not None:
        qs = qs.filter(organization=organization)

    active_keys = list(qs.order_by("pk"))
    if not active_keys:
        return []

    now = timezone.now()
    target_report_org = (
        report_organization if report_organization is not None else organization
    )
    reported_rows: list[tuple[str, str]] = []
    if target_report_org is not None:
        target_org_id = getattr(target_report_org, "pk", target_report_org)
        reported_rows = sorted(
            (
                (str(key.id), key.name)
                for key in active_keys
                if key.organization_id == target_org_id
                and not key.deleted
                and (key.expires_at is None or key.expires_at > now)
            ),
            key=lambda item: (item[1], item[0]),
        )

    pks = [key.pk for key in active_keys]
    seen_gw_ids: set[str] = set()
    gw_ids: list[str] = []
    for key in active_keys:
        if key.gateway_key_id and key.gateway_key_id not in seen_gw_ids:
            seen_gw_ids.add(key.gateway_key_id)
            gw_ids.append(key.gateway_key_id)

    AgentccAPIKey._base_manager.filter(pk__in=pks).update(
        status=AgentccAPIKey.REVOKED,
        updated_at=now,
    )
    _audit_revoked_keys(
        active_keys,
        acting_organization=target_report_org,
        actor=get_current_actor() if actor is _CURRENT_ACTOR else actor,
    )
    for gw_id in gw_ids:
        transaction.on_commit(partial(revoke_gateway_key_best_effort, gw_id))

    return [{"id": key_id, "name": name} for key_id, name in reported_rows]


def _audit_revoked_keys(keys, *, acting_organization, actor) -> None:
    """Write one entry per key, in the key's own organization.

    A key of another organization goes when the whole account is turned off:
    that organization reads what happened, not who did it elsewhere.
    """
    from accounts.models import Organization
    from accounts.models.audit_log import AuditAction, AuditScope

    acting_id = getattr(acting_organization, "pk", acting_organization)
    organizations = Organization._base_manager.in_bulk(
        {key.organization_id for key in keys if key.organization_id}
    )
    for key in keys:
        organization = organizations.get(key.organization_id)
        if organization is None:
            continue
        log_audit(
            organization=organization,
            action=AuditAction.GATEWAY_KEY_REVOKED,
            scope=AuditScope.ORGANIZATION,
            target_id=key.pk,
            changes={"name": key.name, "status": key.REVOKED},
            metadata={"reason": "The key's creator lost access to the organization."},
            actor=actor if str(key.organization_id) == str(acting_id) else None,
        )


def revoke_member_mcp_oauth_grants(user_id, *, organization_id=None) -> None:
    """Revoke MCP OAuth grants for ``user_id`` (optionally scoped to an org)."""
    if user_id is None:
        return
    try:
        from mcp_server.oauth_revocation import revoke_mcp_oauth_grants
    except ImportError:
        return
    revoke_mcp_oauth_grants(user_id=user_id, organization_id=organization_id)
