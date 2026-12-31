"""The cost of a trace, as the list of traces shows it.

A trace that has an unknown cost shows none, a free one shows zero, and the
number is of the whole trace, not of its root. The cost of a session is in
``test_session_cost_ordered_sum``.
"""

import uuid
from datetime import UTC, datetime, timedelta

import pytest

from tracer.tests._tdb_seed import seed_spans

pytestmark = pytest.mark.django_db
START = datetime(2026, 12, 1, 9, tzinfo=UTC)
UNKNOWN = {"fi.cost.kind": "unknown"}


@pytest.mark.parametrize(
    "child, cost",
    [
        ({"cost": None, "span_attributes": UNKNOWN}, None),
        ({"cost": 0.0}, 0.0),
        ({"cost": 0.5}, 0.5),
    ],
    ids=["unknown", "free", "priced"],
)
def test_the_list_of_traces_shows_the_cost_of_the_trace(
    auth_client, observe_project, child, cost
):
    trace = str(uuid.uuid4())
    root = {
        "project_id": str(observe_project.id),
        "trace_id": trace,
        "id": f"{trace}-root",
        "name": "root",
        "observation_type": "chain",
        "status": "OK",
        "start_time": START,
        "end_time": START + timedelta(seconds=1),
    }
    call = {
        **root,
        "id": f"{trace}-call",
        "parent_span_id": f"{trace}-root",
        "observation_type": "llm",
        "prompt_tokens": 100,
        "completion_tokens": 20,
        "total_tokens": 120,
        **child,
    }
    seed_spans([root, call])

    response = auth_client.post(
        "/tracer/trace/list_traces_of_session/",
        {
            "project_id": str(observe_project.id),
            "filters": [
                {
                    "column_id": "created_at",
                    "filter_config": {
                        "col_type": "SYSTEM_METRIC",
                        "filter_type": "datetime",
                        "filter_op": "between",
                        "filter_value": [
                            (START - timedelta(hours=1)).isoformat(),
                            (START + timedelta(hours=1)).isoformat(),
                        ],
                    },
                }
            ],
            "page_number": 0,
            "page_size": 10,
        },
        format="json",
    )
    assert response.status_code == 200, response.content
    (row,) = response.json()["result"]["table"]
    assert row["cost"] == cost
    assert row["total_tokens"] == 120
