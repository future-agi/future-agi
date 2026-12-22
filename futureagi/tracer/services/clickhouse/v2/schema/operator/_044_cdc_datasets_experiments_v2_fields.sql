-- Operator-run replicated ClickHouse step matching packaged OSS CDC migration
-- cdc_006_datasets_experiments_v2_fields.sql.
-- Metadata-only additive columns; safe to run repeatedly before or after
-- Django migration model_hub.0135.
ALTER TABLE model_hub_dataset ADD COLUMN IF NOT EXISTS description String;
ALTER TABLE model_hub_dataset ADD COLUMN IF NOT EXISTS metadata String;
ALTER TABLE model_hub_dataset ADD COLUMN IF NOT EXISTS tags String;
ALTER TABLE model_hub_dataset ADD COLUMN IF NOT EXISTS folder_id Nullable(UUID);
ALTER TABLE model_hub_score ADD COLUMN IF NOT EXISTS value_updated_at Nullable(DateTime64(6));
