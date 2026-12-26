"""The scope an Observe span export to a dataset carries from the request to
the worker, and the worker's re-check of it.

The request authorizes one organization and either one workspace or, for an
organization Admin or Owner who resolved no workspace, every workspace of the
organization. The worker writes rows only while that still holds: the actor
may still write there, and the dataset and the source project are still in
the organization and inside the workspace rule the request applied. When it
no longer holds, the worker writes no rows, marks Failed the mapped columns
that hold no rows yet, and ends the job with a failure that records the
refusal.
"""

from __future__ import annotations

import uuid
from typing import Any, NamedTuple

from django.db import transaction
from django.db.models import Exists, OuterRef, Q
from temporalio.exceptions import ApplicationError

from accounts.models import Organization, User
from accounts.models.workspace import Workspace
from model_hub.models.choices import StatusType
from model_hub.models.develop_dataset import Cell, Column, Dataset
from tfc.routers import force_primary
from tfc.utils.base_viewset import no_rows_q, withholds_workspace_rows
from tracer.models.project import Project
from tracer.services.clickhouse.v2.span_reader import ConflictingSpanOwnerError

SCOPE_VERSION = 1
DENIED_ERROR_TYPE = "DatasetExportDenied"


class _Scope(NamedTuple):
    organization_id: uuid.UUID
    workspace_id: uuid.UUID | None
    user_id: uuid.UUID


def workspace_scope_q(field_name: str, workspace: Any, organization: Any) -> Q:
    """Rows of ``workspace`` through ``field_name``; no filter without one.

    Without a workspace, a request that reads no workspace rows gets no row;
    anywhere else (the export worker, an Admin or Owner who resolved none)
    the organization filter is the whole scope.

    A default workspace also sees the organization's other default workspaces
    and rows with no workspace.
    """
    if not workspace:
        if withholds_workspace_rows():
            return no_rows_q()
        return Q()

    if getattr(workspace, "is_default", False):
        return (
            Q(**{field_name: workspace})
            | Q(
                **{
                    f"{field_name}__is_default": True,
                    f"{field_name}__organization": organization,
                }
            )
            | Q(**{f"{field_name}__isnull": True})
        )

    return Q(**{field_name: workspace})


def export_scope(organization: Any, workspace: Any, user: Any) -> dict[str, Any]:
    """The scope an export is dispatched with: the request's workspace, or the
    whole organization when the request resolved none (the caller has already
    checked that the actor holds the Admin or Owner grant)."""
    return {
        "v": SCOPE_VERSION,
        "organization_id": str(organization.id),
        "workspace_id": str(workspace.id) if workspace is not None else None,
        "org_wide": workspace is None,
        "user_id": str(user.id),
    }


def _denied(reason: str, **record: Any) -> ApplicationError:
    # Not retried: a refusal gives the same answer on every attempt.
    return ApplicationError(
        f"Dataset export refused: {reason}",
        {"reason": reason, **record},
        type=DENIED_ERROR_TYPE,
        non_retryable=True,
    )


def _as_uuid(value: Any) -> uuid.UUID | None:
    if value is None:
        return None
    try:
        return uuid.UUID(str(value))
    except (ValueError, TypeError, AttributeError):
        return None


def _parse_scope(scope: Any, org_id: Any) -> _Scope | None:
    """The ids of a well-formed scope that names the payload's organization."""
    if not isinstance(scope, dict) or scope.get("v") != SCOPE_VERSION:
        return None
    organization_id = _as_uuid(scope.get("organization_id"))
    user_id = _as_uuid(scope.get("user_id"))
    raw_workspace_id = scope.get("workspace_id")
    workspace_id = _as_uuid(raw_workspace_id)
    org_wide = scope.get("org_wide")
    if organization_id is None or user_id is None or not isinstance(org_wide, bool):
        return None
    if organization_id != _as_uuid(org_id):
        return None
    # Exactly one of: a workspace, or the organization-wide grant.
    if org_wide:
        if raw_workspace_id is not None:
            return None
    elif workspace_id is None:
        return None
    return _Scope(organization_id, workspace_id, user_id)


def _actor_holds_scope(
    user_id: uuid.UUID, organization: Organization, workspace: Workspace | None
) -> bool:
    user = User.objects.using("default").filter(pk=user_id, is_active=True).first()
    if user is None:
        return False
    if workspace is None:
        return bool(user.has_global_workspace_access(organization))
    return bool(user.can_write_to_workspace(workspace))


def _lock_export_scope_rows(
    dataset_id: Any,
    project_id: Any,
    *,
    organization_id: uuid.UUID,
    workspace_id: uuid.UUID | None,
    user_id: uuid.UUID,
) -> None:
    # Every chunk locks in a fixed order: dataset, project, the actor's
    # organization membership, then workspace and workspace membership (when
    # scoped) — matching ``WorkspaceManagementView.delete`` (which locks
    # OrganizationMembership before Workspace) so concurrent workspace
    # deactivation or membership revocation serializes without deadlocking.
    from accounts.models.organization_membership import OrganizationMembership
    from accounts.models.workspace import WorkspaceMembership

    datasets = Dataset.no_workspace_objects.using("default")
    projects = Project.no_workspace_objects.using("default")
    list(datasets.select_for_update(no_key=True).filter(pk=dataset_id).values("pk"))
    list(projects.select_for_update(no_key=True).filter(pk=project_id).values("pk"))
    org_memberships = OrganizationMembership._base_manager.using("default")
    list(
        org_memberships.select_for_update(no_key=True)
        .filter(user_id=user_id, organization_id=organization_id)
        .order_by("pk")
        .values("pk")
    )
    if workspace_id is not None:
        workspaces = Workspace.no_workspace_objects.using("default")
        list(
            workspaces.select_for_update(no_key=True)
            .filter(pk=workspace_id)
            .values("pk")
        )
        ws_memberships = WorkspaceMembership._base_manager.using("default")
        list(
            ws_memberships.select_for_update(no_key=True)
            .filter(user_id=user_id, workspace_id=workspace_id)
            .order_by("pk")
            .values("pk")
        )


def verify_export_scope(
    scope: Any,
    *,
    dataset_id: Any,
    project_id: Any,
    org_id: Any,
    lock: bool = False,
) -> None:
    """Raise a non-retryable ``ApplicationError`` (type ``DatasetExportDenied``)
    unless the export may still write.

    Read from the primary database: the scope is well formed and names the
    payload's organization; the actor is an active user who can still write to
    the scope's workspace, or still holds the Admin or Owner grant for an
    organization-wide scope; the dataset and the source project are live in
    the organization and inside the scope's workspace rule. A payload with no
    scope is refused: no scope is derived from the dataset in its place.

    With ``lock`` (inside the caller's transaction) the dataset, project,
    organization membership, and (when workspace-scoped) workspace and
    workspace membership rows are locked FOR NO KEY UPDATE in canonical order
    before the check, so neither the target nor the actor's membership can
    leave the scope before the caller's writes commit.
    """
    parsed = _parse_scope(scope, org_id)
    if parsed is None:
        raise _denied("missing_or_malformed_scope")
    if _as_uuid(dataset_id) is None or _as_uuid(project_id) is None:
        raise _denied("missing_target")
    organization_id, workspace_id, user_id = parsed

    if lock:
        _lock_export_scope_rows(
            dataset_id,
            project_id,
            organization_id=organization_id,
            workspace_id=workspace_id,
            user_id=user_id,
        )

    with force_primary():
        organizations = Organization.objects.using("default")
        organization = organizations.filter(pk=organization_id).first()
        if organization is None:
            raise _denied("organization_not_found")

        in_org = {"organization_id": organization_id}
        workspace: Workspace | None = None
        if workspace_id is not None:
            workspaces = Workspace.objects.using("default").filter(is_active=True)
            workspace = workspaces.filter(pk=workspace_id, **in_org).first()
            if workspace is None:
                raise _denied("workspace_not_found")

        if not _actor_holds_scope(user_id, organization, workspace):
            raise _denied("actor_not_allowed")

        rule = workspace_scope_q("workspace", workspace, organization)
        datasets = Dataset.no_workspace_objects.using("default")
        if not datasets.filter(rule, pk=dataset_id, **in_org).exists():
            raise _denied("dataset_out_of_scope")
        projects = Project.no_workspace_objects.using("default")
        if not projects.filter(rule, pk=project_id, **in_org).exists():
            raise _denied("project_out_of_scope")


def is_export_refusal(error: BaseException) -> bool:
    """Whether ``error`` is a non-retryable export refusal."""
    return (
        isinstance(error, ApplicationError) and error.type == DENIED_ERROR_TYPE
    ) or isinstance(error, ConflictingSpanOwnerError)


def mark_refused_export_columns_failed(
    column_span_mapping_data: Any, *, dataset_id: Any, org_id: Any
) -> int:
    """Set the Failed status on the columns a refused export owns, so the
    refusal shows on the dataset. Returns how many changed.

    When mappings carry ``created_by_export``, only columns flagged as created
    by this export (``created_by_export is True``) are marked Failed, even if
    an earlier chunk of the same export already populated cells in them;
    pre-existing columns (``created_by_export is False``) are left unchanged.

    For legacy payloads that omit ``created_by_export``, falls back to marking
    mapped Completed columns that hold no live rows yet.

    The update runs under the dataset row's ``FOR NO KEY UPDATE`` lock so a
    concurrent valid export cannot observe an unlocked status flip.
    """
    dataset_pk = _as_uuid(dataset_id)
    organization_pk = _as_uuid(org_id)
    if dataset_pk is None or organization_pk is None:
        return 0
    if not isinstance(column_span_mapping_data, list):
        return 0
    dict_mappings = [
        mapping
        for mapping in column_span_mapping_data
        if isinstance(mapping, dict) and mapping.get("span_field")
    ]
    if not dict_mappings:
        return 0
    has_ownership_flags = any(
        "created_by_export" in mapping for mapping in dict_mappings
    )
    if has_ownership_flags:
        column_pks = {
            _as_uuid(mapping.get("column_id"))
            for mapping in dict_mappings
            if mapping.get("created_by_export") is True
        }
    else:
        column_pks = {_as_uuid(mapping.get("column_id")) for mapping in dict_mappings}
    column_pks.discard(None)
    if not column_pks:
        return 0

    with transaction.atomic(using="default"):
        list(
            Dataset.no_workspace_objects.using("default")
            .select_for_update(no_key=True)
            .filter(pk=dataset_pk, organization_id=organization_pk)
            .values("pk")
        )
        filters: list[Any] = []
        if not has_ownership_flags:
            holds_a_row = Cell.no_workspace_objects.filter(
                column_id=OuterRef("pk"), row__deleted=False
            )
            filters.append(~Exists(holds_a_row))
        columns = Column.no_workspace_objects.using("default").filter(
            *filters,
            pk__in=column_pks,
            dataset_id=dataset_pk,
            dataset__organization_id=organization_pk,
            status=StatusType.COMPLETED.value,
        )
        return columns.update(status=StatusType.FAILED.value)


def refused_export_failure(
    error: BaseException, *, dataset_id: Any, columns_marked_failed: int | None
) -> ApplicationError:
    """The failure a refused chunk ends its job with, recorded by Temporal as
    the activity's failure: for a refusal ``error``, the same message, type
    and non-retryable flag, with details naming the refusal's reason, the
    target dataset and how many of its mapped columns were marked Failed
    (None when that mark could not be written). Ids and a count only, never a
    span or cell value; a dataset id that does not parse is recorded as None."""
    if isinstance(error, ConflictingSpanOwnerError):
        reason: Any = "conflicting_span_owner"
    else:
        details = error.details if isinstance(error, ApplicationError) else ()
        first = details[0] if details else None
        reason = first.get("reason") if isinstance(first, dict) else None
    dataset_pk = _as_uuid(dataset_id)
    return _denied(
        str(reason),
        dataset_id=str(dataset_pk) if dataset_pk is not None else None,
        columns_marked_failed=columns_marked_failed,
    )
