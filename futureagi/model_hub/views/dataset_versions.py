"""Create and inspect immutable dataset versions and source provenance."""

from typing import cast
from uuid import UUID

from django.core.exceptions import ValidationError
from django.db import transaction
from django.db.models import Count, IntegerField, OuterRef, Q, Subquery
from django.db.models.functions import Coalesce
from rest_framework.exceptions import ValidationError as RequestValidationError
from rest_framework.permissions import SAFE_METHODS, IsAuthenticated
from rest_framework.request import Request
from rest_framework.response import Response
from rest_framework.views import APIView

from accounts.models.user import User
from accounts.permissions import RefusesSupportSession
from model_hub.models.dataset_versions import (
    DatasetVersion,
    DatasetVersionItem,
    DatasetVersionTag,
)
from model_hub.serializers.contracts import (
    MODEL_HUB_ERROR_RESPONSES,
    ModelHubErrorResponseSerializer,
)
from model_hub.serializers.dataset_versions import (
    DatasetVersionCreateResponseSerializer,
    DatasetVersionCreateSerializer,
    DatasetVersionDetailResponseSerializer,
    DatasetVersionItemReadSerializer,
    DatasetVersionListResponseSerializer,
    DatasetVersionPageQuerySerializer,
    DatasetVersionReadSerializer,
    DatasetVersionResolveQuerySerializer,
    DatasetVersionResolveResponseSerializer,
    DatasetVersionUpdateResponseSerializer,
    DatasetVersionUpdateSerializer,
    dataset_version_order,
)
from model_hub.services.dataset_audit_writes import record_label_move
from model_hub.services.dataset_environments import assign_tag
from model_hub.services.dataset_version_counts import version_count_annotations
from model_hub.services.dataset_version_save import SaveError, save_version
from model_hub.services.dataset_version_service import (
    DatasetVersionItemInput,
    create_dataset_version,
)
from model_hub.services.dataset_version_table import require_dataset_versioning
from model_hub.utils.json_parser import BoundedJSONParser
from model_hub.utils.workspace_scope import (
    request_workspace,
    scoped_dataset_queryset,
)
from tfc.routers import primary_required
from tfc.utils.api_contracts import _serializer_errors, validated_request
from tfc.utils.general_methods import GeneralMethods

_gm = GeneralMethods()
_MAX_SNAPSHOT_BODY_BYTES = 10 * 1024 * 1024


class BoundedSnapshotJSONParser(BoundedJSONParser):
    max_body_bytes = _MAX_SNAPSHOT_BODY_BYTES


def _item_count_annotation():
    """Count active items via scalar subquery to avoid joining items into GROUP BY."""
    return Coalesce(
        Subquery(
            DatasetVersionItem.no_workspace_objects.filter(
                dataset_version_id=OuterRef("pk"),
                deleted=False,
            )
            .order_by()
            .values("dataset_version_id")
            .annotate(total=Count("id"))
            .values("total")[:1],
            output_field=IntegerField(),
        ),
        0,
    )


def _scoped_version_queryset(request, dataset_id, *, include_counts=True):
    """Return non-deleted versions for a dataset visible to this tenant."""

    if getattr(request, "organization", None) is None:
        return DatasetVersion.no_workspace_objects.none()
    return (
        DatasetVersion.objects.filter(
            dataset__in=scoped_dataset_queryset(request).filter(id=dataset_id),
            deleted=False,
        )
        .select_related("created_by")
        .prefetch_related("tags", "dataset")
        .annotate(
            **dataset_version_order(),
            **(version_count_annotations() if include_counts else {}),
        )
    )


def page_query_refusal(request):
    """Return a 400 for an invalid limit or offset, else None. Reads no data."""

    if request.method != "GET":
        return None
    serializer = DatasetVersionPageQuerySerializer(data=request.query_params)
    if serializer.is_valid():
        return None
    return GeneralMethods(request=request).bad_request(_serializer_errors(serializer))


@require_dataset_versioning
class DatasetVersionListView(APIView):
    """Create and list immutable versions for one visible dataset."""

    permission_classes = [IsAuthenticated]
    parser_classes = (BoundedSnapshotJSONParser,)

    def get_permissions(self):
        # Support sessions may read versions, not save or restore them.
        permissions = list(super().get_permissions())
        request = getattr(self, "request", None)
        if request is not None and request.method not in SAFE_METHODS:
            permissions.append(RefusesSupportSession())
        return permissions

    def refuse_before_acl(self, request):
        """Checked by the dataset route guard before its ACL reads anything."""

        return page_query_refusal(request)

    @validated_request(
        request_serializer=DatasetVersionCreateSerializer,
        responses={
            201: DatasetVersionCreateResponseSerializer,
            429: ModelHubErrorResponseSerializer,
            **MODEL_HUB_ERROR_RESPONSES,
        },
        reject_unknown_fields=True,
        operation_id="dataset_versions_create",
        operation_description=(
            "Save operations or restore_from against base_version_id (409 on a "
            "stale base), returning result.version and result.row_id_map. "
            "New or restored live rows require ROW_ADD admission (429 on refusal). "
            "Alternatively, create a snapshot from an explicit items list "
            "of at most 10,000 entries and a JSON request body at most 10 MiB "
            "(10,485,760 bytes). Oversized bodies return 400 before JSON parsing. "
            "An empty list creates an empty version; "
            "the explicit-items branch never reads mutable rows. Requires workspace "
            "write access. Parent versions must belong to the same visible "
            "dataset. Returns version metadata; read items through the detail "
            "endpoint. Explicit-items retries create a fresh version; row-change "
            "retries with the previous base_version_id return 409."
        ),
    )
    @primary_required
    def post(self, request: Request, dataset_id: UUID):
        if getattr(request, "organization", None) is None:
            return _gm.not_found("Dataset not found")
        dataset = scoped_dataset_queryset(request).filter(id=dataset_id).first()
        if dataset is None:
            return _gm.not_found("Dataset not found")

        user = cast(User, request.user)
        workspace = dataset.workspace or request_workspace(request)
        if not user.can_access_organization(dataset.organization) or (
            workspace is None or not user.can_write_to_workspace(workspace)
        ):
            return _gm.forbidden_response("Workspace write access required.")
        data = request.validated_data
        if "items" not in data:
            try:
                version, row_id_map = save_version(request, dataset.id, data)
            except SaveError as exc:
                return Response(
                    {"status": False, "result": exc.message}, status=exc.status
                )
            except RequestValidationError as exc:
                return _gm.bad_request(exc.detail)
            except ValidationError as exc:
                return _gm.bad_request(exc.messages)
            return _gm.success_response(
                {
                    "version": DatasetVersionReadSerializer(version).data,
                    "row_id_map": row_id_map,
                },
                status=201,
            )
        parent_id = data.get("parent_version_id")
        parent = None
        if parent_id is not None:
            parent = DatasetVersion.no_workspace_objects.filter(
                id=parent_id,
                dataset=dataset,
                deleted=False,
            ).first()
            if parent is None:
                return _gm.not_found("Parent dataset version not found")
        items = [DatasetVersionItemInput(**item) for item in data["items"]]
        try:
            version = create_dataset_version(
                dataset=dataset,
                items=items,
                created_by=user,
                parent_version=parent,
                description=data.get("description", ""),
                metadata=data.get("metadata"),
                source_revision=data.get("source_revision", ""),
            )
        except ValidationError as exc:
            return _gm.bad_request(
                exc.message_dict if hasattr(exc, "message_dict") else exc.messages
            )
        version.item_count = len(items)  # type: ignore[attr-defined]
        return _gm.success_response(
            DatasetVersionReadSerializer(
                version, context={"explicit_items": True}
            ).data,
            status=201,
        )

    @validated_request(
        query_serializer=DatasetVersionPageQuerySerializer,
        responses={
            200: DatasetVersionListResponseSerializer,
            **MODEL_HUB_ERROR_RESPONSES,
        },
    )
    def get(self, request, dataset_id):
        if getattr(request, "organization", None) is None:
            return _gm.not_found("Dataset not found")
        dataset = scoped_dataset_queryset(request).filter(id=dataset_id).first()
        if dataset is None:
            return _gm.not_found("Dataset not found")

        versions = (
            _scoped_version_queryset(request, dataset.id)
            .annotate(item_count=_item_count_annotation())
            .order_by("-created_at", "-id")
        )
        limit = request.validated_query_data["limit"]
        offset = request.validated_query_data["offset"]
        page = list(versions[offset : offset + limit + 1])
        return _gm.success_response(
            {
                "dataset_id": dataset.id,
                "versions": DatasetVersionReadSerializer(page[:limit], many=True).data,
                "limit": limit,
                "offset": offset,
                "has_more": len(page) > limit,
            }
        )


@require_dataset_versioning
class DatasetVersionResolveView(APIView):
    """Resolve one version of a visible dataset by tag name or as_of time."""

    permission_classes = [IsAuthenticated]

    @validated_request(
        query_serializer=DatasetVersionResolveQuerySerializer,
        responses={
            200: DatasetVersionResolveResponseSerializer,
            **MODEL_HUB_ERROR_RESPONSES,
        },
        operation_id="dataset_versions_resolve",
        operation_description=(
            "Return the version a tag currently points at (tag), or the latest "
            "non-deleted version created at or before a timestamp (as_of). "
            "A tag resolves to whatever version it points at, including a run "
            "capture version; as_of skips run capture versions. "
            "Exactly one of tag or as_of is required. 404 when nothing matches. "
            "An as_of offset such as +00:00 must be URL-encoded (%2B00:00), "
            "because a literal + in a query string is read as a space."
        ),
    )
    def get(self, request, dataset_id):
        query = request.validated_query_data
        versions = _scoped_version_queryset(request, dataset_id).annotate(
            item_count=Count(
                "items",
                filter=Q(items__deleted=False),
                distinct=True,
            )
        )
        if "tag" in query:
            version = versions.filter(
                tags__dataset_id=dataset_id, tags__name=query["tag"]
            ).first()
        else:
            version = (
                versions.filter(created_at__lte=query["as_of"])
                .exclude(metadata__has_key="capture")
                .order_by("-created_at", "-id")
                .first()
            )
        if version is None:
            return _gm.not_found("Dataset version not found")
        return _gm.success_response(
            {"version": DatasetVersionReadSerializer(version).data}
        )


@require_dataset_versioning
class DatasetVersionDetailView(APIView):
    """Read one version and a bounded page of its provenance-bearing items."""

    permission_classes = [IsAuthenticated]

    def get_permissions(self):
        # Support sessions may read versions, not edit or tag them.
        permissions = list(super().get_permissions())
        request = getattr(self, "request", None)
        if request is not None and request.method not in SAFE_METHODS:
            permissions.append(RefusesSupportSession())
        return permissions

    def refuse_before_acl(self, request):
        """Checked by the dataset route guard before its ACL reads anything."""

        return page_query_refusal(request)

    @validated_request(
        query_serializer=DatasetVersionPageQuerySerializer,
        responses={
            200: DatasetVersionDetailResponseSerializer,
            **MODEL_HUB_ERROR_RESPONSES,
        },
    )
    def get(self, request, dataset_id, version_id):
        version = (
            _scoped_version_queryset(request, dataset_id)
            .annotate(item_count=_item_count_annotation())
            .filter(id=version_id)
            .first()
        )
        if version is None:
            return _gm.not_found("Dataset version not found")

        limit = request.validated_query_data["limit"]
        offset = request.validated_query_data["offset"]

        items = DatasetVersionItem.objects.filter(
            dataset_version=version,
            deleted=False,
        ).order_by("created_at", "id")
        page = list(items[offset : offset + limit + 1])
        has_more = len(page) > limit
        if has_more:
            page = page[:limit]

        return _gm.success_response(
            {
                "version": DatasetVersionReadSerializer(version).data,
                "items": DatasetVersionItemReadSerializer(page, many=True).data,
                "limit": limit,
                "offset": offset,
                "has_more": has_more,
            }
        )

    @validated_request(
        request_serializer=DatasetVersionUpdateSerializer,
        responses={
            200: DatasetVersionUpdateResponseSerializer,
            **MODEL_HUB_ERROR_RESPONSES,
        },
        reject_unknown_fields=True,
        operation_id="dataset_versions_update",
        operation_description=(
            "Update description or set a dataset-unique tag (trimmed, lowercased, "
            "matching [a-z0-9][a-z0-9._-]{0,29}). Setting an existing tag moves it; "
            "re-setting it on the same version is a no-op. Null clears all tags. "
            "Environment assignment/moves require a trimmed note; "
            "same-version retries are no-ops. "
            "Requires workspace write access."
        ),
    )
    @primary_required
    @transaction.atomic
    def patch(self, request, dataset_id, version_id):
        dataset = scoped_dataset_queryset(request).select_for_update(of=("self",))
        dataset = dataset.filter(id=dataset_id).first()
        if dataset is None:
            return _gm.not_found("Dataset not found")
        workspace = dataset.workspace or request_workspace(request)
        if not request.user.can_access_organization(dataset.organization) or (
            workspace is None or not request.user.can_write_to_workspace(workspace)
        ):
            return _gm.forbidden_response("Workspace write access required.")
        version = (
            DatasetVersion.objects.select_for_update(of=("self",))
            .filter(dataset=dataset, id=version_id, deleted=False)
            .first()
        )
        if version is None:
            return _gm.not_found("Dataset version not found")
        data, moved_from = request.validated_data, None
        if "tag" in data:
            if data["tag"] is None:
                cleared = list(version.tags.values_list("name", flat=True))
                existing = None
            else:
                cleared = []
                existing = DatasetVersionTag.objects.filter(
                    dataset=dataset, name=data["tag"]
                ).first()
            try:
                moved_from = assign_tag(
                    dataset,
                    version,
                    data["tag"],
                    data.get("note", ""),
                    request.user,
                )
            except RequestValidationError as exc:
                return _gm.bad_request(str(exc.detail[0]))
            for name in cleared:
                record_label_move(
                    dataset,
                    request.user,
                    name,
                    version.pk,
                    None,
                    data.get("note"),
                )
            if data["tag"] is not None and (
                existing is None or existing.version_id != version.id
            ):
                record_label_move(
                    dataset,
                    request.user,
                    data["tag"],
                    existing.version_id if existing else None,
                    version.pk,
                    data.get("note"),
                )
        if "description" in data:
            version.description = data["description"]
            version.save(update_fields=["description", "updated_at"])
        version.item_count = version.items.filter(deleted=False).count()
        return _gm.success_response(
            {
                "version": DatasetVersionReadSerializer(version).data,
                "tag_moved_from": moved_from,
            }
        )
