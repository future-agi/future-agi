"""Inspect immutable dataset versions and source provenance."""

from django.db import transaction
from django.db.models import Count, Q
from rest_framework.exceptions import ValidationError as RequestValidationError
from rest_framework.permissions import IsAuthenticated
from rest_framework.views import APIView

from model_hub.models.dataset_versions import (
    DatasetVersion,
    DatasetVersionItem,
    DatasetVersionTag,
)
from model_hub.serializers.contracts import MODEL_HUB_ERROR_RESPONSES
from model_hub.serializers.dataset_versions import (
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
from model_hub.services.dataset_version_table import require_dataset_versioning
from model_hub.utils.workspace_scope import (
    request_organization,
    request_workspace,
    scoped_dataset_queryset,
)
from tfc.routers import primary_required
from tfc.utils.api_contracts import _serializer_errors, validated_request
from tfc.utils.general_methods import GeneralMethods

_gm = GeneralMethods()


def _scoped_version_queryset(request, dataset_id, *, include_counts=True):
    """Return non-deleted versions for a dataset visible to this tenant."""

    if request_organization(request) is None:
        return DatasetVersion.objects.none()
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
    """List immutable versions for one visible dataset."""

    permission_classes = [IsAuthenticated]

    def refuse_before_acl(self, request):
        """Checked by the dataset route guard before its ACL reads anything."""

        return page_query_refusal(request)

    @validated_request(
        query_serializer=DatasetVersionPageQuerySerializer,
        responses={
            200: DatasetVersionListResponseSerializer,
            **MODEL_HUB_ERROR_RESPONSES,
        },
    )
    def get(self, request, dataset_id):
        if request_organization(request) is None:
            return _gm.not_found("Dataset not found")
        dataset = scoped_dataset_queryset(request).filter(id=dataset_id).first()
        if dataset is None:
            return _gm.not_found("Dataset not found")

        versions = (
            _scoped_version_queryset(request, dataset.id)
            .annotate(
                item_count=Count(
                    "items",
                    filter=Q(items__deleted=False),
                    distinct=True,
                )
            )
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
            .annotate(
                item_count=Count(
                    "items",
                    filter=Q(items__deleted=False),
                    distinct=True,
                )
            )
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
