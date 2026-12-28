import threading
import uuid
from datetime import UTC, datetime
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
from tracer.services.clickhouse.query_builders.base import NIL_UUID
from tracer.services.clickhouse.v2.trace_session_dict_reader import (
    resolve_session_fields,
)
from tracer.views.trace_session import (
    TraceSessionView,
    _project_queryset_for_request,
    _resolve_ch_session_fields,
)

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
def test_resolve_session_fields_ignores_wrong_project_overlay_and_keeps_ordinary_shape(
    overlay_env,
):
    env = overlay_env
    project_a = env["project_a"]
    project_b = env["project_b"]
    alias_id = str(uuid.uuid4())
    survivor_id = str(uuid.uuid4())
    first_seen = datetime(2026, 11, 1, 12, 0, tzinfo=UTC)

    TraceSessionOverlay._base_manager.create(
        trace_session_id=survivor_id,
        project_id=project_b.id,
        bookmarked=True,
        display_name=_OTHER_PROJECT_OVERLAY_NAME,
    )

    ch_rows = [
        (alias_id, survivor_id, "ext-session-1", first_seen, str(project_a.id)),
    ]
    with mock.patch(
        "tracer.services.clickhouse.v2.trace_session_dict_reader._get_client",
        return_value=_fake_ch_reader_client(ch_rows),
    ):
        unscoped = resolve_session_fields([alias_id])
        multi_project = resolve_session_fields(
            [alias_id], project_ids=[project_a.id, project_b.id]
        )

    expected_keys = {
        "external_session_id",
        "first_seen",
        "project_id",
        "bookmarked",
        "display_name",
    }
    for result in (unscoped, multi_project):
        rec = result[alias_id]
        assert set(rec.keys()) == expected_keys
        assert rec["project_id"] == str(project_a.id)
        assert rec["external_session_id"] == "ext-session-1"
        assert rec["bookmarked"] is False
        assert rec["display_name"] is None

    TraceSessionOverlay._base_manager.filter(trace_session_id=survivor_id).update(
        project_id=project_a.id,
        display_name="own-project-label",
    )
    with mock.patch(
        "tracer.services.clickhouse.v2.trace_session_dict_reader._get_client",
        return_value=_fake_ch_reader_client(ch_rows),
    ):
        ordinary = resolve_session_fields([alias_id])
        with_canonical = resolve_session_fields([alias_id], include_canonical_id=True)

    assert set(ordinary[alias_id].keys()) == expected_keys
    assert ordinary[alias_id]["bookmarked"] is True
    assert ordinary[alias_id]["display_name"] == "own-project-label"
    assert with_canonical[alias_id]["canonical_session_id"] == survivor_id
    assert with_canonical[alias_id]["display_name"] == "own-project-label"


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


@pytest.mark.django_db
def test_ch_only_patch_with_remapped_alias_writes_canonical_overlay(overlay_env):
    env = overlay_env
    project_a = env["project_a"]
    project_a2 = env["project_a2"]
    project_b = env["project_b"]
    alias_id = str(uuid.uuid4())
    survivor_id = str(uuid.uuid4())
    first_seen = datetime(2026, 11, 1, 12, 0, tzinfo=UTC)
    ch_rows = [(alias_id, survivor_id, "ext-alias", first_seen, str(project_a.id))]

    client = _jwt_client(env["member_a"], env["org"], env["ws_a"])
    with mock.patch(
        "tracer.services.clickhouse.v2.trace_session_dict_reader._get_client",
        return_value=_fake_ch_reader_client(ch_rows),
    ):
        resp = client.patch(
            f"/tracer/trace-session/{alias_id}/",
            {"bookmarked": True, "name": "canonical-rename"},
            format="json",
        )

    assert resp.status_code == status.HTTP_200_OK, resp.content
    data = resp.json()
    assert data["id"] == survivor_id
    assert data["project"] == str(project_a.id)
    assert data["bookmarked"] is True
    assert data["name"] == "canonical-rename"

    assert not TraceSessionOverlay._base_manager.filter(
        trace_session_id=alias_id
    ).exists()
    overlay = TraceSessionOverlay._base_manager.get(trace_session_id=survivor_id)
    assert overlay.project_id == project_a.id
    assert overlay.bookmarked is True
    assert overlay.display_name == "canonical-rename"

    # CH-only session cannot reassign its project via PATCH.
    with mock.patch(
        "tracer.services.clickhouse.v2.trace_session_dict_reader._get_client",
        return_value=_fake_ch_reader_client(ch_rows),
    ):
        move_resp = client.patch(
            f"/tracer/trace-session/{alias_id}/",
            {"project": str(project_a2.id), "name": "wrong-project"},
            format="json",
        )
    assert move_resp.status_code == status.HTTP_400_BAD_REQUEST, move_resp.content
    overlay.refresh_from_db()
    assert overlay.project_id == project_a.id
    assert overlay.display_name == "canonical-rename"

    # Incompatible owner on the canonical survivor blocks alias PATCH.
    other_alias = str(uuid.uuid4())
    other_survivor = str(uuid.uuid4())
    foreign_overlay = TraceSessionOverlay._base_manager.create(
        trace_session_id=other_survivor,
        project_id=project_b.id,
        bookmarked=False,
        display_name=_OTHER_PROJECT_OVERLAY_NAME,
    )
    conflict_rows = [
        (other_alias, other_survivor, "ext-conflict", first_seen, str(project_a.id))
    ]
    with mock.patch(
        "tracer.services.clickhouse.v2.trace_session_dict_reader._get_client",
        return_value=_fake_ch_reader_client(conflict_rows),
    ):
        bad_resp = client.patch(
            f"/tracer/trace-session/{other_alias}/",
            {"bookmarked": True, "name": "hijack"},
            format="json",
        )

    assert bad_resp.status_code == status.HTTP_400_BAD_REQUEST, bad_resp.content
    assert "Session ownership changed" in str(bad_resp.json())
    assert not TraceSessionOverlay._base_manager.filter(
        trace_session_id=other_alias
    ).exists()
    foreign_overlay.refresh_from_db()
    assert foreign_overlay.project_id == project_b.id
    assert foreign_overlay.display_name == _OTHER_PROJECT_OVERLAY_NAME
    assert foreign_overlay.bookmarked is False


@pytest.mark.django_db
def test_ch_only_delete_with_remapped_alias_targets_canonical_survivor(overlay_env):
    env = overlay_env
    project_a = env["project_a"]
    project_b = env["project_b"]
    alias_id = str(uuid.uuid4())
    survivor_id = str(uuid.uuid4())
    first_seen = datetime(2026, 11, 1, 12, 0, tzinfo=UTC)
    ch_rows = [(alias_id, survivor_id, "ext-del", first_seen, str(project_a.id))]

    survivor_overlay = TraceSessionOverlay._base_manager.create(
        trace_session_id=survivor_id,
        project_id=project_a.id,
        bookmarked=True,
        display_name="live-survivor-name",
    )

    client = _jwt_client(env["member_a"], env["org"], env["ws_a"])
    writer_client = mock.Mock()
    with (
        mock.patch(
            "tracer.services.clickhouse.v2.trace_session_dict_reader._get_client",
            return_value=_fake_ch_reader_client(ch_rows),
        ),
        mock.patch(
            "tracer.services.clickhouse.v2.curated_writer._get_client",
            return_value=writer_client,
        ),
    ):
        del_resp = client.delete(f"/tracer/trace-session/{alias_id}/")

    assert del_resp.status_code == status.HTTP_204_NO_CONTENT, del_resp.content
    survivor_overlay.refresh_from_db()
    assert survivor_overlay.deleted is True
    assert survivor_overlay.display_name is None
    assert survivor_overlay.bookmarked is False
    assert not TraceSessionOverlay._base_manager.filter(
        trace_session_id=alias_id
    ).exists()

    writer_client.insert.assert_called_once()
    inserted_row = writer_client.insert.call_args.args[1][0]
    assert inserted_row[0] == str(project_a.id)
    assert inserted_row[1] == survivor_id
    assert inserted_row[5] == 1

    # Alias lookup is blocked by the canonical survivor's deleted overlay even
    # if ClickHouse still returns the stale unmerged row.
    with mock.patch(
        "tracer.services.clickhouse.v2.trace_session_dict_reader._get_client",
        return_value=_fake_ch_reader_client(ch_rows),
    ):
        stale_read = client.get(f"/tracer/trace-session/{alias_id}/")
    assert stale_read.status_code == status.HTTP_400_BAD_REQUEST, stale_read.content
    assert "Session not found" in str(stale_read.json())

    # Foreign overlay on the canonical survivor rejects alias DELETE before CH write.
    other_alias = str(uuid.uuid4())
    other_survivor = str(uuid.uuid4())
    foreign_overlay = TraceSessionOverlay._base_manager.create(
        trace_session_id=other_survivor,
        project_id=project_b.id,
        bookmarked=True,
        display_name=_OTHER_PROJECT_OVERLAY_NAME,
    )
    conflict_rows = [
        (other_alias, other_survivor, "ext-conflict", first_seen, str(project_a.id))
    ]
    conflict_writer = mock.Mock()
    with (
        mock.patch(
            "tracer.services.clickhouse.v2.trace_session_dict_reader._get_client",
            return_value=_fake_ch_reader_client(conflict_rows),
        ),
        mock.patch(
            "tracer.services.clickhouse.v2.curated_writer._get_client",
            return_value=conflict_writer,
        ),
    ):
        bad_del = client.delete(f"/tracer/trace-session/{other_alias}/")

    assert bad_del.status_code == status.HTTP_400_BAD_REQUEST, bad_del.content
    assert "Session ownership changed" in str(bad_del.json())
    conflict_writer.insert.assert_not_called()
    foreign_overlay.refresh_from_db()
    assert foreign_overlay.deleted is False
    assert foreign_overlay.display_name == _OTHER_PROJECT_OVERLAY_NAME
    assert foreign_overlay.bookmarked is True


@pytest.mark.django_db
def test_a_repeated_session_delete_queues_its_span_tombstones_again(overlay_env):
    # The marker was written but the queued task was lost: the session is still
    # listed, and deleting it again is the way out. A marker in a project
    # outside the caller's scope stays not found.
    env = overlay_env
    session_id, foreign_id = str(uuid.uuid4()), str(uuid.uuid4())
    for marked_id, project in (
        (session_id, env["project_a"]),
        (foreign_id, env["project_b"]),
    ):
        TraceSessionOverlay._base_manager.create(
            trace_session_id=marked_id, project_id=project.id, deleted=True
        )
    client = _jwt_client(env["member_a"], env["org"], env["ws_a"])
    writer_client = mock.Mock()
    with (
        mock.patch(
            "tracer.services.clickhouse.v2.trace_session_dict_reader._get_client",
            return_value=_fake_ch_reader_client([]),
        ),
        mock.patch(
            "tracer.services.clickhouse.v2.curated_writer._get_client",
            return_value=writer_client,
        ),
        mock.patch(
            "tracer.services.clickhouse.v2.span_writer.retire_session_spans_on_commit"
        ) as retire,
    ):
        again = client.delete(f"/tracer/trace-session/{session_id}/")
        outside = client.delete(f"/tracer/trace-session/{foreign_id}/")

    assert again.status_code == status.HTTP_204_NO_CONTENT, again.content
    assert outside.status_code == status.HTTP_404_NOT_FOUND, outside.content
    retire.assert_called_once_with(env["project_a"].id, [session_id])
    writer_client.insert.assert_not_called()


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


@pytest.mark.django_db
def test_overlay_list_helpers_enforce_project_binding_and_fail_closed(overlay_env):
    env = overlay_env
    project_a = env["project_a"]
    project_b = env["project_b"]
    session_id = str(uuid.uuid4())

    TraceSessionOverlay._base_manager.create(
        trace_session_id=session_id,
        project_id=project_b.id,
        bookmarked=True,
        display_name=_OTHER_PROJECT_OVERLAY_NAME,
    )

    with mock.patch(
        "tracer.services.clickhouse.v2.trace_session_dict_reader."
        "resolve_external_session_ids",
        return_value={session_id: "ext-fallback"},
    ):
        multi_names = TraceSessionView._fetch_session_names(
            [session_id],
            [project_a.id, project_b.id],
            project_id_by_session={session_id: project_a.id},
        )
        empty_project_names = TraceSessionView._fetch_session_names([session_id], [])

    assert multi_names == {session_id: "ext-fallback"}
    assert empty_project_names == {session_id: "ext-fallback"}

    empty_bookmark_filter = TraceSessionView._build_bookmark_filter(True, [])
    assert empty_bookmark_filter["filter_config"]["filter_value"] == [NIL_UUID]


@pytest.mark.django_db
def test_foreign_deleted_overlay_does_not_hide_live_ch_session_or_allow_mutation(
    overlay_env,
):
    env = overlay_env
    project_a = env["project_a"]
    other_org_project = env["other_org_project"]
    session_id = str(uuid.uuid4())
    first_seen = datetime(2026, 11, 1, 12, 0, tzinfo=UTC)

    foreign_deleted = TraceSessionOverlay._base_manager.create(
        trace_session_id=session_id,
        project_id=other_org_project.id,
        bookmarked=False,
        display_name=None,
        deleted=True,
    )

    ch_rows = [(session_id, session_id, "ext-live", first_seen, str(project_a.id))]
    request = mock.Mock(
        organization=env["org"],
        workspace=env["ws_a"],
        user=env["member_a"],
        no_workspace_access=False,
    )
    with mock.patch(
        "tracer.services.clickhouse.v2.trace_session_dict_reader._get_client",
        return_value=_fake_ch_reader_client(ch_rows),
    ):
        resolved = _resolve_ch_session_fields(request, session_id)

    assert resolved is not None
    assert resolved["project_id"] == str(project_a.id)
    assert resolved["display_name"] is None
    assert resolved["bookmarked"] is False

    client = _jwt_client(env["member_a"], env["org"], env["ws_a"])
    with mock.patch(
        "tracer.services.clickhouse.v2.trace_session_dict_reader._get_client",
        return_value=_fake_ch_reader_client(ch_rows),
    ):
        patch_resp = client.patch(
            f"/tracer/trace-session/{session_id}/",
            {"bookmarked": True, "name": "should-not-hijack"},
            format="json",
        )

    assert patch_resp.status_code == status.HTTP_400_BAD_REQUEST, patch_resp.content
    assert "Session ownership changed" in str(patch_resp.json())
    foreign_deleted.refresh_from_db()
    assert foreign_deleted.project_id == other_org_project.id
    assert foreign_deleted.deleted is True
    assert foreign_deleted.display_name is None


def _workspace_a_request(env):
    return mock.Mock(
        organization=env["org"],
        workspace=env["ws_a"],
        user=env["member_a"],
        no_workspace_access=False,
    )


@pytest.mark.django_db
def test_ch_session_detail_read_is_scoped_to_the_projects_its_gate_admits(
    overlay_env,
):
    env = overlay_env
    project_a = env["project_a"]
    session_id = str(uuid.uuid4())
    first_seen = datetime(2026, 11, 1, 12, 0, tzinfo=UTC)
    request = _workspace_a_request(env)
    admitted = {
        str(value)
        for value in _project_queryset_for_request(request).values_list("id", flat=True)
    }
    client = _fake_ch_reader_client(
        [(session_id, session_id, "ext-live", first_seen, str(project_a.id))]
    )

    with mock.patch(
        "tracer.services.clickhouse.v2.trace_session_dict_reader._get_client",
        return_value=client,
    ):
        resolved = _resolve_ch_session_fields(request, session_id)

    assert resolved is not None
    assert resolved["project_id"] == str(project_a.id)
    sql = client.query.call_args.args[0]
    parameters = client.query.call_args.kwargs["parameters"]
    assert "ts.project_id IN %(pids)s" in sql
    assert set(parameters["pids"]) == admitted
    assert str(project_a.id) in admitted
    assert str(env["other_org_project"].id) not in admitted


@pytest.mark.django_db
def test_ch_session_detail_read_keeps_its_gate_after_the_scoped_read(overlay_env):
    env = overlay_env
    session_id = str(uuid.uuid4())
    first_seen = datetime(2026, 11, 1, 12, 0, tzinfo=UTC)
    # A reader that ignores the scope still cannot hand back another tenant's
    # session: the project gate after the read is unchanged.
    client = _fake_ch_reader_client(
        [
            (
                session_id,
                session_id,
                "ext-foreign",
                first_seen,
                str(env["other_org_project"].id),
            )
        ]
    )

    with mock.patch(
        "tracer.services.clickhouse.v2.trace_session_dict_reader._get_client",
        return_value=client,
    ):
        resolved = _resolve_ch_session_fields(_workspace_a_request(env), session_id)

    assert resolved is None


@pytest.mark.django_db
def test_ch_session_detail_resolves_when_the_workspace_has_too_many_projects_to_bind(
    overlay_env,
):
    env = overlay_env
    session_id = str(uuid.uuid4())
    first_seen = datetime(2026, 11, 1, 12, 0, tzinfo=UTC)

    def resolve(project):
        client = _fake_ch_reader_client(
            [(session_id, session_id, "ext-live", first_seen, str(project.id))]
        )
        reader = "tracer.services.clickhouse.v2.trace_session_dict_reader"
        with (
            mock.patch(f"{reader}._get_client", return_value=client),
            mock.patch(f"{reader}._MAX_BOUND_PROJECT_IDS", 1),
        ):
            fields = _resolve_ch_session_fields(_workspace_a_request(env), session_id)
        # Workspace A has two projects, more than the limit set here.
        assert "pids" not in client.query.call_args.kwargs["parameters"]
        return fields

    assert resolve(env["project_a"])["project_id"] == str(env["project_a"].id)
    assert resolve(env["other_org_project"]) is None
