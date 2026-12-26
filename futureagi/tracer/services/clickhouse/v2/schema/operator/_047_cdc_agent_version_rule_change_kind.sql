-- Operator-run replicated ClickHouse step matching packaged OSS CDC migration
-- cdc_009_agent_version_rule_change_kind.sql.
-- Metadata-only additive nullable column; safe to run repeatedly before or after
-- Django migration simulate.0219.
ALTER TABLE simulate_agent_version ADD COLUMN IF NOT EXISTS rule_change_kind Nullable(String);
