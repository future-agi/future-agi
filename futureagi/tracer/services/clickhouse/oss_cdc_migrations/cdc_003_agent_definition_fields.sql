ALTER TABLE simulate_agent_definition ADD COLUMN IF NOT EXISTS found_checked_at Nullable(DateTime64(6));
ALTER TABLE simulate_agent_definition ADD COLUMN IF NOT EXISTS production_project_id Nullable(UUID);
ALTER TABLE simulate_agent_definition ADD COLUMN IF NOT EXISTS source_checked_at Nullable(DateTime64(6));
