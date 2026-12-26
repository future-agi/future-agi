"""Who saved a version of the gateway settings, and who changed one afterwards.

Every save is a version of its own and holds its person and its time. Going back
to an older version only moves ``is_active``, and a guardrail policy changes the
version in use without a new one: both are kept as audit entries, and the history
reads the last one of each version from there.
"""

from collections.abc import Sequence
from typing import Any

from accounts.models.audit_log import AuditAction, AuditLog, AuditScope
from accounts.models.organization import Organization
from accounts.models.user import User
from agentcc.models import AgentccOrgConfig


def record_activation(
    organization: Organization,
    user: User,
    *,
    before: AgentccOrgConfig | None,
    after: AgentccOrgConfig,
) -> None:
    """Note that ``user`` put the stored version ``after`` back into use.

    Belongs in the transaction of that change: without the entry there is no
    change, so an error is not swallowed here as ``log_audit`` does.
    """
    AuditLog.objects.create(
        organization=organization,
        actor=user,
        action=AuditAction.GATEWAY_SETTINGS_ACTIVATED,
        scope=AuditScope.ORGANIZATION,
        target_id=after.id,
        changes={
            "version": {"old": before.version if before else None, "new": after.version}
        },
        metadata={"config_version": after.version},
    )


def record_guardrail_change(
    organization: Organization, user: User, config: AgentccOrgConfig
) -> None:
    """Note that ``user`` changed the checks of ``config``, the version in use,
    through a guardrail policy. Belongs in its transaction, as record_activation.
    """
    AuditLog.objects.create(
        organization=organization,
        actor=user,
        action=AuditAction.GATEWAY_SETTINGS_GUARDRAILS_CHANGED,
        scope=AuditScope.ORGANIZATION,
        target_id=config.id,
        changes={},
        metadata={"config_version": config.version},
    )


def with_history(
    versions: Sequence[AgentccOrgConfig], *, with_names: bool
) -> Sequence[AgentccOrgConfig]:
    """``versions`` with the three fields OrgConfigVersionSerializer adds.

    ``last_activation`` is None for a version that was never put back into use
    since these entries are kept, and so is ``last_guardrail_change`` for one that
    no guardrail policy changed. People are named only ``with_names``: for those
    who may read the member list. A person without a name is given by email.
    """

    def person(user: User | None) -> str | None:
        if user is None or not with_names:
            return None
        return user.name or user.email

    entries = (
        AuditLog.objects.filter(
            organization_id__in={version.organization_id for version in versions},
            action__in=(
                AuditAction.GATEWAY_SETTINGS_ACTIVATED,
                AuditAction.GATEWAY_SETTINGS_GUARDRAILS_CHANGED,
            ),
            target_id__in=[version.id for version in versions],
        )
        .select_related("actor")
        .order_by("target_id", "action", "-created_at")
        .distinct("target_id", "action")
    )
    last = {
        (entry.target_id, entry.action): {
            "at": entry.created_at,
            "by": person(entry.actor),
            "from_version": (entry.changes.get("version") or {}).get("old"),
        }
        for entry in entries
    }
    for version in versions:
        # Any: the three are fields of the serializer, not of the model.
        row: Any = version
        row.created_by_name = person(version.created_by)
        row.last_activation = last.get(
            (version.id, AuditAction.GATEWAY_SETTINGS_ACTIVATED)
        )
        row.last_guardrail_change = last.get(
            (version.id, AuditAction.GATEWAY_SETTINGS_GUARDRAILS_CHANGED)
        )
    return versions
