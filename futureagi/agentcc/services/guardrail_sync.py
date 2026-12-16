"""
Guardrail Sync Service — merges guardrail policies into the org config
and pushes the result to the gateway.
"""

import hashlib

import structlog
from django.db import DatabaseError, transaction

from agentcc.guardrail_collision_merge import merge_policy_checks_within_policy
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

_MAX_ACTIVE_VERSION_RELOCKS = 3


class ActiveVersionConflictError(Exception):
    """The active version kept changing during lock acquisition."""


def org_config_versions(org):
    return AgentccOrgConfig.no_workspace_objects.using(
        transaction.get_connection().alias
    ).filter(organization=org, deleted=False)


def lock_org_config_writer(org) -> None:
    """Serialize org-config writes per organization within a transaction."""
    conn = transaction.get_connection()
    if conn.vendor != "postgresql":
        return
    org_id = getattr(org, "pk", None)
    if org_id is None:
        org_id = getattr(org, "id", org)
    lock_id = int.from_bytes(
        hashlib.sha256(f"agentcc-org-config:{org_id}".encode()).digest()[:8],
        "big",
        signed=True,
    )
    with conn.cursor() as cursor:
        cursor.execute("SELECT pg_advisory_xact_lock(%s)", [lock_id])


def lock_active_org_config(org):
    """Lock the organization's active config in the caller's transaction."""
    lock_org_config_writer(org)
    candidates = org_config_versions(org).filter(is_active=True)
    # At READ COMMITTED a lock wait can skip the now-inactive row
    # without seeing its replacement until the next statement.
    for _ in range(1 + _MAX_ACTIVE_VERSION_RELOCKS):
        active = candidates.select_for_update().first()
        if active is not None or not candidates.exists():
            return active
    raise ActiveVersionConflictError("The active config version changed. Please retry.")


def push_active_org_config(org, deliver) -> tuple[bool, int | None]:
    """After commit, push under lock and return the outcome and attempted version."""
    try:
        with transaction.atomic():
            config = lock_active_org_config(org)
            if config is None:
                return False, None
            return deliver(str(org.id), config), config.version
    except DatabaseError as exc:
        logger.warning(
            "org_config_push_failed",
            org_id=str(org.id),
            error=type(exc).__name__,
        )
        return False, None


def _with_synced_checks(saved, checks):
    """Merge policy-synced ``checks`` into ``saved`` without wiping org-wide rules.

    Preserves:
    - Pipeline settings (``_PIPELINE_SETTING_KEYS``).
    - Org-wide rules stored in ``saved["rules"]`` (written by Add check /
      ``update-guardrail``) so saving a key-scoped policy or syncing policies
      never deletes org-wide rules.
    - Direct (non-policy) org-wide entries stored in a ``saved["checks"]`` dict
      (entries without ``_policy``) when no global policy checks exist.
    """
    kept = saved if isinstance(saved, dict) else {}
    settings = {key: kept[key] for key in _PIPELINE_SETTING_KEYS if key in kept}
    if settings.get("timeout_ms") == "":
        del settings["timeout_ms"]

    preserved: dict = {**settings}

    # Always preserve org-wide rules added outside guardrail policies.
    saved_rules = kept.get("rules")
    if isinstance(saved_rules, list) and saved_rules:
        preserved["rules"] = list(saved_rules)

    # When global policies produce no checks (e.g. only key-scoped policies
    # exist), keep any direct non-policy org-wide entries in a checks dict.
    if not checks and isinstance(kept.get("checks"), dict):
        direct_checks = {
            name: entry
            for name, entry in kept["checks"].items()
            if not (isinstance(entry, dict) and entry.get("_policy"))
        }
        if direct_checks:
            preserved["checks"] = direct_checks
            return preserved

    preserved["checks"] = checks
    return preserved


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

    # Merge checks — last policy wins per check name; within a single policy
    # that already stores duplicate or aliased entries for the same check,
    # collapse them field by field before merging across policies.
    merged_checks = {}
    for policy in policies:
        for check in merge_policy_checks_within_policy(policy.checks):
            name = check.get("name")
            if name:
                config = check.get("config")
                if config is not None and not isinstance(config, dict):
                    from agentcc.services.config_push import OrgConfigRejected

                    raise OrgConfigRejected(
                        "The gateway cannot accept this config: "
                        "policy check config must be a JSON object."
                    )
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

    try:
        with transaction.atomic():
            active_config = lock_active_org_config(org)

            if not active_config:
                logger.info(
                    "guardrail_sync_skipped",
                    reason="no active org config",
                    org_id=str(org.id),
                )
                return False

            # Update guardrails in-place on the active config instead of
            # creating a new version. This prevents unbounded version
            # accumulation — only explicit user saves from the org config UI
            # should create new versions.
            active_config.guardrails = _with_synced_checks(
                active_config.guardrails, checks
            )
            active_config.save(update_fields=["guardrails", "updated_at"])
            if push:
                # Checked as every other org-config save is, before the commit,
                # so a config the gateway cannot take is not kept. A caller
                # passing push=False validates the config itself after further
                # changes.
                from agentcc.services.config_push import validate_org_config

                validate_org_config(active_config)
    except ActiveVersionConflictError:
        # The active version kept changing while the write waited for its
        # lock: nothing was written, so there is nothing to deliver.
        logger.info(
            "guardrail_sync_skipped",
            reason="active version changed during the write",
            org_id=str(org.id),
        )
        return False

    if not push:
        return active_config

    from agentcc.services.config_push import push_org_config

    try:
        synced, version = push_active_org_config(org, push_org_config)
    except ActiveVersionConflictError:
        logger.info(
            "guardrail_sync_skipped",
            reason="active version changed during delivery",
            org_id=str(org.id),
        )
        return False
    if synced:
        logger.info(
            "guardrail_sync_success",
            org_id=str(org.id),
            version=version,
            policy_count=len(policies),
        )
    return synced


# --- Gateway V2 additive helpers ---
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
        merged_guardrails = {"enabled": True, **merged_guardrails}  # type: ignore[dict-item]
    return merged_guardrails, len(policies)
