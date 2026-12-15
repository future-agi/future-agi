ALTER TABLE model_hub_dataset ADD COLUMN IF NOT EXISTS description String;
ALTER TABLE model_hub_dataset ADD COLUMN IF NOT EXISTS metadata String;
ALTER TABLE model_hub_dataset ADD COLUMN IF NOT EXISTS tags String;
ALTER TABLE model_hub_dataset ADD COLUMN IF NOT EXISTS folder_id Nullable(UUID);
ALTER TABLE model_hub_score ADD COLUMN IF NOT EXISTS value_updated_at Nullable(DateTime64(6));
