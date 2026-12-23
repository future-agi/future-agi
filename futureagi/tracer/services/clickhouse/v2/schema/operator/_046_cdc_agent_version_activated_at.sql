-- Operator-run replicated ClickHouse step matching packaged OSS CDC migration
-- cdc_008_agent_version_activated_at.sql.
-- Metadata-only additive column; safe to run repeatedly before or after
-- Django migration simulate.0217.
ALTER TABLE simulate_agent_version ADD COLUMN IF NOT EXISTS activated_at Nullable(DateTime64(6));
