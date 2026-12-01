"""Gateway API key metadata names that only the platform may set.

The gateway's auth plugin copies every stored metadata entry ``name`` into
the request as ``key_<name>``. These names land on slots the gateway reads
as the key's identity and permissions after authentication:

* ``org_id`` -> ``key_org_id``: which organization's config and provider
  credentials serve the request (tenant/resolve.go, cache/scope.go).
* ``type`` -> ``key_type``: internal, managed or byok, which picks the
  providers allowed and whether credits apply (provider_failover.go,
  handlers.go, plugins/credits/credits.go).
* ``access_groups`` -> ``key_access_groups``: model alias access.
* ``team`` and ``role`` -> ``key_team`` and ``key_role``: RBAC, budgets and
  audit (plugins/rbac/rbac.go, plugins/audit/audit.go).
* ``allow_policy_override`` -> ``key_allow_policy_override``: per-request
  guardrail policy overrides (guardrails/plugin.go).

Names starting with ``auth_`` or ``key_`` are reserved as well, so a later
slot cannot be reached the same way.
"""

RESERVED_KEY_METADATA_NAMES = frozenset(
    {"org_id", "type", "access_groups", "team", "role", "allow_policy_override"}
)
RESERVED_KEY_METADATA_PREFIXES = ("auth_", "key_")
RESERVED_KEY_METADATA_MESSAGE = (
    "Metadata names org_id, type, access_groups, team, role and "
    "allow_policy_override, and names starting with auth_ or key_, are "
    "reserved for the platform."
)


def reserved_key_metadata_names(metadata):
    """The reserved names present in ``metadata``, sorted."""
    if not isinstance(metadata, dict):
        return []
    return sorted(
        name
        for name in metadata
        if str(name) in RESERVED_KEY_METADATA_NAMES
        or str(name).startswith(RESERVED_KEY_METADATA_PREFIXES)
    )


def platform_key_metadata(metadata, organization_id):
    """Key metadata as the platform sends it to the gateway.

    Reserved names are dropped and ``org_id`` is always the key's own
    organization, so a stored value can never point a key at another
    organization or change what kind of key it is.
    """
    metadata = metadata if isinstance(metadata, dict) else {}
    reserved = set(reserved_key_metadata_names(metadata))
    cleaned = {
        name: value for name, value in metadata.items() if name not in reserved
    }
    if organization_id:
        cleaned["org_id"] = str(organization_id)
    return cleaned
