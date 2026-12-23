"""Org config settings that need a paid plan or a licence to turn on.

Every route that makes a config version active asks here. On the cloud no
route can turn on what another one refuses. A self-hosted install is refused
only what the full config save names.
"""

from collections.abc import Collection

from pydantic import TypeAdapter

from agentcc.models import AgentccOrgConfig
from agentcc.services.config_push import _RULE_TO_REGISTRY, pushed_guardrails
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
    Protect or audit export and the organization may not use it.

    A feature that ``active``, the version it replaces, already runs is not
    checked: its settings can be kept, changed or turned off.

    Off the cloud only the features in ``self_hosted`` are checked. Self-hosted
    users turn the others on without a licence today, and keep that.
    """
    stored = active or AgentccOrgConfig()
    turned_on = []
    if _is_on(config.privacy) and not _is_on(stored.privacy):
        turned_on.append(EEFeature.DATA_MASKING)
    if (
        config.guardrails != stored.guardrails
        and _runs_protect(config)
        and not _runs_protect(stored)
    ):
        turned_on.append(EEFeature.PROTECT)
    if _is_on(config.audit) and not _is_on(stored.audit):
        turned_on.append(EEFeature.AUDIT_LOGS)
    if capability_service.get_deployment_location() != DeploymentLocation.CLOUD:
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


def _runs_protect(config: AgentccOrgConfig) -> bool:
    """Whether the gateway runs a Future AGI check, org-wide or for a key.

    Read from the section as pushed, where every stored shape is one map and
    the provider is in the check's config.
    """
    try:
        guardrails = pushed_guardrails(config)
    except (AttributeError, TypeError, ValueError):
        return False  # The gateway cannot load it, so it runs none of it.
    return any(
        check.get("enabled") is True
        and (check.get("config") or {}).get("provider") == "futureagi"
        and name not in _BUILT_IN_CHECKS
        for section in (guardrails, *(guardrails.get("key_policies") or ()))
        for name, check in (section.get("checks") or {}).items()
    )
