"""Org config settings that need a paid plan or a licence to turn on.

Every route that makes a config version active asks here, so no route can
turn on what another one refuses.
"""

from pydantic import TypeAdapter

from agentcc.models import AgentccOrgConfig
from agentcc.services.config_push import (
    _RULE_TO_REGISTRY,
    OrgConfigRejected,
    pushed_guardrails,
)
from tfc import ee_gating
from tfc.ee_gating import EEFeature

_ENABLED = TypeAdapter(bool)
# The gateway runs its own check under these names, whatever the provider.
_BUILT_IN_CHECKS = frozenset(_RULE_TO_REGISTRY.values()) | {"input-validation"}


def require_licence_to_turn_on(
    active: AgentccOrgConfig | None, config: AgentccOrgConfig
) -> None:
    """Raise ``FeatureUnavailable`` when ``config`` turns on data masking,
    Protect or audit export and the organization may not use it.

    A feature that ``active``, the version it replaces, already runs is not
    checked: its settings can be kept, changed or turned off.

    Raises ``OrgConfigRejected`` when the new guardrails cannot be read: what
    they turn on is then not known.
    """
    stored = active or AgentccOrgConfig()
    turned_on = []
    if _is_on(config.privacy) and not _is_on(stored.privacy):
        turned_on.append(EEFeature.DATA_MASKING)
    if config.guardrails != stored.guardrails and not _stored_runs_protect(stored):
        try:
            runs_protect = _runs_protect(config)
        except (AttributeError, TypeError, ValueError):
            # Not chained: the contract's error repeats the value it refused.
            raise OrgConfigRejected(
                "The gateway cannot accept this config: its guardrails section "
                "cannot be read."
            ) from None
        if runs_protect:
            turned_on.append(EEFeature.PROTECT)
    if _is_on(config.audit) and not _is_on(stored.audit):
        turned_on.append(EEFeature.AUDIT_LOGS)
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


def _runs_protect(config: AgentccOrgConfig) -> bool:
    """Whether the gateway runs a Future AGI check, org-wide or for a key.

    Read from the section as pushed, where every stored shape is one map and
    the provider is in the check's config.
    """
    guardrails = pushed_guardrails(config)
    return any(
        check.get("enabled") is True
        and (check.get("config") or {}).get("provider") == "futureagi"
        and name not in _BUILT_IN_CHECKS
        for section in (guardrails, *(guardrails.get("key_policies") or ()))
        for name, check in (section.get("checks") or {}).items()
    )


def _stored_runs_protect(stored: AgentccOrgConfig) -> bool:
    try:
        return _runs_protect(stored)
    except (AttributeError, TypeError, ValueError):
        return False  # The gateway cannot load it, so it runs none of it.
