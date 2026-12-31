"""The rows of the dataset grid: its own filters, row details and counts.

``system:*`` filters and ``<column id>::<path>`` filters are applied here and
nowhere else, so the table, the row view and every action on "all rows shown"
cover the same rows. A filter that is not known here is refused: skipping it
would show, or delete, rows outside the filter.
"""

import structlog
from django.core.cache import cache
from django.db import DatabaseError
from django.db.models import (
    Case,
    CharField,
    Count,
    F,
    Func,
    JSONField,
    TextField,
    When,
)
from django.db.models.fields.json import KeyTransform
from rest_framework.exceptions import ValidationError

from model_hub.models.choices import CellStatus, SourceChoices, StatusType
from model_hub.models.develop_dataset import Row
from model_hub.models.row_sources import RowSource, RowSourceKind
from model_hub.services.bounded_dataset_read import (
    BoundedDatasetReadDeadline,
    BoundedDatasetReadDeadlineExceeded,
    statement_timed_out,
)
from model_hub.services.dataset_failed_filters import (
    COLLAB_FILTERS,
    FAILED_FILTERS,
    apply_collab_filter,
    apply_failed_filter,
    apply_nested_filter,
    failure_columns,
    failure_counts,
    nested_filter_path,
    validate_failed_filter,
    validate_row_ids_filter,
)
from model_hub.services.dataset_row_state import (
    ROW_IDS_FILTER,
    ROW_STATUSES,
    STATUS_FILTER,
    attach_row_state,
    named_filter_values,
    shown_rows,
    with_row_status,
)
from model_hub.services.dataset_splits import (
    SPLIT_FILTER,
    attach_split_ids,
    filter_split_rows,
)
from model_hub.services.row_source_gate import row_source_enabled
from model_hub.services.row_sources import attach_row_sources

logger = structlog.get_logger(__name__)

SYSTEM_PREFIX = "system:"
# Distinct tags the grid's Tags menu lists, the most used first.
MAX_COUNTED_TAGS = 200
# While a column has one of these, each open tab reads the shown pages again
# every 5 seconds (``needsColumnRefresh`` in the web app).
REFRESHED_STATUSES = {
    StatusType.RUNNING.value,
    StatusType.QUEUED.value,
    StatusType.NOT_STARTED.value,
    StatusType.EDITING.value,
    StatusType.EXPERIMENT_EVALUATION.value,
    StatusType.PARTIAL_RUN.value,
}
# How often those reads count the dataset's rows and cells again.
REFRESHED_COUNTS_SECONDS = 30


class _JsonTexts(Func):
    """One output row per element of a JSON array."""

    function = "jsonb_array_elements_text"
    output_field = TextField()
    set_returning_function = True


def _json_type(expression):
    return Func(expression, function="jsonb_typeof", output_field=CharField())


def _with_tags(rows):
    """Rows whose tags are a list, read where ``user_metadata`` reads them."""
    return (
        rows.alias(_user_metadata=KeyTransform("metadata", "metadata"))
        .alias(_user_metadata_type=_json_type(F("_user_metadata")))
        .alias(
            _tags=Case(
                When(
                    _user_metadata_type="object",
                    then=KeyTransform("tags", "_user_metadata"),
                ),
                default=KeyTransform("tags", "metadata"),
                output_field=JSONField(),
            )
        )
        .alias(_tags_type=_json_type(F("_tags")))
        .filter(_tags_type="array")
    )


def _source_rows(rows, key, config, dataset):
    values, negative = named_filter_values(config)
    if not row_source_enabled():
        raise ValidationError({"filters": "Row sources are not recorded here."})
    sources = RowSource.objects.filter(
        dataset_id=dataset.id,
        organization_id=dataset.organization_id,
        workspace_id=dataset.workspace_id,
    )
    if key == "system:source_kind":
        # The recorded sources are the ones the Source column shows.
        if not set(values) <= set(RowSourceKind.values):
            raise ValidationError({"filters": "Unknown row source."})
        sources = sources.filter(kind__in=values)
    else:
        validate_row_ids_filter(
            {"filter_type": "categorical", "filter_op": "in", "filter_value": values}
        )
        sources = sources.filter(project_id__in=values)
    matching = sources.values("row_id")
    return rows.exclude(id__in=matching) if negative else rows.filter(id__in=matching)


def is_grid_filter(item):
    """A filter this module applies, rather than one on a column's whole value."""
    key = str(item.get("column_id") or "")
    return key.startswith(SYSTEM_PREFIX) or "::" in key


def apply_grid_filter(cells, rows, item, columns_map, **scope):
    """Rows one of the grid's own filters keeps; None for a plain column filter.

    ``scope`` is the authorized ``dataset`` and the ``user_id`` that "me" means.
    """
    try:
        return _apply_grid_filter(cells, rows, item, columns_map, **scope)
    except DatabaseError as exc:
        if statement_timed_out(exc):
            raise BoundedDatasetReadDeadlineExceeded(
                "The dataset read deadline was exceeded."
            ) from exc
        raise


def _apply_grid_filter(
    cells, rows, item, columns_map, *, dataset=None, user_id=None, deadline=None
):
    key = str(item.get("column_id") or "")
    config = item.get("filter_config") or {}
    if not key.startswith(SYSTEM_PREFIX):
        parsed = nested_filter_path(item, columns_map)
        if parsed is None:
            return None
        return apply_nested_filter(cells, rows, item, parsed)
    if dataset is None:
        raise ValidationError({"filters": "This filter needs a dataset."})
    if key == ROW_IDS_FILTER:
        return rows.filter(id__in=validate_row_ids_filter(config))
    if key == SPLIT_FILTER:
        return filter_split_rows(rows, config, dataset)
    if key == STATUS_FILTER:
        values, negative = named_filter_values(config, ROW_STATUSES)
        rows = with_row_status(rows)
        if negative:
            return rows.exclude(_row_status__in=values)
        return rows.filter(_row_status__in=values)
    if key == "system:tags":
        values, negative = named_filter_values(config)
        tagged = _with_tags(rows).filter(_tags__has_any_keys=values)
        if negative:
            return rows.exclude(id__in=tagged.order_by().values("id"))
        return tagged
    if key in FAILED_FILTERS:
        validate_failed_filter(item, columns_map)
        return apply_failed_filter(cells, rows, item, columns_map)
    if key == "system:cell_error":
        if (
            config.get("filter_type") != "boolean"
            or config.get("filter_op") != "equals"
            or config.get("filter_value") is not True
        ):
            raise ValidationError({"filters": "Invalid errored-cells filter."})
        generated = [
            column.id
            for column in columns_map.values()
            if column.source != SourceChoices.OTHERS.value
        ]
        errored = cells.filter(
            column_id__in=generated, status=CellStatus.ERROR.value, deleted=False
        )
        return rows.filter(id__in=errored.order_by().values("row_id"))
    if key in ("system:source_kind", "system:source_project"):
        return _source_rows(rows, key, config, dataset)
    if key in COLLAB_FILTERS:
        if user_id is None:
            from tfc.middleware.workspace_context import get_current_user

            user_id = getattr(get_current_user(), "id", None)
        return apply_collab_filter(rows, item, dataset, user_id)
    if key in ("system:expression", "system:language"):
        deadline = deadline or BoundedDatasetReadDeadline.start()
        if key == "system:expression":
            from model_hub.services.expression_rows import filter_expression_rows

            return filter_expression_rows(rows, config, columns_map, deadline=deadline)
        from model_hub.services.dataset_collab_translate import filter_language_rows

        values, negative = named_filter_values(config)
        return filter_language_rows(
            dataset, rows, values, negative=negative, deadline=deadline
        )
    raise ValidationError({"filters": f"Unknown row filter: {key}."})


def attach_row_meta(table, rows, dataset, *, cells_by_row=None):
    """Set ``row_meta`` on a page of table rows: a fixed number of queries."""
    by_id = {str(row.id): row for row in rows}
    attach_row_state(
        table, dataset=dataset, states={key: row.metadata for key, row in by_id.items()}
    )
    attach_split_ids(table, dataset)
    attach_row_sources(table, dataset=dataset)
    for item in table:
        row = by_id[item["row_id"]]
        # An edit writes the cell, not the row: the newer of both is the change.
        changed = [row.updated_at] + [
            cell.updated_at
            for cell in (cells_by_row or {}).get(row.id, ())
            if cell.column.source == SourceChoices.OTHERS.value
        ]
        item.setdefault("row_meta", {}).update(
            created_at=row.created_at.isoformat(), updated_at=max(changed).isoformat()
        )
    return table


def grid_counts(dataset, cells, columns_map):
    """What the grid's own filters would keep, for their labels and menus.

    ``cells`` are the cells of the shown rows. Status counts include archived
    rows, which is how a person finds them again.
    """
    live = Row.objects.filter(dataset=dataset, deleted=False).order_by()
    status = dict.fromkeys(ROW_STATUSES, 0)
    status.update(
        with_row_status(live)
        .annotate(row_status=F("_row_status"))
        .values("row_status")
        .annotate(count=Count("id"))
        .values_list("row_status", "count")
    )
    tags = dict(
        _with_tags(shown_rows(live))
        .annotate(tag=_JsonTexts(F("_tags")))
        .values("tag")
        .annotate(count=Count("id", distinct=True))
        .order_by("-count", "tag")
        .values_list("tag", "count")[:MAX_COUNTED_TAGS]
    )
    failures = (
        failure_counts(cells, columns_map)
        if failure_columns(columns_map)
        else {"failed_rows": 0, "failed_by_eval": []}
    )
    return {**failures, "status": status, "tags": tags}


def refreshed_grid_counts(dataset, cells, columns_map):
    """``grid_counts`` for a page that is read again every few seconds.

    One of all the readers of a dataset counts again every 30 seconds, and the
    others get its last counts. The read after the work ends counts for itself.
    """
    key = f"dataset-grid-counts:{dataset.id}"
    try:
        if not cache.add(f"{key}:due", 1, REFRESHED_COUNTS_SECONDS):
            kept = cache.get(key)
            if kept is not None:
                return kept
    except Exception as exc:  # noqa: BLE001 - the counts can always be read
        logger.warning("dataset_grid_counts_unkept", error_type=type(exc).__name__)
        return grid_counts(dataset, cells, columns_map)
    counts = grid_counts(dataset, cells, columns_map)
    try:
        cache.set(key, counts, 4 * REFRESHED_COUNTS_SECONDS)
    except Exception as exc:  # noqa: BLE001 - the counts can always be read
        logger.warning("dataset_grid_counts_unkept", error_type=type(exc).__name__)
    return counts
