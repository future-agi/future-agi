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
from contextlib import contextmanager, nullcontext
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
from ee.falcon_ai.consumers import WORKSPACE_ACCESS_CLOSE_CODE, FalconAIConsumer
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
            consumer._run_agent(str(conversation.id), "synthetic question", "general")
        )
        if after_run is not None:
            await after_run()

    allowed = SimpleNamespace(allowed=True, reason="")
    with (
        patch("ee.falcon_ai.consumers.check_usage", return_value=allowed),
        patch("ee.falcon_ai.consumers.StreamBuffer") as stream_buffer,
        (
            patch("ee.falcon_ai.consumers.AgentLoop")
            if agent_run is not None
            else nullcontext()
        ) as agent_loop,
        patch(
            "channels.generic.websocket.AsyncJsonWebsocketConsumer.send_json",
            delivered,
        ),
    ):
        # A bare mock would report a stop request to the run's stop watcher.
        stream_buffer.return_value.is_stop_requested.return_value = False
        if agent_loop is not None:
            agent = agent_loop.return_value
            agent.run = agent_run
            agent.partial_content = partial
            agent.model_used = "synthetic-model"
            agent.assistant_message_id = str(uuid.uuid4())
            agent.partial_tool_calls = []
            agent.partial_completion_card = None
            agent.mode = "general"
            agent.total_input_tokens, agent.total_output_tokens = tokens
            agent.llm_client = SimpleNamespace(_gateway_cost=0)
        asyncio.run(run())
    frames = [call.args[0] for call in delivered.await_args_list]
    for frame in frames:
        if frame["type"] == "cancelled":
            assert frame["data"] == {"conversation_id": str(conversation.id)}
    sent = [frame["type"] for frame in frames]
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

    expected = ["text_delta", "cancelled"] if check == "unavailable" else ["text_delta"]
    assert sent == expected
    assert ran == []
    assert statuses[-1] == "cancelled"
    # The text streamed before the refused step is not saved either.
    assert _saved_answers(conversation) == []
    if check == "access_ended":
        consumer.close.assert_called_once_with(code=WORKSPACE_ACCESS_CLOSE_CODE)
        assert consumer._access_refused() is True
    else:
        # Nothing was refused, so the socket stays open.
        consumer.close.assert_not_called()
        assert consumer._access_refused() is False


def test_check_outage_closes_socket_if_terminal_frame_cannot_be_sent(
    organization, workspace
):
    member = _member(organization, [workspace])
    consumer = _open_socket(member)
    conversation = _conversation(member, organization, workspace)
    with patch(
        "sockets.membership.organization_membership_is_active",
        side_effect=OperationalError,
    ):
        sent, ran, statuses = _tool_turn(consumer, conversation)
    assert not ran and "done" not in sent
    assert statuses[-1] == "cancelled"
    consumer.close.assert_awaited_once_with(code=1013)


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
@pytest.mark.parametrize("change", ["member_removed", "account_deactivated"])
def test_open_socket_checks_the_membership_before_each_step(
    step_frame, change, user, organization, workspace
):
    # Keep the production cache interval: only the step requires a fresh read.
    member = _member(organization, [workspace])
    conversation = _conversation(member, organization, workspace)
    consumer = _open_socket(member)
    other_runs = []
    another_run_starts, other_run_was_stopped = _second_run(consumer, other_runs)

    async def membership_ends():
        await another_run_starts()
        # Removed without a notification, after the text was delivered: the
        # step's check is the first to find it.
        await sync_to_async(_end_access)(change, member, organization, workspace)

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
@pytest.mark.parametrize("access", ["allowed", "removed", "unavailable"])
def test_explicit_stop_checks_before_saving_what_the_run_wrote(
    when, ran_step, saved, access, user, organization, workspace
):
    member = _member(organization, [workspace])
    conversation = _conversation(member, organization, workspace)
    consumer = _open_socket(member)
    stops = []
    consumer._emit_chat_usage = MagicMock()

    async def user_stops():
        if access == "removed":
            await sync_to_async(_end_access)(
                "workspace_access_removed", member, organization, workspace
            )
        elif access == "unavailable":
            consumer._detached_access_allowed_now = MagicMock(
                side_effect=OperationalError
            )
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
        tokens=(21, 8),
        answer={"id": str(uuid.uuid4()), "content": ANSWER, "input_tokens": 21},
    )

    assert "stopped" in sent
    assert ran == (["synthetic_tool"] if ran_step else [])
    assert statuses[-1] == "cancelled"
    assert _saved_answers(conversation) == ([saved] if access == "allowed" else [])
    consumer._emit_chat_usage.assert_called_once()
    assert consumer._emit_chat_usage.call_args.args[0] == 21
    assert consumer._access_refused() is False
    consumer.close.assert_not_called()


def _removal_commits_now(change, member, organization, workspace):
    """Apply ``change`` (see ``_end_access``) in a transaction of its own, on
    this thread's database connection. Instead of waiting for a row another
    transaction holds locked, it gives up. Returns whether it committed.
    """
    from django.db import connection, connections, transaction

    try:
        with transaction.atomic():
            with connection.cursor() as cursor:
                cursor.execute("SET LOCAL lock_timeout = '100ms'")
            _end_access(change, member, organization, workspace)
    except OperationalError as exc:
        # Postgres lock_not_available, not a connection or query failure.
        cause = exc.__cause__
        code = getattr(cause, "sqlstate", None) or getattr(cause, "pgcode", None)
        if code == "55P03":
            return False
        raise
    finally:
        connections.close_all()
    return True


def _removal_from_another_connection(*access):
    """Run ``_removal_commits_now`` on another thread, which has a database
    connection of its own."""
    from concurrent.futures import ThreadPoolExecutor

    with ThreadPoolExecutor(max_workers=1) as other:
        return other.submit(_removal_commits_now, *access).result(timeout=10)


@contextmanager
def _removal_tried_inside_the_answer_save(*access):
    """Within the block, each assistant message save first tries the removal
    ``access`` names (as for ``_removal_commits_now``) from another database
    connection, and records in the yielded list whether it committed.

    The answer's transaction saves the message after its access read, so a
    removal that committed there would fall between that read and the
    answer's commit.
    """
    from django.db import connection

    if connection.vendor != "postgresql":
        pytest.skip("requires row locks and lock_timeout")
    save = Message.save
    committed = []

    def save_after_a_removal(message, *args, **kwargs):
        if message.role == "assistant":
            committed.append(_removal_from_another_connection(*access))
        return save(message, *args, **kwargs)

    with patch.object(Message, "save", save_after_a_removal):
        yield committed


@pytest.mark.parametrize("change", ACCESS_CHANGES)
def test_access_removed_during_the_answer_save_waits_for_its_commit(
    change, user, organization, workspace
):
    """The answer's transaction locks the rows that grant access before it
    reads them. A removal that would commit after that read and before the
    answer commits waits for the commit instead, so an answer is stored only
    while the user still had access."""
    member = _member(organization, [workspace])
    conversation = _conversation(member, organization, workspace)
    consumer = _open_socket(member)
    access = (change, member, organization, workspace)

    with _removal_tried_inside_the_answer_save(*access) as committed:
        sent, ran, statuses = _tool_turn(consumer, conversation)

    assert committed == [False]
    assert sent == ["text_delta", "tool_call_start", "done"]
    assert ran == ["synthetic_tool"]
    assert "cancelled" not in statuses
    assert _saved_answers(conversation) == [ANSWER]
    # The rows are released once the answer has committed.
    assert _removal_from_another_connection(*access) is True


def test_explicit_stop_with_access_saves_the_partial_answer_under_the_locks(
    user, organization, workspace
):
    """The authorized control for Stop: the partial answer is saved, and a
    removal that would commit inside that save waits for it."""
    member = _member(organization, [workspace])
    conversation = _conversation(member, organization, workspace)
    consumer = _open_socket(member)
    consumer._emit_chat_usage = MagicMock()
    access = ("workspace_access_removed", member, organization, workspace)
    stops = []

    async def user_stops():
        stops.append(asyncio.ensure_future(consumer._handle_stop()))
        await asyncio.Event().wait()

    async def stop_was_answered():
        await stops[0]

    with _removal_tried_inside_the_answer_save(*access) as committed:
        sent, ran, statuses = _tool_turn(
            consumer,
            conversation,
            before_step=user_stops,
            after_run=stop_was_answered,
            tokens=(21, 8),
        )

    assert committed == [False]
    assert "stopped" in sent
    assert ran == []
    assert statuses[-1] == "cancelled"
    assert _saved_answers(conversation) == [PARTIAL]
    consumer._emit_chat_usage.assert_called_once()
    assert consumer._access_refused() is False
    consumer.close.assert_not_called()
    assert _removal_from_another_connection(*access) is True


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

    def bill_from_cost(cost_usd, model_used, source_id, *, event_id):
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
        *,
        event_id,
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

    consumer.close.assert_called_once_with(code=WORKSPACE_ACCESS_CLOSE_CODE)
    consumer._start_agent_run.assert_not_called()
    consumer.send_json.assert_not_awaited()
    assert not Message.no_workspace_objects.filter(conversation=conversation).exists()
    # Recorded for the socket, so a run's worker thread finds it too.
    assert consumer._worker_access_refused() is True


# The workspace changes that end access while the account stays a member.
WORKSPACE_CHANGES = ["workspace_access_removed", "workspace_deactivated"]


@pytest.mark.parametrize("change", WORKSPACE_CHANGES)
def test_reconnect_after_workspace_access_ends_replays_nothing(
    change, user, organization, workspace
):
    member = _member(organization, [workspace])
    conversation = _conversation(member, organization, workspace)
    consumer = _open_socket(member)
    _end_access(change, member, organization, workspace)
    consumer.send_json = AsyncMock()

    with patch("ee.falcon_ai.consumers.StreamBuffer") as stream_buffer:
        async_to_sync(consumer._handle_reconnect)(
            {"type": "reconnect", "conversation_id": str(conversation.id)}
        )

    consumer.close.assert_called_once_with(code=WORKSPACE_ACCESS_CLOSE_CODE)
    # The buffered stream is not read, and nothing is sent.
    stream_buffer.assert_not_called()
    consumer.send_json.assert_not_awaited()
    assert consumer._access_refused() is True


def test_reconnect_ends_the_replay_once_access_ends(user, organization, workspace):
    member = _member(organization, [workspace])
    conversation = _conversation(member, organization, workspace)
    consumer = _open_socket(member)
    events = [
        {"type": "text_delta", "data": {"text": f"synthetic part {i}"}}
        for i in range(3)
    ]
    sent = []

    async def send_json(frame):
        sent.append(frame)
        if frame in events:
            # A check on another frame ends access after the first event.
            consumer._workspace_closed = True

    consumer.send_json = send_json
    buffer = MagicMock()
    buffer.get_status.return_value = "running"
    buffer.get_all_events.return_value = events
    with patch("ee.falcon_ai.consumers.StreamBuffer", return_value=buffer):
        async_to_sync(consumer._handle_reconnect)(
            {"type": "reconnect", "conversation_id": str(conversation.id)}
        )

    status = {
        "status": "running",
        "event_count": len(events),
        "conversation_id": str(conversation.id),
    }
    assert sent == [{"type": "reconnect_status", "data": status}, events[0]]


@pytest.mark.parametrize("change", WORKSPACE_CHANGES)
def test_feedback_after_workspace_access_ends_writes_nothing(
    change, user, organization, workspace
):
    member = _member(organization, [workspace])
    conversation = _conversation(member, organization, workspace)
    reply = Message.no_workspace_objects.create(
        conversation=conversation, role="assistant", content="synthetic reply"
    )
    consumer = _open_socket(member)
    _end_access(change, member, organization, workspace)
    consumer.send_json = AsyncMock()

    async_to_sync(consumer._handle_feedback)(
        {"type": "feedback", "message_id": str(reply.id), "feedback": "thumbs_up"}
    )

    consumer.close.assert_called_once_with(code=WORKSPACE_ACCESS_CLOSE_CODE)
    consumer.send_json.assert_not_awaited()
    reply.refresh_from_db()
    assert reply.feedback == ""
    assert consumer._access_refused() is True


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

    # The worker checks even when the socket has not seen a notification.
    assert consumer._worker_access_refused() is (change is not None)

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


@pytest.mark.parametrize("demote", [False, True])
def test_detached_global_run_uses_current_legacy_role(demote, organization, workspace):
    member = User.objects.create_user(
        email=f"legacy-{uuid.uuid4().hex}@example.invalid",
        name="Legacy account",
        organization=organization,
        organization_role="Admin",
    )
    consumer = _open_socket(member)
    assert consumer.workspace is None
    conversation = _conversation(member, organization, workspace)

    async def disconnect():
        await consumer.disconnect(1000)
        if demote:
            await sync_to_async(User.objects.filter(pk=member.pk).update)(
                organization_role="Member"
            )

    _, ran, _ = _tool_turn(consumer, conversation, before_step=disconnect)
    assert ran == ([] if demote else ["synthetic_tool"])
    assert _saved_answers(conversation) == ([] if demote else [ANSWER])


@pytest.mark.parametrize("stage", ["title", "compaction"])
@pytest.mark.parametrize("remove", [True, False])
def test_generated_fields_commit_with_the_answer(
    stage, remove, organization, workspace
):
    from ee.falcon_ai.llm_client import FalconLLMClient

    member = _member(organization, [workspace])
    consumer = _open_socket(member)
    conversation = _conversation(member, organization, workspace)
    if stage == "title":
        conversation.title = "New conversation"
        conversation.save(update_fields=["title"])
    else:
        for n in range(20):
            Message.no_workspace_objects.create(
                conversation=conversation, role="user", content=f"Question {n}"
            )
    original = (
        conversation.title,
        conversation.context_summary,
        conversation.total_tokens,
    )
    generated = []

    async def generate(*args):
        generated.append(stage)
        if remove:
            await sync_to_async(_end_access)(
                "workspace_access_removed", member, organization, workspace
            )
        return "Generated text"

    async def stream(client, messages, tools=None, **kwargs):
        is_title = "Generate a short title" in messages[0]["content"]
        text = await generate() if is_title else ANSWER
        yield {"choices": [{"delta": {"content": text}, "finish_reason": "stop"}]}

    with (
        patch.object(FalconLLMClient, "stream_with_retry", stream),
        patch.object(FalconLLMClient, "generate_summary", generate),
    ):
        sent, _ = _run_turn(consumer, conversation, None)

    assert generated == [stage]
    conversation.refresh_from_db()
    if remove:
        assert _saved_answers(conversation) == []
        assert conversation.title == original[0]
        assert conversation.context_summary == original[1]
        assert conversation.total_tokens == original[2]
        assert "title_generated" not in sent
    else:
        assert _saved_answers(conversation) == [ANSWER]
        if stage == "title":
            assert conversation.title == "Generated text"
            assert sent.index("title_generated") < sent.index("done")
        else:
            assert conversation.context_summary == "Generated text"
            assert conversation.total_tokens > 0


@pytest.mark.parametrize("access", ["allowed", "removed"])
def test_stop_saves_the_compaction_summary_with_the_partial_answer(
    access, organization, workspace
):
    from ee.falcon_ai.llm_client import FalconLLMClient

    member = _member(organization, [workspace])
    consumer = _open_socket(member)
    consumer._emit_chat_usage = MagicMock()
    conversation = _conversation(member, organization, workspace)
    for n in range(20):
        Message.no_workspace_objects.create(
            conversation=conversation, role="user", content=f"Question {n}"
        )
    original = (conversation.context_summary, conversation.total_tokens)
    summary = "Summary of the earlier questions."
    summarized = []
    stops = []

    async def summarize(*args):
        summarized.append(summary)
        return summary

    text = {"delta": {"content": PARTIAL}, "finish_reason": None}
    call = {"index": 0, "id": "call_1", "function": {"name": "synthetic_tool"}}
    step = {"delta": {"tool_calls": [call]}, "finish_reason": "tool_calls"}

    async def stream(client, messages, tools=None, **kwargs):
        # Text, then a step: the agent keeps the text as its partial answer
        # before it starts the step.
        yield {"choices": [text]}
        yield {"choices": [step]}

    async def user_stops_once_the_step_starts(frame):
        # The step's own check has passed. When access is removed, that
        # happens just before the Stop, so no check of the socket sees it.
        if frame["type"] != "tool_call_start":
            return
        if access == "removed":
            await sync_to_async(_end_access)(
                "workspace_access_removed", member, organization, workspace
            )
        stops.append(asyncio.ensure_future(consumer._handle_stop()))
        await asyncio.Event().wait()

    async def stop_was_answered():
        await stops[0]

    with (
        patch.object(FalconLLMClient, "stream_with_retry", stream),
        patch.object(FalconLLMClient, "generate_summary", summarize),
    ):
        sent, statuses = _run_turn(
            consumer,
            conversation,
            None,
            on_frame=user_stops_once_the_step_starts,
            after_run=stop_was_answered,
        )

    assert summarized == [summary]
    assert "stopped" in sent
    assert statuses[-1] == "cancelled"
    conversation.refresh_from_db()
    if access == "allowed":
        assert _saved_answers(conversation) == [PARTIAL]
        assert conversation.context_summary == summary
        assert conversation.total_tokens > 0
    else:
        assert _saved_answers(conversation) == []
        assert (conversation.context_summary, conversation.total_tokens) == original
    assert consumer._access_refused() is False
    consumer.close.assert_not_called()


@pytest.mark.parametrize("gateway_only", [True, False])
def test_refused_chat_bills_the_model_stream(gateway_only, organization, workspace):
    from ee.falcon_ai.llm_client import FalconLLMClient

    member = _member(organization, [workspace])
    consumer = _open_socket(member)
    conversation = _conversation(member, organization, workspace)
    model = "gpt-4o-mini"

    async def stream(client, *args, **kwargs):
        if gateway_only:
            client._gateway_cost = 0.25
        yield {
            "model": model,
            "usage": {} if gateway_only else {"prompt_tokens": 100},
            "choices": [{"delta": {"content": ANSWER}, "finish_reason": "stop"}],
        }

    async def end_run_on_text(frame):
        if frame["type"] == "text_delta":
            await sync_to_async(_end_access)(
                "workspace_access_removed", member, organization, workspace
            )
            await consumer._ensure_workspace()

    def price(name, usage, at=None):
        return {"total_cost": 0.1 if name == model else 0.01}

    with (
        patch.object(FalconLLMClient, "stream_with_retry", stream),
        patch("ee.falcon_ai.consumers.emit") as emit,
        patch("ee.falcon_ai.consumers.BillingConfig.get") as config,
        patch(
            "agentic_eval.core_evals.fi_utils.token_count_helper.calculate_total_cost",
            side_effect=price,
        ),
    ):
        config.return_value.calculate_ai_credits.side_effect = lambda cost: 100 * cost
        _, statuses = _run_turn(consumer, conversation, None, on_frame=end_run_on_text)

    assert statuses[-1] == "cancelled"
    assert _saved_answers(conversation) == []
    emit.assert_called_once()
    event = emit.call_args.args[0]
    assert event.properties["model_used"] == model
    assert event.amount == (25 if gateway_only else 10)


def test_late_chat_refusal_emits_one_turn_event(organization, workspace):
    member = _member(organization, [workspace])
    consumer = _open_socket(member)
    conversation = _conversation(member, organization, workspace)
    turn_id = str(uuid.uuid4())
    answer = {"id": turn_id, "content": ANSWER, "input_tokens": 12}
    emit_turn_usage = consumer._emit_turn_usage

    async def after_billing(*args, **kwargs):
        await emit_turn_usage(*args, **kwargs)
        await sync_to_async(_end_access)(
            "workspace_access_removed", member, organization, workspace
        )

    consumer._emit_turn_usage = after_billing
    with (
        patch("ee.falcon_ai.consumers.emit") as emit,
        patch("ee.falcon_ai.consumers.BillingConfig.get") as config,
    ):
        config.return_value.calculate_ai_credits.return_value = 1
        sent, _, statuses = _tool_turn(
            consumer, conversation, tokens=(12, 0), answer=answer
        )
    assert statuses[-1] == "cancelled"
    assert "done" not in sent
    emit.assert_called_once()
    assert emit.call_args.args[0].event_id == turn_id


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
    after_run=None,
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
                user=consumer.scope["user"],
                organization=consumer.organization,
                workspace=consumer.workspace,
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
    def bill_from_cost(cost_usd, *args, event_id):
        if cost_usd > 0:
            consumer_bills.append(cost_usd)

    def bill_tokens(
        input_tokens,
        output_tokens,
        model_used,
        source_id,
        gateway_cost_usd=0,
        *,
        event_id,
    ):
        if input_tokens or output_tokens or gateway_cost_usd:
            consumer_bills.append((input_tokens, output_tokens))

    consumer._emit_chat_usage_from_cost = bill_from_cost
    consumer._emit_chat_usage = bill_tokens

    with (
        (
            patch("ee.agenthub.cluster_rca.agent.ClusterAnalysisAgent", StandInAnalysis)
            if last_turn is not None
            else nullcontext()
        ),
        patch.object(falcon_bridge, "_bill_cost_from_thread", worker_bills_cost),
        patch(
            "tracer.utils.feed.post_rca_comment_to_linked_issue",
            lambda cluster_pk: posted.append(cluster_pk) or True,
        ),
    ):
        # asyncio.run waits for the worker thread before it returns.
        sent, statuses = _run_turn(
            consumer, conversation, analyse, on_frame=on_frame, after_run=after_run
        )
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
    details = {
        "source_id": str(conversation.id),
        "stopped": False,
        "workspace_id": workspace.id,
    }
    assert worker_bills == [(0.25, details)]
    assert consumer_bills == []


@pytest.mark.parametrize("forced", [False, True])
def test_refused_cluster_analysis_step_skips_dispatch_and_bills_once(
    forced, user, organization, workspace
):
    from ee.agenthub.cluster_rca import agent as rca

    member = _member(organization, [workspace])
    conversation = _conversation(member, organization, workspace)
    cluster = _cluster(organization, workspace)
    before_at = cluster.rca_at
    consumer = _open_socket(member)
    _end_access("workspace_access_removed", member, organization, workspace)
    reply = MagicMock(cost_usd=0.25)
    choice = reply.response.choices[0]
    choice.finish_reason = "tool_calls"
    choice.message.tool_calls = [
        SimpleNamespace(
            id="call-1",
            function=SimpleNamespace(name="submit_synthesis", arguments="{}"),
        )
    ]
    stop = MagicMock(cost_usd=0.25)
    stop.response.choices[0].finish_reason = "stop"
    replies = [stop, reply] if forced else [reply]
    for response in replies:
        message = response.response.choices[0].message
        message.model_dump.return_value = {}
        message.reasoning_content = message.content = None
    with (
        # The start write gate is covered in test_cluster_rca_write_gate.py;
        # this test pins the per-step refusal.
        patch(
            "ee.agenthub.cluster_rca.falcon_bridge._can_write_cluster",
            return_value=True,
        ),
        patch.object(rca, "get_gateway_client"),
        patch.object(rca, "build_project_schema_context", return_value=""),
        patch.object(rca.ClusterAnalysisAgent, "_initial_messages", return_value=[]),
        patch.object(rca.ClusterAnalysisAgent, "_execute_tool") as dispatch,
        patch.object(rca, "call_llm_raw", side_effect=replies) as model,
    ):
        sent, statuses, worker_bills, consumer_bills, posted = _cluster_analysis_turn(
            consumer, conversation, cluster, None
        )

    dispatch.assert_not_called()
    # Forced synthesis now refuses before making a second LLM call once access ends.
    assert model.call_count == 1
    assert "rca_step_start" not in sent
    assert statuses[-1] == "cancelled"
    consumer.close.assert_called_once_with(code=WORKSPACE_ACCESS_CLOSE_CODE)
    cluster.refresh_from_db()
    assert cluster.rca_synthesis == EARLIER_DIAGNOSIS
    assert cluster.rca_at == before_at
    assert posted == []
    assert _saved_answers(conversation) == []
    # Billed once, from the worker, for the run the consumer stopped.
    details = {
        "source_id": str(conversation.id),
        "stopped": True,
        "workspace_id": workspace.id,
    }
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
    consumer.close.assert_called_once_with(code=WORKSPACE_ACCESS_CLOSE_CODE)
    assert _saved_answers(conversation) == []
    # Stored before the refusal; a write already made stays.
    cluster.refresh_from_db()
    assert cluster.rca_synthesis == NEW_DIAGNOSIS
    assert posted == [str(cluster.id)]
    details = {
        "source_id": str(conversation.id),
        "stopped": False,
        "workspace_id": workspace.id,
    }
    assert worker_bills == [(0.25, details)]
    assert consumer_bills == []


def test_worker_holds_workspace_membership_through_diagnosis_update(
    organization, workspace
):
    from concurrent.futures import ThreadPoolExecutor

    from django.db import connection, connections, transaction
    from django.db.models import QuerySet

    if not connection.features.has_select_for_update_nowait:
        pytest.skip("requires independent, nonblocking row locks")
    member = _member(organization, [workspace])
    consumer = _open_socket(member)
    cluster = _cluster(organization, workspace)
    conversation = _conversation(member, organization, workspace)
    locked = []
    update = QuerySet.update

    def row_is_locked():
        try:
            with transaction.atomic():
                WorkspaceMembership.no_workspace_objects.select_for_update(
                    nowait=True
                ).get(user=member, workspace=workspace)
        except OperationalError as exc:
            # Postgres lock_not_available, not a connection or query failure.
            cause = exc.__cause__
            return (getattr(cause, "sqlstate", None) or cause.pgcode) == "55P03"
        finally:
            connections.close_all()
        return False

    def update_with_competing_reader(qs, **fields):
        if qs.model is type(cluster) and "rca_synthesis" in fields:
            with ThreadPoolExecutor(max_workers=1) as other:
                locked.append(other.submit(row_is_locked).result(timeout=10))
        return update(qs, **fields)

    def conclude(kwargs):
        _conclude(kwargs)
        return _analysis_result(cluster)

    with patch.object(QuerySet, "update", update_with_competing_reader):
        sent, *_ = _cluster_analysis_turn(consumer, conversation, cluster, conclude)
    assert locked == [True]
    assert "done" in sent
    with ThreadPoolExecutor(max_workers=1) as other:
        assert not other.submit(row_is_locked).result(timeout=10)


def test_worker_check_outage_withholds_answer_even_if_socket_is_healthy(
    organization, workspace
):
    member = _member(organization, [workspace])
    consumer = _open_socket(member)
    cluster = _cluster(organization, workspace)
    conversation = _conversation(member, organization, workspace)

    def last_turn(kwargs):
        _conclude(kwargs)
        return _analysis_result(cluster)

    # The worker's own read of the run's access alone fails, as the step is
    # released, so no write follows. A later socket check would pass.
    with patch.object(
        consumer, "_detached_access_allowed_now", side_effect=OperationalError
    ) as read:
        sent, statuses, bills, other_bills, posted = _cluster_analysis_turn(
            consumer, conversation, cluster, last_turn
        )
    read.assert_called_once()
    assert sent == ["rca_step_start", "cancelled"]
    assert statuses[-1] == "cancelled"
    cluster.refresh_from_db()
    assert cluster.rca_synthesis == EARLIER_DIAGNOSIS
    assert not posted and not _saved_answers(conversation)
    assert [cost for cost, _ in bills] == [0.25] and not other_bills


def test_open_socket_stop_rechecks_worker_write_after_last_step(
    organization, workspace
):
    member = _member(organization, [workspace])
    consumer = _open_socket(member)
    cluster = _cluster(organization, workspace)
    conversation = _conversation(member, organization, workspace)
    loops = []
    stopped = asyncio.Event()

    async def stop():
        await consumer._handle_stop()
        stopped.set()

    async def wait_for_stop():
        await asyncio.wait_for(stopped.wait(), timeout=10)

    async def remember_loop(frame):
        if frame["type"] == "rca_step_start":
            loops.append(asyncio.get_running_loop())

    def last_turn(kwargs):
        _conclude(kwargs)
        _end_access("workspace_access_removed", member, organization, workspace)
        # Stop completes while the worker still holds a finished diagnosis.
        asyncio.run_coroutine_threadsafe(stop(), loops[0]).result(10)
        return _analysis_result(cluster)

    sent, statuses, bills, other_bills, posted = _cluster_analysis_turn(
        consumer,
        conversation,
        cluster,
        last_turn,
        on_frame=remember_loop,
        after_run=wait_for_stop,
    )
    assert "stopped" in sent and statuses[-1] == "cancelled"
    cluster.refresh_from_db()
    assert cluster.rca_synthesis == EARLIER_DIAGNOSIS
    assert not posted and not _saved_answers(conversation)
    assert [cost for cost, _ in bills] == [0.25] and not other_bills


def _checked_cluster_analysis(
    consumer, conversation, cluster, access_changes, *, stored, disconnect=True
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
        if disconnect:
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
        # The worker's fresh read found the change before anything was
        # written.
        assert cluster.rca_synthesis == EARLIER_DIAGNOSIS
        assert cluster.rca_at == before_at
        assert posted == []
        # The run's check before its answer finds the change as well.
        assert saved == []
        assert statuses[-1] == "cancelled"
    # The worker reports a refusal even before the answer gets to the socket.
    details = {
        "source_id": str(conversation.id),
        "stopped": not stored,
        "workspace_id": consumer.workspace.id,
    }
    assert worker_bills == [(0.25, details)]
    assert consumer_bills == []
    if disconnect or stored:
        consumer.close.assert_not_called()
    else:
        # The open socket confirms the worker's refusal and closes as usual.
        consumer.close.assert_awaited_once()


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

    _checked_cluster_analysis(
        consumer, conversation, cluster, sign_in_changes, stored=not revoked
    )

    # The worker's read does not record the credential as used. A revoked row
    # would not move either way, hence the valid case.
    assert _credential_last_used_at(token) == last_used_at


@pytest.mark.parametrize("change", [None, *ACCESS_CHANGES])
@pytest.mark.parametrize("disconnect", [False, True])
def test_cluster_analysis_reads_access_afresh_before_it_stores(
    change, disconnect, user, organization, workspace
):
    member = _member(organization, [workspace])
    conversation = _conversation(member, organization, workspace)
    cluster = _cluster(organization, workspace)
    consumer = _open_socket(member)

    def access_changes():
        if change is not None:
            _end_access(change, member, organization, workspace)

    _checked_cluster_analysis(
        consumer,
        conversation,
        cluster,
        access_changes,
        stored=change is None,
        disconnect=disconnect,
    )


@contextmanager
def _removal_tried_at_access_read_inside_save(*access):
    """Within the block, each in-transaction access read inside the answer save
    first attempts the removal named by ``access`` from another DB connection
    and records whether it committed before the save transaction finished.
    """
    from django.db import connection, transaction

    if connection.vendor != "postgresql":
        pytest.skip("requires row locks and lock_timeout")
    original = FalconAIConsumer._detached_access_allowed_now
    committed = []

    def check_after_removal_attempt(self):
        if transaction.get_connection().in_atomic_block:
            committed.append(_removal_from_another_connection(*access))
        return original(self)

    with patch.object(
        FalconAIConsumer, "_detached_access_allowed_now", check_after_removal_attempt
    ):
        yield committed


@pytest.mark.parametrize("change", ACCESS_CHANGES)
def test_access_rows_are_locked_before_the_access_read_during_answer_save(
    change, user, organization, workspace
):
    """``_save_assistant_message`` acquires its access row locks before reading
    access, so a concurrent removal started at entry to
    ``_detached_access_allowed_now`` waits for the save transaction to commit."""
    member = _member(organization, [workspace])
    conversation = _conversation(member, organization, workspace)
    consumer = _open_socket(member)
    access = (change, member, organization, workspace)

    with _removal_tried_at_access_read_inside_save(*access) as committed:
        sent, ran, statuses = _tool_turn(consumer, conversation)

    assert committed == [False]
    assert sent == ["text_delta", "tool_call_start", "done"]
    assert ran == ["synthetic_tool"]
    assert "cancelled" not in statuses
    assert _saved_answers(conversation) == [ANSWER]
    # Once the save commits, the row locks are released and the removal succeeds.
    assert _removal_from_another_connection(*access) is True


def _saml_change_commits_now(saml_change, token):
    """Apply a SAML credential revocation or identity-provider update on a
    separate database connection with a short lock timeout. Returns whether it
    committed without blocking on a held row lock."""
    from django.db import connection, connections, transaction

    try:
        with transaction.atomic():
            with connection.cursor() as cursor:
                cursor.execute("SET LOCAL lock_timeout = '100ms'")
            if saml_change == "saml_token_revoked":
                AuthToken.objects.filter(id=token.id).update(is_active=False)
            elif saml_change == "saml_idp_updated":
                SAMLMetadataModel.no_workspace_objects.filter(
                    pk=token.origin_idp_id
                ).update(is_enabled=False)
            else:
                raise AssertionError(f"unknown saml_change {saml_change!r}")
    except OperationalError as exc:
        cause = exc.__cause__
        code = getattr(cause, "sqlstate", None) or getattr(cause, "pgcode", None)
        if code == "55P03":
            return False
        raise
    finally:
        connections.close_all()
    return True


def _saml_change_from_another_connection(saml_change, token):
    from concurrent.futures import ThreadPoolExecutor

    with ThreadPoolExecutor(max_workers=1) as other:
        return other.submit(_saml_change_commits_now, saml_change, token).result(
            timeout=10
        )


@contextmanager
def _saml_change_tried_at_access_read_inside_save(saml_change, token):
    from django.db import connection, transaction

    if connection.vendor != "postgresql":
        pytest.skip("requires row locks and lock_timeout")
    original = FalconAIConsumer._detached_access_allowed_now
    committed = []

    def check_after_saml_attempt(self):
        if transaction.get_connection().in_atomic_block:
            committed.append(_saml_change_from_another_connection(saml_change, token))
        return original(self)

    with patch.object(
        FalconAIConsumer, "_detached_access_allowed_now", check_after_saml_attempt
    ):
        yield committed


@pytest.mark.parametrize("saml_change", ["saml_token_revoked", "saml_idp_updated"])
def test_saml_revocation_and_idp_update_wait_for_answer_save_lock(
    saml_change, user, organization, workspace
):
    """On a SAML socket, both SAML credential revocation and identity-provider
    updates wait for the answer-save lock, so the save observes a consistent
    access decision before committing and subsequent checks see the change."""
    member = _member(organization, [workspace])
    conversation = _conversation(member, organization, workspace)
    token, scope = _saml_sign_in(member, organization)
    consumer = _open_socket(member, **scope)

    with _saml_change_tried_at_access_read_inside_save(saml_change, token) as committed:
        sent, ran, statuses = _tool_turn(consumer, conversation)

    assert committed == [False]
    assert sent == ["text_delta", "tool_call_start", "done"]
    assert ran == ["synthetic_tool"]
    assert "cancelled" not in statuses
    assert _saved_answers(conversation) == [ANSWER]
    # Locks are released on commit; the revocation / IdP update now succeeds
    # and invalidates subsequent detached access checks.
    assert _saml_change_from_another_connection(saml_change, token) is True
    assert consumer._detached_access_allowed_now() is False


def test_total_tokens_updated_under_save_locks_only_when_saved(organization, workspace):
    """Conversation ``total_tokens`` is incremented atomically inside
    ``_save_assistant_message`` under the answer-save locks, never via a
    separate unlocked update after billing."""
    member = _member(organization, [workspace])
    conversation = _conversation(member, organization, workspace)
    consumer = _open_socket(member)
    unlocked_calls: list[tuple] = []

    async def record_unlocked(*args, **kwargs):
        unlocked_calls.append(args)

    consumer._update_conversation_tokens = record_unlocked
    answer = {
        "id": str(uuid.uuid4()),
        "content": ANSWER,
        "input_tokens": 30,
        "output_tokens": 12,
    }
    sent, _, statuses = _tool_turn(
        consumer, conversation, tokens=(30, 12), answer=answer
    )

    assert "done" in sent
    assert "cancelled" not in statuses
    assert unlocked_calls == []
    conversation.refresh_from_db()
    assert conversation.total_tokens == 42

    # When access ends before the locked save, neither the answer nor
    # total_tokens is written.
    conv_refused = _conversation(member, organization, workspace)
    consumer_refused = _open_socket(member)
    consumer_refused._update_conversation_tokens = record_unlocked

    async def revoke_before_step():
        await sync_to_async(_end_access)(
            "workspace_access_removed", member, organization, workspace
        )

    _tool_turn(
        consumer_refused,
        conv_refused,
        tokens=(20, 5),
        answer={
            "id": str(uuid.uuid4()),
            "content": ANSWER,
            "input_tokens": 20,
            "output_tokens": 5,
        },
        before_step=revoke_before_step,
    )
    conv_refused.refresh_from_db()
    assert _saved_answers(conv_refused) == []
    assert conv_refused.total_tokens == 0
    assert unlocked_calls == []


@pytest.mark.parametrize("gateway_only", [True, False])
def test_refused_chat_bills_spend_arriving_after_first_text(
    gateway_only, organization, workspace
):
    """When usage or gateway cost arrives in a chunk after the first text
    delta and access is revoked on that later chunk, the turn is cancelled
    without saving the answer and bills the observed spend once."""
    from ee.falcon_ai.llm_client import FalconLLMClient

    member = _member(organization, [workspace])
    consumer = _open_socket(member)
    conversation = _conversation(member, organization, workspace)
    model = "gpt-4o-mini"
    text_frames = 0

    async def stream(client, *args, **kwargs):
        yield {
            "model": model,
            "choices": [{"delta": {"content": "first part"}, "finish_reason": None}],
        }
        if gateway_only:
            client._gateway_cost = 0.25
        yield {
            "model": model,
            "usage": {} if gateway_only else {"prompt_tokens": 100},
            "choices": [
                {"delta": {"content": " second part"}, "finish_reason": "stop"}
            ],
        }

    async def end_run_after_second_text(frame):
        nonlocal text_frames
        if frame["type"] == "text_delta":
            text_frames += 1
            if text_frames == 2:
                await sync_to_async(_end_access)(
                    "workspace_access_removed", member, organization, workspace
                )
                await consumer._ensure_workspace()

    def price(name, usage, at=None):
        return {"total_cost": 0.1 if name == model else 0.01}

    with (
        patch.object(FalconLLMClient, "stream_with_retry", stream),
        patch("ee.falcon_ai.consumers.emit") as emit,
        patch("ee.falcon_ai.consumers.BillingConfig.get") as config,
        patch(
            "agentic_eval.core_evals.fi_utils.token_count_helper.calculate_total_cost",
            side_effect=price,
        ),
    ):
        config.return_value.calculate_ai_credits.side_effect = lambda cost: 100 * cost
        _, statuses = _run_turn(
            consumer, conversation, None, on_frame=end_run_after_second_text
        )

    assert text_frames == 2
    assert statuses[-1] == "cancelled"
    assert _saved_answers(conversation) == []
    emit.assert_called_once()
    event = emit.call_args.args[0]
    assert event.properties["model_used"] == model
    assert event.amount == (25 if gateway_only else 10)


def test_reconnect_replay_rechecks_workspace_access_from_server(
    organization, workspace
):
    """Reconnect replay re-checks live workspace access against the server
    before replay starts and on a bounded interval during replay, stopping
    mid-replay revocations without per-frame DB queries on fast bursts."""
    from ee.falcon_ai.consumers import StreamBuffer

    member = _member(organization, [workspace])
    conversation = _conversation(member, organization, workspace)
    consumer = _open_socket(member)
    delivered: list[dict] = []

    async def send_and_revoke_after_first_replay(payload, close=False):
        delivered.append(payload)
        if payload.get("type") == "text_delta" and payload.get("seq") == 1:
            await sync_to_async(_end_access)(
                "workspace_access_removed", member, organization, workspace
            )

    consumer.send_json = send_and_revoke_after_first_replay

    buffered_events = [
        {"type": "text_delta", "seq": 1, "data": {"delta": "first"}},
        {"type": "text_delta", "seq": 2, "data": {"delta": "second"}},
    ]

    with (
        patch("ee.falcon_ai.consumers._REPLAY_WORKSPACE_RECHECK_INTERVAL_S", 0.0),
        patch.object(StreamBuffer, "get_status", return_value="done"),
        patch.object(StreamBuffer, "get_all_events", return_value=buffered_events),
    ):
        asyncio.run(
            consumer._handle_reconnect(
                {"conversation_id": str(conversation.id), "last_seq": 0}
            )
        )

    assert [e["type"] for e in delivered] == ["reconnect_status", "text_delta"]
    assert delivered[1]["seq"] == 1
    consumer.close.assert_called_once_with(code=WORKSPACE_ACCESS_CLOSE_CODE)
