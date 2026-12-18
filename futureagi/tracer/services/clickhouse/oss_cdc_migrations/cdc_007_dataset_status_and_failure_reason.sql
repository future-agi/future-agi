ALTER TABLE model_hub_dataset ADD COLUMN IF NOT EXISTS status String;
ALTER TABLE model_hub_dataset ADD COLUMN IF NOT EXISTS failure_reason Nullable(String);
