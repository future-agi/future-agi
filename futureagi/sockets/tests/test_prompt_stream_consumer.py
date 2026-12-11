"""Unit tests for PromptStreamConsumer (all TH-5944).

Focus areas:
- Close-code constants match the FE cross-side contract.
- `_resolve_workspace_and_org` — the single access gate:
    - missing `workspace_id` → NOT_FOUND
    - malformed UUID (raises Django `ValidationError`) → NOT_FOUND
    - workspace absent / inactive → NOT_FOUND
    - workspace exists but user has no access → PERMISSION_DENIED
    - happy path returns (workspace, org_id) and does NOT close the socket
- `execute_template_async` — cross-workspace-org defensive check → PERMISSION_DENIED.

Any refactor that regresses the multi-org bug should fail one of these.

Tests are sync + `asyncio.run(...)` on the async methods so they run in any
pytest env without depending on the pytest-asyncio plugin registration.
"""

import asyncio
from unittest.mock import AsyncMock, MagicMock

import pytest
from asgiref.sync import sync_to_async
from django.core.exceptions import ValidationError

from accounts.authentication import WORKSPACE_WRITE_DENIED
from accounts.services.credential_generation import (
    CREDENTIAL_GENERATION_SCOPE_KEY,
    SignInState,
)
from sockets.membership import MEMBERSHIP_CHANGED_EVENT, SIGN_IN_CHANGED_FIELD
from sockets.prompt_stream_consumer import (
    WS_CLOSE_CODE_NOT_FOUND,
    WS_CLOSE_CODE_PERMISSION_DENIED,
    WS_CLOSE_CODE_UNAUTHENTICATED,
    PromptStreamConsumer,
)


@pytest.fixture(autouse=True)
def bypass_database_connection_management(monkeypatch):
    """The Workspace ORM calls are mocked; no real DB connection is needed."""
    monkeypatch.setattr(
        "sockets.workspace_access.database_sync_to_async", sync_to_async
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


def test_frame_checked_while_a_notice_arrives_is_checked_again_before_sending():
    consumer = PromptStreamConsumer()
    consumer.scope = {"type": "websocket"}
    consumer.base_send = AsyncMock()
    frame_checks = []

    async def run():
        notice_checking = asyncio.Event()
        release = asyncio.Event()
        handlers = []

        async def check(*, inbound):
            if inbound:
                # The notice's own check, which reads the sign-in after commit.
                notice_checking.set()
                await release.wait()
                return False
            frame_checks.append(inbound)
            if len(frame_checks) == 1:
                # This frame's first check is in flight when the notice arrives.
                notice = {
                    "type": MEMBERSHIP_CHANGED_EVENT,
                    "organization_id": None,
                    SIGN_IN_CHANGED_FIELD: True,
                }
                handlers.append(
                    asyncio.create_task(consumer.membership_changed(notice))
                )
                await notice_checking.wait()
                return True
            # The check that begins after the notice finds the sign-in ended.
            return False

        consumer._guard.ensure_live = check
        await consumer.send_json({"type": "chunk", "text": "synthetic"})
        release.set()
        await handlers[0]

    asyncio.run(run())

    assert len(frame_checks) == 2
    consumer.base_send.assert_not_awaited()


SIGN_IN_NOTICE = {
    "type": MEMBERSHIP_CHANGED_EVENT,
    "organization_id": None,
    SIGN_IN_CHANGED_FIELD: True,
}


def _signed_in_socket(monkeypatch, state):
    """A socket opened with an ordinary sign-in, as JWTAuthMiddleware records
    it; each read of the sign-in finds ``read.return_value``."""
    read = MagicMock(return_value=state)
    monkeypatch.setattr("sockets.saml_guard.database_sync_to_async", sync_to_async)
    monkeypatch.setattr("sockets.saml_guard.ordinary_sign_in_state", read)
    consumer = PromptStreamConsumer()
    consumer.scope = {
        "type": "websocket",
        "user": MagicMock(is_authenticated=True, pk="synthetic-user"),
        "auth_scope": None,
        "auth_token_id": "synthetic-row",
        CREDENTIAL_GENERATION_SCOPE_KEY: 0,
    }
    consumer.base_send = AsyncMock()
    consumer.channel_layer = AsyncMock()
    consumer.channel_name = "synthetic-channel"
    return consumer, read


def _close_codes(consumer):
    return [
        call.args[0].get("code")
        for call in consumer.base_send.await_args_list
        if call.args[0]["type"] == "websocket.close"
    ]


def test_a_socket_refused_at_connect_sends_no_second_close(monkeypatch):
    consumer, read = _signed_in_socket(monkeypatch, SignInState.CURRENT)

    async def refuse(socket):
        # As refuse_marked_socket does: accept, then close through base_send.
        await socket.accept()
        await socket.base_send({"type": "websocket.close", "code": 4002})
        return True

    monkeypatch.setattr("sockets.prompt_stream_consumer.mark_socket", AsyncMock())
    monkeypatch.setattr("sockets.prompt_stream_consumer.refuse_marked_socket", refuse)
    consumer._socket_organization = AsyncMock(return_value=None)

    async def run():
        await consumer.connect()
        # The sign-in ends after the refusal. Nothing that follows may close
        # the socket again: a notice, a frame or a push.
        read.return_value = SignInState.ENDED
        await consumer.membership_changed(SIGN_IN_NOTICE)
        await consumer.receive_json({"type": "synthetic_probe"})
        await consumer.send_json({"type": "chunk", "text": "synthetic"})

    asyncio.run(run())

    assert _close_codes(consumer) == [4002]
    consumer.channel_layer.group_add.assert_not_awaited()


def test_an_ended_sign_in_sends_its_one_close(monkeypatch):
    consumer, _ = _signed_in_socket(monkeypatch, SignInState.ENDED)

    async def run():
        await consumer.membership_changed(SIGN_IN_NOTICE)
        # A second notice, a frame and a push after the close send nothing.
        await consumer.membership_changed(SIGN_IN_NOTICE)
        await consumer.receive_json({"type": "synthetic_probe"})
        await consumer.send_json({"type": "chunk", "text": "synthetic"})

    asyncio.run(run())

    assert _close_codes(consumer) == [WS_CLOSE_CODE_UNAUTHENTICATED]
    sent = [call.args[0]["type"] for call in consumer.base_send.await_args_list]
    assert sent == ["websocket.close"]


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
    """The single-gate model derives org from the workspace. If a client passes
    a template_id belonging to a different org (spoof), the defensive check
    must close 4003 before running.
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

    consumer.close.assert_awaited_with(code=WS_CLOSE_CODE_PERMISSION_DENIED)
    # An error frame explaining the mismatch was sent before the close.
    frame_payloads = [c.args[0] for c in consumer.send_json.await_args_list]
    assert any(
        p.get("type") == "error" and "organization" in p.get("message", "").lower()
        for p in frame_payloads
    )


def test_execute_template_rejects_template_from_a_different_workspace_same_org(
    monkeypatch,
):
    """Same org, different workspace must ALSO be rejected once the template
    has a workspace_id — org-only scoping let this leak through pre-fix.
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

    consumer.close.assert_awaited_with(code=WS_CLOSE_CODE_PERMISSION_DENIED)
    frame_payloads = [c.args[0] for c in consumer.send_json.await_args_list]
    assert any(
        p.get("type") == "error"
        and "does not belong to the selected workspace" in p.get("message", "")
        for p in frame_payloads
    )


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
    execution.save.assert_called_once_with()
    assert execution.variable_names == {"name": ["changed"]}
    consumer.close.assert_not_awaited()
    assert _error_frames(consumer) == []


_PROMPT_TOOLS = [
    pytest.param(
        "improve_prompt_async",
        "execute_improve_prompt_async",
        {"original_prompt": "Say hi", "improvement_suggestions": "Be brief"},
        {"improve_id": "improve_1"},
        id="improve_prompt",
    ),
    pytest.param(
        "generate_prompt_async",
        "execute_generate_prompt_async",
        {"description": "A greeter"},
        {"generation_id": "generate_1"},
        id="generate_prompt",
    ),
]


@pytest.mark.parametrize(
    ("runner_name", "method_name", "payload", "correlation"), _PROMPT_TOOLS
)
def test_viewer_cannot_improve_or_generate_a_prompt(
    monkeypatch, runner_name, method_name, payload, correlation
):
    consumer = _make_write_check_consumer(monkeypatch, can_write=False)
    runner = AsyncMock()
    monkeypatch.setattr(f"sockets.prompt_stream_consumer.{runner_name}", runner)
    (run_id,) = correlation.values()

    asyncio.run(getattr(consumer, method_name)(payload, run_id))

    runner.assert_not_awaited()
    consumer.close.assert_awaited_once_with(code=WS_CLOSE_CODE_PERMISSION_DENIED)
    assert _error_frames(consumer) == [
        {
            "type": "error",
            "message": WORKSPACE_WRITE_DENIED,
            "session_uuid": "sess-1",
            **correlation,
        }
    ]


@pytest.mark.parametrize(
    ("runner_name", "method_name", "payload", "correlation"), _PROMPT_TOOLS
)
def test_member_can_improve_or_generate_a_prompt(
    monkeypatch, runner_name, method_name, payload, correlation
):
    consumer = _make_write_check_consumer(monkeypatch, can_write=True)
    runner = AsyncMock()
    monkeypatch.setattr(f"sockets.prompt_stream_consumer.{runner_name}", runner)
    (run_id,) = correlation.values()

    asyncio.run(getattr(consumer, method_name)(payload, run_id))

    runner.assert_awaited_once()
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
    consumer.close.assert_awaited_once_with(code=WS_CLOSE_CODE_PERMISSION_DENIED)
    assert _error_frames(consumer) == [
        {
            "type": "error",
            "message": "Template does not belong to the selected workspace.",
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
    execution.save.assert_called_once_with()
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
    consumer.close.assert_awaited_once_with(code=WS_CLOSE_CODE_PERMISSION_DENIED)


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
