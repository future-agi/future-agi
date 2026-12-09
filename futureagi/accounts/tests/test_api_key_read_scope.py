"""Read-only API keys: the ``observe:read`` scope.

A key carries one scope. ``full`` (every key made before scopes existed) acts as
the person who made it, exactly as before. ``observe:read`` reads the public
Observe query API and nothing else: every other call made with it is refused
with 403 ``api_key_scope_refused``, writes first among them.
"""

import uuid
from types import SimpleNamespace

import pytest
from django.db import connection
from rest_framework import status
from rest_framework.exceptions import PermissionDenied
from rest_framework.test import APIClient, APIRequestFactory

from accounts.models import OrgApiKey
from accounts.tests.personal_keys import personal_key_for, session_client_for
from model_hub.models.ai_model import AIModel
from tracer.models.project import Project

GENERATE_URL = "/accounts/key/generate_secret_key/"
LIST_URL = "/accounts/key/get_secret_keys/"
SET_SCOPE_URL = "/accounts/key/set_key_scope/"
PUBLIC_BASE = "/tracer/public/v1/projects"
REFUSED = "api_key_scope_refused"


def _key(user, organization, workspace=None, **fields):
    secret = f"secret_{uuid.uuid4().hex}"
    key = personal_key_for(
        user,
        organization,
        workspace=workspace,
        name=f"key {uuid.uuid4().hex[:8]}",
        api_key=f"rs_{uuid.uuid4().hex}",
        secret_key=secret,
        **fields,
    )
    return key, secret


def _client(key, secret):
    client = APIClient()
    client.credentials(HTTP_X_API_KEY=key.api_key, HTTP_X_SECRET_KEY=secret)
    return client


def _refused(response):
    return response.status_code == status.HTTP_403_FORBIDDEN and REFUSED in str(
        response.content
    )


@pytest.fixture
def project(db, organization, workspace):
    return Project.no_workspace_objects.create(
        name=f"Read Scope {uuid.uuid4().hex[:8]}",
        organization=organization,
        workspace=workspace,
        model_type=AIModel.ModelTypes.GENERATIVE_LLM,
        trace_type="observe",
    )


@pytest.fixture
def stub_query(monkeypatch):
    """The scope gate is under test, not ClickHouse: answer every read."""
    import tracer.views.public_query as public_query

    monkeypatch.setattr(
        public_query,
        "list_resource",
        lambda *a, **k: SimpleNamespace(data=[], next_cursor=None, has_more=False),
    )
    monkeypatch.setattr(public_query, "get_resource", lambda *a, **k: {"id": "stub"})


@pytest.fixture
def read_key(user, organization, workspace):
    return _key(user, organization, workspace, scope="observe:read")


@pytest.fixture
def full_key(user, organization, workspace):
    return _key(user, organization, workspace)


@pytest.fixture
def session_client(user, organization, workspace):
    return session_client_for(user, organization, workspace)


# ---------------------------------------------------------------------------
# model and migration default
# ---------------------------------------------------------------------------


@pytest.mark.django_db
class TestScopeDefault:
    def test_new_key_defaults_to_full(self, user, organization):
        key, _ = _key(user, organization)
        key.refresh_from_db()
        assert key.scope == "full"

    def test_column_keeps_a_database_default_of_full(self):
        # A pod still on the previous release inserts keys without naming the
        # column; the database default keeps them full, as every existing key is.
        with connection.cursor() as cursor:
            cursor.execute(
                "SELECT column_default, is_nullable FROM information_schema.columns"
                " WHERE table_name = 'accounts_orgapikey' AND column_name = 'scope'"
            )
            default, nullable = cursor.fetchone()
        assert default.startswith("'full'")
        assert nullable == "NO"

    def test_migration_backfills_full(self):
        from importlib import import_module

        from django.db.migrations import AddField, SeparateDatabaseAndState

        migration = import_module("accounts.migrations.0046_orgapikey_scope")
        operations = []
        for op in migration.Migration.operations:
            if isinstance(op, SeparateDatabaseAndState):
                operations.extend(op.state_operations)
            else:
                operations.append(op)
        (operation,) = [
            op for op in operations if isinstance(op, AddField) and op.name == "scope"
        ]
        assert operation.field.db_default == "full"
        assert "DEFAULT 'full' NOT NULL" in migration._ADD_COLUMN
        assert operation.model_name == "orgapikey"
        assert operation.field.default == "full"
        assert migration.Migration.dependencies == [
            ("accounts", "0045_org_membership_for_signed_in_users")
        ]


# ---------------------------------------------------------------------------
# the public Observe query API admits a read-only key
# ---------------------------------------------------------------------------


@pytest.mark.django_db
class TestReadKeyReadsObserve:
    @pytest.mark.parametrize("resource", ["runs", "traces", "threads"])
    def test_read_key_lists(self, read_key, project, stub_query, resource):
        response = _client(*read_key).get(f"{PUBLIC_BASE}/{project.id}/{resource}/")
        assert response.status_code == status.HTTP_200_OK, response.content

    @pytest.mark.parametrize(
        "resource,resource_id",
        [("runs", "span-1"), ("traces", "trace-1"), ("threads", str(uuid.uuid4()))],
    )
    def test_read_key_reads_one(
        self, read_key, project, stub_query, resource, resource_id
    ):
        response = _client(*read_key).get(
            f"{PUBLIC_BASE}/{project.id}/{resource}/{resource_id}/"
        )
        assert response.status_code == status.HTTP_200_OK, response.content

    def test_full_key_still_reads(self, full_key, project, stub_query):
        response = _client(*full_key).get(f"{PUBLIC_BASE}/{project.id}/traces/")
        assert response.status_code == status.HTTP_200_OK, response.content

    def test_read_key_keeps_project_scoping(self, read_key, stub_query, db):
        from accounts.models.organization import Organization

        other_org = Organization.objects.create(name=f"Other {uuid.uuid4().hex[:6]}")
        foreign = Project.no_workspace_objects.create(
            name=f"Foreign {uuid.uuid4().hex[:8]}",
            organization=other_org,
            model_type=AIModel.ModelTypes.GENERATIVE_LLM,
            trace_type="observe",
        )
        response = _client(*read_key).get(f"{PUBLIC_BASE}/{foreign.id}/traces/")
        assert response.status_code == status.HTTP_404_NOT_FOUND


# ---------------------------------------------------------------------------
# everything else refuses a read-only key
# ---------------------------------------------------------------------------


WRITES = [
    ("post", "/tracer/observation-span/"),
    ("post", "/tracer/observation-span/bulk_create/"),
    ("post", "/tracer/observation-span/create_otel_span/"),
    ("post", "/model-hub/scores/"),
]


@pytest.mark.django_db
class TestReadKeyRefusedElsewhere:
    @pytest.mark.parametrize("method,path", WRITES)
    def test_read_key_cannot_write(self, read_key, method, path):
        response = getattr(_client(*read_key), method)(path, {}, format="json")
        assert _refused(response), (response.status_code, response.content)

    @pytest.mark.parametrize("method,path", WRITES)
    def test_full_key_is_not_scope_refused(self, full_key, method, path):
        # Whatever these routes answered before, they still answer: a full key
        # is never refused for its scope.
        response = getattr(_client(*full_key), method)(path, {}, format="json")
        assert not _refused(response), response.content

    def test_read_key_cannot_read_outside_observe(self, read_key):
        # The scope names what it reads; other read routes are closed to it.
        response = _client(*read_key).get("/model-hub/scores/")
        assert _refused(response), (response.status_code, response.content)

    def test_read_key_cannot_manage_keys(self, read_key):
        response = _client(*read_key).post(
            GENERATE_URL, {"key_name": "escalate"}, format="json"
        )
        assert response.status_code == status.HTTP_403_FORBIDDEN

    def test_read_key_refused_without_a_request(self, read_key):
        # Callers that mint a session or token from a key pass no request;
        # a read-only key must not become broader credentials there.
        from accounts.api_key_policy import authenticate_api_key

        key, secret = read_key
        with pytest.raises(PermissionDenied) as caught:
            authenticate_api_key(key.api_key, secret)
        assert caught.value.get_codes() == REFUSED

    def test_full_key_without_a_request_unchanged(self, full_key):
        from accounts.api_key_policy import authenticate_api_key

        key, secret = full_key
        assert authenticate_api_key(key.api_key, secret).pk == key.pk

    def test_unknown_stored_scope_fails_closed(
        self, user, organization, project, stub_query
    ):
        key, secret = _key(user, organization)
        OrgApiKey._base_manager.filter(pk=key.pk).update(scope="observe:write")
        response = _client(key, secret).get(f"{PUBLIC_BASE}/{project.id}/traces/")
        assert response.status_code == status.HTTP_403_FORBIDDEN


# ---------------------------------------------------------------------------
# the reusable permission
# ---------------------------------------------------------------------------


class TestRequiresKeyScope:
    def _request(self, method, key=None):
        request = getattr(APIRequestFactory(), method)("/x/")
        request.org_api_key = key
        return request

    def test_session_and_jwt_callers_are_untouched(self):
        from accounts.key_scopes import RequiresKeyScope

        permission = RequiresKeyScope("observe:read")()
        assert permission.has_permission(self._request("get"), None)
        assert permission.has_permission(self._request("post"), None)

    def test_full_key_passes(self):
        from accounts.key_scopes import RequiresKeyScope

        permission = RequiresKeyScope("observe:read")()
        key = SimpleNamespace(scope="full")
        assert permission.has_permission(self._request("post", key), None)

    def test_admitted_scope_reads_only(self):
        from accounts.key_scopes import RequiresKeyScope

        permission = RequiresKeyScope("observe:read")()
        key = SimpleNamespace(scope="observe:read")
        assert permission.has_permission(self._request("get", key), None)
        assert permission.has_permission(self._request("head", key), None)
        assert not permission.has_permission(self._request("post", key), None)
        assert not permission.has_permission(self._request("delete", key), None)

    def test_other_scope_refused(self):
        from accounts.key_scopes import RequiresKeyScope

        permission = RequiresKeyScope()()
        key = SimpleNamespace(scope="observe:read")
        assert not permission.has_permission(self._request("get", key), None)

    def test_unknown_scope_name_is_a_programming_error(self):
        from accounts.key_scopes import RequiresKeyScope

        with pytest.raises(ValueError):
            RequiresKeyScope("observe:everything")

    def test_public_query_views_declare_the_read_scope(self):
        from accounts.key_scopes import admits_scope
        from tracer.views import public_query

        for view in (
            public_query.PublicRunListView,
            public_query.PublicRunDetailView,
            public_query.PublicTraceListView,
            public_query.PublicTraceDetailView,
            public_query.PublicThreadListView,
            public_query.PublicThreadDetailView,
        ):
            assert admits_scope(view.permission_classes, "observe:read"), view


# ---------------------------------------------------------------------------
# creating and editing a key's scope
# ---------------------------------------------------------------------------


@pytest.mark.django_db
class TestCreateAndEditScope:
    def test_create_read_only_key(self, session_client):
        response = session_client.post(
            GENERATE_URL,
            {"key_name": "reader", "scope": "observe:read"},
            format="json",
        )
        assert response.status_code == status.HTTP_200_OK, response.content
        result = response.json()["result"]
        assert result["scope"] == "observe:read"
        assert OrgApiKey._base_manager.get(pk=result["key_id"]).scope == "observe:read"

    def test_create_defaults_to_full(self, session_client):
        response = session_client.post(
            GENERATE_URL, {"key_name": "default"}, format="json"
        )
        assert response.status_code == status.HTTP_200_OK, response.content
        result = response.json()["result"]
        assert result["scope"] == "full"
        assert OrgApiKey._base_manager.get(pk=result["key_id"]).scope == "full"

    @pytest.mark.parametrize("scope", ["observe:write", "", "FULL", None, ["full"]])
    def test_create_rejects_unknown_scope(self, session_client, scope):
        response = session_client.post(
            GENERATE_URL, {"key_name": "bad", "scope": scope}, format="json"
        )
        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert not OrgApiKey._base_manager.filter(name="bad").exists()

    def test_coding_agent_key_cannot_be_read_only(self, session_client):
        response = session_client.post(
            GENERATE_URL,
            {
                "key_name": "agent",
                "type": "coding_agent",
                "simulation_environment_id": str(uuid.uuid4()),
                "scope": "observe:read",
            },
            format="json",
        )
        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert "scope" in str(response.content)

    def test_list_shows_scope(self, session_client, user, organization):
        _key(user, organization, scope="observe:read")
        response = session_client.get(LIST_URL)
        assert response.status_code == status.HTTP_200_OK
        scopes = {row["scope"] for row in response.json()["result"]["table"]}
        assert "observe:read" in scopes

    def test_narrow_then_widen(self, session_client, full_key):
        key, secret = full_key
        response = session_client.post(
            SET_SCOPE_URL,
            {"key_id": str(key.pk), "scope": "observe:read"},
            format="json",
        )
        assert response.status_code == status.HTTP_200_OK, response.content
        key.refresh_from_db()
        assert key.scope == "observe:read"
        # Narrowed: the very next write with the same pair is refused.
        refused = _client(key, secret).post("/model-hub/scores/", {}, format="json")
        assert _refused(refused)

        response = session_client.post(
            SET_SCOPE_URL, {"key_id": str(key.pk), "scope": "full"}, format="json"
        )
        assert response.status_code == status.HTTP_200_OK, response.content
        key.refresh_from_db()
        assert key.scope == "full"

    def test_edit_publishes_revocation(self, session_client, full_key, monkeypatch):
        # The collector caches an admitted key; a narrowed key must be dropped.
        import accounts.views.keys as keys_view

        published = []
        monkeypatch.setattr(
            keys_view,
            "_publish_key_revocation",
            lambda key, **kw: published.append(key.pk),
        )
        key, _ = full_key
        session_client.post(
            SET_SCOPE_URL,
            {"key_id": str(key.pk), "scope": "observe:read"},
            format="json",
        )
        assert published == [key.pk]

    @pytest.mark.parametrize("scope", ["observe:write", "", None])
    def test_edit_rejects_unknown_scope(self, session_client, full_key, scope):
        key, _ = full_key
        response = session_client.post(
            SET_SCOPE_URL, {"key_id": str(key.pk), "scope": scope}, format="json"
        )
        assert response.status_code == status.HTTP_400_BAD_REQUEST
        key.refresh_from_db()
        assert key.scope == "full"

    def test_edit_rejects_unknown_fields(self, session_client, full_key):
        key, _ = full_key
        response = session_client.post(
            SET_SCOPE_URL,
            {"key_id": str(key.pk), "scope": "full", "enabled": True},
            format="json",
        )
        assert response.status_code == status.HTTP_400_BAD_REQUEST

    def test_cannot_widen_another_persons_key(
        self, session_client, organization, workspace
    ):
        from accounts.models.user import User

        other = User.objects.create_user(
            email=f"other-{uuid.uuid4().hex[:8]}@example.com",
            password="pw-not-used-1!",
            name="Other",
            organization=organization,
        )
        key, _ = _key(other, organization, workspace, scope="observe:read")
        response = session_client.post(
            SET_SCOPE_URL,
            {"key_id": str(key.pk), "scope": "full"},
            format="json",
        )
        assert response.status_code in (
            status.HTTP_400_BAD_REQUEST,
            status.HTTP_404_NOT_FOUND,
        )
        key.refresh_from_db()
        assert key.scope == "observe:read"

    def test_api_key_cannot_widen_itself(self, read_key):
        key, secret = read_key
        response = _client(key, secret).post(
            SET_SCOPE_URL, {"key_id": str(key.pk), "scope": "full"}, format="json"
        )
        assert response.status_code == status.HTTP_403_FORBIDDEN
        key.refresh_from_db()
        assert key.scope == "observe:read"

    def test_full_api_key_cannot_edit_scopes(self, full_key):
        # Scope edits need an interactive session, as creating a key does.
        key, secret = full_key
        response = _client(key, secret).post(
            SET_SCOPE_URL,
            {"key_id": str(key.pk), "scope": "observe:read"},
            format="json",
        )
        assert response.status_code == status.HTTP_403_FORBIDDEN
        key.refresh_from_db()
        assert key.scope == "full"


@pytest.mark.django_db
class TestAdminScopeEdits:
    """Narrowing follows disable (an admin may narrow a member's key);
    widening a key is its owner's alone."""

    def _member_key(self, organization, workspace):
        from accounts.models.user import User

        member = User.objects.create_user(
            email=f"member-{uuid.uuid4().hex[:8]}@example.com",
            password="pw-not-used-1!",
            name="Member",
            organization=organization,
        )
        return _key(member, organization, workspace)

    def test_admin_narrows_a_members_key(self, session_client, organization, workspace):
        key, _ = self._member_key(organization, workspace)
        response = session_client.post(
            SET_SCOPE_URL,
            {"key_id": str(key.pk), "scope": "observe:read"},
            format="json",
        )
        assert response.status_code == status.HTTP_200_OK, response.content
        key.refresh_from_db()
        assert key.scope == "observe:read"

    def test_admin_cannot_widen_a_members_key(
        self, session_client, organization, workspace
    ):
        key, _ = self._member_key(organization, workspace)
        OrgApiKey._base_manager.filter(pk=key.pk).update(scope="observe:read")
        response = session_client.post(
            SET_SCOPE_URL, {"key_id": str(key.pk), "scope": "full"}, format="json"
        )
        assert response.status_code == status.HTTP_400_BAD_REQUEST
        key.refresh_from_db()
        assert key.scope == "observe:read"
