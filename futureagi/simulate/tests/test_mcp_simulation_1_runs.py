"""An agent's list of the workspace's runs leaves the calls to list_run_calls."""

import pytest

from simulate.tests.test_agent_answers import _ask, _size
from simulate.tests.test_simulation_read_surfaces import (  # noqa: F401 - a fixture
    simulation_tree,
)

pytestmark = pytest.mark.django_db


def test_runs_are_listed_without_their_calls(
    auth_client,
    user,
    workspace,
    simulation_tree,  # noqa: F811
):
    call = simulation_tree["call_execution"]
    call.provider_call_data = {"vapi": {"raw": "x" * 70_000}}
    call.save(update_fields=["provider_call_data"])

    web = auth_client.get("/simulate/api/test-executions/").json()["results"]
    answer = _ask(user, workspace, "list_test_executions")

    assert "_mcp" not in answer, "nothing had to be cut"
    assert _size(answer) < 8 * 1024
    assert any(row["calls"] for row in web)
    for row, whole in zip(answer["results"], web, strict=True):
        assert "calls" not in row
        assert row["id"] == whole["id"]
        for name in ("status", "total_calls", "success_rate", "calls_attempted"):
            assert row[name] == whole[name]
