"""Trace root replay contract, with UTC inline chdb fixtures (no server/DDL)."""

import re
from datetime import UTC, datetime, timedelta


import pytest

from tracer.services.trajectdb.query_builders.trace_list import TraceListQueryBuilderV2

pytestmark = pytest.mark.unit
PROJECT = "11111111-1111-4111-8111-111111111111"
NOW = datetime(2026, 8, 31, 12, 30, 0, 123456, tzinfo=UTC)


def make_builder(cls=TraceListQueryBuilderV2, *, days=7, **kwargs):
    scope = {} if "project_ids" in kwargs else {"project_id": PROJECT}
    return cls(
        **scope,
        filters=[
            {
                "column_id": "created_at",
                "filter_config": {
                    "col_type": "SYSTEM_METRIC",
                    "filter_type": "datetime",
                    "filter_op": "between",
                    "filter_value": [NOW - timedelta(days=days), NOW],
                },
            }
        ],
        **kwargs,
    )


def root_row(**changes):
    return {
        "project_id": PROJECT,
        "trace_id": "trace",
        "root_span_id": "root",
        "start_time": NOW - timedelta(minutes=1),
        "_root_observation_type": "SPAN",
        "_root_service_name": "svc",
        "_root_start_hour": NOW.replace(minute=0, second=0, microsecond=0),
        "_root_version": 2,
        **changes,
    }


def complete_root_row(row, *, project_id=PROJECT):
    """Explicit V2 wire fixture for tests mocking the classifier/hydration."""
    result = {
        "project_id": project_id,
        "root_span_id": f"root-{row.get('trace_id', '')}",
        "start_time": NOW - timedelta(minutes=1),
        **row,
    }
    result.setdefault("_root_observation_type", result.get("observation_type", "SPAN"))
    result.setdefault("_root_service_name", "svc")
    utc_start = result["start_time"]
    utc_start = (
        utc_start.replace(tzinfo=UTC)
        if utc_start.tzinfo is None
        else utc_start.astimezone(UTC)
    )
    result.setdefault(
        "_root_start_hour",
        utc_start.replace(minute=0, second=0, microsecond=0),
    )
    result.setdefault("_root_version", 1)
    return result


def content_identity_row(identity):
    project, trace, span, start, kind, service, hour, version = identity
    return {
        "project_id": project,
        "trace_id": trace,
        "root_span_id": span,
        "start_time": datetime.fromtimestamp(start // 1_000_000, UTC).replace(
            microsecond=start % 1_000_000
        ),
        "_root_observation_type": kind,
        "_root_service_name": service,
        "_root_start_hour": datetime.fromtimestamp(hour // 1_000_000, UTC),
        "_root_version": version,
    }


def assert_coherent_classifier(sql):
    """Assert the new physical tuple AND its tombstone/value bindings."""
    assert "argMax(tuple(" in sql and "AS _physical_winner" in sql
    assert "is_deleted" in sql.split("AS _physical_winner", 1)[0]
    assert re.search(r"_physical_winner\.\d+ AS latest_is_deleted", sql)
    assert "WHERE latest_is_deleted = 0" in sql


def physical_row(**changes):
    return {
        "project_id": PROJECT,
        "observation_type": "SPAN",
        "service_name": "svc",
        "trace_id": "trace",
        "id": "root",
        "start_time": NOW - timedelta(minutes=1),
        "_version": 2,
        "is_deleted": 0,
        "parent_span_id": "",
        "input": "new-input",
        "output": None,
        "project_version_id": None,
        "name": "new-name",
        **changes,
    }


def values_where(sql):
    """Lower PREWHERE and an ensuing same-depth WHERE without losing predicates."""
    depth, prewhere = 0, {}

    def token(match):
        nonlocal depth
        word = match.group()
        if word == "(":
            depth += 1
        elif word == ")":
            prewhere.pop(depth, None)
            depth -= 1
        elif word == "SELECT":
            prewhere[depth] = False
        elif word == "PREWHERE":
            prewhere[depth] = True
            return "WHERE"
        elif word == "WHERE" and prewhere.get(depth):
            return "AND"
        return word

    return re.sub(r"'(?:\\.|[^'\\])*'|\b(?:SELECT|PREWHERE|WHERE)\b|[()]", token, sql)
