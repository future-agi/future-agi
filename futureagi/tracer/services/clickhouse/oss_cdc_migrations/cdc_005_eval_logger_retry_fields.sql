ALTER TABLE tracer_eval_logger ADD COLUMN IF NOT EXISTS next_attempt_at Nullable(DateTime64(6));
ALTER TABLE tracer_eval_logger ADD COLUMN IF NOT EXISTS upstream_wait Nullable(String);
