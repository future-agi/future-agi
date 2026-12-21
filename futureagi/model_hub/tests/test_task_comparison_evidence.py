"""Regression contracts for native values and shared comparison evidence."""

import pytest

from model_hub.tests.test_task_comparison import (
    comparison as comparison,
)
from model_hub.tests.test_task_comparison import query, recorded_trace, task_url
from model_hub.tests.test_task_comparison import (
    trace_store as trace_store,
)

pytestmark = [
    pytest.mark.django_db,
    pytest.mark.usefixtures("urlconf_loaded_without_workspace_context"),
]


@pytest.mark.parametrize("tag", [1, 1.0, "1", "1.0"])
def test_integral_trial_attributes_keep_authorized_evidence(
    auth_client,
    comparison,
    trace_store,
    tag,
):
    trace_id = recorded_trace(comparison, trace_store)
    _, store, _ = trace_store
    store[trace_id][0]["attrs_number"]["fi.experiment.trial"] = tag
    _, dataset, run, other, examples = comparison
    response = auth_client.get(task_url(dataset), query(run, other, examples[0]))
    assert response.status_code == 200
    trial = response.json()["result"]["lanes"][0]["trials"][0]
    assert trial["trace_id"] == trace_id
    assert [s["n"] for s in trial["steps"]] == [1, 2]
    assert [(s["trace_id"], s["id"]) for s in trial["trace_spans"]] == [
        (trace_id, "root"),
        (trace_id, "tool"),
        (trace_id, "reply"),
    ]


@pytest.mark.parametrize(
    "tag",
    [
        1.5,
        1.0000000000000002,
        2.0,
        0.0,
        -1.0,
        True,
        None,
        "not-a-number",
        float("nan"),
        float("inf"),
        "1.0000000000000001",
    ],
)
def test_invalid_trial_attributes_never_authorize_evidence(
    auth_client,
    comparison,
    trace_store,
    tag,
):
    trace_id = recorded_trace(comparison, trace_store)
    _, store, _ = trace_store
    store[trace_id][0]["attrs_number"]["fi.experiment.trial"] = tag
    _, dataset, run, other, examples = comparison
    response = auth_client.get(task_url(dataset), query(run, other, examples[0]))
    assert response.status_code == 200
    trial = response.json()["result"]["lanes"][0]["trials"][0]
    assert trial["trace_id"] is None
    assert trial["steps"] == []
    assert trial["story"] == []
    assert "trace_spans" not in trial
