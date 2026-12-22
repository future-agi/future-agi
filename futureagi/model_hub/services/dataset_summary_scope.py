"""Resolve the Dataset Summary row population for an authorized dataset."""

from rest_framework.exceptions import APIException, NotFound

from model_hub.models.dataset_versions import DatasetVersion
from model_hub.serializers.dataset_versions import dataset_version_order
from model_hub.services.experiment_split_scope import split_member_ids

MAX_VERSION_NUMBER = 9223372036854775807


class HistoricalSummaryUnavailable(APIException):
    status_code = 409
    default_detail = (
        "Historical summary evidence is unavailable for this saved version."
    )
    default_code = "historical_summary_unavailable"


def resolve_summary_row_ids(dataset, query):
    """Return the row ids to summarize, or ``None`` for every live row.

    ``dataset`` must already be authorized for the caller. Every requested
    split must belong to it (404 otherwise). An empty list is an explicitly
    empty population and never falls back to the whole dataset.

    A saved version is refused with 409 once it is known to exist: version
    snapshots hold row values, not the scores as they were, so projecting
    today's scores onto them would present invented history.
    """
    row_ids = None
    split_ids = query.get("split_ids")
    if split_ids is not None:
        try:
            row_ids = sorted(split_member_ids(dataset, split_ids))
        except ValueError:
            raise NotFound("Summary selection not found.") from None

    version = query.get("version")
    if version is not None:
        versions = DatasetVersion.no_workspace_objects.filter(
            dataset=dataset,
            organization_id=dataset.organization_id,
            workspace_id=dataset.workspace_id,
            deleted=False,
        )
        if isinstance(version, int):
            # Numbers are stable positions that count deleted predecessors,
            # the same numbering the version list shows.
            numbered = versions.annotate(**dataset_version_order())
            exists = (
                version <= MAX_VERSION_NUMBER
                # django-stubs cannot see the annotated "number" field.
                and numbered.filter(number=version).exists()  # type: ignore[misc]
            )
        else:
            exists = versions.filter(pk=version).exists()
        if not exists:
            raise NotFound("Dataset version not found.")
        raise HistoricalSummaryUnavailable()

    return row_ids
