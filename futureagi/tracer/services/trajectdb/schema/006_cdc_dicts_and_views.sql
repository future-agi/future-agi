-- Tables that `trajectdb pg-mirror --target-prefix pg_` writes to, and what reads them.
--
-- They must be real tables: the mirror cannot write to a view and starts over for ever.
-- Column names and types are those of PostgreSQL as the mirror stores them: text for uuid,
-- json and timestamptz. The mirror adds the other columns when the first row that has them
-- arrives. A read of a column that does not exist yet gives NULL and no error, so every
-- column that something here or in the backend reads is declared. `cdc_bootstrap.py` takes
-- its CREATE statements from this file.

CREATE TABLE IF NOT EXISTS pg_tracer_eval_logger (
    id String, _peerdb_version Int64 DEFAULT 0, _peerdb_is_deleted Int64 DEFAULT 0,
    _peerdb_synced_at String DEFAULT '', created_at Nullable(String), updated_at Nullable(String),
    deleted Nullable(Bool), deleted_at Nullable(String), trace_id Nullable(String),
    observation_span_id Nullable(String), trace_session_id Nullable(String),
    target_type Nullable(String), custom_eval_config_id Nullable(String), eval_task_id Nullable(String),
    output_bool Nullable(Bool), output_float Nullable(Float64), output_str Nullable(String),
    output_str_list Nullable(String), eval_explanation Nullable(String), error Nullable(Bool),
    error_message Nullable(String), status Nullable(String), config_hash Nullable(String),
    skipped_reason Nullable(String), output_metadata Nullable(String),
    results_explanation Nullable(String), results_tags Nullable(String), eval_tags Nullable(String),
    eval_type_id Nullable(String), eval_id Nullable(String)
) ENGINE = ReplacingMergeTree(_peerdb_version, _peerdb_is_deleted) ORDER BY (id)
SETTINGS allow_experimental_replacing_merge_with_cleanup = 1;
-- A column that is not declared reads as NULL, without an error. A store that
-- has the table from before gets the later ones here.
ALTER TABLE pg_tracer_eval_logger ADD COLUMN IF NOT EXISTS skipped_reason Nullable(String);
ALTER TABLE pg_tracer_eval_logger ADD COLUMN IF NOT EXISTS output_metadata Nullable(String);
ALTER TABLE pg_tracer_eval_logger ADD COLUMN IF NOT EXISTS results_explanation Nullable(String);
ALTER TABLE pg_tracer_eval_logger ADD COLUMN IF NOT EXISTS results_tags Nullable(String);
ALTER TABLE pg_tracer_eval_logger ADD COLUMN IF NOT EXISTS eval_tags Nullable(String);
ALTER TABLE pg_tracer_eval_logger ADD COLUMN IF NOT EXISTS eval_type_id Nullable(String);
ALTER TABLE pg_tracer_eval_logger ADD COLUMN IF NOT EXISTS eval_id Nullable(String);

CREATE TABLE IF NOT EXISTS pg_trace_annotation (
    id String, _peerdb_version Int64 DEFAULT 0, _peerdb_is_deleted Int64 DEFAULT 0,
    _peerdb_synced_at String DEFAULT '', created_at Nullable(String), updated_at Nullable(String),
    deleted Nullable(Bool), deleted_at Nullable(String), trace_id Nullable(String),
    observation_span_id Nullable(String), annotation_label_id Nullable(String),
    annotation_value Nullable(String), annotation_value_bool Nullable(Bool),
    annotation_value_float Nullable(Float64), user_id Nullable(String)
) ENGINE = ReplacingMergeTree(_peerdb_version, _peerdb_is_deleted) ORDER BY (id)
SETTINGS allow_experimental_replacing_merge_with_cleanup = 1;

CREATE TABLE IF NOT EXISTS pg_model_hub_score (
    id String, _peerdb_version Int64 DEFAULT 0, _peerdb_is_deleted Int64 DEFAULT 0,
    _peerdb_synced_at String DEFAULT '', created_at Nullable(String), updated_at Nullable(String),
    deleted Nullable(Bool), deleted_at Nullable(String), source_type Nullable(String),
    trace_id Nullable(String), observation_span_id Nullable(String), trace_session_id Nullable(String),
    label_id Nullable(String), value Nullable(String), annotator_id Nullable(String),
    score_source Nullable(String), notes Nullable(String), organization_id Nullable(String),
    workspace_id Nullable(String), tracer_project_id Nullable(String)
) ENGINE = ReplacingMergeTree(_peerdb_version, _peerdb_is_deleted) ORDER BY (id)
SETTINGS allow_experimental_replacing_merge_with_cleanup = 1;

CREATE TABLE IF NOT EXISTS pg_model_hub_dataset (
    id String, _peerdb_version Int64 DEFAULT 0, _peerdb_is_deleted Int64 DEFAULT 0,
    _peerdb_synced_at String DEFAULT '', created_at Nullable(String), updated_at Nullable(String),
    deleted Nullable(Bool), deleted_at Nullable(String), name Nullable(String), source Nullable(String),
    organization_id Nullable(String), workspace_id Nullable(String)
) ENGINE = ReplacingMergeTree(_peerdb_version, _peerdb_is_deleted) ORDER BY (id)
SETTINGS allow_experimental_replacing_merge_with_cleanup = 1;

CREATE TABLE IF NOT EXISTS pg_model_hub_column (
    id String, _peerdb_version Int64 DEFAULT 0, _peerdb_is_deleted Int64 DEFAULT 0,
    _peerdb_synced_at String DEFAULT '', created_at Nullable(String), updated_at Nullable(String),
    deleted Nullable(Bool), deleted_at Nullable(String), name Nullable(String),
    data_type Nullable(String), dataset_id Nullable(String), source Nullable(String),
    source_id Nullable(String)
) ENGINE = ReplacingMergeTree(_peerdb_version, _peerdb_is_deleted) ORDER BY (id)
SETTINGS allow_experimental_replacing_merge_with_cleanup = 1;

CREATE TABLE IF NOT EXISTS pg_model_hub_row (
    id String, _peerdb_version Int64 DEFAULT 0, _peerdb_is_deleted Int64 DEFAULT 0,
    _peerdb_synced_at String DEFAULT '', created_at Nullable(String), updated_at Nullable(String),
    deleted Nullable(Bool), deleted_at Nullable(String), dataset_id Nullable(String)
) ENGINE = ReplacingMergeTree(_peerdb_version, _peerdb_is_deleted) ORDER BY (id)
SETTINGS allow_experimental_replacing_merge_with_cleanup = 1;

CREATE TABLE IF NOT EXISTS pg_model_hub_cell (
    id String, _peerdb_version Int64 DEFAULT 0, _peerdb_is_deleted Int64 DEFAULT 0,
    _peerdb_synced_at String DEFAULT '', created_at Nullable(String), updated_at Nullable(String),
    deleted Nullable(Bool), deleted_at Nullable(String), dataset_id Nullable(String),
    column_id Nullable(String), row_id Nullable(String), value Nullable(String), status Nullable(String)
) ENGINE = ReplacingMergeTree(_peerdb_version, _peerdb_is_deleted) ORDER BY (id)
SETTINGS allow_experimental_replacing_merge_with_cleanup = 1;
-- Which cells a dataset has. The cells are ordered by id, so one dataset would be read
-- from the whole table, and past some 100,000 cells that needs more memory than a query may
-- use. Their own order cannot start with the dataset: a DELETE that the mirror gets names
-- only the id, and a cell that moves would be there twice. So this is a hint and not the
-- truth: it keeps the ids of deleted and moved cells. Read the cells by these ids and
-- compare their `dataset_id` again. It is filled as the mirror writes; the cells of a store
-- from before come in when the mirror copies the table again (--rebootstrap).
CREATE TABLE IF NOT EXISTS dataset_cell_ids (
    dataset_id String, id String, _peerdb_version Int64 DEFAULT 0
) ENGINE = ReplacingMergeTree(_peerdb_version) ORDER BY (dataset_id, id)
SETTINGS allow_experimental_replacing_merge_with_cleanup = 1;
CREATE MATERIALIZED VIEW IF NOT EXISTS dataset_cell_ids_feed TO dataset_cell_ids AS
SELECT ifNull(dataset_id, '') AS dataset_id, id, _peerdb_version FROM pg_model_hub_cell;

CREATE TABLE IF NOT EXISTS pg_model_hub_promptversion (
    id String, _peerdb_version Int64 DEFAULT 0, _peerdb_is_deleted Int64 DEFAULT 0,
    _peerdb_synced_at String DEFAULT '', created_at Nullable(String), updated_at Nullable(String),
    deleted Nullable(Bool), deleted_at Nullable(String), original_template_id Nullable(String),
    template_version Nullable(String), commit_message Nullable(String)
) ENGINE = ReplacingMergeTree(_peerdb_version, _peerdb_is_deleted) ORDER BY (id)
SETTINGS allow_experimental_replacing_merge_with_cleanup = 1;

CREATE TABLE IF NOT EXISTS pg_model_hub_prompttemplate (
    id String, _peerdb_version Int64 DEFAULT 0, _peerdb_is_deleted Int64 DEFAULT 0,
    _peerdb_synced_at String DEFAULT '', created_at Nullable(String), updated_at Nullable(String),
    deleted Nullable(Bool), deleted_at Nullable(String), name Nullable(String),
    organization_id Nullable(String), workspace_id Nullable(String)
) ENGINE = ReplacingMergeTree(_peerdb_version, _peerdb_is_deleted) ORDER BY (id)
SETTINGS allow_experimental_replacing_merge_with_cleanup = 1;

CREATE TABLE IF NOT EXISTS pg_model_hub_promptlabel (
    id String, _peerdb_version Int64 DEFAULT 0, _peerdb_is_deleted Int64 DEFAULT 0,
    _peerdb_synced_at String DEFAULT '', created_at Nullable(String), updated_at Nullable(String),
    deleted Nullable(Bool), deleted_at Nullable(String), name Nullable(String), type Nullable(String),
    organization_id Nullable(String), workspace_id Nullable(String)
) ENGINE = ReplacingMergeTree(_peerdb_version, _peerdb_is_deleted) ORDER BY (id)
SETTINGS allow_experimental_replacing_merge_with_cleanup = 1;

CREATE TABLE IF NOT EXISTS pg_simulate_test_execution (
    id String, _peerdb_version Int64 DEFAULT 0, _peerdb_is_deleted Int64 DEFAULT 0,
    _peerdb_synced_at String DEFAULT '', created_at Nullable(String), updated_at Nullable(String),
    deleted Nullable(Bool), deleted_at Nullable(String), run_test_id Nullable(String),
    status Nullable(String), agent_definition_id Nullable(String), agent_version_id Nullable(String),
    started_at Nullable(String), completed_at Nullable(String)
) ENGINE = ReplacingMergeTree(_peerdb_version, _peerdb_is_deleted) ORDER BY (id)
SETTINGS allow_experimental_replacing_merge_with_cleanup = 1;

CREATE TABLE IF NOT EXISTS pg_simulate_call_execution (
    id String, _peerdb_version Int64 DEFAULT 0, _peerdb_is_deleted Int64 DEFAULT 0,
    _peerdb_synced_at String DEFAULT '', created_at Nullable(String), updated_at Nullable(String),
    deleted Nullable(Bool), deleted_at Nullable(String), test_execution_id Nullable(String),
    scenario_id Nullable(String), agent_version_id Nullable(String),
    simulation_call_type Nullable(String), status Nullable(String), started_at Nullable(String),
    completed_at Nullable(String), ended_reason Nullable(String), duration_seconds Nullable(Int64),
    response_time_ms Nullable(Int64), cost_cents Nullable(Int64), overall_score Nullable(Float64)
) ENGINE = ReplacingMergeTree(_peerdb_version, _peerdb_is_deleted) ORDER BY (id)
SETTINGS allow_experimental_replacing_merge_with_cleanup = 1;

CREATE TABLE IF NOT EXISTS pg_simulate_scenarios (
    id String, _peerdb_version Int64 DEFAULT 0, _peerdb_is_deleted Int64 DEFAULT 0,
    _peerdb_synced_at String DEFAULT '', created_at Nullable(String), updated_at Nullable(String),
    deleted Nullable(Bool), deleted_at Nullable(String), name Nullable(String),
    scenario_type Nullable(String), agent_definition_id Nullable(String),
    organization_id Nullable(String), workspace_id Nullable(String)
) ENGINE = ReplacingMergeTree(_peerdb_version, _peerdb_is_deleted) ORDER BY (id)
SETTINGS allow_experimental_replacing_merge_with_cleanup = 1;

CREATE TABLE IF NOT EXISTS pg_simulate_agent_definition (
    id String, _peerdb_version Int64 DEFAULT 0, _peerdb_is_deleted Int64 DEFAULT 0,
    _peerdb_synced_at String DEFAULT '', created_at Nullable(String), updated_at Nullable(String),
    deleted Nullable(Bool), deleted_at Nullable(String), agent_name Nullable(String),
    agent_type Nullable(String), provider Nullable(String), organization_id Nullable(String),
    workspace_id Nullable(String)
) ENGINE = ReplacingMergeTree(_peerdb_version, _peerdb_is_deleted) ORDER BY (id)
SETTINGS allow_experimental_replacing_merge_with_cleanup = 1;

CREATE TABLE IF NOT EXISTS pg_simulate_agent_version (
    id String, _peerdb_version Int64 DEFAULT 0, _peerdb_is_deleted Int64 DEFAULT 0,
    _peerdb_synced_at String DEFAULT '', created_at Nullable(String), updated_at Nullable(String),
    deleted Nullable(Bool), deleted_at Nullable(String), version_number Nullable(Int64),
    version_name Nullable(String), status Nullable(String), agent_definition_id Nullable(String),
    organization_id Nullable(String), workspace_id Nullable(String)
) ENGINE = ReplacingMergeTree(_peerdb_version, _peerdb_is_deleted) ORDER BY (id)
SETTINGS allow_experimental_replacing_merge_with_cleanup = 1;

CREATE TABLE IF NOT EXISTS pg_simulate_run_test (
    id String, _peerdb_version Int64 DEFAULT 0, _peerdb_is_deleted Int64 DEFAULT 0,
    _peerdb_synced_at String DEFAULT '', created_at Nullable(String), updated_at Nullable(String),
    deleted Nullable(Bool), deleted_at Nullable(String), name Nullable(String),
    agent_definition_id Nullable(String), agent_version_id Nullable(String),
    organization_id Nullable(String), workspace_id Nullable(String)
) ENGINE = ReplacingMergeTree(_peerdb_version, _peerdb_is_deleted) ORDER BY (id)
SETTINGS allow_experimental_replacing_merge_with_cleanup = 1;

-- The only mirrored table whose id is a number. As text it never equals the key
-- PostgreSQL has, and the mirror's deep parity check reports every row as drift.
CREATE TABLE IF NOT EXISTS pg_usage_apicalllog (
    id Int64, _peerdb_version Int64 DEFAULT 0, _peerdb_is_deleted Int64 DEFAULT 0,
    _peerdb_synced_at String DEFAULT '', created_at Nullable(String), updated_at Nullable(String),
    deleted Nullable(Bool), deleted_at Nullable(String), log_id Nullable(String),
    organization_id Nullable(String), workspace_id Nullable(String), api_call_type_id Nullable(Int64),
    status Nullable(String), source Nullable(String), source_id Nullable(String),
    config String DEFAULT '{}'
) ENGINE = ReplacingMergeTree(_peerdb_version, _peerdb_is_deleted) ORDER BY (id)
SETTINGS allow_experimental_replacing_merge_with_cleanup = 1;
ALTER TABLE pg_usage_apicalllog ADD COLUMN IF NOT EXISTS config String DEFAULT '{}';
ALTER TABLE pg_usage_apicalllog MODIFY COLUMN id Int64;
ALTER TABLE pg_usage_apicalllog MODIFY COLUMN api_call_type_id Nullable(Int64);

-- A row the application soft-deleted is an ordinary row with `deleted` set, and a
-- hard-deleted row has `_peerdb_is_deleted = 1` (hidden from mirrored table reads).
-- Deleting a dataset, column, or row in PostgreSQL does not always leave a visible
-- parent tombstone row after upgrade, so `dataset_cells` fails closed by requiring
-- live dataset, column, and row parents in the mirrored tables. REPLACE, because an
-- upgraded store may have an earlier definition of the view.
CREATE OR REPLACE VIEW dataset_cells AS
SELECT
    c.id AS id,
    c.dataset_id AS dataset_id,
    c.column_id AS column_id,
    c.row_id AS row_id,
    c.value AS value,
    c.status AS status,
    c.created_at AS created_at,
    c.updated_at AS updated_at
FROM pg_model_hub_cell AS c
INNER JOIN (
    SELECT id FROM pg_model_hub_dataset
    WHERE NOT ifNull(deleted, false) AND _peerdb_is_deleted = 0
) AS d ON d.id = c.dataset_id
INNER JOIN (
    SELECT id FROM pg_model_hub_column
    WHERE NOT ifNull(deleted, false) AND _peerdb_is_deleted = 0
) AS k ON k.id = c.column_id
INNER JOIN (
    SELECT id FROM pg_model_hub_row
    WHERE NOT ifNull(deleted, false) AND _peerdb_is_deleted = 0
) AS r ON r.id = c.row_id
WHERE NOT ifNull(c.deleted, false) AND c._peerdb_is_deleted = 0;

CREATE VIEW IF NOT EXISTS simulate_calls AS
SELECT
    id, test_execution_id, scenario_id, agent_version_id, simulation_call_type, status, started_at,
    completed_at, ended_reason, duration_seconds, response_time_ms, cost_cents, overall_score,
    created_at, updated_at
FROM pg_simulate_call_execution
WHERE NOT ifNull(deleted, false);

-- Only a table can feed a dictionary. One over a view or a QUERY is created without an
-- error and stays empty. So the attributes have the column names of the table, and a
-- soft-deleted row is in the dictionary: read `deleted` where that matters. NULL reads as ''.
CREATE DICTIONARY IF NOT EXISTS pg_dataset_dict (
    id String DEFAULT '', name String DEFAULT '', organization_id String DEFAULT '',
    workspace_id String DEFAULT '', deleted Nullable(Bool)
) PRIMARY KEY id SOURCE(CLICKHOUSE(TABLE 'pg_model_hub_dataset'))
LIFETIME(MIN 30 MAX 60) LAYOUT(COMPLEX_KEY_HASHED());

CREATE DICTIONARY IF NOT EXISTS pg_column_dict (
    id String DEFAULT '', name String DEFAULT '', data_type String DEFAULT '',
    dataset_id String DEFAULT '', source String DEFAULT '', source_id String DEFAULT '',
    deleted Nullable(Bool)
) PRIMARY KEY id SOURCE(CLICKHOUSE(TABLE 'pg_model_hub_column'))
LIFETIME(MIN 30 MAX 60) LAYOUT(COMPLEX_KEY_HASHED());

CREATE DICTIONARY IF NOT EXISTS pg_prompt_version_dict (
    id String DEFAULT '', original_template_id String DEFAULT '', template_version String DEFAULT '',
    commit_message String DEFAULT '', deleted Nullable(Bool)
) PRIMARY KEY id SOURCE(CLICKHOUSE(TABLE 'pg_model_hub_promptversion'))
LIFETIME(MIN 30 MAX 60) LAYOUT(COMPLEX_KEY_HASHED());

CREATE DICTIONARY IF NOT EXISTS pg_prompt_template_dict (
    id String DEFAULT '', name String DEFAULT '', organization_id String DEFAULT '',
    workspace_id String DEFAULT '', deleted Nullable(Bool)
) PRIMARY KEY id SOURCE(CLICKHOUSE(TABLE 'pg_model_hub_prompttemplate'))
LIFETIME(MIN 30 MAX 60) LAYOUT(COMPLEX_KEY_HASHED());

CREATE DICTIONARY IF NOT EXISTS pg_prompt_label_dict (
    id String DEFAULT '', name String DEFAULT '', type String DEFAULT '',
    organization_id String DEFAULT '', deleted Nullable(Bool)
) PRIMARY KEY id SOURCE(CLICKHOUSE(TABLE 'pg_model_hub_promptlabel'))
LIFETIME(MIN 30 MAX 60) LAYOUT(COMPLEX_KEY_HASHED());

CREATE DICTIONARY IF NOT EXISTS pg_simulate_scenario_dict (
    id String DEFAULT '', name String DEFAULT '', scenario_type String DEFAULT '',
    agent_definition_id String DEFAULT '', organization_id String DEFAULT '',
    workspace_id String DEFAULT '', deleted Nullable(Bool)
) PRIMARY KEY id SOURCE(CLICKHOUSE(TABLE 'pg_simulate_scenarios'))
LIFETIME(MIN 30 MAX 60) LAYOUT(COMPLEX_KEY_HASHED());

CREATE DICTIONARY IF NOT EXISTS pg_simulate_agent_dict (
    id String DEFAULT '', agent_name String DEFAULT '', agent_type String DEFAULT '',
    provider String DEFAULT '', organization_id String DEFAULT '', workspace_id String DEFAULT '',
    deleted Nullable(Bool)
) PRIMARY KEY id SOURCE(CLICKHOUSE(TABLE 'pg_simulate_agent_definition'))
LIFETIME(MIN 30 MAX 60) LAYOUT(COMPLEX_KEY_HASHED());

CREATE DICTIONARY IF NOT EXISTS pg_simulate_version_dict (
    id String DEFAULT '', version_name String DEFAULT '', status String DEFAULT '',
    agent_definition_id String DEFAULT '', organization_id String DEFAULT '', deleted Nullable(Bool)
) PRIMARY KEY id SOURCE(CLICKHOUSE(TABLE 'pg_simulate_agent_version'))
LIFETIME(MIN 30 MAX 60) LAYOUT(COMPLEX_KEY_HASHED());

CREATE DICTIONARY IF NOT EXISTS pg_simulate_run_test_dict (
    id String DEFAULT '', name String DEFAULT '', agent_definition_id String DEFAULT '',
    agent_version_id String DEFAULT '', organization_id String DEFAULT '',
    workspace_id String DEFAULT '', deleted Nullable(Bool)
) PRIMARY KEY id SOURCE(CLICKHOUSE(TABLE 'pg_simulate_run_test'))
LIFETIME(MIN 30 MAX 60) LAYOUT(COMPLEX_KEY_HASHED());

CREATE DICTIONARY IF NOT EXISTS pg_simulate_test_execution_dict (
    id String DEFAULT '', run_test_id String DEFAULT '', status String DEFAULT '',
    agent_definition_id String DEFAULT '', agent_version_id String DEFAULT '', deleted Nullable(Bool)
) PRIMARY KEY id SOURCE(CLICKHOUSE(TABLE 'pg_simulate_test_execution'))
LIFETIME(MIN 30 MAX 60) LAYOUT(COMPLEX_KEY_HASHED());
