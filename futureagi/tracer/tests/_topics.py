"""What the Topics API tests share: Topics licensed and switched on, people
in each role, and fixture projects, settings and topics."""

from __future__ import annotations

import uuid
from concurrent.futures import ThreadPoolExecutor

from django.db import OperationalError, connection, transaction

from accounts.models.organization_membership import OrganizationMembership
from accounts.models.user import User
from accounts.models.workspace import Workspace
from conftest import WorkspaceAwareAPIClient
from model_hub.models.ai_model import AIModel
from tfc.constants.levels import Level
from tfc.constants.roles import OrganizationRoles
from tracer.models.project import Project
from tracer.models.topics import Topic, TopicConfig, TopicConfigStatus
from tracer.tests.test_instant_eval_insights_licensing import enterprise
from tracer.tests.test_instant_eval_insights_roles import _signed_in


def switch_on(settings, monkeypatch, *features) -> None:
    """Topics licensed (with ``features`` too) on a self-hosted install with
    Topics switched on, and Insights' models left at their defaults, which
    are Turing's: the licence decides the model gate."""
    enterprise("topics", *features)
    settings.CLOUD_DEPLOYMENT = ""
    settings.TOPICS_TAB = True
    for name in ("INSIGHTS_FAST_MODEL", "INSIGHTS_THINKING_MODEL"):
        setattr(settings, name, None)
        monkeypatch.delenv(name, raising=False)


def viewer(organization, workspace):
    return _signed_in(
        organization,
        workspace,
        org_role=OrganizationRoles.MEMBER_VIEW_ONLY,
        org_level=Level.VIEWER,
        ws_role=OrganizationRoles.WORKSPACE_VIEWER,
        ws_level=Level.WORKSPACE_VIEWER,
    )


def without_workspace(monkeypatch, organization, user):
    """A client whose requests resolve the organization but no workspace."""
    from rest_framework.views import APIView

    initial = APIView.initial

    def initial_without_workspace(view, request, *args, **kwargs):
        request.organization = organization
        request.workspace = None
        return initial(view, request, *args, **kwargs)

    monkeypatch.setattr(APIView, "initial", initial_without_workspace)
    client = WorkspaceAwareAPIClient()
    client.force_authenticate(user=user)
    return client


def member(organization):
    """A Member of the organization, in no workspace."""
    person = User.objects.create_user(
        email=f"member-{uuid.uuid4().hex[:8]}@futureagi.com",
        password="testpassword123",
        name="Member",
        organization=organization,
        organization_role=OrganizationRoles.MEMBER,
    )
    OrganizationMembership.no_workspace_objects.update_or_create(
        user=person,
        organization=organization,
        defaults={
            "role": OrganizationRoles.MEMBER,
            "level": Level.MEMBER,
            "is_active": True,
        },
    )
    return person


def elsewhere(organization, user):
    """A project of ``organization`` in a workspace the caller isn't in."""
    return Project.objects.create(
        name="Elsewhere",
        organization=organization,
        workspace=Workspace.objects.create(
            name=f"Other {uuid.uuid4().hex[:10]}",
            organization=organization,
            created_by=user,
        ),
        model_type=AIModel.ModelTypes.GENERATIVE_LLM,
        trace_type="observe",
    )


def live(project, **fields) -> TopicConfig:
    return TopicConfig.objects.create(
        project=project, enabled=True, status=TopicConfigStatus.LIVE, **fields
    )


def topic(project, name, lens="want", **fields) -> Topic:
    return Topic.objects.create(project=project, lens=lens, name=name, **fields)


def project_is_free(project) -> bool:
    """Whether another connection can take the project's row right now, as a
    delete, a drain or a trace's arrival would. Only for tests whose rows are
    committed (``transaction=True``)."""

    def take() -> bool:
        try:
            with transaction.atomic():
                rows = Project._base_manager.select_for_update(no_key=True, nowait=True)
                rows.get(pk=project.pk)
        except OperationalError:
            return False
        finally:
            connection.close()
        return True

    with ThreadPoolExecutor(max_workers=1) as pool:
        return pool.submit(take).result(timeout=10)
