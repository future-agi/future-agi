"""Propagate collect/finalize result failures while keeping old histories replayable."""

from __future__ import annotations

from typing import Any

import pytest
from temporalio import activity

from tfc.temporal.agent_playground import workflows
from tfc.temporal.agent_playground.models import (
    CollectOutputsInput,
    FinalizeGraphExecutionInput,
)
from tfc.temporal.agent_playground.tests.test_branch_skip_replay import (
    FakeActivities,
    _patch_markers,
    _replay,
    _run,
)
from tfc.temporal.agent_playground.workflows import RESULT_FAILURES_PATCH


def _single_node_script() -> dict[str, Any]:
    return {
        "node_ids": ["a"],
        "ready_steps": [
            {"ready_node_ids": ["a"], "skip_nodes": [], "pending_node_ids": []},
            {"ready_node_ids": [], "skip_nodes": [], "pending_node_ids": []},
        ],
    }


class _FailingResultActivities(FakeActivities):
    def __init__(self, *, failure: str, error: str | None = None):
        super().__init__(_single_node_script())
        self.failure = failure
        self.error = error

    @activity.defn(name="collect_outputs_activity")
    async def collect_outputs(self, input: CollectOutputsInput) -> dict[str, Any]:
        if self.failure == "collect":
            result: dict[str, Any] = {
                "graph_execution_id": input.graph_execution_id,
                "output_payload": {},
                "status": "FAILED",
            }
            if self.error is not None:
                result["error"] = self.error
            return result
        return await super().collect_outputs(input)

    @activity.defn(name="finalize_graph_execution_activity")
    async def finalize_graph_execution(
        self, input: FinalizeGraphExecutionInput
    ) -> dict[str, Any]:
        self.finalized.append(input)
        if self.failure == "finalize":
            result: dict[str, Any] = {
                "graph_execution_id": input.graph_execution_id,
                "status": "FAILED",
            }
            if self.error is not None:
                result["error"] = self.error
            return result
        return {
            "graph_execution_id": input.graph_execution_id,
            "status": "SUCCESS",
        }


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("failure", "error", "expected_error"),
    [
        ("collect", "forced collection failure", "forced collection failure"),
        ("collect", None, "Graph output collection failed"),
        ("finalize", "forced finalization failure", "forced finalization failure"),
        ("finalize", None, "Graph finalization failed"),
    ],
)
async def test_result_failure_propagates_and_replays(
    temporal_test_server_options, failure, error, expected_error
):
    acts = _FailingResultActivities(failure=failure, error=error)
    result, history = await _run(acts, temporal_test_server_options)

    assert result.status == "FAILED"
    assert result.error == expected_error
    if failure == "collect":
        assert [(f.status, f.error) for f in acts.finalized] == [
            ("FAILED", expected_error)
        ]
    else:
        assert [(f.status, f.error) for f in acts.finalized] == [("SUCCESS", None)]
    assert len(_patch_markers(history, RESULT_FAILURES_PATCH.encode())) == 1
    assert (await _replay(history)).replay_failure is None


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["collect", "finalize"])
async def test_legacy_history_without_result_failure_patch_replays(
    temporal_test_server_options, monkeypatch, failure
):
    acts = _FailingResultActivities(
        failure=failure,
        error=f"forced {'collection' if failure == 'collect' else 'finalization'} failure",
    )
    real_patched = workflows.workflow.patched

    def pre_patch(patch_id: str) -> bool:
        if patch_id == RESULT_FAILURES_PATCH:
            return False
        return real_patched(patch_id)

    with monkeypatch.context() as historical:
        historical.setattr(workflows.workflow, "patched", pre_patch)
        result, history = await _run(acts, temporal_test_server_options)

    assert result.status == "SUCCESS"
    assert result.error is None
    assert [(f.status, f.error) for f in acts.finalized] == [("SUCCESS", None)]
    assert _patch_markers(history, RESULT_FAILURES_PATCH.encode()) == []
    assert (await _replay(history)).replay_failure is None
