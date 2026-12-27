"""The log storage mode that nobody can turn on anew on the cloud.

``observe_100`` stores the same as ``raw_050`` until its requests reach Observe.
Billing's Data retention does not offer it for that reason, and a config version
cannot turn it on either. An organization that runs with it keeps it.
"""

from agentcc.models import AgentccOrgConfig
from agentcc.services.config_push import resolve_org_log_storage_mode
from agentcc.services.settings_errors import SettingsRefused
from tfc.capabilities import service as capability_service
from tfc.licensing.types import DeploymentLocation

NOT_OFFERED = "observe_100"
NOT_OFFERED_MESSAGE = (
    "This log storage mode cannot be chosen at the moment. It stores the same as "
    "raw_050 (Raw gateway logs). Nothing was changed."
)


def turns_on_mode_not_offered(
    active: AgentccOrgConfig | None, config: AgentccOrgConfig
) -> bool:
    """Whether ``config`` would change the mode in use to the one not offered.

    A mode that is saved outside the config wins over both versions, so then the
    answer is no. Self-hosted installs choose freely, as before.
    """
    before = (active.privacy if active is not None else None) or {}
    after = config.privacy or {}
    if (
        before == after
        or capability_service.get_deployment_location() != DeploymentLocation.CLOUD
    ):
        return False
    org_id = config.organization_id
    return (
        resolve_org_log_storage_mode(org_id, after) == NOT_OFFERED
        and resolve_org_log_storage_mode(org_id, before) != NOT_OFFERED
    )


def refuse_mode_not_offered(
    active: AgentccOrgConfig | None, config: AgentccOrgConfig
) -> None:
    if turns_on_mode_not_offered(active, config):
        raise SettingsRefused(NOT_OFFERED_MESSAGE)
