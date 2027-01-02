"""Run only on the remote disposable PostgreSQL/ClickHouse test stack."""

import uuid
from datetime import UTC, datetime, timedelta

import pytest

from model_hub.models.experiments import ExperimentRunItem
from model_hub.tests.test_task_comparison import (
    comparison as comparison,
)
from model_hub.tests.test_task_comparison import query, task_url
from tracer.models.project import Project
from tracer.services.clickhouse.v2 import get_v2_config
from tracer.services.clickhouse.v2.query_service import V2AnalyticsQueryService
from tracer.tests._ch_seed import seed_ch_spans

pytestmark = [
    pytest.mark.django_db,
    pytest.mark.usefixtures("urlconf_loaded_without_workspace_context"),
]


@pytest.mark.parametrize("trial_tag, joined", [(1.0, True), (1.5, False), (2.0, False)])
def test_stored_float_trial_tags_join_only_the_selected_trial(
    auth_client,
    comparison,
    organization,
    workspace,
    trial_tag,
    joined,
):
    # No fallback to a hosted store, and no skip that can masquerade as proof.
    assert get_v2_config()["host"] in {
        "localhost",
        "127.0.0.1",
        "::1",
        "clickhouse",
        "clickhouse-test",
    }, "This proof requires an isolated ClickHouse test service"
    _, dataset, run, other, examples = comparison
    project = Project.no_workspace_objects.create(
        name="Comparison evidence",
        organization=organization,
        workspace=workspace,
        model_type="GenerativeLLM",
        trace_type="observe",
    )
    trace_id = str(uuid.uuid4())
    root_id, child_id = uuid.uuid4().hex[:16], uuid.uuid4().hex[:16]
    item = ExperimentRunItem.no_workspace_objects.get(
        run=run,
        example_id=examples[0].example_id,
    )
    item.trace_id, item.root_span_id = trace_id.replace("-", ""), root_id
    item.save(update_fields=["trace_id", "root_span_id"])
    start = datetime.now(UTC)
    root = {
        "id": root_id,
        "trace_id": trace_id,
        "project_id": str(project.id),
        "org_id": str(organization.id),
        "parent_span_id": "",
        "name": "trial",
        "observation_type": "span",
        "start_time": start,
        "end_time": start + timedelta(milliseconds=10),
        "latency_ms": 10,
        "span_attributes": {
            "fi.experiment.run_id": str(run.id),
            "fi.experiment.example_id": str(examples[0].example_id),
            "fi.experiment.trial": trial_tag,
        },
    }
    seed_ch_spans(
        [
            root,
            {
                **root,
                "id": child_id,
                "parent_span_id": root_id,
                "observation_type": "llm",
                "name": "answer",
                "output": "answer-1",
            },
        ]
    )
    stored = (
        V2AnalyticsQueryService()
        .execute_ch_query(
            "SELECT attrs_number['fi.experiment.trial'] AS trial FROM spans FINAL "
            "WHERE project_id = %(project_id)s AND trace_id = %(trace_id)s "
            "AND id = %(id)s LIMIT 1",
            {"project_id": str(project.id), "trace_id": trace_id, "id": root_id},
            timeout_ms=3000,
        )
        .data
    )
    assert len(stored) == 1
    assert type(stored[0]["trial"]) is float
    assert stored[0]["trial"] == trial_tag
    response = auth_client.get(task_url(dataset), query(run, other, examples[0]))
    assert response.status_code == 200
    trial = response.json()["result"]["lanes"][0]["trials"][0]
    assert trial["trace_id"] == (trace_id if joined else None)
    assert [(s["trace_id"], s["id"], s["n"]) for s in trial["steps"]] == (
        [(trace_id, child_id, 1)] if joined else []
    )
    assert len(trial["story"]) == int(joined)
