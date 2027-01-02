"""An agent reads what each worker of a call did once, not twice."""

import pytest

from mcp_server.api_executor import MCPRequestContext, executor
from mcp_server.generated_registry import registry
from simulate.services.harness_worker_timeline import worker_timeline
from simulate.services.harness_workers import WORKERS_KEY
from simulate.services.scoring_status import locked_call_metadata_update
from simulate.tests.test_harness_versioning_backfill import (  # noqa: F401 - fixture
    storage as storage,
)
from simulate.tests.test_harness_workers import DECLARED, RUN, SPANS, _cut_short_run


@pytest.mark.django_db
def test_an_event_a_step_holds_is_not_given_again(
    user, workspace, storage, settings, auth_client
):
    _job, _attempt, call = _cut_short_run(user, workspace, storage, settings, "conf")
    timeline = {
        **worker_timeline(SPANS, DECLARED, run_key=RUN),
        "collected_at": "2026-10-31T12:00:00Z",
    }
    locked_call_metadata_update(
        call.id, lambda metadata: metadata.update({WORKERS_KEY: timeline}) or True
    )

    web = auth_client.get(f"/simulate/v3/call-executions/{call.id}/workers/").json()
    answer = executor.execute_sync(
        registry.get("get_call_workers"),
        {"call_execution_id": str(call.id)},
        MCPRequestContext(user, user.organization, workspace),
    )

    assert web["events"]
    assert answer["steps"] == web["steps"]
    held = {
        step[name]["seq"]
        for step in answer["steps"]
        for name in ("handoff", "returned", "call")
        if step.get(name)
    }
    assert held
    assert [one["seq"] for one in answer["events"]] == [
        one["seq"] for one in web["events"] if one["seq"] not in held
    ]
    assert held | {one["seq"] for one in answer["events"]} == {
        one["seq"] for one in web["events"]
    }
