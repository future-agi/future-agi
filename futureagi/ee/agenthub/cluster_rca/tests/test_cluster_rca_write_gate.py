"""Only a caller who may edit the workspace changes a cluster's saved analysis.

A cluster-analysis run over the Falcon socket overwrites the cluster's saved
diagnosis and posts it to a linked issue. A caller without write access to
the cluster's workspace (a Viewer) is refused before the run starts, and a
caller who loses write access during the run stores and posts nothing.
"""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest
from django.db import OperationalError
from structlog.testing import capture_logs

from accounts.models.user import User
from accounts.models.workspace import Workspace, WorkspaceMembership
from ai_tools.base import ToolContext
from ee.agenthub.cluster_rca import falcon_bridge
from ee.agenthub.cluster_rca.tests import test_falcon_bridge as _tfb
from ee.agenthub.cluster_rca.tests.test_support_session_linear_comment import (
    _linked_cluster,
)
from ee.falcon_ai.models import Skill
from ee.falcon_ai.tests.test_falcon_kb_org_wide_scope import _org_user
from ee.falcon_ai.tests.test_run_access import _cluster, _open_socket
from ee.falcon_ai.tests.test_workspace_memories import _conversation, _member
from tfc.constants.levels import Level
from tracer.models.project import Project

pytestmark = pytest.mark.django_db(transaction=True)

_WRITE_REFUSAL = falcon_bridge._WRITE_REFUSAL


def _org_level_user(organization, level: int) -> User:
    """Synthetic organization user at ``level``, with no workspace membership."""
    return _org_user(organization, role=Level.LEVEL_TO_ORG_STRING[level], level=level)


def _set_workspace_level(member, workspace, level: int) -> None:
    WorkspaceMembership.no_workspace_objects.filter(
        user=member, workspace=workspace
    ).update(level=level, role=Level.to_ws_role(level))


def _viewer(organization, workspace) -> User:
    member = _member(organization, [workspace])
    _set_workspace_level(member, workspace, Level.WORKSPACE_VIEWER)
    return member


def _write_refusals(frames: list[dict]) -> list[dict]:
    return [
        f
        for f in frames
        if f.get("type") == "error"
        and (f.get("data") or {}).get("error") == _WRITE_REFUSAL
    ]


def _stand_in_agent(built: list[dict]):
    class _StandInAgent:
        def __init__(self, **kwargs):
            built.append(kwargs)

        def run(self):
            return _tfb._authored_result()

    return _StandInAgent


def _run_bridge(tool_context, cluster) -> SimpleNamespace:
    """Run ``run_cluster_rca`` with the real cluster resolution and persist."""
    frames: list[dict] = []
    posted: list[str] = []
    built: list[dict] = []

    async def send(frame):
        frames.append(frame)

    with (
        patch(
            "ee.agenthub.cluster_rca.agent.ClusterAnalysisAgent",
            _stand_in_agent(built),
        ),
        patch.object(falcon_bridge, "_bill_cost_from_thread") as bill,
        patch(
            "tracer.utils.feed.post_rca_comment_to_linked_issue",
            lambda cluster_pk: posted.append(cluster_pk) or True,
        ),
    ):
        reply = asyncio.run(
            falcon_bridge.run_cluster_rca(
                tool_context=tool_context,
                context_info={
                    "entity_type": "error_cluster",
                    "entity_id": cluster.cluster_id,
                },
                user_message="/cluster-rca",
                send_callback=send,
            )
        )
    cluster.refresh_from_db()
    return SimpleNamespace(
        reply=reply, frames=frames, posted=posted, built=built, bill=bill
    )


class TestCanWriteCluster:
    """The bridge's write check reads live rows and fails closed."""

    @staticmethod
    def _allowed(user, organization, cluster) -> bool:
        return falcon_bridge._can_write_cluster(
            SimpleNamespace(user=user, organization=organization),
            str(cluster.project_id),
        )

    @pytest.mark.parametrize("level", [Level.WORKSPACE_MEMBER, Level.WORKSPACE_ADMIN])
    def test_workspace_writer_may_write(self, level):
        _, org, workspace, cluster = _linked_cluster()
        member = _member(org, [workspace])
        _set_workspace_level(member, workspace, level)

        assert self._allowed(member, org, cluster) is True

    def test_workspace_viewer_may_not_write(self):
        _, org, workspace, cluster = _linked_cluster()

        assert self._allowed(_viewer(org, workspace), org, cluster) is False

    @pytest.mark.parametrize("level", [Level.ADMIN, Level.OWNER])
    def test_org_admin_or_owner_may_write_a_project_without_workspace(self, level):
        _, org, _, _ = _linked_cluster()
        cluster = _cluster(org, None)
        assert cluster.project.workspace_id is None

        assert self._allowed(_org_level_user(org, level), org, cluster) is True

    def test_org_member_may_not_write_a_project_without_workspace(self):
        _, org, _, _ = _linked_cluster()
        cluster = _cluster(org, None)
        assert cluster.project.workspace_id is None

        assert self._allowed(_member(org, []), org, cluster) is False

    def test_inactive_user_may_not_write(self):
        _, org, workspace, cluster = _linked_cluster()
        member = _member(org, [workspace])
        User.objects.filter(pk=member.pk).update(is_active=False)

        assert self._allowed(member, org, cluster) is False

    def test_inactive_workspace_may_not_be_written(self):
        _, org, workspace, cluster = _linked_cluster()
        member = _member(org, [workspace])
        Workspace.no_workspace_objects.filter(pk=workspace.pk).update(is_active=False)

        assert self._allowed(member, org, cluster) is False

    def test_project_of_another_organization_may_not_be_written(self):
        _, org, workspace, _ = _linked_cluster()
        _, _, _, other_cluster = _linked_cluster()
        member = _member(org, [workspace])

        assert self._allowed(member, org, other_cluster) is False

    def test_context_without_user_may_not_write(self):
        _, org, _, cluster = _linked_cluster()

        allowed = falcon_bridge._can_write_cluster(
            SimpleNamespace(organization=org), str(cluster.project_id)
        )

        assert allowed is False

    def test_user_without_pk_may_not_write(self):
        _, org, _, cluster = _linked_cluster()

        assert self._allowed(SimpleNamespace(), org, cluster) is False

    def test_failed_lookup_fails_closed_and_is_logged(self):
        _, org, workspace, cluster = _linked_cluster()
        member = _member(org, [workspace])

        with (
            patch.object(
                Project.no_workspace_objects,
                "filter",
                side_effect=OperationalError("synthetic lookup failure"),
            ),
            capture_logs() as logs,
        ):
            allowed = self._allowed(member, org, cluster)

        assert allowed is False
        assert [
            entry
            for entry in logs
            if entry.get("event") == "cluster_rca_bridge_write_check_failed"
        ]


def _consumer_turn(member, organization, workspace, cluster, *, demote=False):
    """Send ``/cluster-rca`` over a real socket, ``AgentLoop`` and ``ToolContext``.

    Only the analysis agent, the model client, the transport and the stream
    buffer are stand-ins. With ``demote``, the member becomes a workspace
    Viewer once the socket is open.
    """
    conversation = _conversation(member, organization, workspace)
    skill, _ = Skill.no_workspace_objects.get_or_create(
        slug="cluster-rca",
        organization=None,
        defaults={"name": "Cluster RCA", "is_builtin": True, "is_active": True},
    )
    consumer = _open_socket(member)
    if demote:
        _set_workspace_level(member, workspace, Level.WORKSPACE_VIEWER)
    posted: list[str] = []
    built: list[dict] = []
    send_json = AsyncMock()

    def _no_billing(*args, **kwargs):
        return None

    consumer._emit_chat_usage = _no_billing
    consumer._emit_chat_usage_from_cost = _no_billing

    def _resolve(*args, **kwargs):
        return str(cluster.id), str(cluster.project_id), 12

    async def _run():
        await consumer._start_agent_run(
            consumer._run_agent(
                str(conversation.id),
                "/cluster-rca",
                "general",
                context_info={
                    "entity_type": "error_cluster",
                    "entity_id": cluster.cluster_id,
                },
                skill_id=str(skill.id),
            )
        )

    try:
        with (
            patch.object(falcon_bridge, "_resolve_cluster", _resolve),
            patch.object(falcon_bridge, "_bill_cost_from_thread") as bill,
            patch(
                "ee.agenthub.cluster_rca.agent.ClusterAnalysisAgent",
                _stand_in_agent(built),
            ),
            patch(
                "tracer.utils.feed.post_rca_comment_to_linked_issue",
                lambda cluster_pk: posted.append(cluster_pk) or True,
            ),
            patch(
                "ee.falcon_ai.agent.FalconLLMClient",
                return_value=SimpleNamespace(_gateway_cost=0),
            ),
            patch(
                "ee.falcon_ai.consumers.check_usage",
                return_value=SimpleNamespace(allowed=True, reason=""),
            ),
            patch("ee.falcon_ai.consumers.StreamBuffer"),
            patch(
                "channels.generic.websocket.AsyncJsonWebsocketConsumer.send_json",
                send_json,
            ),
        ):
            asyncio.run(_run())
    finally:
        consumer._guard.stop()

    cluster.refresh_from_db()
    return SimpleNamespace(
        consumer=consumer,
        frames=[c.args[0] for c in send_json.await_args_list],
        posted=posted,
        built=built,
        bill=bill,
    )


def test_viewer_cluster_rca_over_the_socket_is_refused():
    _, org, workspace, cluster = _linked_cluster()
    before_at = cluster.rca_at
    member = _member(org, [workspace])

    turn = _consumer_turn(member, org, workspace, cluster, demote=True)

    assert cluster.rca_synthesis == _tfb.EARLIER_DIAGNOSIS
    assert cluster.rca_at == before_at
    assert turn.posted == [], "a Viewer's run posted to the linked issue"
    assert turn.built == [], "the analysis agent was built for a Viewer"
    turn.bill.assert_not_called()
    assert len(_write_refusals(turn.frames)) == 1
    turn.consumer.close.assert_not_called()


def test_member_cluster_rca_over_the_socket_stores_and_posts():
    _, org, workspace, cluster = _linked_cluster()
    member = _member(org, [workspace])

    turn = _consumer_turn(member, org, workspace, cluster)

    assert cluster.rca_synthesis == _tfb.NEW_DIAGNOSIS
    assert turn.posted == [str(cluster.id)]
    assert len(turn.built) == 1
    turn.bill.assert_called_once()
    assert _write_refusals(turn.frames) == []
    turn.consumer.close.assert_not_called()


def test_member_demoted_during_the_run_stores_and_posts_nothing():
    cluster = _tfb.TestRunClusterRcaPersistsThroughTheWorker._cluster()
    before = (cluster.rca_at, cluster.rca_trace)
    workspace = cluster.project.workspace
    consumer = _tfb._member_socket(cluster)
    frames: list[dict] = []

    async def record(frame):
        frames.append(frame)

    def last_turn(kwargs):
        # Runs in the worker thread, after the start check passed.
        _set_workspace_level(consumer.user, workspace, Level.WORKSPACE_VIEWER)
        kwargs["on_event"](
            "synthesis", {"synthesis": _tfb.NEW_DIAGNOSIS, "confidence": "H"}
        )
        return _tfb._authored_result()

    turn = _tfb.TestClusterAnalysisTurnThroughTheConsumer()._drive(
        cluster, consumer, last_turn, on_frame=record
    )

    cluster.refresh_from_db()
    assert cluster.rca_synthesis == _tfb.EARLIER_DIAGNOSIS
    assert (cluster.rca_at, cluster.rca_trace) == before
    assert turn.posted == []
    assert "rca_synthesis" not in turn.delivered
    assert len(_write_refusals(frames)) == 1
    assert "cancelled" not in turn.statuses
    details = {
        "source_id": str(turn.conversation.id),
        "stopped": False,
        "workspace_id": workspace.id,
    }
    assert turn.worker_bills == [(0.25, details)]


@pytest.mark.parametrize(
    ("level", "stored"), [(Level.ADMIN, True), (Level.MEMBER, False)]
)
def test_no_workspace_cluster_from_the_empty_landing(level, stored):
    """An org Admin may analyse a cluster whose project has no workspace; an
    org Member may not."""
    _, org, _, _ = _linked_cluster()
    cluster = _cluster(org, None)
    assert cluster.project.workspace_id is None
    user = _org_level_user(org, level)
    tool_context = ToolContext(
        user=user, organization=org, workspace=None, support_session=False
    )

    run = _run_bridge(tool_context, cluster)

    if stored:
        assert cluster.rca_synthesis == _tfb.NEW_DIAGNOSIS
        assert run.posted == [str(cluster.id)]
    else:
        assert cluster.rca_synthesis == _tfb.EARLIER_DIAGNOSIS
        assert run.posted == []


def test_viewer_support_session_is_refused_at_the_start():
    _, org, workspace, cluster = _linked_cluster()
    before_at = cluster.rca_at
    tool_context = ToolContext(
        user=_viewer(org, workspace),
        organization=org,
        workspace=workspace,
        support_session=True,
    )

    run = _run_bridge(tool_context, cluster)

    assert cluster.rca_synthesis == _tfb.EARLIER_DIAGNOSIS
    assert cluster.rca_at == before_at
    assert run.posted == []
    assert run.built == []
    run.bill.assert_not_called()
    assert len(_write_refusals(run.frames)) == 1
    assert run.reply["content"] == ""
    assert "workspace_unavailable" not in run.reply
