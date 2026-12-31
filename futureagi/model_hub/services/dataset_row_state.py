"""Project saved user state without treating it as trusted row provenance."""

from copy import deepcopy

from django.db.models import Case, CharField, F, Value, When
from django.db.models.fields.json import KeyTextTransform
from rest_framework.exceptions import ValidationError

from model_hub.models.develop_dataset import Row
from model_hub.serializers.dataset_row_read import (
    DatasetRowContextSerializer,
    DatasetRowReadMetaSerializer,
)

STATUS_FILTER = "system:status"
ROW_IDS_FILTER = "system:row_ids"
ARCHIVED = "archived"
ROW_STATUSES = ("approved", "needs_review", "draft", ARCHIVED)
# Row tags are capped the same way as tags that arrive with an import.
MAX_TAG_LENGTH = 64
MAX_ROW_TAGS = 100

# Older row snapshots stored user fields beside these internal state fields.
_STATE_FIELDS = {
    "metadata",
    "source",
    "kind",
    "status",
    "status_reason",
    "expected_source",
    "production",
    "content",
    "cell_sources",
}


def named_filter_values(config, allowed=None):
    """``(values, negative)`` of a row filter that names what it keeps or drops."""
    op, value = config.get("filter_op"), config.get("filter_value")
    values = [value] if op in ("equals", "not_equals") else value
    if (
        op not in ("in", "not_in", "equals", "not_equals")
        or not isinstance(values, list)
        or not 0 < len(values) <= 100
        or not all(isinstance(item, str) and item for item in values)
        or (allowed is not None and not set(values) <= set(allowed))
    ):
        raise ValidationError({"filters": "Invalid dataset row filter."})
    return values, op.startswith("not_")


def with_row_status(rows):
    """Rows with the alias ``_row_status``.

    Rows from before row status have no such key, or no metadata at all: they
    are approved, as is a value this product never writes.
    """
    return rows.alias(_stored_status=KeyTextTransform("status", "metadata")).alias(
        _row_status=Case(
            When(_stored_status__in=ROW_STATUSES, then=F("_stored_status")),
            default=Value(ROW_STATUSES[0]),
            output_field=CharField(),
        )
    )


def _names_archived_rows(item):
    if item.get("column_id") == ROW_IDS_FILTER:
        return True
    if item.get("column_id") != STATUS_FILTER:
        return False
    values, negative = named_filter_values(
        item.get("filter_config") or {}, ROW_STATUSES
    )
    return ARCHIVED in values and not negative


def shown_rows(rows, filters=()):
    """Live rows the grid shows: an archived row only when a filter names it.

    Reads, new runs and "all rows" actions start here, so none of them covers an
    archived row that the person cannot see.
    """
    if any(_names_archived_rows(item) for item in filters or ()):
        return rows
    return with_row_status(rows).exclude(_row_status=ARCHIVED)


def user_metadata(state):
    if isinstance(state.get("metadata"), dict):
        return deepcopy(state["metadata"])
    return {
        key: deepcopy(value) for key, value in state.items() if key not in _STATE_FIELDS
    }


def imported_context(state, *, strict=False):
    """Validate new writes; omit malformed legacy fields from live projections."""
    fields = {
        **DatasetRowContextSerializer().fields,
        "production": DatasetRowReadMetaSerializer().fields["production"],
    }
    result = {}
    for key, field in fields.items():
        if key in state:
            try:
                result[key] = field.run_validation(deepcopy(state[key]))
            except ValidationError as error:
                if strict:
                    raise ValidationError({key: error.detail}) from error
    return result


def attach_row_state(rows, *, dataset, states=None):
    """One scoped query for the already-authorized page, never a provenance read.

    A caller that already read the page's rows passes their stored metadata as
    ``states`` (by row id) and saves that query.
    """
    ids = [row["row_id"] for row in rows]
    if not ids:
        return rows
    if states is None:
        states = {
            str(key): state
            for key, state in Row.objects.filter(
                dataset=dataset,
                id__in=ids,
                deleted=False,
            ).values_list("id", "metadata")
        }
    for row in rows:
        state = states.get(str(row["row_id"]))
        if not isinstance(state, dict) or not state:
            continue
        # Deliberately never lift source/cell_sources from mutable JSON. The
        # separate RowSource reader alone owns row_meta.source and its tenant checks.
        meta = row.setdefault("row_meta", {})
        meta["metadata"] = user_metadata(state)
        context = imported_context(state)
        if "production" in context:
            meta["production"] = context.pop("production")
        row.update(context)
        if "status" in state:
            meta["status"] = state["status"]
        if "status_reason" in state:
            meta["status_reason"] = state["status_reason"]
    return rows
