ALTER TABLE simulate_agent_version ADD COLUMN IF NOT EXISTS activated_at Nullable(DateTime64(6));
