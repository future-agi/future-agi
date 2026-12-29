-- =============================================================================
-- 039 — environment and release DEFAULT expressions and skip indexes on spans
-- =============================================================================
--
-- Populates the `environment` and `release` LowCardinality(String) columns from
-- span and resource OTEL attributes via ClickHouse DEFAULT expressions:
--   - Writers that omit `environment` / `release` on INSERT have ClickHouse
--     compute both once at ingest into 1-byte LowCardinality(String) storage.
--   - Rolling-deploy writers that still pass `environment` / `release`
--     explicitly continue to succeed without error.
--   - Only parts never merged since 028 (they lack these columns on disk)
--     compute the new DEFAULT on read. Parts merged under 028, and rows
--     written with the 028 constants, keep 'default' / '' on disk; readers
--     fall back to the OTEL attributes for those values, and nothing here
--     backfills them.
--   - Resource values are read with getSubcolumn(resource_attrs, 'key.:`Type`'):
--     the resource_attrs.`key`.:Type spelling cannot be computed for an INSERT
--     that omits resource_attrs (NOT_FOUND_COLUMN_IN_BLOCK on 25.3).
--
-- All statements below are metadata-only (no part rewrite, no blocking
-- mutation). ADD INDEX covers parts written after this file is applied; to
-- index historical parts off-peak, operators may run manually:
--   ALTER TABLE spans MATERIALIZE INDEX idx_environment;
--   ALTER TABLE spans MATERIALIZE INDEX idx_release;
-- =============================================================================

ALTER TABLE spans
    ADD COLUMN IF NOT EXISTS environment LowCardinality(String) DEFAULT 'default',
    ADD COLUMN IF NOT EXISTS release LowCardinality(String) DEFAULT '';

ALTER TABLE spans
    MODIFY COLUMN environment LowCardinality(String) DEFAULT multiIf(
        mapContains(attrs_string, 'langfuse.environment') AND (trimBoth(attrs_string['langfuse.environment']) != ''), trimBoth(attrs_string['langfuse.environment']),
        mapContains(attrs_string, 'deployment.environment.name') AND (trimBoth(attrs_string['deployment.environment.name']) != ''), trimBoth(attrs_string['deployment.environment.name']),
        mapContains(attrs_string, 'deployment.environment') AND (trimBoth(attrs_string['deployment.environment']) != ''), trimBoth(attrs_string['deployment.environment']),
        mapContains(attrs_string, 'environment') AND (trimBoth(attrs_string['environment']) != ''), trimBoth(attrs_string['environment']),
        trimBoth(ifNull(getSubcolumn(resource_attrs, 'langfuse.environment.:`String`'), '')) != '', trimBoth(ifNull(getSubcolumn(resource_attrs, 'langfuse.environment.:`String`'), '')),
        ifNull(toString(getSubcolumn(resource_attrs, 'langfuse.environment.:`Date`')), '') != '', ifNull(toString(getSubcolumn(resource_attrs, 'langfuse.environment.:`Date`')), ''),
        trimBoth(ifNull(getSubcolumn(resource_attrs, 'deployment.environment.name.:`String`'), '')) != '', trimBoth(ifNull(getSubcolumn(resource_attrs, 'deployment.environment.name.:`String`'), '')),
        ifNull(toString(getSubcolumn(resource_attrs, 'deployment.environment.name.:`Date`')), '') != '', ifNull(toString(getSubcolumn(resource_attrs, 'deployment.environment.name.:`Date`')), ''),
        trimBoth(ifNull(getSubcolumn(resource_attrs, 'deployment.environment.:`String`'), '')) != '', trimBoth(ifNull(getSubcolumn(resource_attrs, 'deployment.environment.:`String`'), '')),
        ifNull(toString(getSubcolumn(resource_attrs, 'deployment.environment.:`Date`')), '') != '', ifNull(toString(getSubcolumn(resource_attrs, 'deployment.environment.:`Date`')), ''),
        trimBoth(ifNull(getSubcolumn(resource_attrs, 'environment.:`String`'), '')) != '', trimBoth(ifNull(getSubcolumn(resource_attrs, 'environment.:`String`'), '')),
        ifNull(toString(getSubcolumn(resource_attrs, 'environment.:`Date`')), '') != '', ifNull(toString(getSubcolumn(resource_attrs, 'environment.:`Date`')), ''),
        'default'
    ),
    MODIFY COLUMN release LowCardinality(String) DEFAULT multiIf(
        mapContains(attrs_string, 'langfuse.release') AND (trimBoth(attrs_string['langfuse.release']) != ''), trimBoth(attrs_string['langfuse.release']),
        mapContains(attrs_string, 'release') AND (trimBoth(attrs_string['release']) != ''), trimBoth(attrs_string['release']),
        mapContains(attrs_string, 'service.version') AND (trimBoth(attrs_string['service.version']) != ''), trimBoth(attrs_string['service.version']),
        trimBoth(ifNull(getSubcolumn(resource_attrs, 'langfuse.release.:`String`'), '')) != '', trimBoth(ifNull(getSubcolumn(resource_attrs, 'langfuse.release.:`String`'), '')),
        ifNull(toString(getSubcolumn(resource_attrs, 'langfuse.release.:`Date`')), '') != '', ifNull(toString(getSubcolumn(resource_attrs, 'langfuse.release.:`Date`')), ''),
        trimBoth(ifNull(getSubcolumn(resource_attrs, 'release.:`String`'), '')) != '', trimBoth(ifNull(getSubcolumn(resource_attrs, 'release.:`String`'), '')),
        ifNull(toString(getSubcolumn(resource_attrs, 'release.:`Date`')), '') != '', ifNull(toString(getSubcolumn(resource_attrs, 'release.:`Date`')), ''),
        trimBoth(ifNull(getSubcolumn(resource_attrs, 'service.version.:`String`'), '')) != '', trimBoth(ifNull(getSubcolumn(resource_attrs, 'service.version.:`String`'), '')),
        ifNull(toString(getSubcolumn(resource_attrs, 'service.version.:`Date`')), '') != '', ifNull(toString(getSubcolumn(resource_attrs, 'service.version.:`Date`')), ''),
        ''
    );

ALTER TABLE spans
    ADD INDEX IF NOT EXISTS idx_environment environment
    TYPE set(64) GRANULARITY 1;

ALTER TABLE spans
    ADD INDEX IF NOT EXISTS idx_release release
    TYPE bloom_filter(0.01) GRANULARITY 1;
