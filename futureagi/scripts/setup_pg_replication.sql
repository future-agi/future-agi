-- PostgreSQL Logical Replication Setup for trajectdb-pg-mirror
-- Run this on the application PostgreSQL database when auto-create publication
-- is disabled (otherwise trajectdb-pg-mirror creates futureagi_publication via
-- --auto-create-publication).

-- Create publication matching TRAJECTDB_PG_PUBLICATION / Helm pgMirror.publication
DO $$
BEGIN
    IF NOT EXISTS (
        SELECT 1 FROM pg_publication WHERE pubname = 'futureagi_publication'
    ) THEN
        CREATE PUBLICATION futureagi_publication FOR TABLE
            tracer_eval_logger,
            trace_annotation,
            model_hub_score,
            model_hub_dataset,
            model_hub_column,
            model_hub_row,
            model_hub_cell,
            model_hub_promptversion,
            model_hub_prompttemplate,
            model_hub_promptlabel,
            simulate_test_execution,
            simulate_call_execution,
            simulate_scenarios,
            simulate_agent_definition,
            simulate_agent_version,
            simulate_run_test,
            usage_apicalllog;
    END IF;
END
$$;

-- Ensure replica identity covers the primary key for each mirrored table
ALTER TABLE tracer_eval_logger REPLICA IDENTITY DEFAULT;
ALTER TABLE trace_annotation REPLICA IDENTITY DEFAULT;
ALTER TABLE model_hub_score REPLICA IDENTITY DEFAULT;
ALTER TABLE model_hub_dataset REPLICA IDENTITY DEFAULT;
ALTER TABLE model_hub_column REPLICA IDENTITY DEFAULT;
ALTER TABLE model_hub_row REPLICA IDENTITY DEFAULT;
ALTER TABLE model_hub_cell REPLICA IDENTITY DEFAULT;
ALTER TABLE model_hub_promptversion REPLICA IDENTITY DEFAULT;
ALTER TABLE model_hub_prompttemplate REPLICA IDENTITY DEFAULT;
ALTER TABLE model_hub_promptlabel REPLICA IDENTITY DEFAULT;
ALTER TABLE simulate_test_execution REPLICA IDENTITY DEFAULT;
ALTER TABLE simulate_call_execution REPLICA IDENTITY DEFAULT;
ALTER TABLE simulate_scenarios REPLICA IDENTITY DEFAULT;
ALTER TABLE simulate_agent_definition REPLICA IDENTITY DEFAULT;
ALTER TABLE simulate_agent_version REPLICA IDENTITY DEFAULT;
ALTER TABLE simulate_run_test REPLICA IDENTITY DEFAULT;
ALTER TABLE usage_apicalllog REPLICA IDENTITY DEFAULT;
