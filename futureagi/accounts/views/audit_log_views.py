"""Organization-scoped immutable audit log reader endpoint."""

from __future__ import annotations

import uuid

from rest_framework.permissions import IsAuthenticated
from rest_framework.views import APIView

from accounts.models.audit_log import AuditLog
from accounts.models.organization_invite import OrganizationInvite
from accounts.models.user import User
from accounts.models.workspace import Workspace
from accounts.permissions import RefusesSupportSession, RefusesWorkspaceBoundKey
from tfc.capabilities import service as capability_service
from tfc.constants.levels import Level
from tfc.ee_gating import EEFeature, check_ee_feature
from tfc.licensing.types import DeploymentLocation
from tfc.utils.general_methods import GeneralMethods

# The target of these events is a member or an invite.
_PERSON_EVENTS = ("member.", "workspace_member.", "invite.")


def _workspace_ids(changes) -> set[str]:
    """The workspaces an entry's changes name by id, in every stored shape."""
    if not isinstance(changes, dict):
        return set()
    values = [changes.get("workspace_id")]
    if isinstance(changes.get("workspace_ids"), list):
        values += changes["workspace_ids"]
    if isinstance(changes.get("workspace_access"), list):
        values += [
            entry.get("workspace_id")
            for entry in changes["workspace_access"]
            if isinstance(entry, dict)
        ]
    ids = set()
    for value in values:
        try:
            ids.add(str(uuid.UUID(str(value))))
        except ValueError:
            continue
    return ids


def _workspace_names(organization, rows) -> dict[str, str]:
    ids = set().union(*(_workspace_ids(row.changes) for row in rows))
    if not ids:
        return {}
    return {
        str(pk): display_name or name
        for pk, display_name, name in Workspace._base_manager.filter(
            organization=organization, id__in=ids
        ).values_list("id", "display_name", "name")
    }


def _target_emails(organization, rows) -> dict[str, str]:
    """The addresses of the members and invites the rows name by id only."""
    ids = {row.target_id for row in rows if row.action.startswith(_PERSON_EVENTS)}
    if not ids:
        return {}
    invites = OrganizationInvite._base_manager.filter(
        organization=organization, id__in=ids
    ).values_list("id", "target_email")
    users = User._base_manager.filter(id__in=ids).values_list("id", "email")
    return {str(pk): email for pk, email in (*invites, *users)}


class OrganizationAuditLogListAPIView(APIView):
    """GET /accounts/organization/audit-logs/ - List organization audit events.

    Admin/Owner-only reader scoped strictly to the caller's organization.
    Returns every stored ``AuditLog`` action without filtering by legacy
    ``AuditAction.CHOICES`` so newly added lifecycle events (2FA, passkeys,
    API keys, gateway keys, workspace membership changes) are never dropped.
    """

    # The same permissions as AuditLogListView: these events cover the whole
    # organization, so a workspace-bound API key and a session support started
    # for the user do not read them.
    permission_classes = [
        IsAuthenticated,
        RefusesWorkspaceBoundKey,
        RefusesSupportSession,
    ]
    swagger_schema = None
    _gm = GeneralMethods()

    def get(self, request):
        org = getattr(request, "organization", None) or getattr(
            request.user, "organization", None
        )
        if org is None:
            return self._gm.bad_request("No organization context.")

        user_level = request.user.get_membership_level(org)
        if user_level is None or user_level < Level.ADMIN:
            return self._gm.forbidden_response(
                "Only organization owners and admins can view audit logs."
            )

        # Self-hosted admins read their own organization's log without a licence;
        # on cloud the plan decides.
        self_hosted = (
            capability_service.is_configured()
            and capability_service.get_deployment_location()
            == DeploymentLocation.SELF_HOSTED
        )
        if not self_hosted:
            check_ee_feature(EEFeature.AUDIT_LOGS, org_id=str(org.id))

        qs = (
            AuditLog.no_workspace_objects.filter(organization=org)
            .select_related("actor")
            .order_by("-created_at")
        )

        action = (request.query_params.get("action") or "").strip()
        if action:
            qs = qs.filter(action=action)

        scope = (request.query_params.get("scope") or "").strip()
        if scope:
            qs = qs.filter(scope=scope)

        for param, field in (("actor_id", "actor_id"), ("target_id", "target_id")):
            raw_id = (request.query_params.get(param) or "").strip()
            if raw_id:
                try:
                    parsed = uuid.UUID(raw_id)
                except ValueError:
                    return self._gm.bad_request(f"Invalid {param} UUID.")
                qs = qs.filter(**{field: parsed})

        try:
            limit = int(request.query_params.get("limit", 50))
        except (TypeError, ValueError):
            limit = 50
        limit = max(1, min(limit, 200))

        try:
            offset = int(request.query_params.get("offset", 0))
        except (TypeError, ValueError):
            offset = 0
        offset = max(0, offset)

        total = qs.count()
        rows = list(qs[offset : offset + limit])
        # Read now, so entries stored by an older release are named too.
        workspace_names = _workspace_names(org, rows)
        target_emails = _target_emails(org, rows)
        results = [
            {
                "id": str(row.id),
                "organization_id": str(row.organization_id),
                "actor_id": str(row.actor_id) if row.actor_id else None,
                "actor_email": getattr(row.actor, "email", None)
                if row.actor_id
                else None,
                "action": row.action,
                "scope": row.scope,
                "target_id": str(row.target_id),
                "target_email": target_emails.get(str(row.target_id)),
                "workspace_names": {
                    pk: workspace_names[pk]
                    for pk in _workspace_ids(row.changes)
                    if pk in workspace_names
                },
                "changes": row.changes or {},
                "metadata": row.metadata or {},
                "created_at": row.created_at.isoformat() if row.created_at else None,
            }
            for row in rows
        ]

        return self._gm.success_response(
            {
                "results": results,
                "total": total,
                "limit": limit,
                "offset": offset,
            }
        )
