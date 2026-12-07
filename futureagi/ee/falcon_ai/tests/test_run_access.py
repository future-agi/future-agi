"""A running Falcon agent keeps checking the user's access.

A run goes on after its client disconnects, as it always has. Before each
tool batch or cluster-analysis step, and before its answer is saved, the run
checks the user's access: through the socket's own checks while the socket is
open, and by reading the database once it has closed. When access has ended
every run of the socket stops and nothing is saved, while the spend is still
billed. A check that cannot complete stops only the run that asked.
"""

import asyncio
import uuid
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from asgiref.sync import async_to_sync, sync_to_async
from django.db import OperationalError
from django.utils import timezone

from accounts.models.auth_token import AuthToken, AuthTokenOrigin, AuthTokenType
from accounts.models.organization_membership import OrganizationMembership
from accounts.models.user import User
from accounts.models.workspace import Workspace, WorkspaceMembership
from ee.falcon_ai.consumers import FalconAIConsumer
from ee.falcon_ai.models import Message
from ee.falcon_ai.tests.test_workspace_memories import _conversation, _member
from saml2_auth.models import SAMLMetadataModel
from sockets.membership import MEMBERSHIP_CLOSE_CODE

pytestmark = pytest.mark.django_db(transaction=True)

ANSWER = "synthetic answer"
PARTIAL = "synthetic partial answer"
EARLIER_DIAGNOSIS = "Earlier completed root cause."
NEW_DIAGNOSIS = "Auth pool exhaustion causes the timeout."
# Every way the user's access to the socket's workspace can end.
ACCESS_CHANGES = [
    "account_deactivated",
    "member_removed",
    "workspace_access_removed",
    "workspace_deactivated",
]


def _open_socket(member, **scope):
    """Run the socket handshake for ``member`` with no workspace in the URL.

    The sign-in and membership guards are the real ones; only the transport is
    a stand-in. ``scope`` adds entries, such as a SAML sign-in's.
    """
    consumer = FalconAIConsumer()
    consumer.scope = {
        "type": "websocket",
        "query_string": b"",
        "user": member,
        **scope,
    }
    consumer.accept = AsyncMock()
    consumer.close = AsyncMock()
    consumer.channel_layer = AsyncMock()
    consumer.channel_name = "synthetic-channel"
    with patch("ee.falcon_ai.consumers.check_ee_feature"):
        async_to_sync(consumer.connect)()
    consumer.accept.assert_called_once()
    consumer.close.assert_not_called()
    return consumer


def _end_access(change, member, organization, workspace):
    """Apply one of ``ACCESS_CHANGES``."""
    if change == "account_deactivated":
        User.objects.filter(pk=member.pk).update(is_active=False)
    elif change == "member_removed":
        OrganizationMembership.no_workspace_objects.filter(
            user=member, organization=organization
        ).update(is_active=False)
    elif change == "workspace_access_removed":
        WorkspaceMembership.no_workspace_objects.filter(
            user=member, workspace=workspace
        ).update(is_active=False)
    elif change == "workspace_deactivated":
        Workspace.no_workspace_objects.filter(id=workspace.id).update(is_active=False)
    else:
        raise AssertionError(f"unknown change {change!r}")


def _saved_answers(conversation):
    return list(
        Message.no_workspace_objects.filter(
            conversation=conversation, role="assistant"
        ).values_list("content", flat=True)
    )


def _saml_sign_in(member, organization):
    """An active SAML credential for ``member``, and the scope it gives."""
    idp = SAMLMetadataModel.objects.create(
        organization=organization,
        identity_type=SAMLMetadataModel.IDENTITY_OKTA,
        relay_state=f"synthetic-relay-{uuid.uuid4().hex}",
        is_enabled=True,
    )
    token = AuthToken.objects.create(
        user=member,
        auth_type=AuthTokenType.ACCESS,
        auth_origin=AuthTokenOrigin.SAML,
        scoped_organization=organization,
        origin_idp=idp,
        # A new identity provider starts at generation 1.
        origin_idp_generation=1,
        last_used_at=timezone.now(),
        is_active=True,
    )
    scope = {
        "auth_scope": SimpleNamespace(org_id=organization.id),
        "auth_token_id": token.id,
    }
    return token, scope


def _update_credential(token, **values):
    AuthToken.objects.filter(id=token.id).update(**values)


def _credential_last_used_at(token):
    return AuthToken.objects.get(id=token.id).last_used_at


def _run_turn(
    consumer,
    conversation,
    agent_run,
    *,
    after_run=None,
    on_frame=None,
    tokens=(0, 0),
    partial=PARTIAL,
):
    """Run one turn through the consumer, ``agent_run`` standing in for the
    agent loop's ``run``.

    ``after_run``, when given, is awaited once the run has finished, inside
    the event loop. ``on_frame``, when given, is awaited with each frame as it
    is delivered. ``tokens`` are the input and output tokens the run has used
    and ``partial`` the text it has written, which a stopped run bills and
    saves. Returns the frame types delivered and the stream statuses
    recorded.
    """

    async def deliver(frame, **kwargs):
        if on_frame is not None:
            await on_frame(frame)

    delivered = AsyncMock(side_effect=deliver)

    async def run():
        await consumer._start_agent_run(
            consumer._run_agent(str(conversation.id), "synthetic question", None)
        )
        if after_run is not None:
            await after_run()

    allowed = SimpleNamespace(allowed=True, reason="")
    with (
        patch("ee.falcon_ai.consumers.check_usage", return_value=allowed),
        patch("ee.falcon_ai.consumers.StreamBuffer") as stream_buffer,
        patch("ee.falcon_ai.consumers.AgentLoop") as agent_loop,
        patch(
            "channels.generic.websocket.AsyncJsonWebsocketConsumer.send_json",
            delivered,
        ),
    ):
        agent = agent_loop.return_value
        agent.run = agent_run
        # What a stopped run would save as its partial answer.
        agent.partial_content = partial
        agent.assistant_message_id = str(uuid.uuid4())
        agent.partial_tool_calls = []
        agent.mode = "general"
        # The tokens a stopped run would bill.
        agent.total_input_tokens, agent.total_output_tokens = tokens
        agent.llm_client = SimpleNamespace(_gateway_cost=0)
        asyncio.run(run())
    sent = [call.args[0]["type"] for call in delivered.await_args_list]
    statuses = [
        call.args[0] for call in stream_buffer.return_value.set_status.call_args_list
    ]
    return sent, statuses


def _tool_turn(
    consumer,
    conversation,
    *,
    step_frame="tool_call_start",
    before_step=None,
    after_step=None,
    after_run=None,
    answer=None,
    tokens=(0, 0),
    partial=PARTIAL,
):
    """Run one turn that writes some text, then starts a step.

    Like the Falcon agent, the stand-in sends the step's start frame and then
    runs the step; with ``step_frame`` "rca_step_start" the frame is a
    cluster-analysis step's. ``before_step`` and ``after_step``, when given,
    are awaited just before the start frame and just after the step.
    ``answer`` is the finished turn's result; ``tokens`` and ``partial`` are
    as for ``_run_turn``. Returns the frame types delivered, the steps that
    ran and the stream statuses recorded.
    """
    ran = []
    result = answer or {"id": str(uuid.uuid4()), "content": ANSWER}

    async def agent_run(**kwargs):
        send = kwargs["send_callback"]
        await send({"type": "text_delta", "data": {"delta": "before the step"}})
        if before_step is not None:
            await before_step()
        await send(
            {
                "type": step_frame,
                "data": {"call_id": "tc_1", "tool_name": "synthetic_tool"},
            }
        )
        ran.append("synthetic_tool")
        if after_step is not None:
            await after_step()
        return result

    sent, statuses = _run_turn(
        consumer,
        conversation,
        agent_run,
        after_run=after_run,
        tokens=tokens,
        partial=partial,
    )
    return sent, ran, statuses


@pytest.mark.parametrize("step_frame", ["tool_call_start", "rca_step_start"])
@pytest.mark.parametrize("check", ["access_ended", "unavailable"])
def test_step_starts_only_after_a_fresh_workspace_check(
    check, step_frame, user, organization, workspace
):
    member = _member(organization, [workspace])
    conversation = _conversation(member, organization, workspace)
    consumer = _open_socket(member)
    if check == "access_ended":
        _end_access("workspace_access_removed", member, organization, workspace)
    else:
        consumer._workspace_still_allowed = AsyncMock(
            side_effect=OperationalError("synthetic database outage")
        )

    sent, ran, statuses = _tool_turn(consumer, conversation, step_frame=step_frame)

    assert sent == ["text_delta"]
    assert ran == []
    assert statuses[-1] == "cancelled"
    # The text streamed before the refused step is not saved either.
    assert _saved_answers(conversation) == []
    if check == "access_ended":
        consumer.close.assert_called_once_with(code=4003)
        assert consumer._access_refused() is True
    else:
        # Nothing was refused, so the socket stays open.
        consumer.close.assert_not_called()
        assert consumer._access_refused() is False


def _second_run(consumer, other_runs):
    """Hooks that start a second run of the socket before the step, and check
    once the turn has finished that it was stopped too."""

    async def another_run_starts():
        other_runs.append(consumer._start_agent_run(asyncio.Event().wait()))

    async def other_run_was_stopped():
        # Checked inside the event loop: asyncio.run cancels any task still
        # pending when it ends, so a check after it would pass either way.
        assert other_runs[0].cancelled()

    return another_run_starts, other_run_was_stopped


@pytest.mark.parametrize("step_frame", ["tool_call_start", "rca_step_start"])
def test_open_saml_socket_checks_the_sign_in_before_each_step(
    step_frame, settings, user, organization, workspace
):
    # Frames sent within this interval reuse the socket's last check, so the
    # step's own check is the first to read the credential again.
    settings.SAML_SOCKET_REVALIDATE_SECONDS = 60
    member = _member(organization, [workspace])
    conversation = _conversation(member, organization, workspace)
    token, scope = _saml_sign_in(member, organization)
    consumer = _open_socket(member, **scope)
    _update_credential(token, is_active=False)
    other_runs = []
    another_run_starts, other_run_was_stopped = _second_run(consumer, other_runs)

    sent, ran, statuses = _tool_turn(
        consumer,
        conversation,
        step_frame=step_frame,
        before_step=another_run_starts,
        after_run=other_run_was_stopped,
    )

    assert sent == ["text_delta"]
    assert ran == []
    assert statuses[-1] == "cancelled"
    assert _saved_answers(conversation) == []
    consumer.close.assert_called_once_with(code=4001)
    assert consumer._guard.revoked is True
    assert consumer._access_refused() is True


@pytest.mark.parametrize("step_frame", ["tool_call_start", "rca_step_start"])
def test_open_socket_checks_the_membership_before_each_step(
    step_frame, settings, user, organization, workspace
):
    # No recent result is reused, so each frame reads the membership again.
    settings.SOCKET_MEMBERSHIP_REVALIDATE_SECONDS = 0
    member = _member(organization, [workspace])
    conversation = _conversation(member, organization, workspace)
    consumer = _open_socket(member)
    other_runs = []
    another_run_starts, other_run_was_stopped = _second_run(consumer, other_runs)

    async def membership_ends():
        await another_run_starts()
        # Removed without a notification, after the text was delivered: the
        # step's check is the first to find it.
        await sync_to_async(_end_access)(
            "member_removed", member, organization, workspace
        )

    sent, ran, statuses = _tool_turn(
        consumer,
        conversation,
        step_frame=step_frame,
        before_step=membership_ends,
        after_run=other_run_was_stopped,
    )

    assert sent == ["text_delta"]
    assert ran == []
    assert statuses[-1] == "cancelled"
    assert _saved_answers(conversation) == []
    consumer.close.assert_called_once_with(code=MEMBERSHIP_CLOSE_CODE)
    assert consumer._membership.closed is True
    assert consumer._access_refused() is True


def test_step_runs_and_the_answer_is_saved_while_access_remains(
    user, organization, workspace
):
    member = _member(organization, [workspace])
    conversation = _conversation(member, organization, workspace)
    consumer = _open_socket(member)

    sent, ran, statuses = _tool_turn(consumer, conversation)

    assert sent == ["text_delta", "tool_call_start", "done"]
    assert ran == ["synthetic_tool"]
    assert "cancelled" not in statuses
    assert _saved_answers(conversation) == [ANSWER]
    consumer.close.assert_not_called()


def test_run_goes_on_after_the_client_disconnects(user, organization, workspace):
    member = _member(organization, [workspace])
    conversation = _conversation(member, organization, workspace)
    consumer = _open_socket(member)

    async def client_leaves():
        # Such as a page reload while the run is going.
        await consumer.disconnect(1000)

    _, ran, statuses = _tool_turn(consumer, conversation, before_step=client_leaves)

    # Frames are not asserted: the transport is a stand-in that records them
    # after the disconnect too.
    assert ran == ["synthetic_tool"]
    assert "cancelled" not in statuses
    assert _saved_answers(conversation) == [ANSWER]
    consumer.close.assert_not_called()


@pytest.mark.parametrize("change", ACCESS_CHANGES)
def test_run_after_the_client_disconnects_stops_once_access_ends(
    change, user, organization, workspace
):
    member = _member(organization, [workspace])
    conversation = _conversation(member, organization, workspace)
    consumer = _open_socket(member)
    other_runs = []

    async def client_leaves_then_access_ends():
        other_runs.append(consumer._start_agent_run(asyncio.Event().wait()))
        await consumer.disconnect(1000)
        await sync_to_async(_end_access)(change, member, organization, workspace)

    async def other_run_was_stopped():
        # Checked inside the event loop: asyncio.run cancels any task still
        # pending when it ends, so a check after it would pass either way.
        assert other_runs[0].cancelled()

    _, ran, statuses = _tool_turn(
        consumer,
        conversation,
        before_step=client_leaves_then_access_ends,
        after_run=other_run_was_stopped,
    )

    # Stopped before its next tool batch, read from the database.
    assert ran == []
    assert statuses[-1] == "cancelled"
    assert _saved_answers(conversation) == []
    assert consumer._access_refused() is True


@pytest.mark.parametrize("change", ACCESS_CHANGES)
def test_answer_is_not_saved_once_access_ends_after_the_last_step(
    change, user, organization, workspace
):
    member = _member(organization, [workspace])
    conversation = _conversation(member, organization, workspace)
    consumer = _open_socket(member)
    other_runs = []

    async def client_leaves_then_access_ends():
        other_runs.append(consumer._start_agent_run(asyncio.Event().wait()))
        await consumer.disconnect(1000)
        await sync_to_async(_end_access)(change, member, organization, workspace)

    async def other_run_was_stopped():
        assert other_runs[0].cancelled()

    _, ran, statuses = _tool_turn(
        consumer,
        conversation,
        after_step=client_leaves_then_access_ends,
        after_run=other_run_was_stopped,
    )

    assert ran == ["synthetic_tool"]
    assert statuses[-1] == "cancelled"
    # Neither the answer nor the text streamed before it is saved.
    assert _saved_answers(conversation) == []


@pytest.mark.parametrize("change", ["member_removed", "workspace_deactivated"])
def test_run_stopped_by_another_runs_refusal_saves_no_partial_answer(
    change, user, organization, workspace
):
    member = _member(organization, [workspace])
    conversation = _conversation(member, organization, workspace)
    consumer = _open_socket(member)
    other_checks = []

    async def another_run_finds_access_ended():
        await consumer.disconnect(1000)
        await sync_to_async(_end_access)(change, member, organization, workspace)
        # Another run of the socket reaches its next step and finds access
        # ended. That stops this run while it is still writing text, before
        # any check of its own.
        other_checks.append(asyncio.ensure_future(consumer._run_may_continue()))
        await asyncio.Event().wait()

    async def other_run_was_refused():
        assert await other_checks[0] is False

    _, ran, statuses = _tool_turn(
        consumer,
        conversation,
        before_step=another_run_finds_access_ended,
        after_run=other_run_was_refused,
    )

    assert ran == []
    assert statuses[-1] == "cancelled"
    assert _saved_answers(conversation) == []


def test_a_check_that_cannot_complete_stops_only_the_run_that_asked(
    user, organization, workspace
):
    member = _member(organization, [workspace])
    conversation = _conversation(member, organization, workspace)
    consumer = _open_socket(member)
    other_runs = []

    async def client_leaves():
        other_runs.append(consumer._start_agent_run(asyncio.Event().wait()))
        await consumer.disconnect(1000)

    async def other_run_goes_on():
        assert not other_runs[0].done()
        other_runs[0].cancel()

    outage = OperationalError("synthetic database outage")
    with patch(
        "ee.falcon_ai.consumers.organization_membership_is_active",
        side_effect=outage,
    ):
        _, ran, statuses = _tool_turn(
            consumer,
            conversation,
            before_step=client_leaves,
            after_run=other_run_goes_on,
        )

    assert ran == []
    assert statuses[-1] == "cancelled"
    # This run's access was not confirmed, so it saves nothing; nothing was
    # refused, so nothing is recorded for the socket.
    assert _saved_answers(conversation) == []
    assert consumer._access_refused() is False


@pytest.mark.parametrize(
    "when, ran_step, saved",
    [
        ("while_writing", False, PARTIAL),
        ("during_the_step_check", False, PARTIAL),
        ("during_the_answer_check", True, ANSWER),
    ],
)
def test_explicit_stop_still_saves_what_the_run_wrote(
    when, ran_step, saved, user, organization, workspace
):
    member = _member(organization, [workspace])
    conversation = _conversation(member, organization, workspace)
    consumer = _open_socket(member)
    stops = []

    async def user_stops():
        stops.append(asyncio.ensure_future(consumer._handle_stop()))
        await asyncio.Event().wait()

    async def answer_check_is_slow():
        # The step's own check has passed; the Stop lands while the
        # answer's check is still running.
        consumer._workspace_still_allowed = user_stops

    before_step = after_step = None
    if when == "while_writing":
        before_step = user_stops
    elif when == "during_the_step_check":
        consumer._workspace_still_allowed = user_stops
    else:
        after_step = answer_check_is_slow

    async def stop_was_answered():
        await stops[0]

    sent, ran, statuses = _tool_turn(
        consumer,
        conversation,
        before_step=before_step,
        after_step=after_step,
        after_run=stop_was_answered,
    )

    assert "stopped" in sent
    assert ran == (["synthetic_tool"] if ran_step else [])
    assert statuses[-1] == "cancelled"
    assert _saved_answers(conversation) == [saved]
    assert consumer._access_refused() is False
    consumer.close.assert_not_called()


@pytest.mark.parametrize("revoked", [True, False])
def test_saml_run_after_the_client_disconnects_rechecks_the_credential(
    revoked, user, organization, workspace
):
    member = _member(organization, [workspace])
    conversation = _conversation(member, organization, workspace)
    token, scope = _saml_sign_in(member, organization)
    consumer = _open_socket(member, **scope)
    last_used_at = timezone.now() - timedelta(minutes=1)

    async def client_leaves():
        await consumer.disconnect(1000)
        # Set once the socket has closed, so only the run's own checks could
        # move it.
        await sync_to_async(_update_credential)(
            token, last_used_at=last_used_at, is_active=not revoked
        )

    _, ran, statuses = _tool_turn(consumer, conversation, before_step=client_leaves)

    if revoked:
        # Stopped before its next tool batch; nothing is saved.
        assert ran == []
        assert statuses[-1] == "cancelled"
        assert _saved_answers(conversation) == []
    else:
        assert ran == ["synthetic_tool"]
        assert "cancelled" not in statuses
        assert _saved_answers(conversation) == [ANSWER]
    # The run's checks only read the credential; they do not record it as
    # used. A revoked row would not move either way, hence the valid case.
    assert _credential_last_used_at(token) == last_used_at


def test_withheld_answer_is_billed_but_not_saved(user, organization, workspace):
    member = _member(organization, [workspace])
    conversation = _conversation(member, organization, workspace)
    consumer = _open_socket(member)
    billed = []

    def bill_from_cost(cost_usd, model_used, source_id):
        billed.append((cost_usd, model_used, source_id))

    consumer._emit_chat_usage_from_cost = bill_from_cost

    async def client_leaves_then_access_ends():
        await consumer.disconnect(1000)
        await sync_to_async(_end_access)(
            "member_removed", member, organization, workspace
        )

    # A finished answer that carries its own cost.
    answer = {
        "id": str(uuid.uuid4()),
        "content": ANSWER,
        "model_used": "synthetic-model",
        "mode": "general",
        "cost_usd": 0.4,
    }
    _, ran, statuses = _tool_turn(
        consumer,
        conversation,
        after_step=client_leaves_then_access_ends,
        answer=answer,
    )

    assert ran == ["synthetic_tool"]
    assert statuses[-1] == "cancelled"
    assert _saved_answers(conversation) == []
    assert billed == [(0.4, "synthetic-model", str(conversation.id))]


@pytest.mark.parametrize("partial", ["", PARTIAL])
def test_refused_run_bills_the_tokens_it_used_and_saves_nothing(
    partial, user, organization, workspace
):
    member = _member(organization, [workspace])
    conversation = _conversation(member, organization, workspace)
    consumer = _open_socket(member)
    billed = []

    def bill_tokens(
        input_tokens,
        output_tokens,
        model_used,
        source_id,
        gateway_cost_usd=0,
    ):
        billed.append((input_tokens, output_tokens, source_id))

    consumer._emit_chat_usage = bill_tokens

    async def client_leaves_then_access_ends():
        await consumer.disconnect(1000)
        await sync_to_async(_end_access)(
            "member_removed", member, organization, workspace
        )

    _, ran, statuses = _tool_turn(
        consumer,
        conversation,
        before_step=client_leaves_then_access_ends,
        tokens=(120, 45),
        partial=partial,
    )

    assert ran == []
    assert statuses[-1] == "cancelled"
    # Nothing is saved, with or without text written before the refusal;
    # the tokens used so far are billed once.
    assert _saved_answers(conversation) == []
    assert billed == [(120, 45, str(conversation.id))]


def test_chat_in_a_deactivated_workspace_closes_the_socket(
    user, organization, workspace
):
    member = _member(organization, [workspace])
    conversation = _conversation(member, organization, workspace)
    consumer = _open_socket(member)
    _end_access("workspace_deactivated", member, organization, workspace)
    # The member's own workspace membership is still active.
    assert member.can_access_workspace(workspace) is True
    consumer.send_json = AsyncMock()
    consumer._start_agent_run = MagicMock()

    async_to_sync(consumer._handle_chat)(
        {
            "type": "chat",
            "conversation_id": str(conversation.id),
            "message": "synthetic chat in a deactivated workspace",
        }
    )

    consumer.close.assert_called_once_with(code=4003)
    consumer._start_agent_run.assert_not_called()
    consumer.send_json.assert_not_awaited()
    assert not Message.no_workspace_objects.filter(conversation=conversation).exists()
    # Recorded for the socket, so a run's worker thread finds it too.
    assert consumer._worker_access_refused() is True


def test_worker_finds_a_refusal_the_socket_recorded(user, organization, workspace):
    member = _member(organization, [workspace])
    consumer = _open_socket(member)
    assert consumer._worker_access_refused() is False

    _end_access("member_removed", member, organization, workspace)
    # A membership notification makes the socket check again now.
    assert async_to_sync(consumer._ensure_member)(force=True) is False

    consumer.close.assert_called_once_with(code=MEMBERSHIP_CLOSE_CODE)
    assert consumer._worker_access_refused() is True


@pytest.mark.parametrize("change", [None, *ACCESS_CHANGES])
def test_worker_reads_access_afresh_once_the_socket_closed(
    change, user, organization, workspace
):
    member = _member(organization, [workspace])
    consumer = _open_socket(member)
    if change is not None:
        _end_access(change, member, organization, workspace)

    # While the socket is open, the worker reads what the socket's own checks
    # recorded; those checks find the change at the run's next step.
    assert consumer._worker_access_refused() is False

    async_to_sync(consumer.disconnect)(1000)
    assert consumer._worker_access_refused() is (change is not None)
    # Read only: nothing is recorded and no run is stopped.
    assert consumer._access_refused() is False


@pytest.mark.parametrize("revoked", [True, False])
def test_worker_reads_the_saml_credential_afresh_without_using_it(
    revoked, user, organization, workspace
):
    member = _member(organization, [workspace])
    token, scope = _saml_sign_in(member, organization)
    consumer = _open_socket(member, **scope)
    async_to_sync(consumer.disconnect)(1000)
    last_used_at = timezone.now() - timedelta(minutes=1)
    # Revoked after the run's last step: no check of the socket runs between
    # then and the worker's write, so only the fresh read can find it.
    _update_credential(token, last_used_at=last_used_at, is_active=not revoked)

    assert consumer._worker_access_refused() is revoked
    assert consumer._access_refused() is False
    assert _credential_last_used_at(token) == last_used_at


def test_worker_counts_a_read_that_cannot_complete_as_a_refusal(
    user, organization, workspace
):
    member = _member(organization, [workspace])
    consumer = _open_socket(member)
    async_to_sync(consumer.disconnect)(1000)

    with patch(
        "ee.falcon_ai.consumers.organization_membership_is_active",
        side_effect=OperationalError("synthetic database outage"),
    ):
        assert consumer._worker_access_refused() is True
    assert consumer._worker_access_refused() is False
    assert consumer._access_refused() is False


def _cluster(organization, workspace):
    """An error cluster in ``workspace`` that already has a diagnosis."""
    from model_hub.models.ai_model import AIModel
    from tracer.models.project import Project
    from tracer.models.trace_error_analysis import ClusterSource, TraceErrorGroup

    project = Project.objects.create(
        name=f"Synthetic project {uuid.uuid4().hex[:8]}",
        organization=organization,
        workspace=workspace,
        model_type=AIModel.ModelTypes.GENERATIVE_LLM,
        trace_type="observe",
    )
    now = timezone.now()
    return TraceErrorGroup.objects.create(
        project=project,
        cluster_id=f"E-{uuid.uuid4().hex[:8]}",
        error_type="auth-timeout",
        source=ClusterSource.SCANNER,
        title="auth timeout under load",
        first_seen=now - timedelta(hours=6),
        last_seen=now,
        error_count=12,
        unique_traces=9,
        rca_synthesis=EARLIER_DIAGNOSIS,
        rca_fix="Earlier fix.",
        rca_confidence="H",
        rca_at=now - timedelta(hours=1),
        rca_failures_at_run=10,
    )


def _analysis_result(cluster):
    """A finished cluster analysis with a new diagnosis and some spend."""
    from ee.agenthub.cluster_rca.constants import Confidence
    from ee.agenthub.cluster_rca.types import ClusterAnalysisResult, ClusterSynthesis

    return ClusterAnalysisResult(
        cluster_id=cluster.cluster_id,
        synthesis=ClusterSynthesis(
            synthesis=NEW_DIAGNOSIS,
            fix="Enlarge the pool.",
            confidence=Confidence.HIGH,
        ),
        terminated_reason="synthesis_submitted",
        investigation_complete=True,
        synthesis_is_last_resort=False,
        cost_usd=0.25,
    )


def _cluster_analysis_turn(
    consumer,
    conversation,
    cluster,
    last_turn,
    *,
    on_frame=None,
    worker_bills=None,
):
    """Run a cluster-analysis turn through the consumer, the real bridge and
    its worker thread.

    Only the analysis agent is a stand-in: in the worker thread, its ``run``
    calls ``last_turn`` with the agent's arguments and returns what that
    returns. ``on_frame`` is as for ``_run_turn``. Returns the frame types
    delivered, the stream statuses, the worker's bills as ``(cost_usd,
    details)`` pairs (also appended to ``worker_bills`` when given), the
    consumer's own bills and the clusters posted to a linked issue.
    """
    from ee.agenthub.cluster_rca import falcon_bridge

    worker_bills = [] if worker_bills is None else worker_bills
    consumer_bills = []
    posted = []

    class StandInAnalysis:
        def __init__(self, **kwargs):
            self.kwargs = kwargs

        def run(self):
            return last_turn(self.kwargs)

    async def analyse(**kwargs):
        return await falcon_bridge.run_cluster_rca(
            tool_context=SimpleNamespace(
                organization=consumer.organization, workspace=consumer.workspace
            ),
            context_info={
                "entity_type": "error_cluster",
                "entity_id": cluster.cluster_id,
            },
            user_message="/cluster-rca",
            send_callback=kwargs["send_callback"],
        )

    def worker_bills_cost(organization, cost_usd, **details):
        worker_bills.append((cost_usd, details))

    # The consumer's own usage paths; like them, nothing is billed for zero.
    def bill_from_cost(cost_usd, *args):
        if cost_usd > 0:
            consumer_bills.append(cost_usd)

    def bill_tokens(
        input_tokens,
        output_tokens,
        model_used,
        source_id,
        gateway_cost_usd=0,
    ):
        if input_tokens or output_tokens or gateway_cost_usd:
            consumer_bills.append((input_tokens, output_tokens))

    consumer._emit_chat_usage_from_cost = bill_from_cost
    consumer._emit_chat_usage = bill_tokens

    with (
        patch("ee.agenthub.cluster_rca.agent.ClusterAnalysisAgent", StandInAnalysis),
        patch.object(falcon_bridge, "_bill_cost_from_thread", worker_bills_cost),
        patch(
            "tracer.utils.feed.post_rca_comment_to_linked_issue",
            lambda cluster_pk: posted.append(cluster_pk) or True,
        ),
    ):
        # asyncio.run waits for the worker thread before it returns.
        sent, statuses = _run_turn(consumer, conversation, analyse, on_frame=on_frame)
    return sent, statuses, worker_bills, consumer_bills, posted


def _conclude(kwargs):
    """Start the concluding step, as the agent's usual last turn does: the
    step runs in memory right after its start frame, and the loop ends."""
    kwargs["on_event"]("tool_call", {"tool": "submit_synthesis", "args": {}})


def test_cluster_analysis_step_runs_once_its_frame_is_checked_and_sent(
    user, organization, workspace
):
    member = _member(organization, [workspace])
    conversation = _conversation(member, organization, workspace)
    cluster = _cluster(organization, workspace)
    consumer = _open_socket(member)
    delivered = []
    delivered_when_the_step_ran = []

    async def record(frame):
        delivered.append(frame["type"])

    def last_turn(kwargs):
        _conclude(kwargs)
        delivered_when_the_step_ran.append(list(delivered))
        return _analysis_result(cluster)

    sent, statuses, worker_bills, consumer_bills, posted = _cluster_analysis_turn(
        consumer, conversation, cluster, last_turn, on_frame=record
    )

    assert delivered_when_the_step_ran == [["rca_step_start"]]
    assert sent == ["rca_step_start", "done"]
    assert "cancelled" not in statuses
    consumer.close.assert_not_called()
    cluster.refresh_from_db()
    assert cluster.rca_synthesis == NEW_DIAGNOSIS
    assert posted == [str(cluster.id)]
    saved = _saved_answers(conversation)
    assert len(saved) == 1
    assert NEW_DIAGNOSIS in saved[0]
    # Billed once, from the worker, under the conversation.
    details = {"source_id": str(conversation.id), "stopped": False}
    assert worker_bills == [(0.25, details)]
    assert consumer_bills == []


def test_refused_last_cluster_analysis_step_stores_nothing_and_bills_once(
    user, organization, workspace
):
    """The last step's check is answered before the step runs, although the
    stand-in returns its result right after the step, with no model turn in
    between."""
    member = _member(organization, [workspace])
    conversation = _conversation(member, organization, workspace)
    cluster = _cluster(organization, workspace)
    before_at = cluster.rca_at
    consumer = _open_socket(member)
    _end_access("workspace_access_removed", member, organization, workspace)
    stopped_when_the_step_ran = []

    def last_turn(kwargs):
        _conclude(kwargs)
        stopped_when_the_step_ran.append(kwargs["stop_event"].is_set())
        return _analysis_result(cluster)

    sent, statuses, worker_bills, consumer_bills, posted = _cluster_analysis_turn(
        consumer, conversation, cluster, last_turn
    )

    # The refusal had stopped the run before its step went on.
    assert stopped_when_the_step_ran == [True]
    assert "rca_step_start" not in sent
    assert statuses[-1] == "cancelled"
    consumer.close.assert_called_once_with(code=4003)
    cluster.refresh_from_db()
    assert cluster.rca_synthesis == EARLIER_DIAGNOSIS
    assert cluster.rca_at == before_at
    assert posted == []
    assert _saved_answers(conversation) == []
    # Billed once, from the worker, for the run the consumer stopped.
    details = {"source_id": str(conversation.id), "stopped": True}
    assert worker_bills == [(0.25, details)]
    assert consumer_bills == []


def test_refusal_after_the_worker_finished_still_bills_the_run_once(
    user, organization, workspace
):
    """The worker has stored and billed the run; the consumer is still sending
    the run's last frames when a check finds access ended. The run's result
    never reaches the consumer, the answer is not saved, and the run stays
    billed once."""
    member = _member(organization, [workspace])
    conversation = _conversation(member, organization, workspace)
    cluster = _cluster(organization, workspace)
    consumer = _open_socket(member)
    worker_bills = []

    async def access_ends_once_the_worker_has_billed(frame):
        if frame["type"] != "rca_step_result":
            return
        for _ in range(1000):
            if worker_bills:
                break
            await asyncio.sleep(0.01)
        assert worker_bills, "the worker never billed the run"
        await sync_to_async(_end_access)(
            "workspace_access_removed", member, organization, workspace
        )
        assert await consumer._ensure_workspace() is False

    def last_turn(kwargs):
        _conclude(kwargs)
        kwargs["on_event"](
            "tool_result", {"tool": "submit_synthesis", "result": {"ok": True}}
        )
        return _analysis_result(cluster)

    sent, statuses, _, consumer_bills, posted = _cluster_analysis_turn(
        consumer,
        conversation,
        cluster,
        last_turn,
        on_frame=access_ends_once_the_worker_has_billed,
        worker_bills=worker_bills,
    )

    assert sent == ["rca_step_start", "rca_step_result"]
    assert statuses[-1] == "cancelled"
    consumer.close.assert_called_once_with(code=4003)
    assert _saved_answers(conversation) == []
    # Stored before the refusal; a write already made stays.
    cluster.refresh_from_db()
    assert cluster.rca_synthesis == NEW_DIAGNOSIS
    assert posted == [str(cluster.id)]
    details = {"source_id": str(conversation.id), "stopped": False}
    assert worker_bills == [(0.25, details)]
    assert consumer_bills == []


def _detached_cluster_analysis(
    consumer, conversation, cluster, access_changes, *, stored
):
    """Run a cluster-analysis turn on ``consumer`` and check what it stored.

    The client leaves once the step's start frame has passed its check and
    been sent, and ``access_changes`` is called right after. No check of the
    socket runs between then and the worker's write, so only the worker's
    fresh read can find the change. When ``stored``, the new diagnosis is
    stored, posted to the linked issue and saved as the answer; otherwise
    none of these. Either way the run is billed once, from the worker.
    """
    before_at = cluster.rca_at

    async def client_leaves_then_access_changes(frame):
        if frame["type"] != "rca_step_start":
            return
        await consumer.disconnect(1000)
        await sync_to_async(access_changes)()

    def last_turn(kwargs):
        # No other frame: sending one can run a check of the socket, which
        # could record the change before the worker's write.
        _conclude(kwargs)
        return _analysis_result(cluster)

    _, statuses, worker_bills, consumer_bills, posted = _cluster_analysis_turn(
        consumer,
        conversation,
        cluster,
        last_turn,
        on_frame=client_leaves_then_access_changes,
    )

    cluster.refresh_from_db()
    saved = _saved_answers(conversation)
    if stored:
        assert cluster.rca_synthesis == NEW_DIAGNOSIS
        assert posted == [str(cluster.id)]
        assert len(saved) == 1
        assert NEW_DIAGNOSIS in saved[0]
        assert "cancelled" not in statuses
    else:
        # The worker read access afresh right before its write.
        assert cluster.rca_synthesis == EARLIER_DIAGNOSIS
        assert cluster.rca_at == before_at
        assert posted == []
        # The run's check before its answer finds the change as well.
        assert saved == []
        assert statuses[-1] == "cancelled"
    # The worker bills before the run's answer is checked, and its read stops
    # nothing, so the run it billed had not been stopped.
    details = {"source_id": str(conversation.id), "stopped": False}
    assert worker_bills == [(0.25, details)]
    assert consumer_bills == []
    # Only reads found the change; nothing closed the socket.
    consumer.close.assert_not_called()


@pytest.mark.parametrize("revoked", [True, False])
def test_detached_cluster_analysis_reads_the_sign_in_afresh_before_it_stores(
    revoked, user, organization, workspace
):
    member = _member(organization, [workspace])
    conversation = _conversation(member, organization, workspace)
    cluster = _cluster(organization, workspace)
    token, scope = _saml_sign_in(member, organization)
    consumer = _open_socket(member, **scope)
    last_used_at = timezone.now() - timedelta(minutes=1)

    def sign_in_changes():
        # Set once the socket has closed, so only the run's own reads could
        # move it.
        _update_credential(token, last_used_at=last_used_at, is_active=not revoked)

    _detached_cluster_analysis(
        consumer, conversation, cluster, sign_in_changes, stored=not revoked
    )

    # The worker's read does not record the credential as used. A revoked row
    # would not move either way, hence the valid case.
    assert _credential_last_used_at(token) == last_used_at


@pytest.mark.parametrize("change", [None, *ACCESS_CHANGES])
def test_detached_cluster_analysis_reads_access_afresh_before_it_stores(
    change, user, organization, workspace
):
    member = _member(organization, [workspace])
    conversation = _conversation(member, organization, workspace)
    cluster = _cluster(organization, workspace)
    consumer = _open_socket(member)

    def access_changes():
        if change is not None:
            _end_access(change, member, organization, workspace)

    _detached_cluster_analysis(
        consumer, conversation, cluster, access_changes, stored=change is None
    )
