"""
Guardrail Sync Service — merges guardrail policies into the org config
and pushes the result to the gateway.
"""

import structlog
from django.db import transaction

from agentcc.models import AgentccOrgConfig
from agentcc.models.guardrail_policy import AgentccGuardrailPolicy

logger = structlog.get_logger(__name__)

# Pipeline settings saved from the Settings tab, in every spelling push and
# the serializer read. Only these survive a sync; everything else in the
# section is rebuilt from the policies as before, so inline key policies and
# other keys are not carried past the validation they were saved under.
_PIPELINE_SETTING_KEYS = (
    "fail_open",
    "failOpen",
    "pipeline_mode",
    "pipelineMode",
    "timeout_ms",
)


def _with_synced_checks(saved, checks):
    """``checks`` plus the pipeline settings the saved section holds."""
    kept = saved if isinstance(saved, dict) else {}
    settings = {key: kept[key] for key in _PIPELINE_SETTING_KEYS if key in kept}
    if settings.get("timeout_ms") == "":
        del settings["timeout_ms"]
    return {**settings, "checks": checks}


def sync_guardrail_policies(org, user=None, *, push=True):
    """
    Collect all active guardrail policies for the org, merge their checks
    into a single guardrail config, create a new org config version, and
    push to the gateway.

    Returns:
        True on successful gateway push, False on failure or skip.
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

    # The gateway contract has no guardrails.enabled; an empty map means "no
    # org-wide checks" and keeps the org's payload valid.
    checks = list(merged_checks.values()) if merged_checks else {}

    with transaction.atomic():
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
        active_config.guardrails = _with_synced_checks(active_config.guardrails, checks)
        active_config.save(update_fields=["guardrails", "updated_at"])
        if push:
            # Checked as every other org-config save is, before the commit, so
            # a config the gateway cannot take is not kept. A caller passing
            # push=False validates the config itself after further changes.
            from agentcc.services.config_push import validate_org_config

            validate_org_config(active_config)

    # Push to gateway
    from agentcc.services.config_push import push_org_config

    if not push:
        return active_config
    synced = push_org_config(str(org.id), active_config)
    if synced:
        logger.info(
            "guardrail_sync_success",
            org_id=str(org.id),
            version=active_config.version,
            policy_count=len(policies),
        )
    return synced
