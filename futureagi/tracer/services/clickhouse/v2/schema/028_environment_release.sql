-- =============================================================================
-- 028 — environment and release as first-class span dimensions
-- =============================================================================
--
-- Before this file both lived only inside `resource_attrs` (typed JSON) or the
-- span attribute maps, so dashboards, list filters and the Observe picker
-- could not group or narrow by them without a JSON path scan.
--
-- Writers (fi-collector converter.go and the Django adapter.py) derive:
--   environment: langfuse.environment, deployment.environment.name,
--                deployment.environment — span attributes first, then
--                resource attributes; 'default' when none is set.
--   release:     langfuse.release, service.version — same order; '' when unset.
--
-- Rows written before this file read the column DEFAULT ('default' / '').
-- LowCardinality: environments and releases are small, repeated sets.
--
-- Rollout order: apply the ch25 schema job (028) before starting app pods.
-- The Django adapter and the collector insert both columns by name, so an app
-- pod that writes before this file has run fails its span inserts.
-- Rows written before 028 keep the DEFAULT until the opt-in backfill
-- (manage.py ch25_backfill --environment-release, dry run unless --execute,
-- never against real or staging data without the owner's explicit approval).
-- =============================================================================

ALTER TABLE spans
    ADD COLUMN IF NOT EXISTS environment LowCardinality(String) DEFAULT 'default',
    ADD COLUMN IF NOT EXISTS release LowCardinality(String) DEFAULT '';
