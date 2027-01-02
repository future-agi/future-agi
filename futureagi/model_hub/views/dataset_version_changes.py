"""Read the saved changes between two dataset versions."""

from django.db import DatabaseError
from rest_framework import serializers
from rest_framework.permissions import IsAuthenticated
from rest_framework.views import APIView

from model_hub.serializers import contracts
from model_hub.serializers.dataset_version_changes import (
    DatasetVersionChangesResponseSerializer,
)
from model_hub.services.bounded_dataset_read import (
    BoundedDatasetReadDeadline,
    BoundedDatasetReadDeadlineExceeded,
    BoundedDatasetReadLimitExceeded,
    bounded_dataset_read,
)
from model_hub.services.dataset_table_snapshot import (
    DatasetTableExactLimitExceeded,
    assert_dataset_table_response_within_limits,
)
from model_hub.services.dataset_version_diff import version_diff
from model_hub.services.dataset_version_snapshot import SnapshotReader, version_history
from model_hub.services.dataset_version_table import require_dataset_versioning
from model_hub.views.dataset_versions import _scoped_version_queryset
from tfc.utils.api_contracts import validated_request
from tfc.utils.general_methods import GeneralMethods


class VersionChangesQuerySerializer(serializers.Serializer):
    against = serializers.CharField(default="parent", max_length=36)
    row_id = serializers.UUIDField(required=False)
    page = serializers.IntegerField(default=0, min_value=0, max_value=2147483647)


@require_dataset_versioning
class DatasetVersionChangesView(APIView):
    permission_classes = [IsAuthenticated]

    @validated_request(
        query_serializer=VersionChangesQuerySerializer,
        responses={
            200: DatasetVersionChangesResponseSerializer,
            400: contracts.ModelHubErrorResponseSerializer,
            404: contracts.ModelHubErrorResponseSerializer,
            413: contracts.ModelHubErrorResponseSerializer,
            503: contracts.ModelHubErrorResponseSerializer,
        },
        operation_id="dataset_version_changes",
        operation_description=(
            "Compare saved versions, older to newer. against=parent|latest|UUID. "
            "row_id selects rows; value/split counts stay global. page is reserved."
        ),
    )
    def get(self, request, dataset_id, version_id):
        gm = GeneralMethods()
        deadline = BoundedDatasetReadDeadline.start()
        try:
            with bounded_dataset_read():
                return self._read(request, dataset_id, version_id, deadline)
        except (BoundedDatasetReadLimitExceeded, DatasetTableExactLimitExceeded):
            return gm.custom_error_response(413, "Historical projection is too large.")
        except (BoundedDatasetReadDeadlineExceeded, DatabaseError):
            return gm.custom_error_response(503, "Dataset read deadline exceeded.")

    def _read(self, request, dataset_id, version_id, deadline):
        gm = GeneralMethods()
        deadline.before_query()
        target = (
            _scoped_version_queryset(request, dataset_id)
            .filter(
                pk=version_id,
            )
            .select_related(None)
            .prefetch_related(None)
            .only(
                "id",
                "dataset_id",
                "organization_id",
                "workspace_id",
            )
            .first()
        )
        if target is None:
            return gm.not_found("Dataset version not found")
        # Numbers count hidden versions too; an explicit branch parent never
        # changes the numbered history's preceding-snapshot comparison.
        versions = version_history(target, deadline)
        by_id = {str(v.id): i for i, v in enumerate(versions) if not v.deleted}
        index = by_id[str(target.id)]
        query = request.validated_query_data
        against = query["against"]
        baseline: int | None
        if against == "parent":
            baseline = next(
                (i for i in range(index - 1, -1, -1) if not versions[i].deleted),
                -1,
            )
        elif against == "latest":
            baseline = max(by_id.values())
        else:
            baseline = by_id.get(against)
        if baseline is None:
            return gm.not_found("Version to compare against not found")
        start, end = sorted((index, baseline))
        result = version_diff(
            versions,
            start,
            end,
            query.get("row_id"),
            reader=SnapshotReader(deadline),
        )
        assert_dataset_table_response_within_limits(result)
        deadline.checkpoint()
        return gm.success_response(result)
