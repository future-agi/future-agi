-- Derived metrics use scalar/JSON payloads. Scalar payloads replace server-specific aggregate states.
CREATE TABLE IF NOT EXISTS derived_metric_inputs (
    org_id String, workspace_id String, project_id String, snapshot_id String, unit_id String,
    day Date, unit_start DateTime64(6, 'UTC'), bucket_start DateTime64(6, 'UTC'),
    input_values String DEFAULT '{}', sampling_design String DEFAULT '', status String DEFAULT 'ok',
    value_bool Nullable(UInt8), value_number Nullable(Float64), value_text Nullable(String)
) ENGINE = MergeTree() ORDER BY (org_id, workspace_id, project_id, snapshot_id, unit_id);

CREATE TABLE IF NOT EXISTS derived_metric_results (
    org_id String, workspace_id String, project_id String, metric_id String, run_id String,
    result_id String, rollup String DEFAULT '', group_key String DEFAULT '',
    window_start DateTime64(6, 'UTC'), window_end DateTime64(6, 'UTC'), as_of DateTime64(6, 'UTC'),
    status String DEFAULT '', value Nullable(Float64), result_json String DEFAULT '{}',
    std_error Nullable(Float64), ci_low Nullable(Float64), ci_high Nullable(Float64), effective_n Nullable(Float64),
    ci_df Nullable(UInt64), ci_method String DEFAULT '', ci_status String DEFAULT '', ci_reason String DEFAULT '', ci_interval String DEFAULT ''
) ENGINE = MergeTree() ORDER BY (org_id, workspace_id, project_id, metric_id, run_id, result_id, rollup, group_key);

CREATE TABLE IF NOT EXISTS derived_metric_commits (
    org_id String, workspace_id String, project_id String, metric_id String, run_id String,
    result_id String DEFAULT '',
    committed_at DateTime64(6, 'UTC') DEFAULT now64(6, 'UTC'), version UInt64 DEFAULT 0
) ENGINE = ReplacingMergeTree(version) ORDER BY (org_id, workspace_id, project_id, metric_id, run_id)
SETTINGS allow_experimental_replacing_merge_with_cleanup = 1;
-- A run can write several results (an attempt that failed or was repeated). The
-- newest commit names the one that counts, so only that one is shown. Without
-- `result_id` in the join a committed run would show all of its attempts.
CREATE OR REPLACE VIEW derived_metrics AS
SELECT r.*
FROM derived_metric_results AS r
INNER JOIN (
    SELECT org_id, workspace_id, project_id, metric_id, run_id, result_id
    FROM derived_metric_commits FINAL
) AS c
    ON r.org_id = c.org_id AND r.workspace_id = c.workspace_id
    AND r.project_id = c.project_id AND r.metric_id = c.metric_id
    AND r.run_id = c.run_id AND r.result_id = c.result_id;

CREATE TABLE IF NOT EXISTS metric_field_values (
    org_id String, project_id String, field_id String, field_version UInt32, level String DEFAULT '',
    unit_id String, generation UInt64 DEFAULT 0, attempt_id String DEFAULT '', last_arrival_ns UInt64 DEFAULT 0,
    inputs String DEFAULT '{}', inputs_bool String DEFAULT '{}', inputs_text String DEFAULT '{}', row_deleted UInt8 DEFAULT 0, _version UInt64 DEFAULT 0
) ENGINE = ReplacingMergeTree(_version) ORDER BY (org_id, project_id, field_id, field_version, level, unit_id, generation, attempt_id)
SETTINGS allow_experimental_replacing_merge_with_cleanup = 1;
CREATE TABLE IF NOT EXISTS metric_field_values_checkpoint (
    org_id String, project_id String, field_id String, field_version UInt32, level String DEFAULT '', unit_id String,
    generation UInt64 DEFAULT 0, attempt_id String DEFAULT '', last_arrival_ns UInt64 DEFAULT 0,
    inputs String DEFAULT '{}', inputs_bool String DEFAULT '{}', inputs_text String DEFAULT '{}', row_deleted UInt8 DEFAULT 0, _version UInt64 DEFAULT 0
) ENGINE = ReplacingMergeTree(_version) ORDER BY (org_id, project_id, field_id, field_version, level, unit_id, generation, attempt_id)
SETTINGS allow_experimental_replacing_merge_with_cleanup = 1;

CREATE TABLE IF NOT EXISTS metric_bucket_totals (
    org_id String, workspace_id String, project_id String, metric_id String, metric_version UInt32,
    bucket_start DateTime64(6, 'UTC'), group_key String DEFAULT '', scope_key String DEFAULT '', stratum_key String DEFAULT '',
    unit_count UInt64 DEFAULT 0, valid_count UInt64 DEFAULT 0, missing_count UInt64 DEFAULT 0, invalid_count UInt64 DEFAULT 0,
    aggregate_json String DEFAULT '{}', row_deleted UInt8 DEFAULT 0, version UInt64 DEFAULT 0, generation UInt64 DEFAULT 0, attempt_id String DEFAULT ''
) ENGINE = ReplacingMergeTree(version) ORDER BY (org_id, project_id, metric_id, metric_version, bucket_start, group_key, scope_key, stratum_key, generation, attempt_id)
SETTINGS allow_experimental_replacing_merge_with_cleanup = 1;
CREATE TABLE IF NOT EXISTS metric_bucket_totals_checkpoint (
    org_id String, workspace_id String, project_id String, metric_id String, metric_version UInt32,
    bucket_start DateTime64(6, 'UTC'), group_key String DEFAULT '', scope_key String DEFAULT '', stratum_key String DEFAULT '',
    unit_count UInt64 DEFAULT 0, valid_count UInt64 DEFAULT 0, missing_count UInt64 DEFAULT 0, invalid_count UInt64 DEFAULT 0,
    aggregate_json String DEFAULT '{}', row_deleted UInt8 DEFAULT 0, version UInt64 DEFAULT 0, generation UInt64 DEFAULT 0, attempt_id String DEFAULT ''
) ENGINE = ReplacingMergeTree(version) ORDER BY (org_id, project_id, metric_id, metric_version, bucket_start, group_key, scope_key, stratum_key, generation, attempt_id)
SETTINGS allow_experimental_replacing_merge_with_cleanup = 1;
CREATE TABLE IF NOT EXISTS metric_bucket_retired_parts (
    org_id String, workspace_id String, project_id String, metric_id String, metric_version UInt32,
    bucket_start DateTime64(6, 'UTC'), group_key String DEFAULT '', scope_key String DEFAULT '', stratum_key String DEFAULT '',
    unit_count UInt64 DEFAULT 0, valid_count UInt64 DEFAULT 0, missing_count UInt64 DEFAULT 0, invalid_count UInt64 DEFAULT 0,
    aggregate_json String DEFAULT '{}', row_deleted UInt8 DEFAULT 0, version UInt64 DEFAULT 0, generation UInt64 DEFAULT 0, attempt_id String DEFAULT ''
) ENGINE = ReplacingMergeTree(version) ORDER BY (org_id, project_id, metric_id, metric_version, bucket_start, group_key, scope_key, stratum_key, generation, attempt_id)
SETTINGS allow_experimental_replacing_merge_with_cleanup = 1;

CREATE TABLE IF NOT EXISTS metric_unit_state (
    org_id String, project_id String, level String DEFAULT '', unit_id String, generation UInt64 DEFAULT 0,
    attempt_id String DEFAULT '', last_arrival_ns UInt64 DEFAULT 0, first_seen DateTime64(6, 'UTC'), due_at DateTime64(6, 'UTC'),
    row_deleted UInt8 DEFAULT 0, _version UInt64 DEFAULT 0
) ENGINE = ReplacingMergeTree(_version) ORDER BY (org_id, project_id, level, unit_id, generation, attempt_id)
SETTINGS allow_experimental_replacing_merge_with_cleanup = 1;

CREATE TABLE IF NOT EXISTS metric_source_dependencies (
    org_id String, project_id String, trace_id String, span_id String, generation UInt64 DEFAULT 0,
    attempt_id String DEFAULT '', unit_start DateTime64(6, 'UTC'), row_deleted UInt8 DEFAULT 0, _version UInt64 DEFAULT 0
) ENGINE = ReplacingMergeTree(_version) ORDER BY (org_id, project_id, trace_id, span_id, generation, attempt_id)
SETTINGS allow_experimental_replacing_merge_with_cleanup = 1;

CREATE TABLE IF NOT EXISTS list_current_root_facts (
    org_id String, project_id String, observation_type String DEFAULT '', service_name String DEFAULT '', start_hour DateTime64(6, 'UTC'),
    trace_id String, span_id String, unit_start DateTime64(6, 'UTC'), end_time Nullable(DateTime64(6, 'UTC')),
    parent_span_id String DEFAULT '', canonical_session_id String DEFAULT '', canonical_user_id String DEFAULT '', name String DEFAULT '',
    input String DEFAULT '', cost Float64 DEFAULT 0, total_tokens UInt64 DEFAULT 0, source_version UInt64 DEFAULT 0,
    row_deleted UInt8 DEFAULT 0, generation UInt64 DEFAULT 0, attempt_id String DEFAULT '', _version UInt64 DEFAULT 0
) ENGINE = ReplacingMergeTree(_version) ORDER BY (org_id, project_id, observation_type, service_name, start_hour, trace_id, span_id, generation, attempt_id)
SETTINGS allow_experimental_replacing_merge_with_cleanup = 1;
CREATE TABLE IF NOT EXISTS list_current_members (
    org_id String, project_id String, observation_type String DEFAULT '', service_name String DEFAULT '', start_hour DateTime64(6, 'UTC'),
    trace_id String, span_id String, unit_start DateTime64(6, 'UTC'), end_time Nullable(DateTime64(6, 'UTC')),
    parent_span_id String DEFAULT '', canonical_session_id String DEFAULT '', canonical_user_id String DEFAULT '', name String DEFAULT '',
    input String DEFAULT '', cost Float64 DEFAULT 0, total_tokens UInt64 DEFAULT 0, source_version UInt64 DEFAULT 0,
    row_deleted UInt8 DEFAULT 0, generation UInt64 DEFAULT 0, attempt_id String DEFAULT '', _version UInt64 DEFAULT 0
) ENGINE = ReplacingMergeTree(_version) ORDER BY (org_id, project_id, observation_type, service_name, start_hour, trace_id, span_id, generation, attempt_id)
SETTINGS allow_experimental_replacing_merge_with_cleanup = 1;
CREATE TABLE IF NOT EXISTS list_current_user_activity (
    org_id String, project_id String, observation_type String DEFAULT '', service_name String DEFAULT '', start_hour DateTime64(6, 'UTC'),
    trace_id String, span_id String, unit_start DateTime64(6, 'UTC'), end_time Nullable(DateTime64(6, 'UTC')),
    parent_span_id String DEFAULT '', canonical_session_id String DEFAULT '', canonical_user_id String DEFAULT '', name String DEFAULT '',
    input String DEFAULT '', cost Float64 DEFAULT 0, total_tokens UInt64 DEFAULT 0, source_version UInt64 DEFAULT 0,
    row_deleted UInt8 DEFAULT 0, generation UInt64 DEFAULT 0, attempt_id String DEFAULT '', _version UInt64 DEFAULT 0
) ENGINE = ReplacingMergeTree(_version) ORDER BY (org_id, project_id, canonical_user_id, observation_type, service_name, start_hour, trace_id, span_id, generation, attempt_id)
SETTINGS allow_experimental_replacing_merge_with_cleanup = 1;

CREATE TABLE IF NOT EXISTS derived_metric_snapshot_units (
    org_id String, workspace_id String, project_id String, snapshot_id String, unit_id String,
    unit_start DateTime64(6, 'UTC'), bucket_start DateTime64(6, 'UTC'), status String DEFAULT '',
    value_bool Nullable(UInt8), value_number Nullable(Float64), value_text Nullable(String), sampling_design String DEFAULT ''
) ENGINE = MergeTree() ORDER BY (org_id, workspace_id, project_id, snapshot_id, bucket_start, unit_id);
CREATE TABLE IF NOT EXISTS derived_metric_snapshot_buckets (
    org_id String, workspace_id String, project_id String, snapshot_id String, bucket_start DateTime64(6, 'UTC'),
    group_key String DEFAULT '', scope_key String DEFAULT '', stratum_key String DEFAULT '', unit_count UInt64 DEFAULT 0,
    valid_count UInt64 DEFAULT 0, aggregate_json String DEFAULT '{}'
) ENGINE = MergeTree() ORDER BY (org_id, project_id, snapshot_id, bucket_start, group_key, scope_key, stratum_key);
