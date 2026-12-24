"""Dataset grid views and row layouts: list, create, change, delete and restore."""

from django.db import IntegrityError, transaction
from django.db.models import Q
from django.shortcuts import get_object_or_404
from rest_framework.exceptions import PermissionDenied
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from model_hub.models.dataset_views import DatasetSavedView
from model_hub.models.develop_dataset import Dataset
from model_hub.serializers.dataset_views import (
    DatasetViewChangeSerializer,
    DatasetViewDeletedResponseSerializer,
    DatasetViewListResponseSerializer,
    DatasetViewQuerySerializer,
    DatasetViewResponseSerializer,
    DatasetViewSerializer,
    DatasetViewWriteSerializer,
)
from model_hub.services.dataset_list_views import (
    LIST_SURFACE,
    create_list_view,
    list_views,
    locked_list_view,
    shown_list_view,
)
from model_hub.services.dataset_permissions import visible_datasets
from model_hub.services.dataset_view_surfaces import (
    GRID,
    check_restorable,
    saved_views,
    shown_view,
    stored_view,
)
from tfc.constants.levels import Level
from tfc.middleware.workspace_context import (
    get_current_organization,
    get_current_workspace,
)
from tfc.permissions.utils import get_effective_workspace_level
from tfc.utils.api_contracts import validated_request
from tfc.utils.api_errors import build_error_envelope
from tracer.models.saved_view import SavedView


def _scope(request):
    if hasattr(request, "_dataset_view_scope"):
        return request._dataset_view_scope
    organization = getattr(request, "organization", None) or get_current_organization()
    workspace = getattr(request, "workspace", None) or get_current_workspace()
    if (
        not organization
        or not workspace
        or workspace.organization_id != organization.id
    ):
        raise PermissionDenied("An active organization and workspace are required.")
    level = get_effective_workspace_level(request.user, workspace.id)
    if level is None or level < Level.VIEWER:
        raise PermissionDenied("Workspace access required.")
    request._dataset_view_scope = (organization, workspace, level)
    return request._dataset_view_scope


def _datasets(request):
    organization, workspace, _ = _scope(request)
    workspace_filter = Q(workspace=workspace)
    if workspace.is_default:
        # Match the classic grid's legacy default-workspace dataset scope.
        workspace_filter |= Q(workspace__isnull=True) | Q(
            workspace__is_default=True, workspace__organization=organization
        )
    # The route's access check does not know the dataset named as `scope`, so a
    # dataset closed to the caller is left out here.
    return visible_datasets(
        request,
        Dataset.no_workspace_objects.filter(
            workspace_filter, organization=organization, deleted=False
        ),
    )


def _views(request, surface=None):
    return (
        saved_views(surface)
        .filter(dataset__in=_datasets(request))
        .filter(Q(created_by=request.user) | Q(shared=True))
        .select_related("created_by")
    )


def _can_share(request):
    """Whether the workspace role writes; shared views are workspace content.

    The effective level cannot answer this: it counts the organization level,
    so an organization Member seated here as a Viewer reads as a Member.
    """
    if not hasattr(request, "_dataset_view_can_share"):
        workspace = _scope(request)[1]
        request._dataset_view_can_share = request.user.can_write_to_workspace(workspace)
    return request._dataset_view_can_share


def _can_delete(request, view):
    if view.shared and not _can_share(request):
        return False
    return view.created_by_id == request.user.id or (
        view.shared and _scope(request)[2] >= Level.ADMIN
    )


def _result(request, view):
    if isinstance(view, SavedView):
        shown, scope = shown_list_view(view), view.workspace_id
    else:
        shown, scope = shown_view(view), view.dataset_id
    return DatasetViewSerializer(
        {
            **shown,
            "id": view.id,
            "scope": scope,
            "shared": view.shared,
            "mine": view.created_by_id == request.user.id,
            "can_delete": _can_delete(request, view),
            # A shared list view outlives its author's account.
            "created_by": view.created_by.name if view.created_by else "",
            "created_at": view.created_at,
        }
    ).data


def _success(result):
    return Response({"status": True, "result": result})


def _name_taken(surface):
    kind = "view" if surface == GRID else "layout"
    return Response(
        build_error_envelope(
            f"A {kind} with that name already exists.", status_code=409
        ),
        status=409,
    )


class DatasetSavedViewsView(APIView):
    permission_classes = [IsAuthenticated]
    # A private view is a personal preference, so a Viewer may keep their own.
    # Shared views still need the workspace write role, checked below.
    workspace_write_exempt = True
    # The dataset ACL treats every non-read method as an edit; a saved view
    # needs only View on the dataset.
    dataset_permissions = {"post": "view"}

    @validated_request(
        query_serializer=DatasetViewQuerySerializer,
        responses={200: DatasetViewListResponseSerializer},
    )
    def get(self, request):
        query = request.validated_query_data
        if query["surface"] == LIST_SURFACE:
            views = list_views(_scope(request)[1], request.user).filter(deleted=False)
        else:
            dataset = get_object_or_404(_datasets(request), id=query["scope"])
            views = _views(request, query["surface"]).filter(
                dataset=dataset, deleted=False
            )
        if query.get("after"):
            cursor = get_object_or_404(views, id=query["after"])
            views = views.filter(
                Q(created_at__gt=cursor.created_at)
                | Q(created_at=cursor.created_at, id__gt=cursor.id)
            )
        page_size = query["page_size"]
        page = list(views[: page_size + 1])
        return _success(
            {
                "results": [_result(request, view) for view in page[:page_size]],
                "next": str(page[page_size - 1].id) if len(page) > page_size else None,
            }
        )

    @validated_request(
        request_serializer=DatasetViewWriteSerializer,
        responses={200: DatasetViewResponseSerializer},
    )
    def post(self, request):
        data = request.validated_data
        if data["surface"] == LIST_SURFACE:
            return self._save_list_view(request, data)
        dataset = get_object_or_404(_datasets(request), id=data["scope"])
        try:
            with transaction.atomic():
                if "restore_id" in data:
                    view = get_object_or_404(
                        _views(request, data["surface"]).select_for_update(),
                        id=data["restore_id"],
                        dataset=dataset,
                    )
                    if view.shared and not _can_share(request):
                        raise PermissionDenied(
                            "Sharing a view requires workspace write access."
                        )
                    if not _can_delete(request, view):
                        raise PermissionDenied(
                            "Only the author or an administrator can restore this view."
                        )
                    check_restorable(view, dataset)
                    view.deleted = False
                    view.save(update_fields=["deleted"])
                else:
                    if data["shared"] and not _can_share(request):
                        raise PermissionDenied(
                            "Sharing a view requires workspace write access."
                        )
                    view = DatasetSavedView.objects.create(
                        dataset=dataset,
                        created_by=request.user,
                        shared=data["shared"],
                        **stored_view(
                            data["surface"], data["name"], data["state"], dataset
                        ),
                    )
        except IntegrityError:
            return _name_taken(data["surface"])
        return _success(_result(request, view))

    def _save_list_view(self, request, data):
        workspace = _scope(request)[1]
        try:
            with transaction.atomic():
                if "restore_id" in data:
                    view = locked_list_view(workspace, request.user, data["restore_id"])
                    if not _can_delete(request, view):
                        raise PermissionDenied(
                            "Only the author or an administrator can restore this view."
                        )
                    view.deleted = False
                    view.save(update_fields=["deleted"])
                else:
                    if data["shared"] and not _can_share(request):
                        raise PermissionDenied(
                            "Sharing a view requires workspace write access."
                        )
                    view = create_list_view(
                        workspace,
                        request.user,
                        name=data["name"],
                        state=data["state"],
                        shared=data["shared"],
                    )
        except IntegrityError:
            return _name_taken(GRID)
        return _success(_result(request, view))


class DatasetSavedViewDetailView(APIView):
    permission_classes = [IsAuthenticated]
    # As above: the caller's own private view, or the workspace write role.
    workspace_write_exempt = True
    dataset_permissions = {"delete": "view", "put": "view"}

    @validated_request(
        request_serializer=DatasetViewChangeSerializer,
        responses={200: DatasetViewResponseSerializer},
    )
    def put(self, request, view_id):
        data = request.validated_data
        try:
            with transaction.atomic():
                view = get_object_or_404(
                    _views(request, data["surface"]).select_for_update(),
                    id=view_id,
                    deleted=False,
                )
                if (view.shared or data["shared"]) and not _can_share(request):
                    raise PermissionDenied(
                        "Changing a shared view requires workspace write access."
                    )
                # A view keeps its author's name, so an administrator who may
                # delete it still may not put other content under that name.
                if view.created_by_id != request.user.id:
                    raise PermissionDenied("Only the author can change this view.")
                changes = stored_view(
                    data["surface"], data["name"], data["state"], view.dataset
                )
                view.name = changes["name"]
                view.state = changes["state"]
                view.shared = data["shared"]
                view.save(update_fields=["name", "state", "shared"])
        except IntegrityError:
            return _name_taken(data["surface"])
        return _success(_result(request, view))

    @validated_request(responses={200: DatasetViewDeletedResponseSerializer})
    def delete(self, request, view_id):
        with transaction.atomic():
            view = (
                _views(request)
                .select_for_update()
                .filter(id=view_id, deleted=False)
                .first()
            ) or locked_list_view(
                _scope(request)[1], request.user, view_id, deleted=False
            )
            if view.shared and not _can_share(request):
                raise PermissionDenied(
                    "Deleting a shared view requires workspace write access."
                )
            if not _can_delete(request, view):
                raise PermissionDenied(
                    "Only the author or an administrator can delete this view."
                )
            view.deleted = True
            view.save(update_fields=["deleted"])
        return _success({"id": str(view.id)})
