"""Org config settings that need a paid plan or a licence to turn on.

Every route that makes a config version active asks here. A self-hosted install
is refused only what the full config save names. The routes of the guardrail
policies have a check of their own.
"""

from collections.abc import Collection

from pydantic import TypeAdapter

from agentcc.models import AgentccOrgConfig
from agentcc.services.config_push import (
    _RULE_TO_REGISTRY,
    UNBUILDABLE_ERRORS,
    pushed_guardrails,
)
from agentcc.services.ip_allowlist import adds_ip_entries
from tfc import ee_gating
from tfc.capabilities import service as capability_service
from tfc.ee_gating import EEFeature
from tfc.licensing.types import DeploymentLocation

_ENABLED = TypeAdapter(bool)
# The gateway runs its own check under these names, whatever the provider.
_BUILT_IN_CHECKS = frozenset(_RULE_TO_REGISTRY.values()) | {"input-validation"}


def require_licence_to_turn_on(
    active: AgentccOrgConfig | None,
    config: AgentccOrgConfig,
    *,
    self_hosted: Collection[EEFeature] = (),
) -> None:
    """Raise ``FeatureUnavailable`` when ``config`` turns on data masking,
    Protect, audit export or the IP lists and the organization may not use it.

    A feature that ``active``, the version it replaces, already runs is not
    checked: its settings can be kept, changed or turned off. The IP lists are
    the exception: entries can be kept or taken off, and a new one is checked.

    Off the cloud only the features in ``self_hosted`` are checked. Self-hosted
    users turn the others on without a licence today, and keep that.
    """
    on_cloud = capability_service.get_deployment_location() == DeploymentLocation.CLOUD
    if not on_cloud and not self_hosted:
        return
    stored = active or AgentccOrgConfig()
    turned_on = []
    if _is_on(config.privacy) and not _is_on(stored.privacy):
        turned_on.append(EEFeature.DATA_MASKING)
    if (
        config.guardrails != stored.guardrails
        and _runs_protect(config, unreadable=True)
        and not _runs_protect(stored, unreadable=False)
    ):
        turned_on.append(EEFeature.PROTECT)
    if _is_on(config.audit) and not _is_on(stored.audit):
        turned_on.append(EEFeature.AUDIT_LOGS)
    if _is_on(config.ip_acl) and (
        not _is_on(stored.ip_acl)
        or any(
            adds_ip_entries(config.ip_acl.get(name), stored.ip_acl.get(name))
            for name in ("allow", "deny")
        )
    ):
        turned_on.append(EEFeature.IP_ALLOWLIST)
    if not on_cloud:
        turned_on = [feature for feature in turned_on if feature in self_hosted]
    for feature in turned_on:
        ee_gating.check_ee_feature(feature, org_id=str(config.organization_id))


def _is_on(section: object) -> bool:
    """Whether the gateway applies a privacy or audit section. It reads only
    ``enabled``: patterns or sinks kept in a section turned off do nothing."""
    if not isinstance(section, dict):
        return False
    try:
        return _ENABLED.validate_python(section.get("enabled"))
    except ValueError:
        # Null is off; the gateway contract refuses any other value.
        return False


def _runs_protect(config: AgentccOrgConfig, *, unreadable: bool) -> bool:
    """Whether the gateway runs a Future AGI check, org-wide or for a key.

    Read from the section as pushed, where every stored shape is one map and
    the provider is in the check's config. ``unreadable`` is the answer for a
    section that cannot be read alone. A push can still send its checks: saved
    key policies replace the ones in the section.
    """
    try:
        guardrails = pushed_guardrails(config)
    except (AttributeError, *UNBUILDABLE_ERRORS):
        return unreadable
    return any(
        check.get("enabled") is True
        and (check.get("config") or {}).get("provider") == "futureagi"
        and name not in _BUILT_IN_CHECKS
        for section in (guardrails, *(guardrails.get("key_policies") or ()))
        for name, check in (section.get("checks") or {}).items()
    )
