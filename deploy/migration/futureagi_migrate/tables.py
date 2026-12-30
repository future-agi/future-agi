"""What each legacy table becomes: one spec per object that is copied over HTTP.

A table without a special shape needs no entry of its own. Its columns are
matched by name with the target's, and a filled column the target lacks stops
the run, because TrajectDB would answer OK and drop it.
"""

from __future__ import annotations

import json
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from typing import Any

from .routing import LEGACY_VECTOR_TABLES, ROUTING_MAP, VECTOR_TABLES
from .rows import curated_trace_row
from .vector_etl import normalize_vector

COPIED = frozenset({"bulk-convert", "coordinator-http", "http-chunker", "export-vectors"})
SPANS = "spans"
VECTORS = frozenset(VECTOR_TABLES + LEGACY_VECTOR_TABLES)
# The column that holds a vector, by target table.
VECTOR_COLUMNS = {"cluster_centroids": "centroid", "trace_input_embeddings": "embedding", "all_tags": "embedding", "all_tags_properties": "embedding"}
# The column a customer's vectors are told apart by.
TENANT_COLUMNS = {name: "project_id" for name in ("cluster_centroids", "trace_input_embeddings", "error_embeddings", "f6_grouping_features", "f6_grouping_buckets")}

Shape = Callable[[Mapping[str, Any]], dict[str, Any]]


@dataclass(frozen=True)
class TableSpec:
    source: str
    target: str
    renames: Mapping[str, str] = field(default_factory=dict)
    shape: Shape | None = None
    # Newest wins by this target column; without one the content decides.
    version: str = ""
    # Several source rows may share a key: (column, min or max) of the group.
    merged: Mapping[str, str] = field(default_factory=dict)


def _text(meta: Mapping[str, Any], *names: str) -> str:
    return next((str(meta[name]) for name in names if meta.get(name) not in (None, "")), "")


def _vector_row(table: str) -> Shape:
    """A row of the legacy vector layout (id, eval_id, vector, Nested metadata,
    deleted). Must build the same keys as ``TrajectDBVectorDB._row_from_metadata``
    (futureagi/agentic_eval/core/database/tdb_vector.py) and the clustering
    tables' writers: a row whose key is empty would replace all others."""

    def shape(row: Mapping[str, Any]) -> dict[str, Any]:
        if "metadata.key" in row:
            row = {**row, "metadata": {"key": row["metadata.key"], "value": row["metadata.value"]}}
        elif not isinstance(row.get("metadata"), (Mapping, list)):
            return dict(row)  # A table with columns of its own.
        flat = normalize_vector(dict(row))
        meta = json.loads(flat["metadata_json"])
        ident, scope, vector = str(row["id"]), str(row.get("eval_id") or ""), flat["vector"]
        out: dict[str, Any] = {"organization_id": _text(meta, "organization_id"), "metadata_json": flat["metadata_json"]}
        item = _text(meta, "item_id")
        if table not in ("all_tags", "all_tags_properties"):
            out |= {"id": ident}
        if table == "feedbacks":
            feedback, field_name = _text(meta, "feedback_id"), _text(meta, "feedback_input", "input_column")
            out |= {
                "eval_id": scope, "workspace_id": _text(meta, "workspace_id"), "feedback_id": feedback,
                "feedback_revision": _text(meta, "feedback_revision"), "feedback_input": field_name, "item_id": item,
                "item_key": f"{feedback}:{field_name}" if feedback else item,
            }
        elif table == "ground_truths":
            out |= {"eval_id": scope, "workspace_id": _text(meta, "workspace_id"), "column_name": _text(meta, "column_name"), "item_id": item}
        elif table == "syn":
            out |= {
                "eval_id": scope, "file_id": _text(meta, "file_id"), "chunk_id": _text(meta, "chunk_id") or ident, "item_id": item,
                "source_dataset_id": _text(meta, "source_dataset_id"), "chunk_text": _text(meta, "chunk_text", "index_column"),
            }
        elif table == "dataset_embeddings":
            out |= {
                "dataset_id": _text(meta, "dataset_id") or scope, "cell_id": _text(meta, "cell_id", "item_id"),
                "media_url": _text(meta, "media_url"), "processed_timestamp": _text(meta, "processed_timestamp"),
            }
        elif table == "error_embeddings":
            # The writer gives the project as the scope of the vector.
            out |= {
                "project_id": scope, "error_detail_pk": _text(meta, "error_detail_pk"), "error_id": _text(meta, "error_id"),
                "trace_id": _text(meta, "trace_id"), "category": _text(meta, "category") or "Uncategorized",
                "family": _text(meta, "family") or "Uncategorized", "clustered": int(_text(meta, "clustered").lower() in ("1", "true")),
            }
            if meta.get("embedded_at"):
                out["embedded_at"] = str(meta["embedded_at"]).replace("T", " ")
        elif table in ("all_tags", "all_tags_properties"):
            out |= {"metric_id": _text(meta, "metric_id"), "property": _text(meta, "property")}
            if table == "all_tags":
                out["tag"] = _text(meta, "tag")
                out.pop("metadata_json")  # That table has no column for it.
                if rest := set(meta) - {"organization_id", "metric_id", "property", "tag"}:
                    raise ValueError(f"all_tags has no column for {sorted(rest)}")
        if table in ("feedbacks", "ground_truths", "dataset_embeddings"):
            out |= {"input_type": _text(meta, "input_type") or "text", "vector_dim": len(vector)}
        out[VECTOR_COLUMNS.get(table, "vector")] = vector
        out["is_deleted"] = int(bool(row.get("deleted")))
        return out

    return shape


_FALCON = ("id", "organization_id", "project_id", "trace_id", "started_at", "completed_at", "status", "tool_calls", "result_json", "error")


def _falcon_row(row: Mapping[str, Any]) -> dict[str, Any]:
    out = {name: row[name] for name in _FALCON if name in row}
    if rest := {name: value for name, value in row.items() if name not in _FALCON}:
        out["result_json"] = json.dumps(rest, ensure_ascii=False, sort_keys=True)
    return out


_SEEN = {"first_seen": "min", "last_seen": "max"}
_OWN: dict[str, TableSpec] = {
    "traces": TableSpec("traces", "curated_traces", {"id": "trace_id"}, shape=curated_trace_row, version="version"),
    "end_users": TableSpec("end_users", "curated_end_users", {"organization_id": "org_id"}, version="version"),
    "trace_sessions": TableSpec("trace_sessions", "curated_trace_sessions", {"organization_id": "org_id"}, version="version"),
    "falcon_analysis_log": TableSpec("falcon_analysis_log", "falcon_analysis_log", shape=_falcon_row),
}


def spec_for(source: str) -> TableSpec | None:
    """The spec of a legacy table, ``None`` for one that is not copied."""
    if source in _OWN:
        return _OWN[source]
    rule = ROUTING_MAP.get(source)
    if rule is None or rule.mechanism not in COPIED:
        return None
    if source in VECTORS and source not in ("cluster_centroids", "trace_input_embeddings", "f6_grouping_features", "f6_grouping_buckets"):
        return TableSpec(source, rule.target, shape=_vector_row(source))
    if rule.target.startswith("fi_observed_attribute_"):
        return TableSpec(source, rule.target, merged=_SEEN)
    return TableSpec(source, rule.target)
