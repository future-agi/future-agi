"""Unit tests for PromptStreamConsumer (all TH-5944).

Focus areas:
- Close-code constants match the FE cross-side contract.
- `_resolve_workspace_and_org` — the single access gate:
    - missing `workspace_id` → NOT_FOUND
    - malformed UUID (raises Django `ValidationError`) → NOT_FOUND
    - workspace absent / inactive → NOT_FOUND
    - workspace exists but user has no access → PERMISSION_DENIED
    - happy path returns (workspace, org_id) and does NOT close the socket
- `execute_template_async` — uniform NOT_FOUND refusal for missing, other-org,
  and other-workspace templates.
- `execute_improve_prompt_async` — EE optimization entitlement check matching
  REST → PERMISSION_DENIED.

Any refactor that regresses the multi-org bug should fail one of these.

Tests are sync + `asyncio.run(...)` on the async methods so they run in any
pytest env without depending on the pytest-asyncio plugin registration.
"""

import asyncio
from collections.abc import Callable
from unittest.mock import AsyncMock, MagicMock

import pytest
from asgiref.sync import sync_to_async
from django.core.exceptions import ValidationError

from accounts.authentication import WORKSPACE_WRITE_DENIED
from sockets.org_scope import organization_2fa_allowed
from sockets.prompt_stream_consumer import (
    TEMPLATE_NOT_FOUND_MESSAGE,
    WS_CLOSE_CODE_NOT_FOUND,
    WS_CLOSE_CODE_PERMISSION_DENIED,
    WS_CLOSE_CODE_UNAUTHENTICATED,
    PromptStreamConsumer,
)
from tfc.capabilities.service import CapabilityDecision
from tfc.capabilities.tests.optimization_fixtures import (
    optimization_license as optimization_license,
)
from tfc.ee_gating import EEFeature, FeatureUnavailable
from tfc.licensing.types import DenialReason, DeploymentLocation


@pytest.fixture(autouse=True)
def bypass_database_connection_management(monkeypatch):
    """The Workspace ORM calls are mocked; no real DB connection is needed."""
    monkeypatch.setattr(
        "sockets.workspace_access.database_sync_to_async", sync_to_async
    )
    monkeypatch.setattr(
        "sockets.workspace_access.check_socket_org_2fa",
        sync_to_async(organization_2fa_allowed),
    )
    monkeypatch.setattr(
        "sockets.prompt_stream_consumer.database_sync_to_async", sync_to_async
    )


def _make_consumer(workspace_id=None, user=None):
    consumer = PromptStreamConsumer()
    consumer.scope = {"type": "websocket"}
    consumer.session_uuid = "sess-1"
    consumer.workspace_id = workspace_id
    consumer.user = user or MagicMock()
    consumer.send_json = AsyncMock()
    consumer.close = AsyncMock()
    return consumer


# ---------------------------------------------------------------------------
# Close-code contract — pinned BE-side. The FE test at
# frontend/src/sections/workbench/createPrompt/__tests__/ws-close-codes.test.js
# physically reads THIS file at test time and asserts the numeric values
# match its own `WS_CLOSE_CODES` constant, so drift on either side breaks CI.
# If you change these numbers, change the FE mirror too and re-run both suites.
# ---------------------------------------------------------------------------


def test_close_code_constants_match_the_ws_contract():
    assert WS_CLOSE_CODE_UNAUTHENTICATED == 4001
    assert WS_CLOSE_CODE_PERMISSION_DENIED == 4003
    assert WS_CLOSE_CODE_NOT_FOUND == 4004


# ---------------------------------------------------------------------------
# _resolve_workspace_and_org — the single access gate
# ---------------------------------------------------------------------------


def test_resolve_returns_none_when_workspace_id_missing():
    consumer = _make_consumer(workspace_id=None)
    workspace, org_id = asyncio.run(consumer._resolve_workspace_and_org())
    assert (workspace, org_id) == (None, None)
    consumer.close.assert_awaited_once_with(code=WS_CLOSE_CODE_NOT_FOUND)
    err_frame = consumer.send_json.await_args.args[0]
    assert err_frame["type"] == "error"
    assert "workspace_id" in err_frame["message"].lower()


def test_resolve_returns_none_when_workspace_id_is_malformed_uuid(monkeypatch):
    """Django `UUIDField.to_python` raises ``ValidationError`` — not ``ValueError``.

    If the except clause forgets ValidationError the socket hangs on any bad
    query string, so pin it explicitly.
    """
    consumer = _make_consumer(workspace_id="not-a-uuid")

    def _raise_validation_error(*args, **kwargs):
        raise ValidationError("bad uuid")

    monkeypatch.setattr(
        "sockets.prompt_stream_consumer.Workspace.objects.get",
        _raise_validation_error,
    )
    workspace, org_id = asyncio.run(consumer._resolve_workspace_and_org())
    assert (workspace, org_id) == (None, None)
    consumer.close.assert_awaited_once_with(code=WS_CLOSE_CODE_NOT_FOUND)


def test_resolve_returns_none_when_workspace_does_not_exist(monkeypatch):
    from sockets.prompt_stream_consumer import Workspace

    consumer = _make_consumer(workspace_id="00000000-0000-0000-0000-000000000000")

    def _raise_dne(*args, **kwargs):
        raise Workspace.DoesNotExist()

    monkeypatch.setattr(
        "sockets.prompt_stream_consumer.Workspace.objects.get", _raise_dne
    )
    workspace, org_id = asyncio.run(consumer._resolve_workspace_and_org())
    assert (workspace, org_id) == (None, None)
    consumer.close.assert_awaited_once_with(code=WS_CLOSE_CODE_NOT_FOUND)


def test_resolve_returns_none_when_user_has_no_workspace_access(monkeypatch):
    consumer = _make_consumer(workspace_id="00000000-0000-0000-0000-000000000000")
    consumer.user.can_access_workspace = MagicMock(return_value=False)

    workspace_obj = MagicMock(organization_id="org-a")
    monkeypatch.setattr(
        "sockets.prompt_stream_consumer.Workspace.objects.get",
        lambda **kw: workspace_obj,
    )

    workspace, org_id = asyncio.run(consumer._resolve_workspace_and_org())
    assert (workspace, org_id) == (None, None)
    consumer.close.assert_awaited_once_with(code=WS_CLOSE_CODE_PERMISSION_DENIED)


def test_resolve_happy_path_pins_org_and_does_not_close(monkeypatch):
    consumer = _make_consumer(workspace_id="00000000-0000-0000-0000-000000000000")
    consumer.user.can_access_workspace = MagicMock(return_value=True)

    workspace_obj = MagicMock(organization_id="org-a")
    monkeypatch.setattr(
        "sockets.prompt_stream_consumer.Workspace.objects.get",
        lambda **kw: workspace_obj,
    )

    workspace, org_id = asyncio.run(consumer._resolve_workspace_and_org())
    assert workspace is workspace_obj
    assert org_id == "org-a"
    consumer.close.assert_not_awaited()


# ---------------------------------------------------------------------------
# execute_template_async — cross-workspace-org defensive check
# ---------------------------------------------------------------------------


def test_execute_template_rejects_template_from_a_different_org(monkeypatch):
    """The single-gate model derives org from the workspace. A template from
    another org gets the same uniform refusal as a missing template.
    """
    consumer = _make_consumer(workspace_id="00000000-0000-0000-0000-000000000000")
    consumer.user.can_access_workspace = MagicMock(return_value=True)

    workspace_obj = MagicMock(id="ws-a", organization_id="org-a")
    # workspace_id=None so this exercises the org-fallback branch, not the
    # workspace-match branch below.
    template_obj = MagicMock(workspace_id=None, organization_id="org-b")

    monkeypatch.setattr(
        "sockets.prompt_stream_consumer.Workspace.objects.get",
        lambda **kw: workspace_obj,
    )
    monkeypatch.setattr(
        "sockets.prompt_stream_consumer.PromptTemplate.objects.get",
        lambda **kw: template_obj,
    )

    asyncio.run(
        consumer.execute_template_async(content={"version": 1}, template_id="tmpl-1")
    )

    consumer.close.assert_awaited_once_with(code=WS_CLOSE_CODE_NOT_FOUND)
    assert _error_frames(consumer) == [
        {
            "type": "error",
            "message": TEMPLATE_NOT_FOUND_MESSAGE,
            "session_uuid": "sess-1",
            "template_id": "tmpl-1",
        }
    ]


def test_execute_template_rejects_template_from_a_different_workspace_same_org(
    monkeypatch,
):
    """Same org, different workspace must ALSO be rejected with the uniform
    template refusal once the template has a workspace_id.
    """
    consumer = _make_consumer(workspace_id="ws-b")
    consumer.user.can_access_workspace = MagicMock(return_value=True)

    workspace_obj = MagicMock(id="ws-b", organization_id="org-a")
    template_obj = MagicMock(workspace_id="ws-a", organization_id="org-a")

    monkeypatch.setattr(
        "sockets.prompt_stream_consumer.Workspace.objects.get",
        lambda **kw: workspace_obj,
    )
    monkeypatch.setattr(
        "sockets.prompt_stream_consumer.PromptTemplate.objects.get",
        lambda **kw: template_obj,
    )

    asyncio.run(
        consumer.execute_template_async(content={"version": 1}, template_id="tmpl-1")
    )

    consumer.close.assert_awaited_once_with(code=WS_CLOSE_CODE_NOT_FOUND)
    assert _error_frames(consumer) == [
        {
            "type": "error",
            "message": TEMPLATE_NOT_FOUND_MESSAGE,
            "session_uuid": "sess-1",
            "template_id": "tmpl-1",
        }
    ]


def test_execute_template_allows_null_workspace_template_in_same_org(monkeypatch):
    """A legacy/org-wide template (workspace_id=None) runs from its own org's
    default workspace, where the REST views list it too.
    """
    consumer = _make_consumer(workspace_id="ws-b")
    consumer.user.can_access_workspace = MagicMock(return_value=True)

    workspace_obj = MagicMock(id="ws-b", organization_id="org-a", is_default=True)
    template_obj = MagicMock(workspace_id=None, organization_id="org-a")

    monkeypatch.setattr(
        "sockets.prompt_stream_consumer.Workspace.objects.get",
        lambda **kw: workspace_obj,
    )
    monkeypatch.setattr(
        "sockets.prompt_stream_consumer.PromptTemplate.objects.get",
        lambda **kw: template_obj,
    )

    asyncio.run(
        consumer.execute_template_async(content={"version": 1}, template_id="tmpl-1")
    )

    # Should proceed past the access checks (it'll fail later on PromptVersion
    # lookup since that isn't mocked here, but it must NOT be closed for
    # permission reasons).
    for call in consumer.close.await_args_list:
        assert call.kwargs.get("code") != WS_CLOSE_CODE_PERMISSION_DENIED


# ---------------------------------------------------------------------------
# Write access — every execute path saves shared rows or calls a model, so a
# read-only member (Viewer) is refused, as on the REST endpoints.
# ---------------------------------------------------------------------------


def _make_write_check_consumer(
    monkeypatch, *, can_write, auth_scope=None, is_default=False
):
    """A consumer whose run would get all the way to the runner if allowed."""
    consumer = _make_consumer(workspace_id="ws-a")
    if auth_scope is not None:
        consumer.scope["auth_scope"] = auth_scope
    consumer.channel_name = "test-channel"
    consumer.channel_layer = None
    consumer.user.can_access_workspace = MagicMock(return_value=True)
    consumer.user.can_write_to_workspace = MagicMock(return_value=can_write)

    workspace_obj = MagicMock(id="ws-a", organization_id="org-a", is_default=is_default)
    monkeypatch.setattr(
        "sockets.prompt_stream_consumer.Workspace.objects.get",
        lambda **kw: workspace_obj,
    )
    monkeypatch.setattr(
        "sockets.prompt_stream_consumer.WebSocketDirectManager", MagicMock()
    )
    return consumer


def _patch_template_run(monkeypatch, *, template_workspace_id="ws-a"):
    template_obj = MagicMock(
        workspace_id=template_workspace_id, organization_id="org-a"
    )
    execution = MagicMock(variable_names={"name": ["saved"]})
    run_template = AsyncMock()
    monkeypatch.setattr(
        "sockets.prompt_stream_consumer.PromptTemplate.objects.get",
        lambda **kw: template_obj,
    )
    monkeypatch.setattr(
        "sockets.prompt_stream_consumer.PromptVersion.objects.get",
        MagicMock(return_value=execution),
    )
    monkeypatch.setattr(
        "sockets.prompt_stream_consumer.run_template_async", run_template
    )
    return execution, run_template


def _error_frames(consumer):
    return [
        c.args[0]
        for c in consumer.send_json.await_args_list
        if c.args[0].get("type") == "error"
    ]


_RUN_CONTENT = {"version": "v1", "variable_names": {"name": ["changed"]}}


def test_viewer_cannot_run_a_template(monkeypatch):
    consumer = _make_write_check_consumer(monkeypatch, can_write=False)
    execution, run_template = _patch_template_run(monkeypatch)

    asyncio.run(
        consumer.execute_template_async(content=_RUN_CONTENT, template_id="tmpl-1")
    )

    run_template.assert_not_awaited()
    execution.save.assert_not_called()
    assert execution.variable_names == {"name": ["saved"]}
    consumer.close.assert_awaited_once_with(code=WS_CLOSE_CODE_PERMISSION_DENIED)
    assert _error_frames(consumer) == [
        {
            "type": "error",
            "message": WORKSPACE_WRITE_DENIED,
            "session_uuid": "sess-1",
            "template_id": "tmpl-1",
        }
    ]


def test_viewer_signed_in_through_an_org_bound_session_cannot_run_a_template(
    monkeypatch,
):
    """The socket only accepts a signed-in user's token; an org-bound (SAML)
    session is the only scoped credential it sees, and it carries no role of
    its own, so the user's workspace role still decides."""
    consumer = _make_write_check_consumer(
        monkeypatch, can_write=False, auth_scope=MagicMock(org_id="org-a")
    )
    execution, run_template = _patch_template_run(monkeypatch)

    asyncio.run(
        consumer.execute_template_async(content=_RUN_CONTENT, template_id="tmpl-1")
    )

    run_template.assert_not_awaited()
    execution.save.assert_not_called()
    consumer.close.assert_awaited_once_with(code=WS_CLOSE_CODE_PERMISSION_DENIED)


def test_member_can_run_a_template(monkeypatch):
    consumer = _make_write_check_consumer(monkeypatch, can_write=True)
    execution, run_template = _patch_template_run(monkeypatch)

    asyncio.run(
        consumer.execute_template_async(content=_RUN_CONTENT, template_id="tmpl-1")
    )

    run_template.assert_awaited_once()
    assert run_template.await_args.kwargs["execution"] is execution
    execution.save.assert_called_once_with(
        update_fields=["variable_names", "updated_at"]
    )
    assert execution.variable_names == {"name": ["changed"]}
    consumer.close.assert_not_awaited()
    assert _error_frames(consumer) == []


_PROMPT_TOOLS = [
    pytest.param(
        "improve_prompt_async",
        "handle_improve_prompt",
        {"existing_prompt": "Say hi", "improvement_requirements": "Be brief"},
        "improve_id",
        id="improve_prompt",
    ),
    pytest.param(
        "generate_prompt_async",
        "handle_generate_prompt",
        {"statement": "A greeter"},
        "generation_id",
        id="generate_prompt",
    ),
]


async def _await_direct_jobs(consumer):
    tasks = [job.task for job in consumer._direct_jobs.values() if job.task is not None]
    if tasks:
        await asyncio.gather(*tasks)


@pytest.mark.parametrize(
    ("runner_name", "method_name", "payload", "id_key"), _PROMPT_TOOLS
)
def test_viewer_cannot_improve_or_generate_a_prompt(
    monkeypatch, runner_name, method_name, payload, id_key
):
    consumer = _make_write_check_consumer(monkeypatch, can_write=False)
    consumer.user.id = "user-1"
    runner = AsyncMock()
    monkeypatch.setattr(f"sockets.prompt_stream_consumer.{runner_name}", runner)

    asyncio.run(getattr(consumer, method_name)(payload))

    runner.assert_not_awaited()
    assert not consumer._direct_jobs
    consumer.close.assert_awaited_once_with(code=WS_CLOSE_CODE_PERMISSION_DENIED)
    errors = _error_frames(consumer)
    assert len(errors) == 1
    assert errors[0]["type"] == "error"
    assert errors[0]["message"] == WORKSPACE_WRITE_DENIED
    assert errors[0]["session_uuid"] == "sess-1"
    assert errors[0][id_key]


@pytest.mark.parametrize(
    ("runner_name", "method_name", "payload", "id_key"), _PROMPT_TOOLS
)
def test_member_can_improve_or_generate_a_prompt(
    monkeypatch: pytest.MonkeyPatch,
    runner_name: str,
    method_name: str,
    payload: dict[str, str],
    id_key: str,
    optimization_license: Callable[[bool], None],
) -> None:
    optimization_license(False)
    consumer = _make_write_check_consumer(monkeypatch, can_write=True)
    consumer.user.id = "user-1"
    consumer._renew_workspace = AsyncMock(return_value=True)
    runner = AsyncMock()
    monkeypatch.setattr(f"sockets.prompt_stream_consumer.{runner_name}", runner)

    async def scenario() -> None:
        await getattr(consumer, method_name)(payload)
        await _await_direct_jobs(consumer)

    asyncio.run(scenario())

    runner.assert_awaited_once()
    assert id_key in runner.await_args.kwargs
    consumer.close.assert_not_awaited()
    assert _error_frames(consumer) == []


# ---------------------------------------------------------------------------
# Templates with no workspace belong to the organization's default workspace,
# as in the REST views; other workspaces of the org cannot run them.
# ---------------------------------------------------------------------------


def test_template_without_workspace_is_refused_from_a_non_default_workspace(
    monkeypatch,
):
    consumer = _make_write_check_consumer(monkeypatch, can_write=True, is_default=False)
    execution, run_template = _patch_template_run(
        monkeypatch, template_workspace_id=None
    )

    asyncio.run(
        consumer.execute_template_async(content=_RUN_CONTENT, template_id="tmpl-1")
    )

    run_template.assert_not_awaited()
    execution.save.assert_not_called()
    assert execution.variable_names == {"name": ["saved"]}
    consumer.close.assert_awaited_once_with(code=WS_CLOSE_CODE_NOT_FOUND)
    assert _error_frames(consumer) == [
        {
            "type": "error",
            "message": TEMPLATE_NOT_FOUND_MESSAGE,
            "session_uuid": "sess-1",
            "template_id": "tmpl-1",
        }
    ]


def test_template_without_workspace_runs_from_the_default_workspace(monkeypatch):
    consumer = _make_write_check_consumer(monkeypatch, can_write=True, is_default=True)
    execution, run_template = _patch_template_run(
        monkeypatch, template_workspace_id=None
    )

    asyncio.run(
        consumer.execute_template_async(content=_RUN_CONTENT, template_id="tmpl-1")
    )

    run_template.assert_awaited_once()
    execution.save.assert_called_once_with(
        update_fields=["variable_names", "updated_at"]
    )
    consumer.close.assert_not_awaited()
    assert _error_frames(consumer) == []


@pytest.mark.parametrize("is_default", [False, True])
def test_template_in_another_workspace_is_refused_even_from_the_default_workspace(
    monkeypatch, is_default
):
    consumer = _make_write_check_consumer(
        monkeypatch, can_write=True, is_default=is_default
    )
    execution, run_template = _patch_template_run(
        monkeypatch, template_workspace_id="ws-other"
    )

    asyncio.run(
        consumer.execute_template_async(content=_RUN_CONTENT, template_id="tmpl-1")
    )

    run_template.assert_not_awaited()
    execution.save.assert_not_called()
    consumer.close.assert_awaited_once_with(code=WS_CLOSE_CODE_NOT_FOUND)
    assert _error_frames(consumer) == [
        {
            "type": "error",
            "message": TEMPLATE_NOT_FOUND_MESSAGE,
            "session_uuid": "sess-1",
            "template_id": "tmpl-1",
        }
    ]


# ---------------------------------------------------------------------------
# improve_prompt — column placeholders resolve only after the workspace gate,
# within the workspace and organization the gate resolved.
# ---------------------------------------------------------------------------

_IMPROVE_CONTENT = {
    "existing_prompt": "Use {{column-id}}",
    "improvement_requirements": "Be concise",
}


def _record_improve_path(monkeypatch, calls):
    async def fake_replace(prompt, workspace, organization_id):
        calls.append(("replace", prompt, workspace, organization_id))
        return "resolved prompt"

    async def fake_improve(**kwargs):
        calls.append(("improve", kwargs))

    monkeypatch.setattr(
        "sockets.prompt_stream_consumer.replace_ids_with_column_name_async",
        fake_replace,
    )
    monkeypatch.setattr(
        "sockets.prompt_stream_consumer.improve_prompt_async", fake_improve
    )
    monkeypatch.setattr(
        "sockets.prompt_stream_consumer.check_ee_feature", lambda *_, **__: None
    )


def test_handle_improve_prompt_leaves_placeholders_to_the_gated_run(monkeypatch):
    calls = []
    _record_improve_path(monkeypatch, calls)
    consumer = _make_write_check_consumer(monkeypatch, can_write=True)
    consumer.user.id = "user-1"
    consumer._renew_workspace = AsyncMock(return_value=True)

    async def scenario():
        await consumer.handle_improve_prompt(_IMPROVE_CONTENT)
        assert len(consumer._direct_jobs) == 1
        assert calls == []
        for job in tuple(consumer._direct_jobs.values()):
            if job.task is not None:
                job.task.cancel()
                await asyncio.gather(job.task, return_exceptions=True)

    asyncio.run(scenario())


def test_improve_prompt_resolves_placeholders_with_the_gates_scope(monkeypatch):
    calls = []
    _record_improve_path(monkeypatch, calls)
    consumer = _make_consumer(workspace_id="00000000-0000-0000-0000-000000000000")
    consumer.user.id = "user-1"
    consumer._renew_workspace = AsyncMock(return_value=True)
    consumer._make_ws_manager = MagicMock(return_value=MagicMock())
    workspace_obj = MagicMock(id="ws-a", organization_id="org-a")

    def fetch_workspace(**kwargs):
        calls.append(("fetch",))
        return workspace_obj

    def can_access(workspace):
        calls.append(("access",))
        return True

    consumer.user.can_access_workspace = MagicMock(side_effect=can_access)
    consumer.user.can_write_to_workspace = MagicMock(return_value=True)
    monkeypatch.setattr(
        "sockets.prompt_stream_consumer.Workspace.objects.get", fetch_workspace
    )

    async def scenario():
        await consumer.handle_improve_prompt(_IMPROVE_CONTENT)
        await _await_direct_jobs(consumer)

    asyncio.run(scenario())

    assert [call[0] for call in calls] == ["fetch", "access", "replace", "improve"]
    assert calls[2] == ("replace", "Use {{column-id}}", workspace_obj, "org-a")
    improve_kwargs = calls[3][1]
    assert improve_kwargs["original_prompt"] == "resolved prompt"
    assert improve_kwargs["workspace"] is workspace_obj
    assert improve_kwargs["organization_id"] == "org-a"
    consumer.close.assert_not_awaited()


@pytest.mark.parametrize(
    "workspace_id, can_access, close_code",
    [
        (None, True, WS_CLOSE_CODE_NOT_FOUND),
        (
            "00000000-0000-0000-0000-000000000000",
            False,
            WS_CLOSE_CODE_PERMISSION_DENIED,
        ),
    ],
)
def test_improve_prompt_resolves_nothing_when_the_gate_refuses(
    monkeypatch, workspace_id, can_access, close_code
):
    calls = []
    _record_improve_path(monkeypatch, calls)
    consumer = _make_consumer(workspace_id=workspace_id)
    consumer.user.id = "user-1"
    consumer.user.can_access_workspace = MagicMock(return_value=can_access)
    monkeypatch.setattr(
        "sockets.prompt_stream_consumer.Workspace.objects.get",
        lambda **kwargs: MagicMock(id="ws-a", organization_id="org-a"),
    )

    asyncio.run(consumer.handle_improve_prompt(_IMPROVE_CONTENT))

    assert calls == []
    consumer.close.assert_awaited_once_with(code=close_code)


# ---------------------------------------------------------------------------
# Disconnect — a run keeps going (and saves its output) when the socket drops;
# only a revoked SAML session cancels it.
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("revoked", [False, True])
def test_disconnect_cancels_runs_only_for_a_revoked_session(revoked):
    async def scenario():
        consumer = _make_consumer()
        consumer._guard.revoked = revoked
        run = consumer._create_task(asyncio.sleep(60))
        await consumer.disconnect(1006)
        await asyncio.sleep(0)
        cancelled = run.cancelled()
        run.cancel()
        return cancelled

    assert asyncio.run(scenario()) is revoked


# ---------------------------------------------------------------------------
# Uniform run_template refusals & improve_prompt optimization entitlement
# ---------------------------------------------------------------------------


def test_run_template_refusals_are_uniform_across_missing_and_other_scope_templates(
    monkeypatch,
):
    """Missing, malformed, other-org, and other-workspace templates all emit
    the exact same error frame and close code."""
    from sockets.prompt_stream_consumer import PromptTemplate

    def _missing(**_kw):
        raise PromptTemplate.DoesNotExist()

    def _malformed(**_kw):
        raise ValidationError("bad uuid")

    cases = [
        ("missing", False, _missing),
        ("malformed-uuid", False, _malformed),
        (
            "other-org-legacy",
            True,
            lambda **_kw: MagicMock(workspace_id=None, organization_id="org-b"),
        ),
        (
            "other-org-scoped",
            True,
            lambda **_kw: MagicMock(workspace_id="ws-other", organization_id="org-b"),
        ),
        (
            "other-org-same-workspace-id",
            True,
            lambda **_kw: MagicMock(workspace_id="ws-a", organization_id="org-b"),
        ),
        (
            "other-workspace-same-org",
            True,
            lambda **_kw: MagicMock(workspace_id="ws-other", organization_id="org-a"),
        ),
        (
            "null-workspace-non-default",
            False,
            lambda **_kw: MagicMock(workspace_id=None, organization_id="org-a"),
        ),
    ]

    outcomes = set()
    for name, is_default, lookup in cases:
        consumer = _make_write_check_consumer(
            monkeypatch, can_write=True, is_default=is_default
        )
        execution, run_template = _patch_template_run(monkeypatch)
        monkeypatch.setattr(
            "sockets.prompt_stream_consumer.PromptTemplate.objects.get", lookup
        )

        asyncio.run(
            consumer.execute_template_async(content=_RUN_CONTENT, template_id="tmpl-1")
        )

        run_template.assert_not_awaited()
        execution.save.assert_not_called()
        consumer.close.assert_awaited_once_with(code=WS_CLOSE_CODE_NOT_FOUND)
        frames = _error_frames(consumer)
        assert frames == [
            {
                "type": "error",
                "message": TEMPLATE_NOT_FOUND_MESSAGE,
                "session_uuid": "sess-1",
                "template_id": "tmpl-1",
            }
        ], name
        close_code = consumer.close.await_args.kwargs["code"]
        outcomes.add((close_code, tuple(sorted(frames[0].items()))))

    assert len(outcomes) == 1


@pytest.fixture
def cloud_plan(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("tfc.capabilities.service.is_configured", lambda: True)
    monkeypatch.setattr(
        "tfc.capabilities.service.get_deployment_location",
        lambda: DeploymentLocation.CLOUD,
    )


@pytest.mark.usefixtures("cloud_plan")
def test_improve_prompt_enforces_optimization_entitlement(monkeypatch):
    consumer = _make_write_check_consumer(monkeypatch, can_write=True)
    consumer.user.id = "user-1"
    runner = AsyncMock()
    monkeypatch.setattr("sockets.prompt_stream_consumer.improve_prompt_async", runner)
    detail = "Optimization is not available on your current plan."
    check = MagicMock(
        side_effect=FeatureUnavailable(EEFeature.OPTIMIZATION, detail=detail)
    )
    monkeypatch.setattr("sockets.prompt_stream_consumer.check_ee_feature", check)

    asyncio.run(
        consumer.handle_improve_prompt(
            {"existing_prompt": "Say hi", "improvement_requirements": "Be brief"}
        )
    )

    check.assert_called_once_with(EEFeature.OPTIMIZATION, org_id="org-a")
    runner.assert_not_awaited()
    assert not consumer._direct_jobs
    consumer.close.assert_awaited_once_with(code=WS_CLOSE_CODE_PERMISSION_DENIED)
    errors = _error_frames(consumer)
    assert len(errors) == 1
    assert errors[0]["type"] == "error"
    assert errors[0]["message"] == detail
    assert errors[0]["session_uuid"] == "sess-1"
    assert errors[0]["improve_id"].startswith("improve_")


@pytest.mark.usefixtures("cloud_plan")
def test_improve_prompt_allows_entitled_member_and_checks_derived_org(monkeypatch):
    consumer = _make_write_check_consumer(monkeypatch, can_write=True)
    consumer.user.id = "user-1"
    consumer._renew_workspace = AsyncMock(return_value=True)
    runner = AsyncMock()
    monkeypatch.setattr("sockets.prompt_stream_consumer.improve_prompt_async", runner)
    check = MagicMock(return_value=None)
    monkeypatch.setattr("sockets.prompt_stream_consumer.check_ee_feature", check)

    async def scenario():
        await consumer.handle_improve_prompt(
            {"existing_prompt": "Say hi", "improvement_requirements": "Be brief"}
        )
        await _await_direct_jobs(consumer)

    asyncio.run(scenario())

    check.assert_called_once_with(EEFeature.OPTIMIZATION, org_id="org-a")
    runner.assert_awaited_once()
    consumer.close.assert_not_awaited()
    assert _error_frames(consumer) == []


@pytest.mark.usefixtures("cloud_plan")
def test_handle_improve_prompt_denies_unentitled_org_through_ee_gating(monkeypatch):
    consumer = _make_write_check_consumer(monkeypatch, can_write=True)
    consumer.user.id = "user-1"
    runner = AsyncMock()
    monkeypatch.setattr("sockets.prompt_stream_consumer.improve_prompt_async", runner)
    monkeypatch.setattr(
        "sockets.prompt_stream_consumer.replace_ids_with_column_name_async",
        AsyncMock(side_effect=lambda prompt, *_args: prompt),
    )
    monkeypatch.setattr("tfc.capabilities.service.is_configured", lambda: True)
    service_check = MagicMock(
        return_value=CapabilityDecision(
            allowed=False,
            feature_id="optimization",
            reason_code=DenialReason.PLAN_FEATURE_MISSING.value,
        )
    )
    monkeypatch.setattr("tfc.capabilities.service.check", service_check)

    asyncio.run(
        consumer.handle_improve_prompt(
            {
                "existing_prompt": "Say hi",
                "improvement_requirements": "Be brief",
            }
        )
    )

    service_check.assert_called_once_with("optimization", org_id="org-a")
    runner.assert_not_awaited()
    assert not consumer._direct_jobs
    consumer.close.assert_awaited_once_with(code=WS_CLOSE_CODE_PERMISSION_DENIED)
    frames = [c.args[0] for c in consumer.send_json.await_args_list]
    assert [f["type"] for f in frames] == ["error"]
    assert frames[0]["message"] == "Optimization isn't included in your plan."
    assert frames[0]["session_uuid"] == "sess-1"
    assert frames[0]["improve_id"].startswith("improve_")


def test_generate_prompt_does_not_check_optimization_entitlement(monkeypatch):
    consumer = _make_write_check_consumer(monkeypatch, can_write=True)
    consumer.user.id = "user-1"
    consumer._renew_workspace = AsyncMock(return_value=True)
    runner = AsyncMock()
    monkeypatch.setattr("sockets.prompt_stream_consumer.generate_prompt_async", runner)
    check = MagicMock(side_effect=AssertionError("should not be called"))
    monkeypatch.setattr("sockets.prompt_stream_consumer.check_ee_feature", check)

    async def scenario():
        await consumer.handle_generate_prompt({"statement": "A greeter"})
        await _await_direct_jobs(consumer)

    asyncio.run(scenario())

    check.assert_not_called()
    runner.assert_awaited_once()
    consumer.close.assert_not_awaited()
    assert _error_frames(consumer) == []
