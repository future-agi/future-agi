"""
Guardrail Sync Service — merges guardrail policies into the org config
and pushes the result to the gateway.
"""

import structlog
from django.db import transaction

from agentcc.models import AgentccOrgConfig
from agentcc.models.guardrail_policy import AgentccGuardrailPolicy
from agentcc.services.config_push import MCPCredentialPlacementRefused
from agentcc.services.org_config_writer import lock_org

logger = structlog.get_logger(__name__)


def policy_guardrails(org):
    """The guardrails section a policy sync writes for ``org``, and the number
    of policies it merged: the checks of the org's active global policies,
    by priority, the last policy winning per check name, as a checks list
    whose entries name their policy (``_policy``).

    The Guardrails page's switch and edit on such a section write the version
    they save with this section too (guardrail_policy_checks), so a later
    sync keeps what they changed.
    """
    # Gather only SCOPE_GLOBAL active policies ordered by priority
    policies = list(
        AgentccGuardrailPolicy.no_workspace_objects.filter(
            organization=org,
            is_active=True,
            deleted=False,
            scope=AgentccGuardrailPolicy.SCOPE_GLOBAL,
        ).order_by("priority", "name")
    )

    # Merge checks — last policy wins per check name
    merged_checks = {}
    for policy in policies:
        for check in policy.checks:
            name = check.get("name")
            if name:
                merged_checks[name] = {
                    **check,
                    "_policy": str(policy.id),
                    "_policy_name": policy.name,
                    "_mode": policy.mode,
                    "_scope": policy.scope,
                }

    # With no check left in any active global policy, the section is an empty
    # checks list, which the push sends as an empty section, so the gateway
    # stops running the checks it had. Earlier releases stored
    # {"enabled": false, "checks": []} here, a push the gateway contract
    # refused (release round 6B, fix (a)).
    merged_guardrails = {"checks": list(merged_checks.values())}
    if merged_checks:
        merged_guardrails = {"enabled": True, **merged_guardrails}
    return merged_guardrails, len(policies)


def sync_guardrail_policies(org, user=None, *, push=True):
    """
    Collect all active guardrail policies for the org, merge their checks
    into a single guardrail config, write it into the active org config
    version, and push to the gateway.

    Returns:
        True on successful gateway push, False on failure or skip.
    Raises:
        MCPCredentialPlacementRefused before commit; callers that also edit a
        policy keep that edit in the same outer transaction.
    """
    with transaction.atomic():
        # Serialize policy edits and version writers before reading either.
        lock_org(org.pk)
        merged_guardrails, policy_count = policy_guardrails(org)
        # Get current active org config with lock
        active_config = (
            AgentccOrgConfig.no_workspace_objects.select_for_update()
            .filter(
                organization=org,
                is_active=True,
                deleted=False,
            )
            .first()
        )

        if not active_config:
            logger.info(
                "guardrail_sync_skipped",
                reason="no active org config",
                org_id=str(org.id),
            )
            return False

        # Update guardrails in-place on the active config instead of creating
        # a new version. This prevents unbounded version accumulation — only
        # explicit user saves from the org config UI should create new versions.
        active_config.guardrails = merged_guardrails
        active_config.save(update_fields=["guardrails", "updated_at"])
        if push:
            # Checked as every other org-config save is, before the commit, so
            # a config the gateway cannot take is not kept. A caller passing
            # push=False validates the config itself after further changes.
            from agentcc.services.config_push import validate_org_config

            validate_org_config(active_config)

        if not push:
            return active_config
        from agentcc.services.config_push import push_org_config

        # A placement refusal unwinds this save and the caller's policy edit.
        # Other push failures keep the save; a savepoint also contains a failed
        # database operation inside a push before we report it as unsynced.
        try:
            with transaction.atomic():
                synced = push_org_config(str(org.id), active_config)
        except MCPCredentialPlacementRefused:
            raise
        except Exception:
            logger.exception("guardrail_policy_sync_failed", org_id=str(org.pk))
            synced = False
    if synced:
        logger.info(
            "guardrail_sync_success",
            org_id=str(org.id),
            version=active_config.version,
            policy_count=policy_count,
        )
    return synced
