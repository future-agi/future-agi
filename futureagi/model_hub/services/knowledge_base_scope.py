"""Resolve knowledge base references inside one organization and workspace.

Every lookup takes an explicit organization and workspace and never reads the
ambient workspace context, so request handlers and background workers apply
the same rule. A workspace can use its own knowledge bases; the organization's
default workspace can also use the organization's knowledge bases saved
without a workspace.
"""

from uuid import UUID

from django.core.exceptions import ValidationError

from accounts.models.workspace import Workspace
from model_hub.models.develop_dataset import KnowledgeBaseFile
from model_hub.utils.workspace_scope import workspace_filter


class KnowledgeBaseUnavailable(ValueError):
    """The knowledge base is missing, deleted or not usable from the workspace."""

    def __init__(self):
        super().__init__("Knowledge base not found in this workspace.")


def _reference_id(value):
    value = getattr(value, "pk", value)
    if isinstance(value, UUID):
        return value
    try:
        return UUID(str(value))
    except (TypeError, ValueError):
        raise KnowledgeBaseUnavailable() from None


def scope_workspace(organization_id, workspace_id):
    """Return the active workspace a stored record belongs to, or ``None``.

    A record saved without a workspace belongs to its organization's default
    workspace.
    """
    organization_id = getattr(organization_id, "pk", organization_id)
    workspace_id = getattr(workspace_id, "pk", workspace_id)
    if not organization_id:
        return None
    try:
        candidates = Workspace.no_workspace_objects.filter(
            organization_id=organization_id,
            is_active=True,
        )
        if workspace_id:
            candidates = candidates.filter(pk=workspace_id)
        else:
            candidates = candidates.filter(is_default=True)
        return candidates.first()
    except (ValidationError, TypeError, ValueError):
        return None


def knowledge_base_files_for_scope(
    organization_id, workspace_id, *, organization_wide: bool = False
):
    """Return the live knowledge bases usable from a stored scope.

    When ``workspace_id`` is absent and ``organization_wide`` is true (for an
    explicit organization-wide caller such as Falcon with no workspace), every
    live knowledge base of the organization is included. Otherwise a missing
    workspace resolves through the organization's active default workspace.
    """
    org_id = getattr(organization_id, "pk", organization_id)
    ws_id = getattr(workspace_id, "pk", workspace_id)
    if organization_wide and not ws_id:
        if not org_id:
            return KnowledgeBaseFile.no_workspace_objects.none()
        try:
            org_uuid = org_id if isinstance(org_id, UUID) else UUID(str(org_id))
        except (TypeError, ValueError):
            return KnowledgeBaseFile.no_workspace_objects.none()
        return KnowledgeBaseFile.no_workspace_objects.filter(
            organization_id=org_uuid,
            deleted=False,
        )
    workspace = scope_workspace(org_id, ws_id)
    if workspace is None:
        return KnowledgeBaseFile.no_workspace_objects.none()
    return KnowledgeBaseFile.no_workspace_objects.filter(
        workspace_filter(workspace),
        organization_id=workspace.organization_id,
        deleted=False,
    )


def resolve_scoped_knowledge_base(
    kb_id, *, organization_id, workspace_id, organization_wide: bool = False
):
    """Return knowledge base ``kb_id`` if the stored scope can use it.

    Raises ``KnowledgeBaseUnavailable`` otherwise.
    """
    queryset = knowledge_base_files_for_scope(
        organization_id,
        workspace_id,
        organization_wide=organization_wide,
    )
    kb = queryset.filter(pk=_reference_id(kb_id)).first()
    if kb is None:
        raise KnowledgeBaseUnavailable()
    return kb


def knowledge_base_has_indexed_content(kb: KnowledgeBaseFile) -> bool:
    """Return True when a knowledge base has at least one indexed file ready for use."""
    from model_hub.models.choices import StatusType

    active_files = kb.files.filter(deleted=False)
    if active_files.exists():
        return active_files.filter(status=StatusType.COMPLETED.value).exists()
    return kb.status in (
        StatusType.COMPLETED.value,
        StatusType.PARTIAL_COMPLETED.value,
    )


def resolve_request_knowledge_base(kb_id, request):
    """Return knowledge base ``kb_id`` if the request's workspace can use it.

    The workspace must be an active workspace of the request's organization.
    A request without a workspace can use no knowledge base. Raises
    ``KnowledgeBaseUnavailable`` otherwise.
    """
    organization = getattr(request, "organization", None) or getattr(
        getattr(request, "user", None), "organization", None
    )
    workspace = getattr(request, "workspace", None)
    if organization is None or workspace is None:
        raise KnowledgeBaseUnavailable()
    return resolve_scoped_knowledge_base(
        kb_id,
        organization_id=organization.pk,
        workspace_id=workspace.pk,
    )
