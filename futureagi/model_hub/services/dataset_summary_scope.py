"""Authorize the parent before resolving any Summary evidence population."""

from uuid import UUID

from rest_framework.exceptions import APIException, NotFound

from model_hub.models.dataset_splits import DatasetSplit
from model_hub.models.dataset_versions import DatasetVersion
from model_hub.models.develop_dataset import Row
from model_hub.serializers.dataset_versions import dataset_version_order
from model_hub.utils.workspace_scope import scoped_dataset_queryset


class HistoricalSummaryUnavailable(APIException):
    status_code = 409
    default_detail = (
        "Historical summary evidence is unavailable for this saved version."
    )
    default_code = "historical_summary_unavailable"


def require_summary_children(queryset, identifiers):
    """Every requested child must belong to the already authorized parent."""
    selected = queryset.filter(pk__in=identifiers)
    if selected.count() != len(set(identifiers)):
        raise NotFound("Summary selection not found.")
    return selected


def resolve_dataset_summary_scope(request, dataset_id, children=None):
    """Return ``(dataset, row_ids)`` for an authorized, current Summary read.

    ``children`` maps the authorized dataset to ``(queryset, ids)`` selections
    that must belong to it. Every selection is checked before a saved version
    is refused, so an unknown selection is never reported as historical.
    """
    try:
        dataset_id = UUID(str(dataset_id))
    except ValueError:
        raise NotFound("Dataset not found.") from None
    dataset = scoped_dataset_queryset(request).filter(pk=dataset_id).first()
    if dataset is None:
        raise NotFound("Dataset not found.")

    query = request.validated_query_data
    split_ids = query.get("split_ids")
    if split_ids is not None:
        require_summary_children(
            DatasetSplit.objects.filter(dataset=dataset), split_ids
        )
    for queryset, identifiers in children(dataset) if children else ():
        if identifiers is not None:
            require_summary_children(queryset, identifiers)

    version = query.get("version")
    if version is not None:
        versions = DatasetVersion.no_workspace_objects.filter(
            dataset=dataset,
            organization_id=dataset.organization_id,
            workspace_id=dataset.workspace_id,
            deleted=False,
        )
        if isinstance(version, int):
            # Numbers are stable ordinals, including deleted predecessors, just
            # like the version list API; they are not a persisted model field.
            exists = (
                version <= 9223372036854775807
                and versions.annotate(**dataset_version_order())
                .filter(number=version)
                .exists()
            )
        else:
            exists = versions.filter(pk=version).exists()
        if not exists:
            raise NotFound("Dataset version not found.")
        # Snapshots contain row values, not frozen scores/rubrics/token usage.
        # Projecting legacy_row onto today's evidence would fabricate history.
        raise HistoricalSummaryUnavailable()

    row_ids = None
    if split_ids is not None:
        row_ids = list(
            Row.no_workspace_objects.filter(
                dataset=dataset,
                deleted=False,
                split_memberships__split_id__in=split_ids,
            )
            .values_list("id", flat=True)
            .distinct()
        )
    # None is all live rows; [] is an explicitly empty selected population.
    return dataset, row_ids
