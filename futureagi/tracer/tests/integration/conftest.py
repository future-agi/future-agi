"""Integration suite fixtures (sub-package scoped).

These do not leak into the parent ``tracer/tests/`` namespace — only tests
collected from ``futureagi/tracer/tests/integration/`` resolve these fixtures.
"""

import uuid
from types import SimpleNamespace

import pytest


def _new_project(organization, workspace, name):
    from model_hub.models.ai_model import AIModel
    from tracer.models.project import Project

    return Project.objects.create(
        name=name,
        organization=organization,
        workspace=workspace,
        model_type=AIModel.ModelTypes.GENERATIVE_LLM,
        trace_type="observe",
        metadata={},
        session_config=[
            {"id": "session_input", "name": "Session Input", "is_visible": True},
        ],
    )


def _corpus(organization, workspace, user, project, writer, counts):
    return SimpleNamespace(
        organization=organization,
        workspace=workspace,
        user=user,
        project=project,
        rows=writer.seeded,
        eval_config_id=writer.eval_config_id,
        annotation_label_id=writer.annotation_label_id,
        choice_eval_config_id=writer.choice_eval_config_id,
        pf_eval_config_id=writer.pf_eval_config_id,
        text_label_id=writer.text_label_id,
        thumbs_label_id=writer.thumbs_label_id,
        categorical_label_id=writer.categorical_label_id,
        annotator_user_id=writer.annotator_user_id,
        counts=counts,
    )


@pytest.fixture(scope="module")
def integration_setup(django_db_setup, django_db_blocker):
    """Module-scoped: commit org/user/workspace/project + seed corpus once per
    module outside the per-test transaction. Module scope ensures pytest tears
    down and re-seeds if xdist worksteal interleaves a ``django_db(transaction=True)``
    test from another module (which flushes Postgres) on the same worker."""
    from accounts.models.organization import Organization
    from accounts.models.organization_membership import OrganizationMembership
    from accounts.models.user import User
    from accounts.models.workspace import Workspace, WorkspaceMembership
    from tfc.constants.levels import Level
    from tfc.constants.roles import OrganizationRoles
    from tfc.middleware.workspace_context import (
        clear_workspace_context,
        set_workspace_context,
    )
    from tracer.tests.integration._seed import DualWriter

    with django_db_blocker.unblock():
        clear_workspace_context()
        org = Organization.objects.create(name=f"int_test_org_{uuid.uuid4().hex[:8]}")
        set_workspace_context(organization=org)
        user = User.objects.create_user(
            email=f"integration-{uuid.uuid4().hex[:8]}@futureagi.com",
            password="testpassword123",
            name="Integration Test User",
            organization=org,
            organization_role=OrganizationRoles.OWNER,
        )
        membership, _ = OrganizationMembership.no_workspace_objects.get_or_create(
            user=user,
            organization=org,
            defaults={
                "role": OrganizationRoles.OWNER,
                "level": Level.OWNER,
                "is_active": True,
            },
        )
        ws = Workspace.objects.create(
            name="Integration Test Workspace",
            organization=org,
            is_default=True,
            is_active=True,
            created_by=user,
        )
        WorkspaceMembership.no_workspace_objects.get_or_create(
            user=user,
            workspace=ws,
            defaults={
                "role": "Workspace Owner",
                "level": Level.OWNER,
                "is_active": True,
                "organization_membership": membership,
            },
        )
        set_workspace_context(workspace=ws, organization=org, user=user)
        project = _new_project(org, ws, "Integration Test Observe")
        writer = DualWriter()
        counts = writer.seed_base_corpus(project=project)

    yield _corpus(org, ws, user, project, writer, counts)

    with django_db_blocker.unblock():
        org.delete()


@pytest.fixture(scope="module")
def voice_integration_setup(django_db_blocker, integration_setup):
    """Module-scoped voice-only project + corpus for voiceCalls cases."""
    from tracer.tests.integration._seed import DualWriter

    org, ws = integration_setup.organization, integration_setup.workspace
    with django_db_blocker.unblock():
        project = _new_project(org, ws, "Integration Test Voice")
        writer = DualWriter()
        counts = writer.seed_voice_corpus(project=project)

    yield _corpus(org, ws, integration_setup.user, project, writer, counts)


# Per-test wrappers — each requests ``db`` so per-test writes roll back.


@pytest.fixture
def organization(integration_setup, db):
    return integration_setup.organization


@pytest.fixture
def workspace(integration_setup, db, organization):
    from tfc.middleware.workspace_context import (
        clear_workspace_context,
        set_workspace_context,
    )

    clear_workspace_context()
    set_workspace_context(
        workspace=integration_setup.workspace,
        organization=organization,
        user=integration_setup.user,
    )
    yield integration_setup.workspace
    clear_workspace_context()


@pytest.fixture
def user(integration_setup, db):
    return integration_setup.user


@pytest.fixture
def observe_project(integration_setup, db):
    return integration_setup.project


@pytest.fixture
def seeded_corpus(integration_setup, db):
    return integration_setup


@pytest.fixture
def voice_corpus(voice_integration_setup, db):
    return voice_integration_setup
