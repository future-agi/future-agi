from futureagi_migrate.routing import *
def test_authoritative_routes():
    assert len(ROUTING_MAP)>=107
    assert route_for('spans').mechanism=='bulk-convert'
    assert route_for('curated_end_users').mechanism=='coordinator-http'
    assert route_for('model_hub_score').command.endswith('--target-prefix pg_')
    assert route_for('feedbacks').mechanism=='export-vectors'
    ok,missing=validate_broadcast_dimensions(BROADCAST_DIMENSION_TABLES); assert ok and not missing
    ok,missing=validate_broadcast_dimensions([]); assert not ok and len(missing)==12


# Every table the last ClickHouse release made (schema files, the bootstrap, the
# vector stores and the materialized views with storage of their own). One
# without a route stops the first preflight of an installation that has it.
LEGACY_TABLES = """
    spans traces trace_sessions end_users end_user_id_remap trace_session_id_remap saved_tags trajectory_items
    tracer_eval_logger tracer_eval_logger_v2 tracer_observation_span tracer_trace trace_session tracer_enduser trace_annotation
    model_hub_score model_hub_dataset model_hub_column model_hub_row model_hub_cell model_hub_feedback model_hub_userevalmetric
    model_hub_promptversion model_hub_prompttemplate model_hub_promptlabel prompt_lookup prompt_label_lookup usage_apicalllog
    simulate_test_execution simulate_call_execution simulate_scenarios simulate_agent_definition simulate_agent_version simulate_run_test
    spans_per_session spans_hourly_rollup trace_count_rollup span_user_rollup dashboard_attr_rollup span_metrics_hourly
    eval_metrics_hourly eval_per_config dataset_cell_metrics_hourly dataset_eval_metrics_hourly
    derived_metric_inputs derived_metric_results derived_metric_commits derived_metric_snapshot_units derived_metric_snapshot_buckets
    metric_field_values metric_field_values_checkpoint metric_bucket_totals metric_bucket_totals_checkpoint metric_bucket_retired_parts
    metric_unit_state metric_source_dependencies list_current_root_facts list_current_members list_current_user_activity
    property_definition_catalog span_attribute_value_catalog property_catalog_activations property_catalog_checkpoints
    property_catalog_deliveries property_catalog_source_streams property_catalog.observed_attribute_keys property_catalog.observed_attribute_values
    observed_attribute_keys observed_attribute_values spans_v2_dead_letter backfill_checkpoints schema_versions events llm_logs falcon_analysis_log
    feedbacks ground_truths dataset_embeddings syn cluster_centroids trace_input_embeddings error_embeddings all_tags all_tags_properties
    f6_grouping_features f6_grouping_buckets
""".split()


def test_every_table_of_the_last_clickhouse_release_has_a_route():
    assert not set(LEGACY_TABLES) - set(ROUTING_MAP)
    assert all(ROUTING_MAP[name].target or ROUTING_MAP[name].reason for name in LEGACY_TABLES)
    assert ROUTING_MAP["observed_attribute_keys"].target == ROUTING_MAP["property_catalog.observed_attribute_keys"].target == "fi_observed_attribute_keys"
