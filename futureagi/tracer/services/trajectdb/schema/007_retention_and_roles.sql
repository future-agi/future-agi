-- Retention metadata is append-only. The runner performs PURGE TRACE and tombstones.
CREATE TABLE IF NOT EXISTS fi_retention_runs (
    run_id String, organization_id String DEFAULT '', project_id String DEFAULT '',
    cutoff_ns UInt64 DEFAULT 0, mode String DEFAULT 'dry-run', rows_purged UInt64 DEFAULT 0,
    tombstones_written UInt64 DEFAULT 0, started_at DateTime64(6, 'UTC') DEFAULT now64(6, 'UTC'),
    completed_at Nullable(DateTime64(6, 'UTC')), status String DEFAULT ''
) ENGINE = MergeTree() ORDER BY (started_at, run_id);

CREATE TABLE IF NOT EXISTS fi_schema_migrations (
    filename String, checksum String, checksum_algorithm String DEFAULT 'sha256',
    applied_at DateTime64(6, 'UTC') DEFAULT now64(6, 'UTC'), applied_by String DEFAULT '',
    statement_count UInt32 DEFAULT 0, mode String DEFAULT 'apply'
) ENGINE = MergeTree() ORDER BY (filename, applied_at);
