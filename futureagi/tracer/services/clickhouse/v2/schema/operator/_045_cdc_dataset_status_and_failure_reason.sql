-- Operator-run replicated ClickHouse step matching packaged OSS CDC migration
-- cdc_007_dataset_status_and_failure_reason.sql.
-- Metadata-only additive columns; safe to run repeatedly before or after
-- Django migration model_hub.0138.
ALTER TABLE model_hub_dataset ADD COLUMN IF NOT EXISTS status String;
ALTER TABLE model_hub_dataset ADD COLUMN IF NOT EXISTS failure_reason Nullable(String);
