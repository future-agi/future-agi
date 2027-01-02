import json
from unittest.mock import patch

import pytest

from mcp_server.api_executor import (
    APIExecutionError,
    DjangoAPIExecutor,
    MCPRequestContext,
)
from mcp_server.generated_registry import registry
from simulate.models import AgentFixRun, HostedHarnessJob
from simulate.pydantic_schemas.agent_fix import Surface
from simulate.selectors.held_back import HELD_BACK_METADATA_KEY
from simulate.services.agent_fix_runs import launch_fix_run
from simulate.services.hosted_harness import HostedHarnessError
from simulate.tests.test_agent_fix_services import KEYS, _receipts
from simulate.tests.test_agent_fix_services import (
    any_suite_may_launch as any_suite_may_launch,
)
from simulate.tests.test_agent_fix_services import environment as environment
from simulate.tests.test_agent_fix_services import source_run as source_run
from simulate.tests.test_agent_fix_services import temporal as temporal
from simulate.tests.test_agent_fix_services import versioning_on as versioning_on
from simulate.tests.test_harness_versioning_backfill import storage as storage

pytestmark = pytest.mark.django_db

MCP = DjangoAPIExecutor()
CODING_AGENT_SCOPES = frozenset({"epoch", "context"})
HELD, SEEN = KEYS
GENERIC_UNKNOWN_MESSAGE = "one or more chosen scenarios were not in the run"
GENERIC_UNKNOWN_BODY = {
    "error": "fix_targets_unknown",
    "message": GENERIC_UNKNOWN_MESSAGE,
    "retryable": False,
}


@pytest.fixture(autouse=True)
def entitled():
    with (
        patch("simulate.views.agent_fix.check_ee_feature"),
        patch("mcp_server.usage_helpers.check_ee_feature"),
    ):
        yield


@pytest.fixture
def both_failing(source_run):
    _receipts(source_run, {HELD: {"refunded": False}, SEEN: {"greeted": False}})
    return source_run


def _hold_back(environment, keys):
    environment.refresh_from_db()
    assert environment.suite_version_id is not None
    metadata = dict(environment.payload.get("metadata") or {})
    metadata[HELD_BACK_METADATA_KEY] = {
        "suite_version_id": str(environment.suite_version_id),
        "scenario_keys": list(keys),
        "seen_keys": [key for key in KEYS if key not in keys],
    }
    HostedHarnessJob.no_workspace_objects.filter(id=environment.id).update(
        payload={**environment.payload, "metadata": metadata}
    )


def _tool(user, workspace, name, scopes, **arguments):
    return MCP.execute_sync(
        registry.get(name),
        arguments,
        MCPRequestContext(user, user.organization, workspace, oauth_scopes=scopes),
    )


def _launch_via_mcp(
    user,
    workspace,
    source_run,
    scopes,
    *,
    targets,
    protected=(),
):
    arguments = {
        "source_run_id": str(source_run.test_execution_id),
        "target_scenario_keys": list(targets),
        "surfaces": ["prompt"],
        "budget_credits": 500,
        "max_minutes": 30,
        "locked_paths": [],
    }
    if protected:
        arguments["protected_scenario_keys"] = list(protected)
    return _tool(user, workspace, "launch_epoch", scopes, **arguments)


def test_scoped_mcp_launch_rejects_hidden_target_indistinguishably_from_missing(
    user, workspace, environment, both_failing
):
    _hold_back(environment, [HELD])
    source_id = str(both_failing.test_execution_id)

    options = _tool(
        user,
        workspace,
        "get_epoch_launch_options",
        CODING_AGENT_SCOPES,
        source_run_id=source_id,
    )
    assert [one["key"] for one in options["scenarios"]] == [SEEN]
    assert HELD not in json.dumps(options, default=str)

    with pytest.raises(APIExecutionError) as hidden_exc:
        _launch_via_mcp(
            user, workspace, both_failing, CODING_AGENT_SCOPES, targets=[HELD]
        )
    with pytest.raises(APIExecutionError) as missing_exc:
        _launch_via_mcp(
            user, workspace, both_failing, CODING_AGENT_SCOPES, targets=["no_such_key"]
        )

    assert hidden_exc.value.status_code == 400
    assert hidden_exc.value.data == GENERIC_UNKNOWN_BODY
    assert (
        hidden_exc.value.status_code,
        hidden_exc.value.data,
        str(hidden_exc.value),
    ) == (
        missing_exc.value.status_code,
        missing_exc.value.data,
        str(missing_exc.value),
    )
    assert HELD not in json.dumps(hidden_exc.value.data)
    assert not AgentFixRun.no_workspace_objects.exists()

    # Unrestricted full-scope OAuth control still launches on the same target.
    created = _launch_via_mcp(user, workspace, both_failing, None, targets=[HELD])
    fix_run = AgentFixRun.no_workspace_objects.get(id=created["id"])
    assert fix_run.request["target_scenario_keys"] == [HELD]


@pytest.mark.parametrize(
    "held_receipt",
    [{"refunded": True}, {"refunded": None}],
    ids=["passing", "unjudged"],
)
def test_scoped_mcp_launch_hides_outcomes_for_non_failing_hidden_targets(
    user, workspace, environment, source_run, held_receipt
):
    _hold_back(environment, [HELD])
    _receipts(source_run, {HELD: held_receipt, SEEN: {"greeted": False}})

    with pytest.raises(APIExecutionError) as hidden_exc:
        _launch_via_mcp(
            user, workspace, source_run, CODING_AGENT_SCOPES, targets=[HELD]
        )
    with pytest.raises(APIExecutionError) as missing_exc:
        _launch_via_mcp(
            user, workspace, source_run, CODING_AGENT_SCOPES, targets=["no_such_key"]
        )

    assert hidden_exc.value.status_code == 400
    assert hidden_exc.value.data == GENERIC_UNKNOWN_BODY
    assert (
        hidden_exc.value.status_code,
        hidden_exc.value.data,
        str(hidden_exc.value),
    ) == (
        missing_exc.value.status_code,
        missing_exc.value.data,
        str(missing_exc.value),
    )
    assert not AgentFixRun.no_workspace_objects.exists()


@pytest.mark.parametrize(
    "held_receipt",
    [{"refunded": True}, {"refunded": False}, {"refunded": None}],
    ids=["passing", "failing", "unjudged"],
)
def test_scoped_mcp_launch_rejects_hidden_protected_key_indistinguishably(
    user, workspace, environment, source_run, held_receipt
):
    _hold_back(environment, [HELD])
    _receipts(source_run, {HELD: held_receipt, SEEN: {"greeted": False}})

    with pytest.raises(APIExecutionError) as hidden_exc:
        _launch_via_mcp(
            user,
            workspace,
            source_run,
            CODING_AGENT_SCOPES,
            targets=[SEEN],
            protected=[HELD],
        )
    with pytest.raises(APIExecutionError) as missing_exc:
        _launch_via_mcp(
            user,
            workspace,
            source_run,
            CODING_AGENT_SCOPES,
            targets=[SEEN],
            protected=["no_such_key"],
        )

    assert hidden_exc.value.status_code == 400
    assert hidden_exc.value.data == GENERIC_UNKNOWN_BODY
    assert (
        hidden_exc.value.status_code,
        hidden_exc.value.data,
        str(hidden_exc.value),
    ) == (
        missing_exc.value.status_code,
        missing_exc.value.data,
        str(missing_exc.value),
    )
    assert not AgentFixRun.no_workspace_objects.exists()


def test_scoped_mcp_launch_rejects_mixed_and_duplicate_hidden_keys_first(
    user, workspace, environment, both_failing
):
    _hold_back(environment, [HELD])

    with pytest.raises(APIExecutionError) as both_hidden:
        _launch_via_mcp(
            user,
            workspace,
            both_failing,
            CODING_AGENT_SCOPES,
            targets=[HELD],
            protected=[HELD],
        )
    with pytest.raises(APIExecutionError) as both_missing:
        _launch_via_mcp(
            user,
            workspace,
            both_failing,
            CODING_AGENT_SCOPES,
            targets=["no_such_key"],
            protected=["no_such_key"],
        )
    assert (both_hidden.value.status_code, both_hidden.value.data) == (
        400,
        GENERIC_UNKNOWN_BODY,
    )
    assert (both_hidden.value.status_code, both_hidden.value.data) == (
        both_missing.value.status_code,
        both_missing.value.data,
    )

    with pytest.raises(APIExecutionError) as mixed_hidden:
        _launch_via_mcp(
            user, workspace, both_failing, CODING_AGENT_SCOPES, targets=[SEEN, HELD]
        )
    with pytest.raises(APIExecutionError) as mixed_missing:
        _launch_via_mcp(
            user,
            workspace,
            both_failing,
            CODING_AGENT_SCOPES,
            targets=[SEEN, "no_such_key"],
        )
    assert (mixed_hidden.value.status_code, mixed_hidden.value.data) == (
        400,
        GENERIC_UNKNOWN_BODY,
    )
    assert (mixed_hidden.value.status_code, mixed_hidden.value.data) == (
        mixed_missing.value.status_code,
        mixed_missing.value.data,
    )
    assert not AgentFixRun.no_workspace_objects.exists()


def test_scoped_mcp_launch_allows_readable_target_and_enforces_readable_set(
    user, workspace, environment, both_failing
):
    _hold_back(environment, [HELD])

    with pytest.raises(HostedHarnessError) as empty_readable:
        launch_fix_run(
            both_failing,
            target_scenario_keys=[SEEN],
            surfaces=[Surface.PROMPT],
            locked_paths=[],
            budget_usd=5.0,
            max_minutes=30,
            user=user,
            readable=frozenset(),
        )
    assert (empty_readable.value.code, empty_readable.value.status_code) == (
        "fix_targets_unknown",
        400,
    )
    assert empty_readable.value.message == GENERIC_UNKNOWN_MESSAGE
    assert not AgentFixRun.no_workspace_objects.exists()

    # Unrestricted caller still receives the missing key name in the message.
    with pytest.raises(HostedHarnessError) as unrestricted_missing:
        launch_fix_run(
            both_failing,
            target_scenario_keys=["never-played"],
            surfaces=[Surface.PROMPT],
            locked_paths=[],
            budget_usd=5.0,
            max_minutes=30,
            user=user,
        )
    assert (
        unrestricted_missing.value.code,
        unrestricted_missing.value.status_code,
    ) == ("fix_targets_unknown", 400)
    assert "never-played" in unrestricted_missing.value.message

    # Scoped MCP launch on a readable failing key succeeds without leaking HELD.
    created = _launch_via_mcp(
        user, workspace, both_failing, CODING_AGENT_SCOPES, targets=[SEEN]
    )
    assert HELD not in json.dumps(created, default=str)
    fix_run = AgentFixRun.no_workspace_objects.get(id=created["id"])
    assert fix_run.request["target_scenario_keys"] == [SEEN]
