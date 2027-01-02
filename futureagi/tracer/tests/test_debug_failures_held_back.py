"""Debug failures as an MCP sign-in granted only a coding agent's tools reads it: none of
the run's held-back calls, by any tool it holds."""

import json
import uuid
from types import SimpleNamespace

import pytest

from mcp_server.api_executor import DjangoAPIExecutor, MCPRequestContext
from mcp_server.generated_registry import registry
from mcp_server.mcp_app import _parse_oauth_scopes
from simulate.models import Scenarios
from simulate.models.hosted_harness import (
    HostedHarnessExecution,
    HostedHarnessJob,
    HostedHarnessScenario,
)
from simulate.models.test_execution import CallExecution
from simulate.selectors.held_back import (
    CODING_AGENT_TOOL_GROUPS,
    HELD_BACK_METADATA_KEY,
)
from tracer.services.simulation_investigation import simulation_evidence_page
from tracer.services.trace_investigation import (
    canonical_wire_result_digest,
    claim_due_investigations,
    publish_investigation,
)
from tracer.tests.test_simulation_investigation import (
    _execution,
    _failure_result,
    _hosted_run,
)

pytestmark = [
    pytest.mark.django_db,
    pytest.mark.usefixtures("_debug_failures_readable"),
]

executor = DjangoAPIExecutor()
EPOCH_ONLY = frozenset({"epoch"})
# Every tool a coding agent's sign-in holds, each checked to read no case its environment
# holds back: Epoch reads hide them (hidden_epoch, hidden_launch_options), the brief and
# verdict never name them, debug failures leaves their calls out (below), and the
# evidence-import and issue-Epoch reads leave out the cases added as them
# (simulate/tests/test_agent_fix_outside.py CHECKED_READS). A new tool in these groups
# fails here until it is checked too.
CHECKED_TOOLS = {
    "whoami",
    "list_workspaces",
    "get_workspace",
    "get_debug_failures",
    "run_debug_failures",
    "list_evidence_imports",
    "create_evidence_import",
    "get_evidence_import",
    "get_evidence_import_case",
    "draft_evidence_import",
    "add_evidence_import_cases",
    "discard_evidence_import",
    "get_epoch_launch_options",
    "list_epochs",
    "get_epoch",
    "launch_epoch",
    "stop_epoch",
    "retry_epoch",
    "get_epoch_coding_agent_brief",
    "submit_epoch_attempt",
    "get_epoch_attempt_verdict",
    "get_epoch_candidate_patch",
    "make_epoch_candidate_default",
    "open_epoch_candidate_pull_request",
    "get_issue_epoch_plan",
    "list_issue_epochs",
    "start_issue_epoch",
    "get_issue_epoch",
    "run_issue_epoch",
    "stop_issue_epoch",
}


def test_every_tool_a_coding_agent_signs_in_with_was_checked():
    held = {tool.name for tool in registry.list_by_groups(CODING_AGENT_TOOL_GROUPS)}

    assert held == CHECKED_TOOLS


@pytest.fixture
def run(organization, workspace):
    """A run of an environment with two failed calls, each on its own case and each
    with a published Debug failures report that quotes it."""
    scenario = Scenarios.objects.create(
        name="Refund",
        source="Refund policy",
        organization=organization,
        workspace=workspace,
    )
    execution, held_call = _execution(
        organization, workspace, scenario, "run", CallExecution.CallStatus.FAILED
    )
    seen_call = CallExecution.objects.create(
        test_execution=execution,
        scenario=scenario,
        status=CallExecution.CallStatus.FAILED,
        call_summary="seen",
    )
    held_case = _hosted_run(organization, workspace, execution)
    seen_case = HostedHarnessScenario.no_workspace_objects.create(
        job=held_case.job,
        scenario_key="seen-case",
        use_case="Book a ride",
        sub_goals=["exact_greeting"],
        tests="the agent books a ride",
    )
    job = HostedHarnessJob.no_workspace_objects.get(test_execution=execution)
    for index, (call, case) in enumerate(
        ((held_call, held_case), (seen_call, seen_case))
    ):
        HostedHarnessExecution.no_workspace_objects.create(
            job=job,
            source_scenario=case,
            execution_key=f"e{index}",
            trial_index=0,
            call_execution=call,
        )
    return SimpleNamespace(
        execution=execution,
        held_call=held_call,
        seen_call=seen_call,
        held_key=held_case.scenario_key,
    )


def _words(call_id, run):
    return "HELD-CALL-WORDS" if call_id == str(run.held_call.id) else "seen words"


def _published(run, context):
    """Debug failures requested through the tool, and each call's report published."""
    _call(run, "run_debug_failures", context)
    for claim in claim_due_investigations(
        worker_id="test-worker", engine_version="omega-v1", limit=2
    )["claims"]:
        page = simulation_evidence_page(
            attempt_id=claim["attempt_id"], lease_token=claim["lease_token"], cursor=0
        )
        call_id = page["calls"][0]["call_execution_id"]
        call = CallExecution.objects.get(id=call_id)
        result = _failure_result(claim, call)
        result["evidence_receipts"][0]["excerpt"] = _words(call_id, run)
        result["findings"][0]["statement"] = _words(call_id, run)
        result["result_digest"] = canonical_wire_result_digest(result)
        publish_investigation(
            idempotency_key=str(claim["attempt_id"]),
            lease_token=claim["lease_token"],
            result=result,
            wire_result_digest=result["result_digest"],
        )


def _call(run, tool, context):
    return executor.execute_sync(
        registry.get(tool), {"test_execution_id": str(run.execution.id)}, context
    )


def _context(user, workspace, scopes):
    return MCPRequestContext(user, user.organization, workspace, oauth_scopes=scopes)


def _holds_back(run, held, seen):
    """The run's environment holds ``held`` back from a coding agent and shows it
    ``seen``, as its held-back set records them."""
    environment = HostedHarnessJob.no_workspace_objects.get(
        test_execution=run.execution
    ).environment
    HostedHarnessJob.no_workspace_objects.filter(id=environment.id).update(
        payload={
            **environment.payload,
            "metadata": {
                **(environment.payload.get("metadata") or {}),
                HELD_BACK_METADATA_KEY: {
                    "suite_version_id": str(uuid.uuid4()),
                    "scenario_keys": list(held),
                    "seen_keys": list(seen),
                },
            },
        }
    )


@pytest.fixture
def held_back(run):
    """The run's environment holds back the first call's case."""
    _holds_back(run, [run.held_key], ["seen-case"])


@pytest.mark.parametrize("tool", ["get_debug_failures", "run_debug_failures"])
def test_a_coding_agent_sign_in_reads_no_held_back_call(
    user, workspace, run, held_back, tool
):
    _published(run, _context(user, workspace, None))

    full = json.dumps(_call(run, tool, _context(user, workspace, None)), default=str)
    shown = json.dumps(
        _call(run, tool, _context(user, workspace, EPOCH_ONLY)), default=str
    )

    # The full read names both calls: the hidden one is really there to leave out.
    assert str(run.held_call.id) in full and "HELD-CALL-WORDS" in full
    assert str(run.held_call.id) not in shown
    assert "HELD-CALL-WORDS" not in shown
    assert str(run.seen_call.id) in shown and "seen words" in shown


def test_the_real_grant_reads_no_call_of_an_environment_that_holds_none_back(
    user, workspace, run
):
    """With no held-back set nothing can be held back, so a coding agent's sign-in, with
    the groups its access token grants, reads no call of the run at all."""
    _published(run, _context(user, workspace, None))
    grant = _parse_oauth_scopes(["epoch", "context"])

    shown = json.dumps(
        _call(run, "get_debug_failures", _context(user, workspace, grant)),
        default=str,
    )

    assert str(run.seen_call.id) not in shown and "seen words" not in shown
    assert str(run.held_call.id) not in shown


def test_a_full_sign_in_and_a_session_read_every_call(
    auth_client, user, workspace, run, held_back
):
    _published(run, _context(user, workspace, None))
    wider = frozenset({"epoch", "observability"})

    for read in (
        json.dumps(_call(run, "get_debug_failures", _context(user, workspace, wider))),
        json.dumps(
            auth_client.get(
                f"/simulate/test-executions/{run.execution.id}/debug-analysis/"
            ).json()
        ),
    ):
        assert str(run.held_call.id) in read and "HELD-CALL-WORDS" in read
