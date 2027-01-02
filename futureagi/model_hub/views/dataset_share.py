from django.db import transaction
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from accounts.models.workspace import Workspace
from accounts.permissions import RefusesSupportSession
from model_hub.serializers.contracts import MODEL_HUB_ERROR_RESPONSES
from model_hub.serializers.dataset_share import (
    AccessRequestedResponseSerializer,
    DatasetAccessRequestSerializer,
    DatasetAccessResponseSerializer,
    DatasetAccessUpdateSerializer,
    SharingPolicyResponseSerializer,
    SharingPolicyUpdateSerializer,
)
from model_hub.services import dataset_share as sharing
from model_hub.utils.workspace_scope import (
    request_organization,
    request_workspace,
    scoped_dataset_queryset,
)
from tfc.constants.levels import Level
from tfc.permissions.utils import get_effective_workspace_level
from tfc.routers import primary_required
from tfc.utils.api_contracts import validated_request


def _workspace(request, workspace_id=None, lock=False):
    organization, workspace = request_organization(request), request_workspace(request)
    if organization is None or workspace is None:
        sharing.fail(404, "Workspace not found")
    queryset = Workspace.no_workspace_objects.filter(
        pk=workspace.pk,
        organization=organization,
        deleted=False,
        is_active=True,
    )
    if lock:
        queryset = queryset.select_for_update(no_key=True)
    workspace = queryset.first()
    if (
        workspace is None
        or (workspace_id is not None and workspace.pk != workspace_id)
        or (get_effective_workspace_level(request.user, workspace.pk) or 0)
        < Level.VIEWER
    ):
        sharing.fail(404, "Workspace not found")
    return workspace


def _dataset(request, dataset_id, lock=False):
    workspace = _workspace(request)
    # The caller's organization and workspace; the access record itself is
    # read and enforced by the sharing service, not by this lookup.
    queryset = scoped_dataset_queryset(request).filter(pk=dataset_id)
    if lock:
        queryset = queryset.select_for_update(of=("self",))
    dataset = queryset.select_related("workspace").first()
    if dataset is None or (dataset.workspace_id is None and not workspace.is_default):
        sharing.fail(404, "Dataset not found")
    # The validated default workspace owns legacy NULL-workspace records.
    # Carry it separately; never migrate a dataset as a side effect of a read.
    dataset._sharing_workspace = workspace
    return dataset


class SharingView(APIView):
    permission_classes = [IsAuthenticated]

    def get_permissions(self):
        permissions = list(super().get_permissions())
        request = getattr(self, "request", None)
        # PUT decides who can open a dataset and whether public links work, so
        # a session started by support cannot send it. Reads stay open, and
        # asking for access (POST) grants nothing.
        if request is not None and request.method == "PUT":
            permissions.append(RefusesSupportSession())
        return permissions

    def handle_exception(self, exc):
        if isinstance(exc, sharing.SharingRefusal):
            return Response(exc.detail, status=exc.status_code)
        return super().handle_exception(exc)


class DatasetAccessView(SharingView):
    @validated_request(
        responses={200: DatasetAccessResponseSerializer, **MODEL_HUB_ERROR_RESPONSES},
    )
    @primary_required
    def get(self, request, dataset_id):
        view = sharing.access_view(request, _dataset(request, dataset_id))
        sharing.require_permission(view, "view")
        return Response(view)

    @validated_request(
        request_serializer=DatasetAccessUpdateSerializer,
        responses={200: DatasetAccessResponseSerializer, **MODEL_HUB_ERROR_RESPONSES},
        reject_unknown_fields=True,
        validation_error_response=sharing.validation_error,
    )
    @primary_required
    def put(self, request, dataset_id):
        with transaction.atomic():
            dataset = _dataset(request, dataset_id, lock=True)
            result = sharing.update_access(request, dataset, request.validated_data)
        return Response(result)

    @validated_request(
        request_serializer=DatasetAccessRequestSerializer,
        responses={
            200: AccessRequestedResponseSerializer,
            201: AccessRequestedResponseSerializer,
            **MODEL_HUB_ERROR_RESPONSES,
        },
        reject_unknown_fields=True,
        validation_error_response=sharing.validation_error,
    )
    @primary_required
    def post(self, request, dataset_id):
        # Asking for access is self-service, including workspace viewers.
        with transaction.atomic():
            dataset = _dataset(request, dataset_id, lock=True)
            result, status = sharing.request_access(
                request,
                dataset,
                request.validated_data["request"],
            )
        return Response(result, status=status)


def _asks_for_access(request):
    # The workspace write check (accounts/authentication.py) skips only this
    # POST: a viewer may ask for access. The sharing service still limits what
    # a viewer may ask for; PUT keeps the write check.
    return request.method == "POST"


DatasetAccessView.post._workspace_write_exempt_when = _asks_for_access


class WorkspaceSharingPolicyView(SharingView):
    @validated_request(
        responses={200: SharingPolicyResponseSerializer, **MODEL_HUB_ERROR_RESPONSES},
    )
    @primary_required
    def get(self, request, workspace_id):
        return Response(sharing.policy_view(request, _workspace(request, workspace_id)))

    @validated_request(
        request_serializer=SharingPolicyUpdateSerializer,
        responses={200: SharingPolicyResponseSerializer, **MODEL_HUB_ERROR_RESPONSES},
        reject_unknown_fields=True,
        validation_error_response=sharing.validation_error,
    )
    @primary_required
    def put(self, request, workspace_id):
        with transaction.atomic():
            workspace = _workspace(request, workspace_id, lock=True)
            result = sharing.update_policy(request, workspace, request.validated_data)
        return Response(result)
