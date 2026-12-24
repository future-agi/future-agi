"""Who saved a version of the gateway settings, and who put one back into use.

Every save is a version of its own and holds its person and its time. Going back
to an older version only moves ``is_active``: that is kept as an audit entry, and
the history reads the last one of each version from there.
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


def with_history(
    versions: Sequence[AgentccOrgConfig], *, with_names: bool
) -> Sequence[AgentccOrgConfig]:
    """``versions`` with the two fields OrgConfigVersionSerializer adds.

    ``last_activation`` is None for a version that was never put back into use
    since these entries are kept. People are named only ``with_names``: for those
    who may read the member list. A person without a name is given by email.
    """

    def person(user: User | None) -> str | None:
        if user is None or not with_names:
            return None
        return user.name or user.email

    entries = (
        AuditLog.objects.filter(
            organization_id__in={version.organization_id for version in versions},
            action=AuditAction.GATEWAY_SETTINGS_ACTIVATED,
            target_id__in=[version.id for version in versions],
        )
        .select_related("actor")
        .order_by("target_id", "-created_at")
        .distinct("target_id")
    )
    last = {
        entry.target_id: {
            "at": entry.created_at,
            "by": person(entry.actor),
            "from_version": (entry.changes.get("version") or {}).get("old"),
        }
        for entry in entries
    }
    for version in versions:
        # Any: the two are fields of the serializer, not of the model.
        row: Any = version
        row.created_by_name = person(version.created_by)
        row.last_activation = last.get(version.id)
    return versions
