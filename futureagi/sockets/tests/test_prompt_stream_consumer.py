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
    """A legacy/org-wide template (workspace_id=None) should run from any
    workspace within its own org — only the org-level check applies.
    """
    consumer = _make_consumer(workspace_id="ws-b")
    consumer.user.can_access_workspace = MagicMock(return_value=True)

    workspace_obj = MagicMock(id="ws-b", organization_id="org-a")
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
# improve_prompt — column placeholders resolve only after the workspace gate,
# within the workspace and organization the gate resolved.
# ---------------------------------------------------------------------------

_IMPROVE_CONTENT = {
    "original_prompt": "Use {{column-id}}",
    "improvement_suggestions": "Be concise",
    "user_id": "user-1",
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


def test_handle_improve_prompt_leaves_placeholders_to_the_gated_run(monkeypatch):
    calls = []
    _record_improve_path(monkeypatch, calls)
    consumer = _make_consumer(workspace_id="ws-a")
    scheduled = []
    consumer._create_task = scheduled.append

    asyncio.run(
        consumer.handle_improve_prompt(
            {"existing_prompt": "Use {{column-id}}", "improvement_requirements": "x"}
        )
    )
    for coroutine in scheduled:
        coroutine.close()

    assert len(scheduled) == 1
    assert calls == []


def test_improve_prompt_resolves_placeholders_with_the_gates_scope(monkeypatch):
    calls = []
    _record_improve_path(monkeypatch, calls)
    consumer = _make_consumer(workspace_id="00000000-0000-0000-0000-000000000000")
    consumer._make_ws_manager = MagicMock(return_value="ws-manager")
    workspace_obj = MagicMock(id="ws-a", organization_id="org-a")

    def fetch_workspace(**kwargs):
        calls.append(("fetch",))
        return workspace_obj

    def can_access(workspace):
        calls.append(("access",))
        return True

    consumer.user.can_access_workspace = MagicMock(side_effect=can_access)
    monkeypatch.setattr(
        "sockets.prompt_stream_consumer.Workspace.objects.get", fetch_workspace
    )

    asyncio.run(consumer.execute_improve_prompt_async(_IMPROVE_CONTENT, "improve_1"))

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
    consumer.user.can_access_workspace = MagicMock(return_value=can_access)
    monkeypatch.setattr(
        "sockets.prompt_stream_consumer.Workspace.objects.get",
        lambda **kwargs: MagicMock(id="ws-a", organization_id="org-a"),
    )

    asyncio.run(consumer.execute_improve_prompt_async(_IMPROVE_CONTENT, "improve_1"))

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
