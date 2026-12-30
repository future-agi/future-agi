-- WS-CH-01 core application tables. Native traces/spans/scores remain built-ins.
CREATE TABLE IF NOT EXISTS spans_v2_dead_letter (
    pg_id String, project_id String, trace_id String, raw_pg_row String,
    error_class String DEFAULT '', error_stage String DEFAULT '',
    attempted_at DateTime64(3, 'UTC') DEFAULT now64(3, 'UTC')
) ENGINE = MergeTree() ORDER BY (attempted_at, pg_id);

CREATE TABLE IF NOT EXISTS backfill_checkpoints (
    project_id String, hour_bucket DateTime64(6, 'UTC'), status String DEFAULT '',
    started_at DateTime64(6, 'UTC') DEFAULT now64(6, 'UTC'),
    finished_at Nullable(DateTime64(6, 'UTC')), _version UInt64 DEFAULT 0
) ENGINE = ReplacingMergeTree(_version) ORDER BY (project_id, hour_bucket)
SETTINGS allow_experimental_replacing_merge_with_cleanup = 1;

-- `version` in the curated tables is epoch nanoseconds. TrajectDB also accepts
-- a date as text there, which then beats every number, so writers send integers.
CREATE TABLE IF NOT EXISTS curated_end_users (
    project_id String, org_id String DEFAULT '', end_user_id String,
    user_id String DEFAULT '', user_id_type String DEFAULT '',
    user_id_hash String DEFAULT '', metadata String DEFAULT '{}',
    first_seen DateTime64(6, 'UTC') DEFAULT now64(6, 'UTC'),
    version UInt64 DEFAULT 0, is_deleted UInt8 DEFAULT 0
) ENGINE = ReplacingMergeTree(version) ORDER BY (project_id, end_user_id)
SETTINGS allow_experimental_replacing_merge_with_cleanup = 1;

CREATE TABLE IF NOT EXISTS curated_trace_sessions (
    project_id String, org_id String DEFAULT '', trace_session_id String,
    external_session_id String DEFAULT '',
    first_seen DateTime64(6, 'UTC') DEFAULT now64(6, 'UTC'),
    version UInt64 DEFAULT 0, is_deleted UInt8 DEFAULT 0
) ENGINE = ReplacingMergeTree(version) ORDER BY (project_id, trace_session_id)
SETTINGS allow_experimental_replacing_merge_with_cleanup = 1;

-- A trace's own fields. The built-in `traces` is a rollup of `spans`: it takes
-- no insert and has none of these.
CREATE TABLE IF NOT EXISTS curated_traces (
    project_id String, trace_id String, project_version_id String DEFAULT '',
    name String DEFAULT '', trace_session_id String DEFAULT '', external_id String DEFAULT '',
    tags String DEFAULT '[]', metadata String DEFAULT '{}',
    input String DEFAULT '', output String DEFAULT '', error String DEFAULT '',
    error_analysis_status String DEFAULT '',
    created_at DateTime64(6, 'UTC') DEFAULT now64(6, 'UTC'),
    updated_at DateTime64(6, 'UTC') DEFAULT now64(6, 'UTC'),
    version UInt64 DEFAULT 0, is_deleted UInt8 DEFAULT 0
) ENGINE = ReplacingMergeTree(version, is_deleted) ORDER BY (project_id, trace_id)
SETTINGS allow_experimental_replacing_merge_with_cleanup = 1;

CREATE TABLE IF NOT EXISTS deleted_traces (
    project_id String, trace_id String, deleted_at DateTime64(6, 'UTC') DEFAULT now64(6, 'UTC'),
    reason String DEFAULT '', source String DEFAULT ''
) ENGINE = MergeTree() ORDER BY (project_id, trace_id, deleted_at);

-- Append-only: one row per stored state of a span that named a simulation call,
-- a provider's call, the origin mark or a run. `spans` keeps the newest state
-- only, so without this a rewrite that drops the name would free the recording.
CREATE TABLE IF NOT EXISTS simulation_recording_provenance (
    project_id String,
    trace_id String,
    span_id String DEFAULT '',
    call_links Array(String) DEFAULT [],
    provider_call_id String DEFAULT '',
    simulation_origin UInt8 DEFAULT 0,
    run_ids Array(String) DEFAULT [],
    run_test_ids Array(String) DEFAULT []
) ENGINE = MergeTree()
ORDER BY (project_id, trace_id, span_id);

CREATE TABLE IF NOT EXISTS tracer_eval_logger_v2 (
    id String, project_id String DEFAULT '', org_id String DEFAULT '', trace_id String DEFAULT '',
    observation_span_id String DEFAULT '', trace_session_id String DEFAULT '',
    custom_eval_config_id String DEFAULT '', target_type String DEFAULT '', status String DEFAULT 'completed',
    output_str_list String DEFAULT '[]', output_metadata String DEFAULT '{}', results_tags String DEFAULT '[]',
    results_explanation String DEFAULT '', eval_tags String DEFAULT '[]', config_hash String DEFAULT '',
    created_at DateTime64(6, 'UTC') DEFAULT now64(6, 'UTC'),
    updated_at DateTime64(6, 'UTC') DEFAULT now64(6, 'UTC'),
    deleted_at Nullable(DateTime64(6, 'UTC')), _version UInt64 DEFAULT 0, is_deleted UInt8 DEFAULT 0
) ENGINE = ReplacingMergeTree(_version) ORDER BY (project_id, custom_eval_config_id, id)
SETTINGS allow_experimental_replacing_merge_with_cleanup = 1;

CREATE TABLE IF NOT EXISTS spans_per_session (
    project_id String, trace_session_id String, hour_first_seen DateTime64(6, 'UTC'),
    span_count UInt64 DEFAULT 0, trace_count UInt64 DEFAULT 0, total_tokens UInt64 DEFAULT 0,
    total_cost Float64 DEFAULT 0, first_seen Nullable(DateTime64(6, 'UTC')),
    last_seen Nullable(DateTime64(6, 'UTC'))
) ENGINE = MergeTree() ORDER BY (project_id, trace_session_id, hour_first_seen);

CREATE TABLE IF NOT EXISTS spans_hourly_rollup (
    project_id String, hour DateTime64(6, 'UTC'), observation_type String DEFAULT '',
    model String DEFAULT '', provider String DEFAULT '', span_count UInt64 DEFAULT 0,
    error_count UInt64 DEFAULT 0, total_tokens UInt64 DEFAULT 0, total_cost Float64 DEFAULT 0
) ENGINE = MergeTree() ORDER BY (project_id, hour, observation_type, model, provider);

CREATE TABLE IF NOT EXISTS trace_count_rollup (
    project_id String, hour DateTime64(6, 'UTC'), trace_count UInt64 DEFAULT 0
) ENGINE = MergeTree() ORDER BY (project_id, hour);

CREATE TABLE IF NOT EXISTS span_user_rollup (
    project_id String, end_user_id String, hour_first_seen DateTime64(6, 'UTC'),
    span_count UInt64 DEFAULT 0, trace_count UInt64 DEFAULT 0, total_tokens UInt64 DEFAULT 0,
    total_cost Float64 DEFAULT 0
) ENGINE = MergeTree() ORDER BY (project_id, end_user_id, hour_first_seen);

CREATE TABLE IF NOT EXISTS dashboard_attr_rollup (
    project_id String, hour DateTime64(6, 'UTC'), attr_key String, attr_value String,
    row_count UInt64 DEFAULT 0, total_cost Float64 DEFAULT 0
) ENGINE = MergeTree() ORDER BY (project_id, hour, attr_key, attr_value);

CREATE TABLE IF NOT EXISTS falcon_analysis_log (
    id String DEFAULT '', organization_id String, project_id String, trace_id String,
    started_at DateTime64(3, 'UTC') DEFAULT now64(3, 'UTC'),
    completed_at Nullable(DateTime64(3, 'UTC')), status String DEFAULT '', tool_calls String DEFAULT '[]',
    result_json String DEFAULT '{}', error String DEFAULT ''
) ENGINE = MergeTree() ORDER BY (organization_id, project_id, trace_id, started_at);

CREATE TABLE IF NOT EXISTS end_user_id_remap (
    old_id String, new_id String, project_id String DEFAULT '', version UInt64 DEFAULT 0
) ENGINE = ReplacingMergeTree(version) ORDER BY old_id
SETTINGS allow_experimental_replacing_merge_with_cleanup = 1;

CREATE TABLE IF NOT EXISTS trace_session_id_remap (
    old_id String, new_id String, project_id String DEFAULT '', version UInt64 DEFAULT 0
) ENGINE = ReplacingMergeTree(version) ORDER BY old_id
SETTINGS allow_experimental_replacing_merge_with_cleanup = 1;

CREATE TABLE IF NOT EXISTS trajectory_items (
    project_id String, scope_id String, item_hash String, item_type String DEFAULT 'raw',
    role String DEFAULT '', content String, persisted_at DateTime64(6, 'UTC') DEFAULT now64(6, 'UTC')
) ENGINE = ReplacingMergeTree(persisted_at) ORDER BY (project_id, scope_id, item_hash)
SETTINGS allow_experimental_replacing_merge_with_cleanup = 1;

CREATE TABLE IF NOT EXISTS saved_tags (
    project_id String, entity_type String, entity_id String, tags String DEFAULT '[]',
    organization_id String DEFAULT '', workspace_id Nullable(String), updated_by Nullable(String),
    version UInt64 DEFAULT 0, is_deleted UInt8 DEFAULT 0
) ENGINE = ReplacingMergeTree(version) ORDER BY (project_id, entity_type, entity_id)
SETTINGS allow_experimental_replacing_merge_with_cleanup = 1;
