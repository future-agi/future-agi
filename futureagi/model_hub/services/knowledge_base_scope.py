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


def knowledge_base_files_for_scope(organization_id, workspace_id):
    """Return the live knowledge bases usable from a stored scope."""
    workspace = scope_workspace(organization_id, workspace_id)
    if workspace is None:
        return KnowledgeBaseFile.no_workspace_objects.none()
    return KnowledgeBaseFile.no_workspace_objects.filter(
        workspace_filter(workspace),
        organization_id=workspace.organization_id,
        deleted=False,
    )


def resolve_scoped_knowledge_base(kb_id, *, organization_id, workspace_id):
    """Return knowledge base ``kb_id`` if the stored scope can use it.

    Raises ``KnowledgeBaseUnavailable`` otherwise.
    """
    queryset = knowledge_base_files_for_scope(organization_id, workspace_id)
    kb = queryset.filter(pk=_reference_id(kb_id)).first()
    if kb is None:
        raise KnowledgeBaseUnavailable()
    return kb


def resolve_request_knowledge_base(kb_id, request):
    """Return knowledge base ``kb_id`` if the request's workspace can use it.

    The workspace must be an active workspace of the request's organization.
    A request without a workspace falls back to the organization's default
    workspace, matching ``scope_workspace`` for stored records. Raises
    ``KnowledgeBaseUnavailable`` otherwise.
    """
    organization = getattr(request, "organization", None) or getattr(
        getattr(request, "user", None), "organization", None
    )
    if organization is None:
        raise KnowledgeBaseUnavailable()
    workspace = getattr(request, "workspace", None)
    return resolve_scoped_knowledge_base(
        kb_id,
        organization_id=organization.pk,
        workspace_id=workspace.pk if workspace is not None else None,
    )
