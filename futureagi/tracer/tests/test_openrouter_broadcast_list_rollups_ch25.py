"""Trace/session list rollups for traces whose usage and content sit on children.

OpenRouter Broadcast sends a root span with no content or usage, a generation
span (LLM) with the prompt, completion, tokens and cost, and one or more
Provider Attempt spans. The R2 real-user test (#3610) found the Observe trace
list, session list and session history reading only the root, so they showed
"-" and $0 for these traces. The rows here are the ones R2 stored from real
OpenRouter payloads, plus the traceAI regression traces from the same run,
whose roots carry content and must render exactly as before.

The statements run on a real ClickHouse: the CI ClickHouse 25.3 sidecar when
one is configured, else an embedded chdb session when chdb is importable,
else the module skips. Nothing here opens a port of its own.
"""

from __future__ import annotations

import pytest

pytestmark = pytest.mark.integration


_SPANS_DDL = """
CREATE TABLE spans
(
    project_id UUID,
    observation_type LowCardinality(String),
    service_name LowCardinality(String) DEFAULT '',
    start_time DateTime64(6, 'UTC'),
    trace_id String,
    id String,
    parent_span_id String DEFAULT '',
    name String DEFAULT '',
    trace_name String MATERIALIZED name,
    end_time Nullable(DateTime64(6, 'UTC')),
    latency_ms Int32 DEFAULT 0,
    project_version_id Nullable(UUID),
    end_user_id Nullable(UUID),
    trace_session_id Nullable(UUID),
    status LowCardinality(String) DEFAULT '',
    model LowCardinality(String) DEFAULT '',
    provider LowCardinality(String) DEFAULT '',
    prompt_tokens Int32 DEFAULT 0,
    completion_tokens Int32 DEFAULT 0,
    total_tokens Int32 DEFAULT 0,
    cost Float64 DEFAULT 0,
    attrs_string Map(LowCardinality(String), String),
    attrs_number Map(LowCardinality(String), Float64),
    attrs_bool Map(LowCardinality(String), UInt8),
    attributes_extra String DEFAULT '{}',
    metadata String DEFAULT '{}',
    resource_attrs JSON(max_dynamic_paths=512),
    input String DEFAULT '',
    output String DEFAULT '',
    input_length UInt32 MATERIALIZED lengthUTF8(input),
    output_length UInt32 MATERIALIZED lengthUTF8(output),
    is_deleted UInt8 DEFAULT 0,
    _version UInt64,
    INDEX idx_trace_id trace_id TYPE bloom_filter(0.001) GRANULARITY 1,
    INDEX idx_trace_session_id trace_session_id TYPE bloom_filter(0.001) GRANULARITY 1
)
ENGINE = ReplacingMergeTree(_version, is_deleted)
PARTITION BY toDate(start_time)
PRIMARY KEY (project_id, observation_type, service_name, toStartOfHour(start_time))
ORDER BY (project_id, observation_type, service_name, toStartOfHour(start_time), trace_id, id)
"""
_TRACES_DDL = """
CREATE TABLE traces
(
    id UUID,
    project_id UUID,
    tags String DEFAULT '[]',
    is_deleted UInt8 DEFAULT 0,
    _version UInt64
)
ENGINE = ReplacingMergeTree(_version, is_deleted)
ORDER BY (project_id, id)
"""
_REMAP_DDL = """
CREATE TABLE trace_session_id_remap
(
    old_id UUID,
    new_id UUID,
    version DateTime64(6, 'UTC') DEFAULT now64(6, 'UTC')
)
ENGINE = ReplacingMergeTree(version)
ORDER BY old_id
"""
