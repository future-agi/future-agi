"""Tenant-scoped audit reads for dataset, experiment and workspace surfaces."""

from uuid import UUID

from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from accounts.models.organization_membership import OrganizationMembership
from accounts.models.workspace import (
    WorkspaceMembership,
    seat_admits_workspace_admin,
)
from accounts.permissions import RefusesWorkspaceBoundKey
from accounts.services.audit_log import check_audit_log_entitlement
from model_hub.models.experiments import ExperimentsTable
from model_hub.serializers.contracts import MODEL_HUB_ERROR_RESPONSES
from model_hub.serializers.dataset_audit import (
    SCOPE_ERROR,
    DatasetAuditQuerySerializer,
    DatasetAuditResponseSerializer,
)
from model_hub.services.dataset_audit import CURSOR_ERROR, audit_page
from model_hub.utils.workspace_scope import (
    request_organization,
    request_workspace,
    scoped_dataset_queryset,
)
from tfc.constants.levels import Level
from tfc.utils.api_contracts import validated_request
from tfc.utils.general_methods import GeneralMethods

_gm = GeneralMethods()


def _query_error(errors):
    if "scope" in errors:
        return Response(
            {
                "status": False,
                "type": "validation_error",
                "code": "invalid_scope",
                "detail": SCOPE_ERROR,
                "message": SCOPE_ERROR,
                "error": SCOPE_ERROR,
                "result": SCOPE_ERROR,
            },
            status=400,
        )
    return _gm.bad_request(errors)


def _organization_admin(request, organization):
    membership = OrganizationMembership.no_workspace_objects.filter(
        user=request.user, organization=organization, is_active=True, deleted=False
    ).first()
    return membership is not None and membership.level_or_legacy >= Level.ADMIN


def _workspace_admin(request, organization, workspace):
    membership = OrganizationMembership.no_workspace_objects.filter(
        user=request.user, organization=organization, is_active=True, deleted=False
    ).first()
    if membership is None:
        return False
    if membership.level_or_legacy >= Level.ADMIN:
        return True
    member = WorkspaceMembership.no_workspace_objects.filter(
        user=request.user, workspace=workspace, is_active=True, deleted=False
    ).first()
    return member is not None and seat_admits_workspace_admin(member)


class DatasetAuditView(APIView):
    permission_classes = [IsAuthenticated]
    http_method_names = ["get", "head", "options"]

    @validated_request(
        query_serializer=DatasetAuditQuerySerializer,
        responses={200: DatasetAuditResponseSerializer, **MODEL_HUB_ERROR_RESPONSES},
        reject_unknown_fields=True,
        validation_error_response=_query_error,
        operation_id="dataset_audit_list",
        operation_description=(
            "Read saved-version, label, deleted-row and run-start history. "
            "Versions, label changes, row deletions and run starts retain snapshots. "
            "Workspace history also includes scoped membership audit records and "
            "requires an active workspace or organization admin. "
            "Opaque cursors are tenant/scope/filter-bound and expire after 24 hours. "
            "Coverage is incomplete; each page names unrecorded actions."
        ),
    )
    def get(self, request):
        params = request.validated_query_data
        kind, raw_id = params["scope"].split(":", 1)
        missing = f"{kind.title()} not found"
        try:
            identifier = UUID(raw_id)
        except ValueError:
            return _gm.not_found(missing)
        organization = request_organization(request)
        workspace = request_workspace(request)
        if organization is None:
            return _gm.not_found(missing)
        datasets = scoped_dataset_queryset(request)
        experiment = None
        if kind == "dataset":
            datasets = datasets.filter(pk=identifier)
            obj = datasets.first()
        elif kind == "experiment":
            experiment = ExperimentsTable.no_workspace_objects.filter(
                pk=identifier, dataset__in=datasets, deleted=False
            ).first()
            obj = experiment
        elif kind == "organization":
            # This history covers the whole organization; a workspace-bound API
            # key reads the dataset, experiment and workspace scopes only.
            if not RefusesWorkspaceBoundKey().has_permission(request, self):
                return _gm.forbidden_response(RefusesWorkspaceBoundKey.message)
            if identifier != organization.pk:
                return _gm.not_found(missing)
            if not _organization_admin(request, organization):
                message = "Only organization admins can do this."
                return Response(
                    {
                        "status": False,
                        "type": "permission_denied",
                        "code": "permission_denied",
                        "detail": message,
                        "message": message,
                        "error": message,
                        "result": message,
                    },
                    status=403,
                )
            obj = organization
        else:
            obj = workspace
            if (
                obj is None
                or obj.pk != identifier
                or obj.deleted
                or not obj.is_active
                or obj.organization_id != organization.pk
            ):
                return _gm.not_found(missing)
            if not _workspace_admin(request, organization, workspace):
                message = "Only workspace admins can do this."
                return Response(
                    {
                        "status": False,
                        "type": "permission_denied",
                        "code": "permission_denied",
                        "detail": message,
                        "message": message,
                        "error": message,
                        "result": message,
                    },
                    status=403,
                )
        if obj is None:
            return _gm.not_found(missing)
        # The history of one dataset or experiment needs no license.
        if kind not in ("dataset", "experiment"):
            check_audit_log_entitlement(organization)
        scope = {"kind": kind, "id": str(obj.pk), "name": obj.name}
        try:
            page = audit_page(
                datasets=datasets,
                experiment=experiment,
                scope=scope,
                params=params,
                tenant=[
                    str(organization.pk),
                    str(getattr(workspace, "pk", "")),
                    str(request.user.pk),
                ],
            )
        except ValueError as exc:
            if str(exc) != CURSOR_ERROR:
                raise
            return _gm.bad_request({"cursor": [CURSOR_ERROR]})
        return Response(DatasetAuditResponseSerializer(page).data)
