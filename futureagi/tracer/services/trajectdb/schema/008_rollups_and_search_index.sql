-- The text and the parent of each span, in columns of their own. `spans` reads a
-- whole span, 25 to 100 microseconds each, to test its input, its output or its
-- parent. Here a text index finds a rare text in milliseconds, whatever the
-- number of spans: `LIKE` and `ILIKE` on an indexed column use it by themselves.
--
-- Written by `tracer/services/trajectdb/writers/spans.py` and by the collector
-- (`fi-collector/pkg/curatedwriter`), before the span itself, whose
-- `payload_encoding` is 'indexed' when the texts here are whole. A span without
-- that word is searched in `spans`. Erased by `writers/deletes.py`: this is a
-- second copy of what a customer sent. Attributes are left out, because links to
-- recordings are among them and those are rewritten later.
--
-- The key is that of a span. With `start_ns` in it, a span that is sent again
-- with another start would leave its older text behind.
CREATE TABLE IF NOT EXISTS span_search_index (
    project_id String,
    trace_id String,
    span_id String,
    start_ns UInt64 DEFAULT 0,
    parent_span_id String DEFAULT '',
    is_root UInt8 DEFAULT 0,
    tags_text String DEFAULT '[]',
    input_text String DEFAULT '',
    output_text String DEFAULT '',
    _version UInt64 DEFAULT 0,
    is_deleted UInt8 DEFAULT 0,
    INDEX idx_tags tags_text TYPE text,
    INDEX idx_input input_text TYPE text,
    INDEX idx_output output_text TYPE text
) ENGINE = ReplacingMergeTree(_version, is_deleted)
ORDER BY (project_id, trace_id, span_id)
SETTINGS allow_experimental_replacing_merge_with_cleanup = 1;

-- There are no rollup views over `spans` here on purpose. Measured on TrajectDB
-- 1.14.2 with 2,000,000 spans over a year, 1,400,000 of them in one project:
--   * A year by day took 10 ms from `spans`, 90 ms from a view by day and 3.5 s
--     from a view by hour, kind, model, provider, status and root. A view hands
--     over every group of every project before the first WHERE.
--   * `PURGE TRACE` and `DELETE FROM spans` rebuild every view from all spans
--     while writes wait: 30 s for one trace, and 0.08 s without the views.
--   * `CREATE MATERIALIZED VIEW x AS ...` without `ENGINE = AggregatingMergeTree()`
--     or `IF NOT EXISTS` is a snapshot that never changes, and says nothing.
