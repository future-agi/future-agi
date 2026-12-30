"""Live CH 25.3 proof that the narrow dashboard replay equals FINAL.

The replay source resolves latest state from a packed ``argMax`` winner plus a
version-only replay leg. That is only admissible if it agrees with the engine's
own merge on every churn shape: a later non-matching version, a tombstone, a
re-parented span, a cleared key, a corrected timestamp and an equal-version
tie. Rows are synthetic and live in a disposable table on the local instance.

This module issues DDL and DML as an admin user, so it opts in explicitly
before it opens a socket: see ``_live_native_port``. Nothing here resolves a
default port, because a developer host's well-known ClickHouse ports are held
by port-forwards to shared clusters.
"""

from __future__ import annotations

import pytest

pytestmark = pytest.mark.integration


_SPANS_DDL = """
    project_id UUID, observation_type LowCardinality(String),
    service_name LowCardinality(String), start_time DateTime64(6, 'UTC'),
    trace_id String, id String, parent_span_id String, name String,
    end_time Nullable(DateTime64(6, 'UTC')), latency_ms Int32,
    org_id Nullable(UUID), project_version_id Nullable(UUID),
    end_user_id Nullable(UUID), trace_session_id Nullable(UUID),
    prompt_version_id Nullable(UUID), prompt_label_id Nullable(UUID),
    custom_eval_config_id Nullable(UUID), status LowCardinality(String),
    status_message String, model LowCardinality(String),
    provider LowCardinality(String), gen_ai_system LowCardinality(String),
    gen_ai_operation LowCardinality(String),
    operation_name LowCardinality(String), prompt_tokens Int32,
    completion_tokens Int32, total_tokens Int32, cost Float64,
    attrs_string Map(LowCardinality(String), String),
    attrs_number Map(LowCardinality(String), Float64),
    attrs_bool Map(LowCardinality(String), UInt8),
    attributes_extra String, input String, output String,
    input_gcs_url Nullable(String), output_gcs_url Nullable(String),
    tags String, span_events String, eval_status LowCardinality(String),
    semconv_source LowCardinality(String), created_at DateTime64(6, 'UTC'),
    updated_at DateTime64(6, 'UTC'), is_deleted UInt8, _version UInt64
"""
