"""SavedView ownership, revision preconditions, per-user tab order, and contract tests."""

import uuid
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from unittest.mock import patch

import pytest
from django.core.exceptions import ValidationError
from django.db import close_old_connections
from django.test import override_settings

from accounts.models.user import User
from accounts.models.workspace import Workspace, WorkspaceMembership
from conftest import WorkspaceAwareAPIClient
from tracer.models.saved_view import SavedView, SavedViewTabOrder
from tracer.tests.test_saved_view import BASE_URL, _filter, _view_url


@pytest.fixture
def saved_view(db, project, workspace, user):
    return SavedView.objects.create(
        project=project,
        workspace=workspace,
        created_by=user,
        name="Error Traces",
        tab_type="traces",
        visibility="personal",
        position=0,
        config={
            "filters": [_filter()],
            "columns": [{"key": "name", "width": 300}],
            "sort": {"field": "start_time", "direction": "desc"},
        },
    )


@pytest.fixture
def shared_view(db, project, workspace, user):
    return SavedView.objects.create(
        project=project,
        workspace=workspace,
        created_by=user,
        name="Shared Errors",
        tab_type="traces",
        visibility="project",
        position=1,
        config={
            "filters": [{"field": "status", "operator": "=", "value": "ERROR"}],
        },
    )


def member(workspace, role):
    user = User.objects.create_user(
        email=f"{role}-{uuid.uuid4()}@example.com",
        password="testpassword123",
        name=role,
        organization=workspace.organization,
        organization_role="Member",
    )
    from accounts.models.organization_membership import OrganizationMembership

    org_membership = OrganizationMembership.no_workspace_objects.create(
        user=user,
        organization=workspace.organization,
        role="Member",
        is_active=True,
    )
    WorkspaceMembership.no_workspace_objects.create(
        user=user,
        workspace=workspace,
        role=role,
        is_active=True,
        organization_membership=org_membership,
    )
    return user


@pytest.fixture
def writer_b(workspace):
    return member(workspace, "workspace_member")


@pytest.fixture
def viewer_c(workspace):
    return member(workspace, "workspace_viewer")


@pytest.fixture
def admin_d(workspace):
    return member(workspace, "workspace_admin")


@pytest.fixture
def client_for(workspace):
    clients = []

    def make(user):
        client = WorkspaceAwareAPIClient()
        client.force_authenticate(user=user)
        client.set_workspace(workspace)
        clients.append(client)
        return client

    yield make
    for client in clients:
        client.stop_workspace_injection()


def reorder(client, project, ids, revision=0, **extra):
    payload = {"order": [{"id": str(pk), "position": i} for i, pk in enumerate(ids)]}
    if project:
        payload["project_id"] = str(project.id)
    if revision is not None:
        payload["expected_revision"] = revision
    return client.post(f"{BASE_URL}/reorder/", {**payload, **extra}, format="json")


@pytest.mark.django_db
class TestSavedViewRevision:
    @pytest.mark.parametrize("tab_type", ["traces", "spans"])
    def test_create_restore_revision(
        self, auth_client, client_for, user, project, tab_type
    ):
        config = {
            "filters": [],
            "columns": [],
            "sort": [],
            "display": {"compareEnabled": False},
            "widgets": [],
            "conversation_id": "fixture",
            "sub_tab": "trace",
            "compare_filters": [],
            "compare_date_filter": {},
            "extra_filters": [],
            "compare_extra_filters": [],
        }
        response = auth_client.post(
            f"{BASE_URL}/",
            {
                "project_id": str(project.id),
                "name": "Full",
                "tab_type": tab_type,
                "config": config,
            },
            format="json",
        )
        assert response.status_code == 200
        data = (
            client_for(user)
            .get(f"{BASE_URL}/?project_id={project.id}")
            .json()["result"]
        )
        record = data["custom_views"][0]
        assert record["revision"] == 1
        assert record["config"] == config
        assert all(record[key] for key in ("is_owner", "can_edit", "can_delete"))
        assert data["tab_order"] == {"revision": 0, "order": [record["id"]]}

    def test_share_saved_version(self, auth_client, saved_view, writer_b, client_for):
        before = saved_view.config
        response = auth_client.patch(
            _view_url(saved_view),
            {"visibility": "project", "expected_revision": 1},
            format="json",
        )
        assert response.status_code == 200
        result = client_for(writer_b).get(_view_url(saved_view)).json()["result"]
        assert result["revision"] == 2
        assert result["config"] == before

    @pytest.mark.parametrize("method", ["put", "patch", "delete"])
    def test_viewer_forbidden_before_precondition(
        self, client_for, viewer_c, shared_view, method
    ):
        response = getattr(client_for(viewer_c), method)(
            _view_url(shared_view), {}, format="json"
        )
        assert response.status_code == 403
        assert response.json()["code"] == "permission_denied"
        shared_view.refresh_from_db()
        assert shared_view.revision == 1 and not shared_view.deleted

    @pytest.mark.parametrize("method", ["put", "patch"])
    @pytest.mark.parametrize("orphan", [False, True])
    def test_writer_changes_a_view_shared_by_a_colleague(
        self, client_for, writer_b, user, shared_view, method, orphan
    ):
        if orphan:
            shared_view.created_by = None
            shared_view.save()
        response = getattr(client_for(writer_b), method)(
            _view_url(shared_view), {"name": "Team view"}, format="json"
        )
        assert response.status_code == 200, response.json()
        shared_view.refresh_from_db()
        assert shared_view.name == "Team view"
        assert shared_view.revision == 2
        assert shared_view.updated_by == writer_b
        assert shared_view.created_by == (None if orphan else user)

    def test_colleagues_do_not_overwrite_each_other(
        self, auth_client, client_for, writer_b, shared_view
    ):
        first = client_for(writer_b).patch(
            _view_url(shared_view),
            {"expected_revision": 1, "name": "Team view"},
            format="json",
        )
        assert first.status_code == 200
        second = auth_client.patch(
            _view_url(shared_view),
            {"expected_revision": 1, "name": "Owner view"},
            format="json",
        )
        assert second.status_code == 409
        shared_view.refresh_from_db()
        assert shared_view.name == "Team view"

    @pytest.mark.parametrize("method", ["get", "put", "patch", "delete"])
    def test_personal_view_stays_with_its_owner(
        self, client_for, writer_b, saved_view, method
    ):
        response = getattr(client_for(writer_b), method)(
            _view_url(saved_view), {} if method != "get" else None, format="json"
        )
        assert response.status_code == 404
        saved_view.refresh_from_db()
        assert saved_view.revision == 1 and not saved_view.deleted

    def test_writer_can_duplicate(self, client_for, writer_b, shared_view):
        response = client_for(writer_b).post(
            _view_url(shared_view, "duplicate/"), {}, format="json"
        )
        assert response.status_code == 200
        result = response.json()["result"]
        assert result["created_by"]["id"] == str(writer_b.id)
        assert result["visibility"] == "personal" and result["revision"] == 1
        shared_view.refresh_from_db()
        assert shared_view.revision == 1

    @pytest.mark.parametrize("actor", ["admin_d", "writer_b"])
    @pytest.mark.parametrize("orphan", [False, True])
    def test_colleague_deletes_shared_views_only(
        self, request, client_for, actor, shared_view, saved_view, orphan
    ):
        if orphan:
            shared_view.created_by = None
            shared_view.save()
            saved_view.created_by = None
            saved_view.save()
        client = client_for(request.getfixturevalue(actor))
        assert (
            client.delete(_view_url(saved_view) + "&expected_revision=1").status_code
            == 404
        )
        assert (
            client.delete(_view_url(shared_view) + "&expected_revision=1").status_code
            == 200
        )
        shared_view.refresh_from_db()
        assert shared_view.deleted

    def test_default_workspace_admin_is_checked_on_record(
        self, workspace, admin_d, client_for, project, user
    ):
        # Modern schema permits one default workspace. Simulate the legacy
        # request's default flag while keeping the database constraint intact.
        workspace.is_default = False
        workspace.save()
        sibling = Workspace.no_workspace_objects.create(
            name="Sibling",
            organization=workspace.organization,
            is_default=True,
            created_by=user,
        )
        project.workspace = sibling
        project.save()
        record = SavedView.no_workspace_objects.create(
            project=project,
            workspace=sibling,
            created_by=user,
            name="Sibling shared",
            tab_type="traces",
            visibility="project",
        )
        original_from_db = Workspace.from_db

        def legacy_from_db(*args, **kwargs):
            instance = original_from_db(*args, **kwargs)
            if instance.id == workspace.id:
                instance.is_default = True
            return instance

        with patch.object(Workspace, "from_db", side_effect=legacy_from_db):
            response = client_for(admin_d).delete(
                _view_url(record) + "&expected_revision=1"
            )
        assert response.status_code == 403

    @pytest.mark.parametrize(
        "actor,expected",
        [
            ("user", (True, True, True)),
            ("writer_b", (False, True, True)),
            ("viewer_c", (False, False, False)),
            ("admin_d", (False, True, True)),
        ],
    )
    def test_policy_matrix(self, request, client_for, shared_view, actor, expected):
        client = client_for(request.getfixturevalue(actor))
        for result in (
            client.get(_view_url(shared_view)).json()["result"],
            client.get(f"{BASE_URL}/?project_id={shared_view.project_id}").json()[
                "result"
            ]["custom_views"][0],
        ):
            assert (
                tuple(result[k] for k in ("is_owner", "can_edit", "can_delete"))
                == expected
            )

    @pytest.mark.parametrize("visibility", ["personal", "project"])
    def test_config_save_preserves_visibility(
        self, auth_client, saved_view, visibility
    ):
        saved_view.visibility = visibility
        saved_view.save()
        response = auth_client.put(
            _view_url(saved_view),
            {
                "expected_revision": 1,
                "config": {"filters": [], "display": {"errors": False}},
            },
            format="json",
        )
        assert response.status_code == 200
        assert response.json()["result"]["visibility"] == visibility
        assert response.json()["result"]["revision"] == 2
        saved_view.refresh_from_db()
        assert not hasattr(saved_view, "expected_revision")

    @override_settings(SAVED_VIEW_REQUIRE_EXPECTED_REVISION=True)
    @pytest.mark.parametrize("method", ["put", "patch", "delete"])
    def test_missing_revision_when_required(self, auth_client, saved_view, method):
        response = getattr(auth_client, method)(
            _view_url(saved_view), {}, format="json"
        )
        assert response.status_code == 428
        assert response.json()["code"] == "revision_required"
        assert "Refresh" in str(response.json())

    def test_omitted_revision_increments_by_default_for_legacy_clients(
        self, auth_client, saved_view
    ):
        response = auth_client.patch(
            _view_url(saved_view), {"name": "Legacy Caller Update"}, format="json"
        )
        assert response.status_code == 200
        assert response.json()["result"]["revision"] == 2
        saved_view.refresh_from_db()
        assert saved_view.revision == 2

    @pytest.mark.parametrize(
        "payload",
        [
            {"name": "Renamed"},
            {"visibility": "project"},
            {"config": {"filters": []}},
            {"name": ""},
        ],
    )
    def test_stale_write_before_body_validation(self, auth_client, saved_view, payload):
        first = auth_client.patch(
            _view_url(saved_view),
            {
                "expected_revision": 1,
                "config": {"display": {"rowHeight": "tall"}},
            },
            format="json",
        )
        assert first.status_code == 200
        second = auth_client.patch(
            _view_url(saved_view),
            {**payload, "expected_revision": 1},
            format="json",
        )
        assert second.status_code == 409
        assert second.json()["code"] == "revision_conflict"
        assert second.json()["result"]["current"] == first.json()["result"]
        assert (
            auth_client.delete(
                _view_url(saved_view) + "&expected_revision=1"
            ).status_code
            == 409
        )

    def test_delete_then_update_is_not_found(self, auth_client, saved_view):
        assert (
            auth_client.delete(
                _view_url(saved_view) + "&expected_revision=1"
            ).status_code
            == 200
        )
        assert (
            auth_client.put(
                _view_url(saved_view), {"expected_revision": 1}, format="json"
            ).status_code
            == 404
        )

    def test_create_retry_does_not_duplicate(self, auth_client, project):
        payload = {
            "project_id": str(project.id),
            "name": "Retry",
            "tab_type": "traces",
        }
        assert (
            auth_client.post(f"{BASE_URL}/", payload, format="json").status_code == 200
        )
        assert (
            auth_client.post(f"{BASE_URL}/", payload, format="json").status_code == 400
        )
        assert SavedView.objects.filter(project=project, name="Retry").count() == 1

    def test_update_retry_conflicts(self, auth_client, saved_view):
        payload = {"expected_revision": 1, "name": "Retry"}
        assert (
            auth_client.put(_view_url(saved_view), payload, format="json").status_code
            == 200
        )
        assert (
            auth_client.put(_view_url(saved_view), payload, format="json").status_code
            == 409
        )
        saved_view.refresh_from_db()
        assert saved_view.revision == 2

    def test_primary_and_replica_list_branches(self, auth_client, saved_view):
        from django.db.models.query import QuerySet

        original = QuerySet.using
        aliases = []

        def using(queryset, alias):
            if queryset.model in (SavedView, SavedViewTabOrder):
                aliases.append(alias)
                return original(queryset, "default")
            return original(queryset, alias)

        with (
            patch("tracer.views.saved_view.DATABASE_FOR_SAVED_VIEW_LIST", "replica"),
            patch.object(QuerySet, "using", using),
        ):
            assert (
                auth_client.get(
                    f"{BASE_URL}/?project_id={saved_view.project_id}"
                ).status_code
                == 200
            )
            assert aliases == ["replica", "replica"]
            aliases.clear()
            assert (
                auth_client.get(
                    f"{BASE_URL}/?project_id={saved_view.project_id}&consistency=primary"
                ).status_code
                == 200
            )
            assert aliases == ["default", "default"]


@pytest.mark.django_db
class TestSavedViewTabOrder:
    @override_settings(SAVED_VIEW_REQUIRE_EXPECTED_REVISION=True)
    def test_required_when_enforced_and_create(self, auth_client, project, saved_view):
        assert reorder(auth_client, project, [saved_view.id], None).status_code == 428
        response = reorder(auth_client, project, [saved_view.id])
        assert response.status_code == 200
        assert response.json()["result"]["tab_order"] == {
            "revision": 1,
            "order": [str(saved_view.id)],
        }

    def test_personal_order_and_conflict(
        self, auth_client, client_for, writer_b, project, saved_view, shared_view
    ):
        positions = {v.id: v.position for v in (saved_view, shared_view)}
        ids = [str(shared_view.id), str(saved_view.id)]
        assert reorder(auth_client, project, ids).status_code == 200
        listing = auth_client.get(f"{BASE_URL}/?project_id={project.id}").json()[
            "result"
        ]
        assert [v["id"] for v in listing["custom_views"]] == ids
        teammate = (
            client_for(writer_b)
            .get(f"{BASE_URL}/?project_id={project.id}")
            .json()["result"]
        )
        assert teammate["tab_order"] == {
            "revision": 0,
            "order": [str(shared_view.id)],
        }
        assert reorder(auth_client, project, ids[::-1], 1).status_code == 200
        conflict = reorder(auth_client, project, ids, 1)
        assert conflict.status_code == 409
        assert conflict.json()["result"]["current"] == {
            "revision": 2,
            "order": ids[::-1],
        }
        assert dict(SavedView.objects.values_list("id", "position")) == positions

    def test_list_never_prunes_order(
        self, auth_client, project, saved_view, shared_view
    ):
        ids = [str(shared_view.id), str(saved_view.id)]
        assert reorder(auth_client, project, ids).status_code == 200
        shared_view.delete()
        data = auth_client.get(f"{BASE_URL}/?project_id={project.id}").json()["result"]
        assert data["tab_order"]["order"] == [str(saved_view.id)]
        assert SavedViewTabOrder.objects.get(project=project).order == ids
        assert reorder(auth_client, project, [saved_view.id], 1).status_code == 200
        assert SavedViewTabOrder.objects.get(project=project).order == [
            str(saved_view.id)
        ]

    def test_mixed_order_is_atomic_and_non_enumerating(
        self, auth_client, project, saved_view
    ):
        foreign = str(uuid.uuid4())
        response = reorder(auth_client, project, [saved_view.id, foreign])
        assert response.status_code == 400
        assert response.json()["code"] == "invalid_order"
        assert foreign not in str(response.json()) and str(saved_view.id) not in str(
            response.json()
        )
        assert not SavedViewTabOrder.objects.exists()

    def test_partial_reorder_keeps_other_views_slots(
        self, auth_client, project, workspace, user
    ):
        t1 = SavedView.objects.create(
            project=project,
            workspace=workspace,
            created_by=user,
            name="Traces 1",
            tab_type="traces",
            position=0,
        )
        t2 = SavedView.objects.create(
            project=project,
            workspace=workspace,
            created_by=user,
            name="Traces 2",
            tab_type="traces",
            position=1,
        )
        i1 = SavedView.objects.create(
            project=project,
            workspace=workspace,
            created_by=user,
            name="Imagine 1",
            tab_type="imagine",
            position=2,
        )
        i2 = SavedView.objects.create(
            project=project,
            workspace=workspace,
            created_by=user,
            name="Imagine 2",
            tab_type="imagine",
            position=3,
        )
        positions = {v.id: v.position for v in (t1, t2, i1, i2)}

        initial = [str(t1.id), str(t2.id), str(i2.id), str(i1.id)]
        assert reorder(auth_client, project, initial, 0).status_code == 200

        resp_traces = reorder(auth_client, project, [str(t2.id), str(t1.id)], 1)
        assert resp_traces.status_code == 200
        expected_after_traces = [str(t2.id), str(t1.id), str(i2.id), str(i1.id)]
        assert resp_traces.json()["result"]["tab_order"]["order"] == (
            expected_after_traces
        )
        listing = auth_client.get(f"{BASE_URL}/?project_id={project.id}").json()[
            "result"
        ]
        assert listing["tab_order"]["order"] == expected_after_traces
        assert [v["id"] for v in listing["custom_views"]] == expected_after_traces

        resp_imagine = reorder(auth_client, project, [str(i1.id), str(i2.id)], 2)
        assert resp_imagine.status_code == 200
        expected_after_imagine = [str(t2.id), str(t1.id), str(i1.id), str(i2.id)]
        assert resp_imagine.json()["result"]["tab_order"]["order"] == (
            expected_after_imagine
        )
        actual = dict(
            SavedView.objects.filter(id__in=positions).values_list("id", "position")
        )
        assert actual == positions

    def test_workspace_bucket_and_clean(self, auth_client, workspace, user, project):
        view = SavedView.objects.create(
            workspace=workspace, created_by=user, name="Users", tab_type="users"
        )
        assert (
            reorder(auth_client, None, [view.id], tab_type="users").status_code == 200
        )
        data = auth_client.get(f"{BASE_URL}/?tab_type=users").json()["result"]
        assert data["tab_order"] == {"revision": 1, "order": [str(view.id)]}
        assert (
            auth_client.get(f"{BASE_URL}/?tab_type=sessions").json()["result"][
                "tab_order"
            ]["revision"]
            == 0
        )
        for kwargs in (
            {"project": project, "tab_type": "users"},
            {"project": None, "tab_type": None},
        ):
            with pytest.raises(ValidationError):
                SavedViewTabOrder(workspace=workspace, user=user, **kwargs).clean()


@pytest.mark.django_db(transaction=True)
def test_saved_view_concurrent_revision(auth_client, saved_view, user, workspace):
    # Two independent DB connections must contend on the actual row lock.
    auth_client.get(_view_url(saved_view))  # finish lazy URL imports before threading
    barrier = Barrier(2)

    def write(name):
        close_old_connections()
        client = WorkspaceAwareAPIClient()
        client.force_authenticate(user=user)
        client.set_workspace(workspace)
        try:
            barrier.wait(timeout=10)
            return client.patch(
                _view_url(saved_view),
                {"name": name, "expected_revision": 1},
                format="json",
            ).status_code
        finally:
            close_old_connections()

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(write, ["Browser A", "Browser B"]))
    assert sorted(results) == [200, 409]
    saved_view.refresh_from_db()
    assert saved_view.revision == 2


@pytest.fixture
def real_client_for(workspace):
    """Use real token authentication: force_authenticate skips workspace write checks."""
    from rest_framework.test import APIClient

    def make(user):
        client = APIClient()
        login = client.post(
            "/accounts/token/",
            {"email": user.email, "password": "testpassword123"},
            format="json",
        )
        assert login.status_code == 200, login.data
        client.credentials(
            HTTP_AUTHORIZATION=f"Bearer {login.data['access']}",
            HTTP_X_WORKSPACE_ID=str(workspace.id),
            HTTP_X_ORGANIZATION_ID=str(workspace.organization_id),
        )
        return client

    return make


@pytest.mark.django_db
@pytest.mark.parametrize(
    "operation", ["create", "put", "patch", "delete", "duplicate", "reorder"]
)
def test_saved_view_viewer_cannot_mutate(
    real_client_for, viewer_c, shared_view, project, operation
):
    client = real_client_for(viewer_c)
    assert client.get(f"{BASE_URL}/?project_id={project.id}").status_code == 200
    if operation == "create":
        response = client.post(
            f"{BASE_URL}/",
            {"name": "Denied", "tab_type": "traces", "project_id": str(project.id)},
            format="json",
        )
    elif operation == "reorder":
        response = reorder(client, project, [shared_view.id])
    elif operation == "duplicate":
        response = client.post(_view_url(shared_view, "duplicate/"), {}, format="json")
    else:
        response = getattr(client, operation)(
            _view_url(shared_view) + "&expected_revision=1",
            {"expected_revision": 1},
            format="json",
        )
    assert response.status_code == 403
    shared_view.refresh_from_db()
    assert shared_view.revision == 1 and not shared_view.deleted


@pytest.mark.django_db
def test_policy_owner_demoted_to_viewer(workspace, project, client_for):
    author = member(workspace, "workspace_member")
    view = SavedView.objects.create(
        project=project,
        workspace=workspace,
        created_by=author,
        name="Author view",
        tab_type="traces",
        visibility="personal",
    )
    WorkspaceMembership.no_workspace_objects.filter(
        user=author, workspace=workspace
    ).update(role="workspace_viewer")

    client = client_for(author)
    list_res = client.get(f"{BASE_URL}/?project_id={project.id}")
    assert list_res.status_code == 200
    row = next(
        v for v in list_res.data["result"]["custom_views"] if v["id"] == str(view.id)
    )
    assert row["is_owner"] is True
    assert row["can_edit"] is False
    assert row["can_delete"] is False

    detail_res = client.get(_view_url(view))
    assert detail_res.status_code == 200
    detail = detail_res.data["result"]
    assert detail["is_owner"] is True
    assert detail["can_edit"] is False
    assert detail["can_delete"] is False


@pytest.mark.django_db
def test_sibling_workspace_viewer_owner_cannot_mutate(
    workspace, project, user, client_for
):
    from accounts.models.organization_membership import OrganizationMembership

    workspace.is_default = False
    workspace.save()
    sibling = Workspace.no_workspace_objects.create(
        name="SiblingViewer",
        organization=workspace.organization,
        is_default=True,
        created_by=user,
    )
    project.workspace = sibling
    project.save()

    actor = member(workspace, "workspace_member")
    org_membership = OrganizationMembership.no_workspace_objects.get(
        user=actor, organization=workspace.organization
    )
    WorkspaceMembership.no_workspace_objects.create(
        user=actor,
        workspace=sibling,
        role="workspace_viewer",
        is_active=True,
        organization_membership=org_membership,
    )
    record = SavedView.no_workspace_objects.create(
        project=project,
        workspace=sibling,
        created_by=actor,
        name="Sibling personal",
        tab_type="traces",
        visibility="personal",
    )

    original_from_db = Workspace.from_db

    def legacy_from_db(*args, **kwargs):
        instance = original_from_db(*args, **kwargs)
        if instance.id == workspace.id:
            instance.is_default = True
        return instance

    with patch.object(Workspace, "from_db", side_effect=legacy_from_db):
        client = client_for(actor)
        list_res = client.get(f"{BASE_URL}/?project_id={project.id}")
        assert list_res.status_code == 200
        row = next(
            v
            for v in list_res.data["result"]["custom_views"]
            if v["id"] == str(record.id)
        )
        assert row["can_edit"] is False
        assert row["can_delete"] is False

        put_res = client.put(
            _view_url(record),
            {"name": "Renamed", "expected_revision": 1},
            format="json",
        )
        assert put_res.status_code == 403

        del_res = client.delete(_view_url(record) + "&expected_revision=1")
        assert del_res.status_code == 403

    record.refresh_from_db()
    assert record.name == "Sibling personal"
    assert record.revision == 1
    assert not record.deleted


@pytest.mark.django_db
@pytest.mark.parametrize(
    "method,action",
    [("get", ""), ("put", ""), ("patch", ""), ("delete", ""), ("post", "duplicate/")],
)
def test_saved_view_wrong_project_is_exact_not_found(
    auth_client, saved_view, method, action
):
    url = f"{BASE_URL}/{saved_view.id}/{action}?project_id={uuid.uuid4()}"
    response = (
        getattr(auth_client, method)(url, {}, format="json")
        if method != "get"
        else auth_client.get(url)
    )
    assert response.status_code == 404
    assert saved_view.name not in str(response.data)
    saved_view.refresh_from_db()
    assert saved_view.revision == 1


@pytest.mark.django_db
def test_saved_view_revoked_membership_rejected(
    real_client_for, writer_b, workspace, shared_view
):
    workspace.is_default = False
    workspace.save()
    # The default-workspace fixture auto-creates this user's membership, so the
    # explicit create in `member()` collides; deactivate whichever row exists.
    WorkspaceMembership.no_workspace_objects.filter(
        user=writer_b, workspace=workspace
    ).update(is_active=False)
    client = real_client_for(writer_b)
    response = client.get(_view_url(shared_view))
    # Workspace authentication denies revoked membership before the view runs.
    assert response.status_code == 403
    assert shared_view.name not in str(response.data)


def test_saved_view_contract_statuses_declared():
    from tracer.views.saved_view import SavedViewViewSet

    for action in ("update", "partial_update", "destroy", "reorder"):
        schema = getattr(SavedViewViewSet, action)._swagger_auto_schema
        # read-query POST endpoints store a per-method dict; others store the
        # options dict directly.
        if "responses" not in schema:
            schema = (
                schema.get("post") or schema.get("put") or next(iter(schema.values()))
            )
        responses = schema["responses"]
        assert {200, 400, 403, 404, 409, 428} <= set(responses)
