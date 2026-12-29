-- Operator-run replicated ClickHouse step matching packaged OSS CDC migrations
-- cdc_004_call_execution_surface_measurement_status.sql and
-- cdc_005_eval_logger_retry_fields.sql.
-- Metadata-only additive nullable columns; safe to run repeatedly before or after
-- Django migrations simulate.0171 and tracer.0155.
ALTER TABLE simulate_call_execution ADD COLUMN IF NOT EXISTS surface_measurement_status Nullable(String);
ALTER TABLE tracer_eval_logger ADD COLUMN IF NOT EXISTS next_attempt_at Nullable(DateTime64(6));
ALTER TABLE tracer_eval_logger ADD COLUMN IF NOT EXISTS upstream_wait Nullable(String);
