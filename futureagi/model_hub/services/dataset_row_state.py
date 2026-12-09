"""Project saved user state without treating it as trusted row provenance."""

from copy import deepcopy

from rest_framework.exceptions import ValidationError

from model_hub.models.develop_dataset import Row
from model_hub.serializers.dataset_row_read import (
    DatasetRowContextSerializer,
    DatasetRowReadMetaSerializer,
)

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


def attach_row_state(rows, *, dataset):
    """One scoped query for the already-authorized page, never a provenance read."""
    ids = [row["row_id"] for row in rows]
    if not ids:
        return rows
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
