"""Authoritative legacy-object routing for a zero dual-write migration.

The map is deliberately data, rather than a collection of heuristics. A caller
must ask for a rule before exporting an object, which prevents accidentally
sending broadcast dimensions through ``bulk-convert``.
"""
from __future__ import annotations
from dataclasses import dataclass
from typing import Literal
Mechanism = Literal["bulk-convert", "coordinator-http", "pg-mirror", "export-vectors", "http-chunker", "bootstrap", "archive", "skip"]
BROADCAST_DIMENSION_TABLES = ("end_users", "trace_sessions", "end_user_id_remap", "trace_session_id_remap", "model_hub_cell", "model_hub_row", "model_hub_column", "model_hub_dataset", "simulate_scenarios", "simulate_agent_definition", "simulate_agent_version", "simulate_call_execution")
CORE_BULK_TABLES = ("spans", "traces", "tracer_eval_logger_v2", "scores")
CURATED_TABLES = ("curated_end_users", "curated_trace_sessions")
PG_TABLES = ("tracer_eval_logger", "trace_annotation", "model_hub_score", "model_hub_dataset", "model_hub_column", "model_hub_row", "model_hub_cell", "model_hub_promptversion", "model_hub_prompttemplate", "model_hub_promptlabel", "simulate_test_execution", "simulate_call_execution", "simulate_scenarios", "simulate_agent_definition", "simulate_agent_version", "simulate_run_test", "usage_apicalllog")
VECTOR_TABLES = ("feedbacks", "ground_truths", "dataset_embeddings", "syn", "cluster_centroids", "trace_input_embeddings", "error_embeddings", "f6_grouping_features", "f6_grouping_buckets", "all_tags")
LEGACY_VECTOR_TABLES = ("all_tags_properties", "insights_key", "insights_value", "events_embedding")
CUSTOM_HTTP_TABLES = ("saved_tags", "falcon_analysis_log", "property_catalog.observed_attribute_keys", "property_catalog.observed_attribute_values", "fi_observed_attribute_keys", "fi_observed_attribute_values", "derived_metric_inputs", "derived_metric_results", "derived_metric_commits", "metric_field_values", "metric_field_values_checkpoint", "metric_bucket_totals", "metric_bucket_totals_checkpoint", "metric_bucket_retired_parts", "metric_unit_state", "metric_source_dependencies", "derived_metric_snapshot_units", "derived_metric_snapshot_buckets", "list_current_root_facts", "list_current_members", "list_current_user_activity", "spans_per_session", "spans_hourly_rollup", "trace_count_rollup", "span_user_rollup", "dashboard_attr_rollup", "agentcc_semantic_cache", "simulation_recording_provenance", "deleted_traces", "spans_v2_dead_letter", "backfill_checkpoints")
RETIRED_OBJECTS = ("trajectory_items", "schema_versions", "events", "llm_logs", "spans_v1", "traces_v1", "scores_v1", "spans_hourly", "trace_rollups", "list_current_projects", "list_current_traces", "list_current_spans", "dataset_cdc", "dataset_cdc_dead_letter", "peerdb_stats", "oss_outbox_cdc", "clickhouse_schema_versions", "backfill_checkpoint_v1", "trace_items_v1", "span_items_v1", "legacy_events_archive", "legacy_llm_logs_archive", "metric_buckets_v1", "metric_units_v1", "metric_results_v1", "metric_inputs_v1", "metric_commits_v1", "property_catalog_v1", "derived_metrics", "metric_field_values_v2", "metric_bucket_totals_v2", "trace_dict", "end_users_dict", "trace_sessions_dict", "fi_observed_attributes_v1", "spans_v2", "traces_v2", "scores_v2")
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
def build_routing_map() -> dict[str, RoutingRule]:
    m: dict[str, RoutingRule] = {}
    for name in CORE_BULK_TABLES:
        target = "scores" if name == "tracer_eval_logger_v2" else name
        m[name] = _rule(name, "bulk-convert", target, "trajectdb bulk-convert --cutoff-ts T0 --shards 0..N-1", "Only core telemetry follows the consistent hash ring")
    m["scores"] = _rule("scores", "bulk-convert", "scores", "trajectdb bulk-convert --cutoff-ts T0 --shards 0..N-1")
    for name in CURATED_TABLES:
        m[name] = _rule(name, "coordinator-http", name, "clickhouse_to_trajectdb.py --coordinator-http --chunk-bytes 3670016", "Broadcast dimensions must reach every shard")
    for name in BROADCAST_DIMENSION_TABLES:
        m.setdefault(name, _rule(name, "coordinator-http", name, "clickhouse_to_trajectdb.py --coordinator-http", "12 broadcast dimensions are never bulk-converted"))
    for name in PG_TABLES:
        m[name] = _rule(name, "pg-mirror", f"pg_{name}", "trajectdb pg-mirror --compat-columns peerdb --target-prefix pg_", "PostgreSQL is authoritative")
    for name in VECTOR_TABLES + LEGACY_VECTOR_TABLES:
        m[name] = _rule(name, "export-vectors", name, "futureagi-migrate-to-trajectdb export-vectors --chunk-bytes 3670016", "Flatten Nested metadata, preserve vector bytes")
    for name in CUSTOM_HTTP_TABLES:
        if name in m: continue
        target = "derived_metrics" if name.startswith("derived_metric") else name.replace("property_catalog.", "fi_")
        reason = "Re-materialize derived metric buckets from migrated spans" if name.startswith("derived_metric") else "HTTP JSONEachRow avoids opaque RowBinary"
        m[name] = _rule(name, "http-chunker", target, "clickhouse_to_trajectdb.py --chunk-bytes 3670016", reason)
    m["derived_metrics"] = _rule("derived_metrics", "http-chunker", "derived_metrics", "clickhouse_to_trajectdb.py --rename-is-deleted row_deleted", "TrajectDB reserves is_deleted semantics")
    for name in RETIRED_OBJECTS: m[name] = _rule(name, "skip", "", "", "Retired or compliance archive only")
    return m
ROUTING_MAP = build_routing_map()
def route_for(source: str) -> RoutingRule:
    try: return ROUTING_MAP[source]
    except KeyError as exc: raise KeyError(f"no migration route for legacy object {source!r}") from exc
def validate_broadcast_dimensions(configured: set[str] | list[str] | tuple[str, ...]) -> tuple[bool, tuple[str, ...]]:
    missing = tuple(name for name in BROADCAST_DIMENSION_TABLES if name not in set(configured))
    return not missing, missing
def plan_rows() -> list[dict[str, str]]:
    return [{"source": r.source, "mechanism": r.mechanism, "target": r.target, "command": r.command, "reason": r.reason} for r in ROUTING_MAP.values()]
