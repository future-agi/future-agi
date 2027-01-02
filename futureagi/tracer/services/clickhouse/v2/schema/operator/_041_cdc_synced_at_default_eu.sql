-- =============================================================================
-- _041 — Give the PeerDB CDC landing tables a _peerdb_synced_at default (EU: all 17 tables)
-- =============================================================================
--
-- PeerDB normalize does not write _peerdb_synced_at; the column default does.
-- Landing tables created from schema.py before it declared DEFAULT now64(6)
-- have no default, so every row lands with 1970-01-01 and readers that window
-- on arrival time (continuous eval candidates, lag checks) never match.
--
-- Operator-run only. It lives in operator/, outside the directory that the
-- full schema glob and ClickHouse init mounts read (fresh databases and CI have
-- no landing tables), and its leading underscore keeps it out of the glob too.
-- Apply it once, by name, on the region it is written for. On a replicated
-- (hosted) cluster:
--   python manage.py ch25_apply_schema --replicated --cluster <cluster> \
--       --zk-table-path-prefix <prefix> --files operator/<this file>
-- The prefix must match the existing schema_versions table, which the command
-- creates when it is missing. On a single-node install, leave out --replicated,
-- --cluster and --zk-table-path-prefix.
--
-- Each statement changes the column default only. The column type stays as
-- it is on the server, no stored row is rewritten, and rows that already
-- landed keep 1970-01-01; only rows that land after it get the arrival time.
-- Tables are qualified with the default database, where PeerDB lands them.
-- =============================================================================
-- EU: every landing table was created from schema.py without the default.

ALTER TABLE default.tracer_eval_logger MODIFY COLUMN _peerdb_synced_at DEFAULT now64(6);
ALTER TABLE default.trace_annotation MODIFY COLUMN _peerdb_synced_at DEFAULT now64(6);
ALTER TABLE default.model_hub_score MODIFY COLUMN _peerdb_synced_at DEFAULT now64(6);
ALTER TABLE default.model_hub_dataset MODIFY COLUMN _peerdb_synced_at DEFAULT now64(6);
ALTER TABLE default.model_hub_column MODIFY COLUMN _peerdb_synced_at DEFAULT now64(6);
ALTER TABLE default.model_hub_row MODIFY COLUMN _peerdb_synced_at DEFAULT now64(6);
ALTER TABLE default.model_hub_cell MODIFY COLUMN _peerdb_synced_at DEFAULT now64(6);
ALTER TABLE default.simulate_test_execution MODIFY COLUMN _peerdb_synced_at DEFAULT now64(6);
ALTER TABLE default.simulate_call_execution MODIFY COLUMN _peerdb_synced_at DEFAULT now64(6);
ALTER TABLE default.usage_apicalllog MODIFY COLUMN _peerdb_synced_at DEFAULT now64(6);
ALTER TABLE default.simulate_scenarios MODIFY COLUMN _peerdb_synced_at DEFAULT now64(6);
ALTER TABLE default.simulate_agent_definition MODIFY COLUMN _peerdb_synced_at DEFAULT now64(6);
ALTER TABLE default.simulate_agent_version MODIFY COLUMN _peerdb_synced_at DEFAULT now64(6);
ALTER TABLE default.simulate_run_test MODIFY COLUMN _peerdb_synced_at DEFAULT now64(6);
ALTER TABLE default.model_hub_promptversion MODIFY COLUMN _peerdb_synced_at DEFAULT now64(6);
ALTER TABLE default.model_hub_prompttemplate MODIFY COLUMN _peerdb_synced_at DEFAULT now64(6);
ALTER TABLE default.model_hub_promptlabel MODIFY COLUMN _peerdb_synced_at DEFAULT now64(6);
