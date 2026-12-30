"""A span with no known cost is served as null, never as a zero charge.

The cost column stores zero for a span whose price is unknown, and the span's
attributes say so. Span detail and trace detail read that mark by one rule, so
a span shows the same cost in both. A known zero stays zero.
"""

import uuid
from datetime import UTC, datetime

import pytest
from rest_framework import status

from tracer.tests._tdb_seed import seed_span

UNKNOWN = {"fi.cost.kind": "unknown"}
REPORTED = {"fi.cost.kind": "provider_reported"}
NOT_ADDITIVE = {**UNKNOWN, "fi.usage.contribution": "none"}

STARTED = datetime(2026, 8, 13, 10, 0, tzinfo=UTC)


def _stored_root(project, cost, attributes):
    """The trace id and the span id of a stored root span."""
    trace_id, span_id = str(uuid.uuid4()), uuid.uuid4().hex[:16]
    seed_span(
        {
            "id": span_id,
            "trace_id": trace_id,
            "project_id": str(project.id),
            "org_id": str(project.organization_id),
            "name": "root",
            "observation_type": "llm",
            "status": "OK",
            "start_time": STARTED,
            "end_time": STARTED,
            "cost": cost,
            "span_attributes": attributes,
        }
    )
    return trace_id, span_id


@pytest.mark.django_db
@pytest.mark.parametrize(
    ("stored", "attributes", "expected"),
    [
        pytest.param(0.0, UNKNOWN, None, id="unknown-price"),
        pytest.param(0.0, REPORTED, 0.0, id="reported-zero"),
        pytest.param(0.0, {}, 0.0, id="unmarked-zero"),
        pytest.param(0.0, NOT_ADDITIVE, 0.0, id="non-additive-summary"),
        pytest.param(0.125, REPORTED, 0.125, id="reported-cost"),
        pytest.param(0.12345678, REPORTED, 0.123457, id="rounded-cost"),
    ],
)
def test_span_detail_and_trace_detail_serve_the_same_cost(
    auth_client, observe_project, stored, attributes, expected
):
    trace_id, span_id = _stored_root(observe_project, stored, attributes)

    detail = auth_client.get(f"/tracer/observation-span/{span_id}/")
    tree = auth_client.get(f"/tracer/trace/{trace_id}/")

    assert detail.status_code == status.HTTP_200_OK, detail.data
    assert tree.status_code == status.HTTP_200_OK, tree.data
    (root,) = tree.data["result"]["observation_spans"]
    assert detail.data["result"]["observation_span"]["cost"] == expected
    assert root["observation_span"]["cost"] == pytest.approx(expected, abs=1e-6)
