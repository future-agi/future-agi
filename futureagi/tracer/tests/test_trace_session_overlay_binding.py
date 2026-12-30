import threading
import uuid
from unittest import mock

import pytest
from django.db import close_old_connections, connection
from rest_framework import status
from rest_framework.test import APIClient

from accounts.models.organization import Organization
from accounts.models.organization_membership import OrganizationMembership
from accounts.models.user import User
from accounts.models.workspace import Workspace, WorkspaceMembership
from model_hub.models.ai_model import AIModel
from tfc.constants.levels import Level
from tfc.constants.roles import OrganizationRoles
from tfc.middleware.workspace_context import clear_workspace_context
from tracer.models.project import Project
from tracer.models.trace_session import TraceSession, TraceSessionOverlay

_PASSWORD = "testpassword123"
_OTHER_PROJECT_OVERLAY_NAME = "PRIVATE_OTHER_PROJECT_OVERLAY_LABEL"


def _create_user(
    organization,
    *,
    email_prefix,
    name,
    org_role,
    org_level,
    workspace=None,
    workspace_role=None,
    workspace_level=None,
):
    user = User.objects.create_user(
        email=f"{email_prefix}-{uuid.uuid4().hex[:8]}@futureagi.com",
        password=_PASSWORD,
        name=name,
        organization=organization,
        organization_role=org_role,
    )
    org_membership, _ = OrganizationMembership.no_workspace_objects.update_or_create(
        user=user,
        organization=organization,
        defaults={
            "role": org_role,
            "level": org_level,
            "is_active": True,
        },
    )
    if workspace is not None:
        WorkspaceMembership.no_workspace_objects.update_or_create(
            user=user,
            workspace=workspace,
            defaults={
                "role": workspace_role,
                "level": workspace_level,
                "organization_membership": org_membership,
                "is_active": True,
            },
        )
    return user


def _jwt_client(user, organization, workspace):
    client = APIClient()
    login_resp = client.post(
        "/accounts/token/",
        {"email": user.email, "password": _PASSWORD},
        format="json",
    )
    assert login_resp.status_code == status.HTTP_200_OK, login_resp.content
    client.credentials(
        HTTP_AUTHORIZATION=f"Bearer {login_resp.data['access']}",
        HTTP_X_ORGANIZATION_ID=str(organization.id),
        HTTP_X_WORKSPACE_ID=str(workspace.id),
    )
    return client


def _build_overlay_env():
    clear_workspace_context()
    org = Organization.objects.create(name="Session Overlay Scope Org")
    owner = _create_user(
        org,
        email_prefix="overlay-owner",
        name="Overlay Owner",
        org_role=OrganizationRoles.OWNER,
        org_level=Level.OWNER,
    )
    ws_a = Workspace.objects.create(
        name="Overlay Workspace A",
        organization=org,
        is_default=False,
        is_active=True,
        created_by=owner,
    )
    ws_b = Workspace.objects.create(
        name="Overlay Workspace B",
        organization=org,
        is_default=False,
        is_active=True,
        created_by=owner,
    )
    member_a = _create_user(
        org,
        email_prefix="overlay-member-a",
        name="Overlay Member A",
        org_role=OrganizationRoles.MEMBER,
        org_level=Level.MEMBER,
        workspace=ws_a,
        workspace_role=OrganizationRoles.WORKSPACE_MEMBER,
        workspace_level=Level.WORKSPACE_MEMBER,
    )

    other_org = Organization.objects.create(name="Other Overlay Org")
    other_owner = _create_user(
        other_org,
        email_prefix="overlay-other-owner",
        name="Other Overlay Owner",
        org_role=OrganizationRoles.OWNER,
        org_level=Level.OWNER,
    )
    other_ws = Workspace.objects.create(
        name="Other Overlay Workspace",
        organization=other_org,
        is_default=True,
        is_active=True,
        created_by=other_owner,
    )

    clear_workspace_context()
    project_a = Project.no_workspace_objects.create(
        name="Overlay Project A1",
        organization=org,
        workspace=ws_a,
        model_type=AIModel.ModelTypes.GENERATIVE_LLM,
        trace_type="observe",
    )
    project_a2 = Project.no_workspace_objects.create(
        name="Overlay Project A2",
        organization=org,
        workspace=ws_a,
        model_type=AIModel.ModelTypes.GENERATIVE_LLM,
        trace_type="observe",
    )
    project_b = Project.no_workspace_objects.create(
        name="Overlay Project B",
        organization=org,
        workspace=ws_b,
        model_type=AIModel.ModelTypes.GENERATIVE_LLM,
        trace_type="observe",
    )
    other_org_project = Project.no_workspace_objects.create(
        name="Other Org Overlay Project",
        organization=other_org,
        workspace=other_ws,
        model_type=AIModel.ModelTypes.GENERATIVE_LLM,
        trace_type="observe",
    )

    clear_workspace_context()
    return {
        "org": org,
        "ws_a": ws_a,
        "ws_b": ws_b,
        "member_a": member_a,
        "project_a": project_a,
        "project_a2": project_a2,
        "project_b": project_b,
        "other_org_project": other_org_project,
    }


@pytest.fixture
def overlay_env(db):
    return _build_overlay_env()


def _fake_ch_reader_client(rows):
    client = mock.Mock()
    client.query.return_value = mock.Mock(result_rows=rows)
    return client


@pytest.mark.django_db
@pytest.mark.parametrize("overlay_deleted", [False, True])
def test_pg_patch_rejects_inconsistent_other_project_overlay_and_rolls_back(
    overlay_env, overlay_deleted
):
    env = overlay_env
    project_a = env["project_a"]
    project_b = env["project_b"]
    session = TraceSession.no_workspace_objects.create(
        project=project_a,
        name="orig-session-name",
        bookmarked=False,
    )
    foreign_overlay = TraceSessionOverlay._base_manager.create(
        trace_session_id=session.id,
        project_id=project_b.id,
        bookmarked=False,
        display_name=_OTHER_PROJECT_OVERLAY_NAME,
        deleted=overlay_deleted,
    )

    client = _jwt_client(env["member_a"], env["org"], env["ws_a"])
    resp = client.patch(
        f"/tracer/trace-session/{session.id}/",
        {"bookmarked": True, "name": "attempted-overwrite"},
        format="json",
    )

    assert resp.status_code == status.HTTP_400_BAD_REQUEST, resp.content
    assert "Session ownership changed" in str(resp.json())
    assert _OTHER_PROJECT_OVERLAY_NAME not in resp.content.decode()

    session.refresh_from_db()
    assert session.name == "orig-session-name"
    assert session.bookmarked is False

    foreign_overlay.refresh_from_db()
    assert foreign_overlay.project_id == project_b.id
    assert foreign_overlay.display_name == _OTHER_PROJECT_OVERLAY_NAME
    assert foreign_overlay.bookmarked is False
    assert foreign_overlay.deleted is overlay_deleted


@pytest.mark.django_db
def test_pg_patch_validated_same_workspace_project_reassignment_is_atomic(overlay_env):
    env = overlay_env
    project_a = env["project_a"]
    project_a2 = env["project_a2"]
    project_b = env["project_b"]

    session = TraceSession.no_workspace_objects.create(
        project=project_a,
        name="before-move",
        bookmarked=False,
    )
    overlay = TraceSessionOverlay._base_manager.create(
        trace_session_id=session.id,
        project_id=project_a.id,
        display_name="before-move",
        bookmarked=False,
    )

    client = _jwt_client(env["member_a"], env["org"], env["ws_a"])
    move_resp = client.patch(
        f"/tracer/trace-session/{session.id}/",
        {"project": str(project_a2.id), "bookmarked": True, "name": "after-move"},
        format="json",
    )

    assert move_resp.status_code == status.HTTP_200_OK, move_resp.content
    body = move_resp.json()
    assert body["project"] == str(project_a2.id)
    assert body["bookmarked"] is True
    assert body["name"] == "after-move"

    session.refresh_from_db()
    overlay.refresh_from_db()
    assert session.project_id == project_a2.id
    assert session.name == "after-move"
    assert session.bookmarked is True
    assert overlay.project_id == project_a2.id
    assert overlay.display_name == "after-move"
    assert overlay.bookmarked is True

    # Reassignment with an incompatible overlay must reject and roll back PG too.
    conflict_session = TraceSession.no_workspace_objects.create(
        project=project_a,
        name="stay-on-a",
        bookmarked=False,
    )
    foreign_overlay = TraceSessionOverlay._base_manager.create(
        trace_session_id=conflict_session.id,
        project_id=project_b.id,
        display_name=_OTHER_PROJECT_OVERLAY_NAME,
        bookmarked=True,
    )
    bad_resp = client.patch(
        f"/tracer/trace-session/{conflict_session.id}/",
        {"project": str(project_a2.id), "name": "blocked-move"},
        format="json",
    )

    assert bad_resp.status_code == status.HTTP_400_BAD_REQUEST, bad_resp.content
    assert "Session ownership changed" in str(bad_resp.json())
    conflict_session.refresh_from_db()
    foreign_overlay.refresh_from_db()
    assert conflict_session.project_id == project_a.id
    assert conflict_session.name == "stay-on-a"
    assert foreign_overlay.project_id == project_b.id
    assert foreign_overlay.display_name == _OTHER_PROJECT_OVERLAY_NAME


@pytest.mark.django_db(transaction=True)
def test_unique_index_creation_race_handles_foreign_and_same_owner():
    env = _build_overlay_env()
    project_a = env["project_a"]
    project_b = env["project_b"]
    client = _jwt_client(env["member_a"], env["org"], env["ws_a"])

    # 1) Real PostgreSQL uniq_session_overlay race where another project wins.
    foreign_race_session = TraceSession.no_workspace_objects.create(
        project=project_a,
        name="before-foreign-race",
        bookmarked=False,
    )
    orig_save = TraceSessionOverlay.save
    foreign_injected = [False]
    worker_errors: list[BaseException] = []

    def inject_foreign_winner(instance, *args, **kwargs):
        if (
            not foreign_injected[0]
            and kwargs.get("force_insert")
            and str(instance.trace_session_id) == str(foreign_race_session.id)
        ):
            foreign_injected[0] = True

            def _insert_foreign():
                close_old_connections()
                try:
                    TraceSessionOverlay._base_manager.create(
                        trace_session_id=foreign_race_session.id,
                        project_id=project_b.id,
                        bookmarked=True,
                        display_name=_OTHER_PROJECT_OVERLAY_NAME,
                    )
                except BaseException as exc:  # pragma: no cover - asserted empty
                    worker_errors.append(exc)
                finally:
                    connection.close()

            worker = threading.Thread(target=_insert_foreign)
            worker.start()
            worker.join(timeout=5)
            assert not worker.is_alive()
        return orig_save(instance, *args, **kwargs)

    with mock.patch.object(
        TraceSessionOverlay, "save", autospec=True, side_effect=inject_foreign_winner
    ):
        race_resp = client.patch(
            f"/tracer/trace-session/{foreign_race_session.id}/",
            {"bookmarked": True, "name": "lost-race-write"},
            format="json",
        )

    assert foreign_injected[0] is True
    assert worker_errors == []
    assert race_resp.status_code == status.HTTP_400_BAD_REQUEST, race_resp.content
    assert "Session ownership changed" in str(race_resp.json())

    foreign_race_session.refresh_from_db()
    assert foreign_race_session.name == "before-foreign-race"
    assert foreign_race_session.bookmarked is False

    winner_overlay = TraceSessionOverlay._base_manager.get(
        trace_session_id=foreign_race_session.id
    )
    assert winner_overlay.project_id == project_b.id
    assert winner_overlay.display_name == _OTHER_PROJECT_OVERLAY_NAME
    assert winner_overlay.bookmarked is True

    # 2) Real PostgreSQL uniq_session_overlay race where the SAME project wins.
    same_race_session = TraceSession.no_workspace_objects.create(
        project=project_a,
        name="before-same-race",
        bookmarked=False,
    )
    same_injected = [False]

    def inject_same_project_winner(instance, *args, **kwargs):
        if (
            not same_injected[0]
            and kwargs.get("force_insert")
            and str(instance.trace_session_id) == str(same_race_session.id)
        ):
            same_injected[0] = True

            def _insert_same():
                close_old_connections()
                try:
                    TraceSessionOverlay._base_manager.create(
                        trace_session_id=same_race_session.id,
                        project_id=project_a.id,
                        bookmarked=False,
                        display_name="concurrent-same-project",
                    )
                except BaseException as exc:  # pragma: no cover - asserted empty
                    worker_errors.append(exc)
                finally:
                    connection.close()

            worker = threading.Thread(target=_insert_same)
            worker.start()
            worker.join(timeout=5)
            assert not worker.is_alive()
        return orig_save(instance, *args, **kwargs)

    with mock.patch.object(
        TraceSessionOverlay,
        "save",
        autospec=True,
        side_effect=inject_same_project_winner,
    ):
        same_resp = client.patch(
            f"/tracer/trace-session/{same_race_session.id}/",
            {"bookmarked": True, "name": "same-project-final"},
            format="json",
        )

    assert same_injected[0] is True
    assert worker_errors == []
    assert same_resp.status_code == status.HTTP_200_OK, same_resp.content
    same_overlay = TraceSessionOverlay._base_manager.get(
        trace_session_id=same_race_session.id
    )
    assert same_overlay.project_id == project_a.id
    assert same_overlay.bookmarked is True
    assert same_overlay.display_name == "same-project-final"


def _workspace_a_request(env):
    return mock.Mock(
        organization=env["org"],
        workspace=env["ws_a"],
        user=env["member_a"],
        no_workspace_access=False,
    )


