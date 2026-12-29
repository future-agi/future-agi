"""Support sessions may investigate a cluster without posting to Linear.

Error Feed's Linear views refuse support sessions, and a cluster-RCA run
started from a support WebSocket session (or from a ``ToolContext`` whose
``support_session`` flag is unknown) must not trigger external Linear writes
through ``post_rca_comment_to_linked_issue`` either.
"""

import asyncio
import threading
import uuid
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest
from django.utils import timezone

from accounts.models.organization import Organization
from accounts.models.organization_membership import OrganizationMembership
from accounts.models.user import User
from accounts.models.workspace import Workspace, WorkspaceMembership
from ai_tools.base import ToolContext
from ee.agenthub.cluster_rca import falcon_bridge
from ee.agenthub.cluster_rca.constants import Confidence
from ee.agenthub.cluster_rca.types import ClusterAnalysisResult, ClusterSynthesis
from ee.falcon_ai.models import Skill
from ee.falcon_ai.tests.test_run_access import _open_socket
from ee.falcon_ai.tests.test_workspace_memories import _conversation, _member
from model_hub.models.ai_model import AIModel
from tfc.constants.levels import Level
from tfc.constants.roles import OrganizationRoles
from tracer.models.project import Project
from tracer.models.trace_error_analysis import ClusterSource, TraceErrorGroup

EARLIER_DIAGNOSIS = "Earlier completed root cause."
NEW_DIAGNOSIS = "Fresh root cause from the cluster analysis run."


def _linked_cluster():
    user = User.objects.create_user(
        email=f"rca-support-{uuid.uuid4().hex[:8]}@futureagi.com",
        password="x",
        name="Rca Support",
    )
    org = Organization.objects.create(name=f"Rca Support Org {uuid.uuid4().hex[:6]}")
    workspace = Workspace.objects.create(
        name="Rca Support WS",
        organization=org,
        created_by=user,
        is_default=True,
        is_active=True,
    )
    # The run stores only for a user who may edit the workspace.
    membership = OrganizationMembership._base_manager.create(
        user=user,
        organization=org,
        is_active=True,
        role=OrganizationRoles.MEMBER,
        level=Level.MEMBER,
    )
    WorkspaceMembership._base_manager.create(
        user=user,
        workspace=workspace,
        organization_membership=membership,
        is_active=True,
        role=OrganizationRoles.WORKSPACE_MEMBER,
        level=Level.WORKSPACE_MEMBER,
    )
    project = Project.objects.create(
        name="Rca Support Project",
        organization=org,
        workspace=workspace,
        model_type=AIModel.ModelTypes.GENERATIVE_LLM,
        trace_type="observe",
    )
    now = timezone.now()
    cluster = TraceErrorGroup.objects.create(
        project=project,
        cluster_id=f"E-{uuid.uuid4().hex[:8]}",
        error_type="auth-timeout",
        source=ClusterSource.SCANNER,
        title="auth timeout under load",
        first_seen=now - timedelta(hours=6),
        last_seen=now,
        error_count=12,
        unique_traces=9,
        external_issue_id="LIN-9001",
        rca_synthesis=EARLIER_DIAGNOSIS,
        rca_fix="Earlier fix.",
        rca_confidence="H",
        rca_at=now - timedelta(hours=1),
        rca_failures_at_run=10,
    )
    return user, org, workspace, cluster


def _authored_result():
    return ClusterAnalysisResult(
        cluster_id="E-support",
        synthesis=ClusterSynthesis(
            synthesis=NEW_DIAGNOSIS,
            fix="Increase pool size.",
            confidence=Confidence.HIGH,
        ),
        terminated_reason="synthesis_submitted",
        investigation_complete=True,
        synthesis_is_last_resort=False,
        cost_usd=0.0,
    )


def _stand_in_agent_class(result):
    class _StandInAgent:
        def __init__(self, **kwargs):
            self.kwargs = kwargs

        def run(self):
            return result

    return _StandInAgent


def _drive_bridge(cluster, tool_context):
    posted: list[str] = []

    def _resolve(*args, **kwargs):
        return str(cluster.id), str(cluster.project_id), 12

    async def _send(frame):
        return None

    with (
        patch.object(falcon_bridge, "_resolve_cluster", _resolve),
        patch.object(falcon_bridge, "_bill_cost_from_thread"),
        patch(
            "ee.agenthub.cluster_rca.agent.ClusterAnalysisAgent",
            _stand_in_agent_class(_authored_result()),
        ),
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
                send_callback=_send,
            )
        )
    cluster.refresh_from_db()
    return reply, posted


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("support_session", [True, None])
def test_support_or_unknown_session_stores_diagnosis_without_posting_to_linear(
    support_session,
):
    user, org, workspace, cluster = _linked_cluster()
    tool_context = ToolContext(
        user=user,
        organization=org,
        workspace=workspace,
        support_session=support_session,
    )

    reply, posted = _drive_bridge(cluster, tool_context)

    assert reply is not None
    assert NEW_DIAGNOSIS in reply["content"]
    assert cluster.rca_synthesis == NEW_DIAGNOSIS
    assert posted == []


@pytest.mark.django_db(transaction=True)
def test_normal_user_session_still_posts_rca_comment_to_linked_issue():
    user, org, workspace, cluster = _linked_cluster()
    tool_context = ToolContext(
        user=user,
        organization=org,
        workspace=workspace,
        support_session=False,
    )

    reply, posted = _drive_bridge(cluster, tool_context)

    assert reply is not None
    assert NEW_DIAGNOSIS in reply["content"]
    assert cluster.rca_synthesis == NEW_DIAGNOSIS
    assert posted == [str(cluster.id)]


@pytest.mark.django_db(transaction=True)
def test_skipped_linked_issue_post_still_runs_post_write_access_check():
    _, _, _, cluster = _linked_cluster()
    access_ended = threading.Event()
    reads: list[int] = []
    posted: list[str] = []

    def access_refused() -> bool:
        reads.append(1)
        return len(reads) >= 2

    with patch(
        "tracer.utils.feed.post_rca_comment_to_linked_issue",
        lambda cluster_pk: posted.append(cluster_pk) or True,
    ):
        stored = falcon_bridge.persist_run_result(
            str(cluster.id),
            _authored_result(),
            error_count_at_run=12,
            trace=None,
            access_ended=access_ended,
            access_refused=access_refused,
            post_linked_issue=False,
        )

    assert stored is True
    assert len(reads) == 2
    assert access_ended.is_set() is True
    assert posted == []


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize(
    ("support_session", "should_post"),
    [(True, False), (False, True)],
)
def test_consumer_propagates_support_session_into_cluster_rca_linear_post(
    support_session, should_post
):
    _, org, workspace, cluster = _linked_cluster()
    member = _member(org, [workspace])
    conversation = _conversation(member, org, workspace)
    skill, _ = Skill.no_workspace_objects.get_or_create(
        slug="cluster-rca",
        organization=None,
        defaults={"name": "Cluster RCA", "is_builtin": True, "is_active": True},
    )
    consumer = _open_socket(member, support_session=support_session)
    posted: list[str] = []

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
            patch.object(falcon_bridge, "_bill_cost_from_thread"),
            patch(
                "ee.agenthub.cluster_rca.agent.ClusterAnalysisAgent",
                _stand_in_agent_class(_authored_result()),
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
                AsyncMock(),
            ),
        ):
            asyncio.run(_run())
    finally:
        consumer._guard.stop()

    cluster.refresh_from_db()
    assert cluster.rca_synthesis == NEW_DIAGNOSIS
    assert posted == ([str(cluster.id)] if should_post else [])
