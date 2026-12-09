"""Shared batch enrichment and window parsing helpers for attribution analytics.

Used by Connected Accounts analytics (`/agentcc/account-pools/analytics`) and
MCP Connectors live analytics (`/agentcc/mcp/analytics/`,
`/agentcc/gateways/<gateway_id>/mcp-analytics/`).

All lookups are strictly scoped to the caller's organization so no cross-org
API keys or user emails can ever be leaked.
"""

from datetime import UTC, datetime, timedelta
from uuid import UUID

from django.utils import timezone

from agentcc.models import AgentccAPIKey

RANGE_DELTAS = {
    "24h": timedelta(hours=24),
    "7d": timedelta(days=7),
    "30d": timedelta(days=30),
}
VALID_RANGES = frozenset(RANGE_DELTAS.keys())
VALID_SCOPES = frozenset({"all", "personal", "workspace"})


def parse_analytics_window(params, *, now=None):
    """Validate `range` and `scope` query params.

    Returns ``(range_key, scope_key, cutoff_dt, error_message)``.
    ``error_message`` is ``None`` when valid.
    """
    range_key = (params.get("range") or "7d").strip().lower()
    if range_key not in VALID_RANGES:
        return (
            None,
            None,
            None,
            "Invalid range. Must be one of: 24h, 7d, 30d.",
        )

    scope_key = (params.get("scope") or "all").strip().lower()
    if scope_key not in VALID_SCOPES:
        return (
            None,
            None,
            None,
            "Invalid scope. Must be one of: all, personal, workspace.",
        )

    anchor = now if now is not None else timezone.now()
    if timezone.is_naive(anchor):
        anchor = timezone.make_aware(anchor, UTC)
    cutoff = anchor - RANGE_DELTAS[range_key]
    return range_key, scope_key, cutoff, None


def format_iso_utc(dt):
    """Format a datetime as ISO-8601 UTC with `Z` suffix, or None."""
    if dt is None:
        return None
    if isinstance(dt, str):
        return dt
    if isinstance(dt, datetime):
        if timezone.is_naive(dt):
            dt = dt.replace(tzinfo=UTC)
        return dt.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    return str(dt)


def _as_uuid(value):
    try:
        return UUID(str(value))
    except (ValueError, TypeError, AttributeError):
        return None


def resolve_api_keys(org_id, api_key_ids):
    """Batch-resolve org-scoped `api_key_id` values to `{key_name, key_prefix}`.

    Matches by `gateway_key_id` first, then by UUID `id` for any remaining
    UUID-shaped identifiers, always strictly filtered to `organization_id=org_id`.
    """
    unique_ids = {str(k).strip() for k in api_key_ids if k and str(k).strip()}
    if not unique_ids:
        return {}

    resolved = {}
    rows = AgentccAPIKey.no_workspace_objects.filter(
        organization_id=org_id,
        gateway_key_id__in=unique_ids,
    ).values("gateway_key_id", "id", "name", "key_prefix")

    for row in rows:
        gw_id = row["gateway_key_id"]
        entry = {
            "key_name": row["name"] or gw_id,
            "key_prefix": row["key_prefix"] or "",
        }
        if gw_id:
            resolved[gw_id] = entry
        resolved[str(row["id"])] = entry

    unresolved_uuids = [
        uid for k in unique_ids if k not in resolved and (uid := _as_uuid(k)) is not None
    ]
    if unresolved_uuids:
        by_pk = AgentccAPIKey.no_workspace_objects.filter(
            organization_id=org_id,
            id__in=unresolved_uuids,
        ).values("id", "name", "key_prefix")
        for row in by_pk:
            pk_str = str(row["id"])
            resolved[pk_str] = {
                "key_name": row["name"] or pk_str,
                "key_prefix": row["key_prefix"] or "",
            }

    return resolved


def resolve_users(org_id, user_ids):
    """Batch-resolve org-member `user_id` values to `{email, display_name}`.

    Only resolves Django `User` rows that belong to `org_id` via
    `OrganizationMembership` so cross-org user PII is never exposed. External
    or non-UUID identifiers fall back to the raw string.
    """
    unique_ids = {str(u).strip() for u in user_ids if u and str(u).strip()}
    if not unique_ids:
        return {}

    uuid_map = {}
    for raw in unique_ids:
        parsed = _as_uuid(raw)
        if parsed is not None:
            uuid_map[parsed] = raw

    resolved = {}
    if uuid_map:
        from accounts.models import User  # noqa: PLC0415

        rows = (
            User.objects.filter(
                id__in=list(uuid_map.keys()),
                organization_memberships__organization_id=org_id,
                organization_memberships__deleted=False,
            )
            .distinct()
            .values("id", "email", "name")
        )
        for row in rows:
            uid_str = str(row["id"])
            email = row["email"] or ""
            display = row["name"] or email or uid_str
            info = {"email": email, "display_name": display}
            resolved[uid_str] = info
            original = uuid_map.get(row["id"])
            if original:
                resolved[original] = info

    return resolved


def user_info_for(resolved_users, user_id):
    """Return `{email, display_name}` for `user_id` with safe fallback."""
    if not user_id:
        return {"email": "", "display_name": ""}
    if user_id in resolved_users:
        return resolved_users[user_id]
    return {
        "email": user_id if "@" in user_id else "",
        "display_name": user_id,
    }


def api_key_info_for(resolved_keys, api_key_id):
    """Return `{key_name, key_prefix}` for `api_key_id` with safe fallback."""
    if not api_key_id:
        return {"key_name": "", "key_prefix": ""}
    if api_key_id in resolved_keys:
        return resolved_keys[api_key_id]
    return {
        "key_name": api_key_id,
        "key_prefix": "",
    }
