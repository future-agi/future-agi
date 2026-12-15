"""Regression tests for Falcon docs execution isolation, voice phone dispatcher
retry/timeout, public GitHub compare credentials, legacy agent binding, and
builder spend ledger accumulation across process restarts."""

from __future__ import annotations

import asyncio
import threading
import uuid
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from channels.db import database_sync_to_async

from ai_tools.base import ToolContext
from ai_tools.tools.docs.search_docs import SearchDocsTool
from ee.falcon_ai.agent import AgentLoop
from ee.voice.temporal.types.phone_number_dispatcher import (
    PhoneNumberRequest,
)
from ee.voice.temporal.workflows.call_execution_workflow import CallExecutionWorkflow
from ee.voice.temporal.workflows.phone_number_dispatcher_workflow import (
    PhoneNumberDispatcherWorkflow,
)
from simulate.models import (
    AgentDefinition,
    AgentVersion,
    HarnessAgentVersionRuntime,
    HostedHarnessJob,
)
from simulate.services import harness_github
from simulate.services.harness_agent_versions import (
    CreationCheck,
    CredentialSet,
    SubmittedCredentials,
    ensure_environment_agent,
)
from simulate.services.harness_provider import _builds_connected_agent
from simulate.services.harness_versioning import nudges
from simulate.services.hosted_harness_gateway import (
    _record_harness_spend,
)
from simulate.temporal.types.activities import AcquireAndSignalPhoneNumbersBatchOutput

# ---------------------------------------------------------------------------
# 1. Docs tool network I/O must not occupy the shared DB executor
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_docs_tool_does_not_block_db_executor_for_other_org():
    """Holding org A docs lookup must not block org B database_sync_to_async."""
    docs_entered = threading.Event()
    release_docs = threading.Event()
    docs_thread_id: int | None = None
    db_thread_id: int | None = None

    def slow_docs_call(tool_name, arguments):
        nonlocal docs_thread_id
        docs_thread_id = threading.get_ident()
        docs_entered.set()
        release_docs.wait(timeout=5)
        return '{"results": [{"title": "Datasets", "path": "docs/datasets.mdx", "snippet": "Add rows."}]}'

    @database_sync_to_async
    def org_b_db_work():
        nonlocal db_thread_id
        db_thread_id = threading.get_ident()
        return "org_b_saved"

    agent = object.__new__(AgentLoop)
    agent.tool_context = ToolContext(
        organization=MagicMock(id=uuid.uuid4()),
        user=MagicMock(id=uuid.uuid4(), pk=1),
        workspace=None,
        interactive_falcon_socket=False,
    )
    tool = SearchDocsTool()

    with patch(
        "ai_tools.tools.docs.search_docs.call_docs_agent",
        side_effect=slow_docs_call,
    ):
        docs_task = asyncio.create_task(
            agent._execute_tool(tool, {"query": "How do I add a dataset row?"})
        )
        # Wait until org A is blocked inside the docs HTTP call.
        await asyncio.wait_for(asyncio.to_thread(docs_entered.wait, 5), timeout=6)
        assert docs_entered.is_set()

        try:
            # Org B must complete its DB executor work while org A is still held.
            result_b = await asyncio.wait_for(org_b_db_work(), timeout=1.5)
            assert result_b == "org_b_saved"
            assert docs_thread_id is not None
            assert db_thread_id is not None
            assert docs_thread_id != db_thread_id
        finally:
            release_docs.set()
            res_a = await asyncio.wait_for(docs_task, timeout=5)
            assert not res_a.is_error


# ---------------------------------------------------------------------------
# 2. Voice phone number dispatcher re-queues failed grants + bounded wait
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_dispatcher_requeues_failed_phone_grant_to_head():
    """A failed grant in acquire_and_signal_phone_numbers_batch is re-queued."""
    with (
        patch("temporalio.workflow.now", return_value=datetime.now(UTC)),
        patch("temporalio.workflow.logger", MagicMock()),
        patch("temporalio.workflow.sleep", new_callable=AsyncMock),
        patch(
            "temporalio.workflow.execute_activity", new_callable=AsyncMock
        ) as mock_exec,
        patch("temporalio.workflow.start_activity", MagicMock()),
        patch(
            "temporalio.workflow.info", return_value=MagicMock(workflow_id="disp-wf")
        ),
        patch("temporalio.workflow.patched", return_value=True),
    ):
        mock_exec.return_value = AcquireAndSignalPhoneNumbersBatchOutput(
            success_count=0,
            failed_count=1,
            failed_call_ids=["call-1"],
            successful_grants={},
        )
        dispatcher = PhoneNumberDispatcherWorkflow()
        dispatcher._state.app_limit = 2
        dispatcher._state.org_limit = 2
        req = PhoneNumberRequest(
            call_id="call-1",
            org_id="org-1",
            workflow_id="wf-call-1",
            call_direction="outbound",
        )
        dispatcher._state.pending_queue = [req]
        dispatcher._state.pending_count = 1
        dispatcher._process_pending_requests()
        assert len(dispatcher._pending_grants) == 1

        await dispatcher._signal_grants_batch()

        assert "call-1" not in dispatcher._state.active_phone_numbers
        queued_ids = [r.call_id for r in dispatcher._state.pending_queue]
        assert queued_ids == ["call-1"]
        assert dispatcher._state.pending_count == 1


@pytest.mark.asyncio
async def test_call_execution_workflow_times_out_when_phone_never_granted():
    """CallExecutionWorkflow fails cleanly when phone grant never arrives."""
    from simulate.temporal.types.activities import (
        CheckBalanceOutput,
    )
    from simulate.temporal.types.call_execution import CallExecutionInput

    wf = CallExecutionWorkflow()
    inp = CallExecutionInput(
        call_id="call-timeout-1",
        org_id="org-1",
        workspace_id="ws-1",
        test_workflow_id="parent-wf-1",
        test_execution_id="exec-1",
    )

    async def fake_execute_activity(name, *args, **kwargs):
        if name in ("prepare_call", "prepare_call_execution"):
            return MagicMock(
                success=True,
                is_outbound=True,
                connection_type="sip",
                metadata={},
                error=None,
            )
        if name == "check_call_balance":
            return CheckBalanceOutput(sufficient=True)
        if name == "request_call_slot":
            wf._slot_granted = True
            return None
        if name == "request_phone_number_slot":
            return None
        return None

    async def fake_wait_condition(predicate, timeout=None):
        if predicate():
            return
        if timeout is None:
            raise AssertionError(
                "wait_condition called without timeout for phone grant"
            )
        raise TimeoutError()

    with (
        patch("temporalio.workflow.logger", MagicMock()),
        patch(
            "temporalio.workflow.info", return_value=MagicMock(workflow_id="call-wf-1")
        ),
        patch("temporalio.workflow.patched", return_value=True),
        patch(
            "temporalio.workflow.execute_activity", side_effect=fake_execute_activity
        ),
        patch("temporalio.workflow.start_activity", MagicMock()),
        patch("temporalio.workflow.wait_condition", side_effect=fake_wait_condition),
        patch.object(
            wf, "_fail", new_callable=AsyncMock, return_value=MagicMock(status="FAILED")
        ) as mock_fail,
    ):
        result = await wf.run(inp)
        assert result.status == "FAILED"
        mock_fail.assert_awaited_once()
        assert "timed out" in mock_fail.call_args.args[1].lower()


# ---------------------------------------------------------------------------
# 3. Public GitHub compare in nudges uses allow_public and surfaces not_connected
# ---------------------------------------------------------------------------


def test_nudges_github_files_public_without_connection_does_not_return_github_error(
    settings,
):
    """Public compare works anonymously when fallback is unset, and surfaces not_connected."""
    settings.GITHUB_APP_FALLBACK_INSTALLATION_ID = ""
    base = MagicMock(
        source={"repository": "owner/public-repo", "commit_sha": "a" * 40},
        agent_payload={"source_access": {"visibility": "public"}},
    )
    new = MagicMock(
        source={"repository": "owner/public-repo", "commit_sha": "b" * 40},
        agent_payload={"source_access": {"visibility": "public"}},
    )

    captured_allow_public: list[bool] = []

    def fake_read_credential(org_id, ws_id=None, *, allow_public=False):
        captured_allow_public.append(allow_public)
        from contextlib import nullcontext

        return nullcontext(
            harness_github.ReadCredential(anonymous_public=True)
            if allow_public
            else harness_github.NO_CREDENTIAL
        )

    with (
        patch(
            "simulate.services.harness_versioning.nudges.cache.get", return_value=None
        ),
        patch("simulate.services.harness_versioning.nudges.cache.set"),
        patch(
            "simulate.services.harness_github.read_credential",
            side_effect=fake_read_credential,
        ),
        patch(
            "simulate.services.harness_github.github_get",
            return_value=harness_github.GitHubResponse(
                "ok",
                body={
                    "status": "ahead",
                    "files": [
                        {
                            "filename": "agent.py",
                            "status": "modified",
                            "additions": 1,
                            "deletions": 0,
                            "patch": "@@ -1 +1 @@\n-a\n+b\n",
                        }
                    ],
                },
            ),
        ),
    ):
        unavailable, files, truncated, inverted = nudges._github_files(
            base, new, organization_id=uuid.uuid4(), workspace_id=uuid.uuid4()
        )
        assert captured_allow_public == [True]
        assert unavailable is None
        assert len(files) == 1

    # Also verify not_connected is never folded into github_error.
    with (
        patch(
            "simulate.services.harness_versioning.nudges.cache.get", return_value=None
        ),
        patch(
            "simulate.services.harness_github.read_credential",
            side_effect=lambda *a, **kw: __import__("contextlib").nullcontext(
                harness_github.NO_CREDENTIAL
            ),
        ),
        patch(
            "simulate.services.harness_github.github_get",
            return_value=harness_github.GitHubResponse("not_connected"),
        ),
    ):
        unavailable2, _, _, _ = nudges._github_files(
            base, new, organization_id=uuid.uuid4(), workspace_id=uuid.uuid4()
        )
        assert unavailable2 == "not_connected"


# ---------------------------------------------------------------------------
# 4. Non-environment agents stay on connected-agent path
# ---------------------------------------------------------------------------


@pytest.mark.django_db
def test_non_environment_agents_stay_on_connected_agent_path(organization, workspace):
    org = organization
    ws = workspace

    # Variant A: legacy-only runtime (not environment-owned) stays on connected path
    legacy_def = AgentDefinition.objects.create(
        organization=org,
        workspace=ws,
        agent_name="legacy-agent",
        agent_type="text",
        inbound=True,
    )
    legacy_ver = AgentVersion.objects.create(
        organization=org,
        agent_definition=legacy_def,
        version_number=1,
        commit_message="init",
    )
    HarnessAgentVersionRuntime.no_workspace_objects.create(
        organization=org,
        agent_definition=legacy_def,
        agent_version=legacy_ver,
        source_kind=HarnessAgentVersionRuntime.SourceKind.GITHUB,
        source={"repository": "org/a", "commit_sha": "a" * 40},
        preflight_status=HarnessAgentVersionRuntime.PreflightStatus.LEGACY,
        credential_names=["OPENAI_API_KEY"],
        agent_payload={"source_access": {"installation_id": "111"}},
    )

    payload_a = {
        "source": {"kind": "github", "repository": "org/b", "ref": "main"},
        "agent": {"connector": "auto", "config": {}},
        "metadata": {"agent_definition_id": str(legacy_def.id)},
    }
    assert _builds_connected_agent(org, ws, payload_a) is True

    # Variant B: no side row at all stays on connected path and binds existing version
    bare_def = AgentDefinition.objects.create(
        organization=org,
        workspace=ws,
        agent_name="bare-agent",
        agent_type="text",
        inbound=True,
    )
    bare_ver = AgentVersion.objects.create(
        organization=org,
        agent_definition=bare_def,
        version_number=1,
        commit_message="init",
    )
    payload_b = {
        "source": {"kind": "github", "repository": "org/b", "ref": "main"},
        "agent": {"connector": "auto", "config": {}},
        "metadata": {"agent_definition_id": str(bare_def.id)},
    }
    assert _builds_connected_agent(org, ws, payload_b) is True

    job_b = HostedHarnessJob.no_workspace_objects.create(
        organization=org,
        workspace=ws,
        run_id=uuid.uuid4(),
        idempotency_key=f"idem-{uuid.uuid4()}",
        request_digest="sha256:" + "0" * 64,
        schema_version="futureagi.harness-job.v1",
        seed=0,
        scenario_count=1,
        artifact_level="full",
        max_artifact_bytes=1024,
        deadline_at=datetime.now(UTC) + timedelta(hours=1),
        payload=payload_b,
        state=HostedHarnessJob.State.QUEUED,
    )
    bound_ver = ensure_environment_agent(
        job_b,
        submitted=SubmittedCredentials(
            secret_set=CredentialSet(env={"OPENAI_API_KEY": "sk-test-secret"}),
            provider_secrets={},
        ),
        check=CreationCheck(
            report={"ok": True}, required_variable_names=["OPENAI_API_KEY"]
        ),
    )
    job_b.refresh_from_db()
    assert bound_ver.id == bare_ver.id
    assert job_b.payload["metadata"]["agent_definition_owner"] == "connected"
    assert job_b.payload["metadata"]["agent_definition_id"] == str(bare_def.id)
    assert job_b.payload["agent"]["secret_refs"] == {}
    assert not HarnessAgentVersionRuntime.no_workspace_objects.filter(
        agent_definition=bare_def
    ).exists()

    # Variant C: environment-owned agent returns False
    env_def = AgentDefinition.objects.create(
        organization=org,
        workspace=ws,
        agent_name="env-agent",
        agent_type="text",
        inbound=True,
    )
    env_ver = AgentVersion.objects.create(
        organization=org,
        agent_definition=env_def,
        version_number=1,
        commit_message="init",
    )
    HarnessAgentVersionRuntime.no_workspace_objects.create(
        organization=org,
        agent_definition=env_def,
        agent_version=env_ver,
        source_kind=HarnessAgentVersionRuntime.SourceKind.GITHUB,
        source={"repository": "org/env", "commit_sha": "b" * 40},
        preflight_status=HarnessAgentVersionRuntime.PreflightStatus.PASSED,
        credential_names=["OPENAI_API_KEY"],
        agent_payload={"definition_owner": "environment"},
    )
    payload_c = {
        "source": {"kind": "github", "repository": "org/env", "ref": "main"},
        "agent": {"connector": "auto", "config": {}},
        "metadata": {"agent_definition_id": str(env_def.id)},
    }
    assert _builds_connected_agent(org, ws, payload_c) is False


# ---------------------------------------------------------------------------
# 5. _record_harness_spend preserves earlier process spend across restarts
# ---------------------------------------------------------------------------


@pytest.mark.django_db
def test_record_harness_spend_accumulates_across_builder_chat_restarts(
    organization, workspace
):
    org = organization
    ws = workspace
    job = HostedHarnessJob.no_workspace_objects.create(
        organization=org,
        workspace=ws,
        run_id=uuid.uuid4(),
        idempotency_key=f"idem-{uuid.uuid4()}",
        request_digest="sha256:" + "0" * 64,
        schema_version="futureagi.harness-job.v1",
        seed=0,
        scenario_count=1,
        artifact_level="full",
        max_artifact_bytes=1024,
        deadline_at=datetime.now(UTC) + timedelta(hours=1),
        payload={"metadata": {}},
        state=HostedHarnessJob.State.RUNNING,
    )

    ledger_a = {
        "total_usd": 5.0,
        "unpriced_turns": 0,
        "stages": [
            {
                "stage": "builder",
                "model": "claude-sonnet-4-5",
                "input_tokens": 1000,
                "output_tokens": 200,
                "cost_usd": 5.0,
            }
        ],
    }
    ledger_b1 = {
        "total_usd": 1.0,
        "unpriced_turns": 0,
        "stages": [
            {
                "stage": "builder",
                "model": "claude-sonnet-4-5",
                "input_tokens": 200,
                "output_tokens": 50,
                "cost_usd": 1.0,
            }
        ],
    }
    ledger_b2 = {
        "total_usd": 6.0,
        "unpriced_turns": 0,
        "stages": [
            {
                "stage": "builder",
                "model": "claude-sonnet-4-5",
                "input_tokens": 1500,
                "output_tokens": 300,
                "cost_usd": 6.0,
            }
        ],
    }

    assert _record_harness_spend(job, 1, builder=ledger_a) is True
    assert _record_harness_spend(job, 1, builder=ledger_b1) is True
    assert _record_harness_spend(job, 1, builder=ledger_b2) is True

    job.refresh_from_db()
    spend = job.payload["metadata"]["harness_spend"]
    assert spend["total_usd"] == pytest.approx(11.0)
    attempt1 = spend["attempts"]["1"]
    assert attempt1["total_usd"] == pytest.approx(11.0)
    stages = attempt1["stages"]
    assert sum(s["input_tokens"] for s in stages) == 2500
    assert sum(s["output_tokens"] for s in stages) == 500
    # Stage names must be unique so billing prices every stage cleanly.
    stage_names = [s["stage"] for s in stages]
    assert len(stage_names) == len(set(stage_names))
