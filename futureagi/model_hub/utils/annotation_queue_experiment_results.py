"""Experiment-result enrichment wrappers for annotation queue previews and content.

Kept in its own module so dataset-row experiment result rendering stays
isolated from ``annotation_queue_helpers.py``.
"""

from typing import Any

from model_hub.models.choices import QueueItemSourceType
from model_hub.utils.annotation_queue_helpers import (
    resolve_source_content as _base_resolve_source_content,
)
from model_hub.utils.annotation_queue_helpers import (
    resolve_source_preview as _base_resolve_source_preview,
)


def _experiment_result_metadata(item: Any) -> dict[str, Any] | None:
    if getattr(item, "source_type", None) != QueueItemSourceType.DATASET_ROW.value:
        return None
    meta = getattr(item, "metadata", None)
    if not isinstance(meta, dict) or meta.get("kind") != "experiment_result":
        return None
    return meta


def augment_experiment_result_preview(item: Any, payload: Any) -> Any:
    """Attach experiment input, output, and scores to dataset-row preview dicts."""
    if (
        not isinstance(payload, dict)
        or payload.get("deleted")
        or payload.get("content_unavailable")
    ):
        return payload
    meta = _experiment_result_metadata(item)
    if meta is None:
        return payload
    return {
        **payload,
        "experiment_result": meta,
        "input": meta.get("input"),
        "output": meta.get("output"),
        "scores": meta.get("scores", {}),
    }


def augment_experiment_result_content(item: Any, data: Any) -> Any:
    """Attach experiment input, output, and scores to dataset-row content dicts."""
    if (
        not isinstance(data, dict)
        or data.get("deleted")
        or data.get("content_unavailable")
    ):
        return data
    meta = _experiment_result_metadata(item)
    if meta is None:
        return data
    raw_fields = data.get("fields")
    fields = dict(raw_fields) if isinstance(raw_fields, dict) else {}
    enriched = {
        **data,
        "experiment_result": meta,
        "input": meta.get("input") if meta.get("input") is not None else fields,
        "output": meta.get("output"),
        "scores": meta.get("scores", {}),
    }
    if meta.get("output") is not None and "output" not in fields:
        fields["output"] = meta.get("output")
    if meta.get("scores") and "scores" not in fields:
        fields["scores"] = meta.get("scores")
    enriched["fields"] = fields
    return enriched


def resolve_source_preview(item: Any, *, ch_cache: Any = None) -> Any:
    """Resolve source preview and include experiment output/scores when present."""
    return augment_experiment_result_preview(
        item, _base_resolve_source_preview(item, ch_cache=ch_cache)
    )


def resolve_source_content(
    item: Any,
    *,
    ch_cache: Any = None,
    cell_cache: Any = None,
    recording_gate: Any = None,
) -> Any:
    """Resolve source content and include experiment output/scores when present."""
    return augment_experiment_result_content(
        item,
        _base_resolve_source_content(
            item,
            ch_cache=ch_cache,
            cell_cache=cell_cache,
            recording_gate=recording_gate,
        ),
    )
