"""Authoritative legacy-object routing for a zero dual-write migration.

The map is deliberately data, rather than a collection of heuristics. A caller
must ask for a rule before exporting an object, which prevents accidentally
sending broadcast dimensions through ``bulk-convert``.
"""
from __future__ import annotations
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from typing import Any, Literal
from .commands import BASELINE_VERSION, supports
from .rows import prepare_rows
Mechanism = Literal["bulk-convert", "coordinator-http", "pg-mirror", "export-vectors", "http-chunker", "bootstrap", "archive", "rebuild", "skip"]
BROADCAST_DIMENSION_TABLES = ("end_users", "trace_sessions", "end_user_id_remap", "trace_session_id_remap", "model_hub_cell", "model_hub_row", "model_hub_column", "model_hub_dataset", "simulate_scenarios", "simulate_agent_definition", "simulate_agent_version", "simulate_call_execution")
# Not ``traces``: in TrajectDB that is a read-only rollup of ``spans``.
CORE_BULK_TABLES = ("spans", "scores")
CURATED_TABLES = ("curated_end_users", "curated_trace_sessions")
# The legacy dimension -> the table the application reads.
CURATED_TARGETS = {"end_users": "curated_end_users", "trace_sessions": "curated_trace_sessions"}
# Aggregate states of ``spans``. No reader is left: every screen reads spans.
ROLLUP_TABLES = ("spans_per_session", "spans_hourly_rollup", "trace_count_rollup", "span_user_rollup", "dashboard_attr_rollup", "span_metrics_hourly", "eval_metrics_hourly", "eval_per_config", "dataset_cell_metrics_hourly", "dataset_eval_metrics_hourly")
# Copies of PostgreSQL tables that no reader needs in the analytics store.
POSTGRES_COPIES = ("tracer_observation_span", "tracer_trace", "trace_session", "tracer_enduser", "model_hub_feedback", "model_hub_userevalmetric", "prompt_lookup", "prompt_label_lookup")
# The catalog of definitions, built from the application's own data.
CATALOG_TABLES = ("property_definition_catalog", "span_attribute_value_catalog", "property_catalog_activations", "property_catalog_checkpoints", "property_catalog_deliveries", "property_catalog_source_streams")
# Raw rows PeerDB lands before it merges them.
PEERDB_PREFIX = "_peerdb_raw_"
PG_TABLES = ("tracer_eval_logger", "trace_annotation", "model_hub_score", "model_hub_dataset", "model_hub_column", "model_hub_row", "model_hub_cell", "model_hub_promptversion", "model_hub_prompttemplate", "model_hub_promptlabel", "simulate_test_execution", "simulate_call_execution", "simulate_scenarios", "simulate_agent_definition", "simulate_agent_version", "simulate_run_test", "usage_apicalllog")
VECTOR_TABLES = ("feedbacks", "ground_truths", "dataset_embeddings", "syn", "cluster_centroids", "trace_input_embeddings", "error_embeddings", "f6_grouping_features", "f6_grouping_buckets", "all_tags")
LEGACY_VECTOR_TABLES = ("all_tags_properties", "insights_key", "insights_value", "events_embedding")
CUSTOM_HTTP_TABLES = ("saved_tags", "falcon_analysis_log", "property_catalog.observed_attribute_keys", "property_catalog.observed_attribute_values", "observed_attribute_keys", "observed_attribute_values", "fi_observed_attribute_keys", "fi_observed_attribute_values", "derived_metric_inputs", "derived_metric_results", "derived_metric_commits", "metric_field_values", "metric_field_values_checkpoint", "metric_bucket_totals", "metric_bucket_totals_checkpoint", "metric_bucket_retired_parts", "metric_unit_state", "metric_source_dependencies", "derived_metric_snapshot_units", "derived_metric_snapshot_buckets", "list_current_root_facts", "list_current_members", "list_current_user_activity", "agentcc_semantic_cache", "simulation_recording_provenance", "deleted_traces")
# Derived metrics, by whether the application can make them again.
# What a user saved: the inputs of a frozen snapshot, the results of a run and
# which of them counts. A saved snapshot cannot be run again, so these are copied.
SAVED_METRIC_TABLES = ("derived_metric_inputs", "derived_metric_results", "derived_metric_commits")
# What the metrics worker computes from spans, or from the saved inputs. It keeps
# part of it as aggregate states and in other columns, which cannot be copied row
# by row, and a part without the rest would be read as a complete one.
REBUILT_METRIC_TABLES = ("metric_field_values", "metric_field_values_checkpoint", "metric_bucket_totals", "metric_bucket_totals_checkpoint", "metric_bucket_retired_parts", "metric_unit_state", "metric_source_dependencies", "list_current_root_facts", "list_current_members", "list_current_user_activity", "derived_metric_snapshot_units", "derived_metric_snapshot_buckets")
RETIRED_OBJECTS = ("spans_v2_dead_letter", "backfill_checkpoints", "schema_versions", "events", "llm_logs", "spans_v1", "traces_v1", "scores_v1", "spans_hourly", "trace_rollups", "list_current_projects", "list_current_traces", "list_current_spans", "dataset_cdc", "dataset_cdc_dead_letter", "peerdb_stats", "oss_outbox_cdc", "clickhouse_schema_versions", "backfill_checkpoint_v1", "trace_items_v1", "span_items_v1", "legacy_events_archive", "legacy_llm_logs_archive", "metric_buckets_v1", "metric_units_v1", "metric_results_v1", "metric_inputs_v1", "metric_commits_v1", "property_catalog_v1", "derived_metrics", "metric_field_values_v2", "metric_bucket_totals_v2", "trace_dict", "end_users_dict", "trace_sessions_dict", "fi_observed_attributes_v1", "spans_v2", "traces_v2", "scores_v2")
@dataclass(frozen=True)
class RoutingRule:
    source: str
    mechanism: Mechanism
    target: str
    command: str
    reason: str = ""
    destructive: bool = False
def _rule(name: str, mechanism: Mechanism, target: str, command: str, reason: str = "", destructive: bool = False) -> RoutingRule:
    return RoutingRule(name, mechanism, target, command, reason, destructive)
def build_routing_map(version: str = BASELINE_VERSION) -> dict[str, RoutingRule]:
    """The rules for a target ``version``: from 1.14.10 on, ``bulk-convert``
    also writes the broadcast tables to every shard and ``pg-mirror`` keeps types."""
    m: dict[str, RoutingRule] = {}
    broadcast = " --broadcast-tables default" if supports("--broadcast-tables", version) else ""
    mirror = "peerdb-typed --snapshot-synced-at epoch" if supports("--snapshot-synced-at", version) else "peerdb"
    for name in CORE_BULK_TABLES:
        m[name] = _rule(name, "bulk-convert", name, f"trajectdb bulk-convert --cutoff-ts T0 --shards N{broadcast}", "Only core telemetry follows the consistent hash ring")
    m["traces"] = _rule("traces", "coordinator-http", "curated_traces", "futureagi-migrate-to-trajectdb backfill", "TrajectDB's own traces is a read-only rollup of spans; a trace's name, tags and metadata live in curated_traces")
    for name in CURATED_TABLES:
        m[name] = _rule(name, "coordinator-http", name, "futureagi-migrate-to-trajectdb backfill", "Broadcast dimensions must reach every shard")
    for name in BROADCAST_DIMENSION_TABLES:
        m.setdefault(name, _rule(name, "coordinator-http", CURATED_TARGETS.get(name, name), "futureagi-migrate-to-trajectdb backfill", "12 broadcast dimensions are never bulk-converted"))
    for name in PG_TABLES:
        m[name] = _rule(name, "pg-mirror", f"pg_{name}", f"trajectdb pg-mirror --compat-columns {mirror} --target-prefix pg_", "PostgreSQL is authoritative")
    for name in VECTOR_TABLES + LEGACY_VECTOR_TABLES:
        m[name] = _rule(name, "export-vectors", name, "futureagi-migrate-to-trajectdb backfill", "Flatten Nested metadata, preserve vector bytes")
    for name in CUSTOM_HTTP_TABLES:
        if name in m: continue
        target = "fi_" + name.removeprefix("property_catalog.") if "observed_attribute" in name and not name.startswith("fi_") else name
        reason = "HTTP JSONEachRow avoids opaque RowBinary"
        m[name] = _rule(name, "http-chunker", target, "futureagi-migrate-to-trajectdb backfill", reason)
    m["derived_metrics"] = _rule("derived_metrics", "http-chunker", "derived_metrics", "futureagi-migrate-to-trajectdb backfill", "TrajectDB reserves is_deleted semantics")
    m["tracer_eval_logger_v2"] = _rule("tracer_eval_logger_v2", "pg-mirror", "pg_tracer_eval_logger", m["tracer_eval_logger"].command, "A copy of PostgreSQL's tracer_eval_logger, which is mirrored")
    m["trajectory_items"] = _rule("trajectory_items", "rebuild", "spans", "", "Joined into the input and output of their spans")
    for name in ROLLUP_TABLES:
        m[name] = _rule(name, "rebuild", "", "", "Aggregate states of spans, which no reader uses any more")
    for name in POSTGRES_COPIES:
        m[name] = _rule(name, "skip", "", "", "A copy of a PostgreSQL table, which keeps every row; nothing reads the copy")
    for name in CATALOG_TABLES:
        m[name] = m[f"property_catalog.{name}"] = _rule(name, "rebuild", "", "", "A catalog derived from the data; observed attributes are copied")
    for name in RETIRED_OBJECTS: m[name] = _rule(name, "skip", "", "", "Retired or compliance archive only")
    return m
ROUTING_MAP = build_routing_map()
def route_for(source: str) -> RoutingRule:
    try: return ROUTING_MAP[source]
    except KeyError as exc: raise KeyError(f"no migration route for legacy object {source!r}") from exc
def validate_broadcast_dimensions(configured: set[str] | list[str] | tuple[str, ...]) -> tuple[bool, tuple[str, ...]]:
    missing = tuple(name for name in BROADCAST_DIMENSION_TABLES if name not in set(configured))
    return not missing, missing
def route_rows(source: str, rows: Iterable[Mapping[str, Any]]) -> tuple[str, Iterable[dict[str, Any]]]:
    """``(target table, rows)`` to load for the rows of a legacy table: spans
    without a name a sender could redirect them with, traces as curated ones."""
    rule = route_for(source)
    if rule.mechanism == "skip":
        raise ValueError(f"{source} is not migrated: {rule.reason}")
    return rule.target, prepare_rows(source, rows)
def plan_rows(version: str = BASELINE_VERSION) -> list[dict[str, str]]:
    return [{"source": r.source, "mechanism": r.mechanism, "target": r.target, "command": r.command, "reason": r.reason} for r in build_routing_map(version).values()]
