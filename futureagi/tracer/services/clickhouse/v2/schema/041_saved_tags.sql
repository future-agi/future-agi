-- =============================================================================
-- 041 — saved_tags: user-saved tags for spans and traces (RMT, UI-owned)
-- =============================================================================
--
-- WHY: tags edited in the UI must be kept for every span and trace of a project,
-- including data sent through the collector, which has no Postgres row. The
-- collector re-sends a trace on every batch and always writes an empty tag list,
-- so a tag edit stored inside `spans` / `traces` rows would be reset by the next
-- batch. This table is written only by the tag endpoints and never by
-- ingestion, so a later ingestion row cannot change it.
--
-- READ RULE: for one (project_id, entity_type, entity_id) the row with the
-- greatest `version` is the saved state. When that row exists and is not a
-- tombstone, its `tags` replace the ingested tags. An explicit '[]' means the
-- tags were cleared and is NOT the same as "no saved row".
--
-- `entity_type` is 'span' or 'trace'. `entity_id` is the span id as ingested
-- (a string) or the dashed lowercase trace id. `tags` holds a JSON array whose
-- items are strings or {"name", "color"} objects, as the tag endpoints accepted
-- them. The column stays a String.
--
-- ENGINE: ReplacingMergeTree(version, is_deleted), latest wins. `version` is
-- DateTime64(6,'UTC') like the curated tables 017 / 018, and is set by the
-- writer on every edit from ONE clock: the Postgres primary's clock_timestamp(),
-- never the local clock of the process that writes. ReplacingMergeTree keeps the
-- greatest version whichever ClickHouse replica took the insert, so replica
-- clock skew does not matter. Two edits stamped in the same microsecond tie:
-- readers' argMax may return either row and a merge keeps the last inserted.
-- Such edits are concurrent, so either result is accepted.
--
-- TTL: NONE. A saved tag is a user edit and must outlive the span and trace
-- rows it describes, the same rule as the other small entity tables. Retention
-- of these rows follows the application's own erasure paths, not a table rule.
--
-- DB-AGNOSTIC: table names are UNQUALIFIED so apply_schema's --ch-database is
-- the single switch for dev / test / prod.
--
-- Topology: created local, or Keeper-coordinated when apply_schema runs with
-- --replicated (cluster DDL is injected at apply).
--
-- cluster-shard-key: saved_tags = cityHash64(project_id)
-- =============================================================================

CREATE TABLE IF NOT EXISTS saved_tags
(
    project_id       UUID,
    entity_type      LowCardinality(String),
    entity_id        String,
    tags             String                  DEFAULT '[]' CODEC(ZSTD(1)),
    organization_id  UUID,
    workspace_id     Nullable(UUID),
    updated_by       Nullable(UUID),
    version          DateTime64(6, 'UTC')    DEFAULT now64(6, 'UTC'),
    is_deleted       UInt8                   DEFAULT 0
)
ENGINE = ReplacingMergeTree(version, is_deleted)
ORDER BY (project_id, entity_type, entity_id)
SETTINGS index_granularity = 8192;
