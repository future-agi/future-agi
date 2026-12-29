"""
Tests for SavedView (Tab System & Saved Views) — Phase 1A.
"""

import uuid
from copy import deepcopy

import pytest
from rest_framework import serializers, status

from accounts.models.workspace import Workspace
from model_hub.models.ai_model import AIModel
from tracer.models.project import Project
from tracer.models.saved_view import SavedView

BASE_URL = "/tracer/saved-views"


def _filter(column_id="status", filter_type="text", filter_op="equals", value="ERROR"):
    return {
        "column_id": column_id,
        "filter_config": {
            "col_type": "SYSTEM_METRIC",
            "filter_type": filter_type,
            "filter_op": filter_op,
            "filter_value": value,
        },
    }


def _view_url(view, action=""):
    return f"{BASE_URL}/{view.id}/{action}?project_id={view.project_id}"


def _workspace_view_url(view, action=""):
    return f"{BASE_URL}/{view.id}/{action}"


@pytest.fixture
def saved_view(db, project, workspace, user):
    """Create a test saved view."""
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
    """Create a project-shared saved view."""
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


@pytest.fixture
def other_user(db, organization):
    """Create a second user for permission tests."""
    from accounts.models.user import User

    return User.objects.create_user(
        email="other@futureagi.com",
        password="testpassword123",
        name="Other User",
        organization=organization,
    )


@pytest.fixture
def other_auth_client(other_user, workspace):
    """Authenticated client for the other user."""
    from conftest import WorkspaceAwareAPIClient

    client = WorkspaceAwareAPIClient()
    client.force_authenticate(user=other_user)
    client.set_workspace(workspace)
    yield client
    client.stop_workspace_injection()


@pytest.fixture
def other_workspace(db, organization, user):
    """Create a same-org non-default workspace for isolation tests."""
    return Workspace.no_workspace_objects.create(
        name="Other Workspace",
        organization=organization,
        is_default=False,
        is_active=True,
        created_by=user,
    )


@pytest.fixture
def other_workspace_project(db, organization, other_workspace):
    return Project.no_workspace_objects.create(
        name="Other Workspace Project",
        organization=organization,
        workspace=other_workspace,
        model_type=AIModel.ModelTypes.GENERATIVE_LLM,
        trace_type="observe",
    )


# =====================================================================
# CRUD Tests
# =====================================================================


class TestSavedViewList:
    @pytest.mark.django_db
    def test_list_returns_default_tabs_and_custom_views(
        self, auth_client, project, saved_view
    ):
        response = auth_client.get(
            f"{BASE_URL}/?project_id={project.id}", format="json"
        )
        assert response.status_code == 200
        data = response.json()["result"]

        # Check default tabs
        assert len(data["default_tabs"]) == 3
        tab_keys = [t["key"] for t in data["default_tabs"]]
        assert tab_keys == ["traces", "spans", "voice"]

        # Check custom views
        assert len(data["custom_views"]) == 1
        assert data["custom_views"][0]["name"] == "Error Traces"

    @pytest.mark.django_db
    def test_list_requires_project_id(self, auth_client):
        response = auth_client.get(f"{BASE_URL}/", format="json")
        assert response.status_code == 200

    @pytest.mark.django_db
    def test_list_returns_404_for_nonexistent_project(self, auth_client):
        fake_id = uuid.uuid4()
        response = auth_client.get(f"{BASE_URL}/?project_id={fake_id}", format="json")
        assert response.status_code == 404

    @pytest.mark.django_db
    def test_list_shows_personal_and_shared_views(
        self, auth_client, project, saved_view, shared_view
    ):
        response = auth_client.get(
            f"{BASE_URL}/?project_id={project.id}", format="json"
        )
        data = response.json()["result"]
        assert len(data["custom_views"]) == 2

    @pytest.mark.django_db
    def test_list_excludes_other_users_personal_views(
        self, other_auth_client, project, saved_view, shared_view
    ):
        """Other user should see shared views but not the first user's personal views."""
        response = other_auth_client.get(
            f"{BASE_URL}/?project_id={project.id}", format="json"
        )
        data = response.json()["result"]
        # Only the shared view should be visible
        assert len(data["custom_views"]) == 1
        assert data["custom_views"][0]["name"] == "Shared Errors"


class TestSavedViewCreate:
    @pytest.mark.django_db
    def test_create_saved_view(self, auth_client, project):
        response = auth_client.post(
            f"{BASE_URL}/",
            {
                "project_id": str(project.id),
                "name": "Slow Traces",
                "tab_type": "traces",
                "visibility": "personal",
                "config": {
                    "filters": [
                        _filter(
                            "latency_ms",
                            filter_type="number",
                            filter_op="greater_than",
                            value=5000,
                        )
                    ],
                },
            },
            format="json",
        )
        assert response.status_code == 200
        data = response.json()["result"]
        assert data["name"] == "Slow Traces"
        assert data["tab_type"] == "traces"
        assert data["visibility"] == "personal"
        assert data["config"]["filters"][0]["column_id"] == "latency_ms"
        assert data["project"] == str(project.id)

    @pytest.mark.django_db
    def test_create_with_empty_name_fails(self, auth_client, project):
        response = auth_client.post(
            f"{BASE_URL}/",
            {
                "project_id": str(project.id),
                "name": "",
                "tab_type": "traces",
            },
            format="json",
        )
        assert response.status_code == 400

    @pytest.mark.django_db
    def test_create_with_invalid_tab_type_fails(self, auth_client, project):
        response = auth_client.post(
            f"{BASE_URL}/",
            {
                "project_id": str(project.id),
                "name": "Bad View",
                "tab_type": "invalid",
            },
            format="json",
        )
        assert response.status_code == 400

    @pytest.mark.django_db
    def test_create_with_invalid_config_keys_fails(self, auth_client, project):
        response = auth_client.post(
            f"{BASE_URL}/",
            {
                "project_id": str(project.id),
                "name": "Bad Config",
                "tab_type": "traces",
                "config": {"bad_key": "value"},
            },
            format="json",
        )
        assert response.status_code == 400

    @pytest.mark.django_db
    def test_create_with_nonexistent_project_fails(self, auth_client):
        response = auth_client.post(
            f"{BASE_URL}/",
            {
                "project_id": str(uuid.uuid4()),
                "name": "Orphan View",
                "tab_type": "traces",
            },
            format="json",
        )
        assert response.status_code == 404

    @pytest.mark.django_db
    def test_position_auto_increments(self, auth_client, project, saved_view):
        """New views should get position = max + 1."""
        response = auth_client.post(
            f"{BASE_URL}/",
            {
                "project_id": str(project.id),
                "name": "Second View",
                "tab_type": "spans",
            },
            format="json",
        )
        assert response.status_code == 200
        data = response.json()["result"]
        assert data["position"] == saved_view.position + 1

    @pytest.mark.django_db
    def test_create_voice_tab_type(self, auth_client, project):
        response = auth_client.post(
            f"{BASE_URL}/",
            {
                "project_id": str(project.id),
                "name": "Voice Errors",
                "tab_type": "voice",
            },
            format="json",
        )
        assert response.status_code == 200
        assert response.json()["result"]["tab_type"] == "voice"

    @pytest.mark.django_db
    def test_trace_drawer_default_is_stored_beside_the_list_default(
        self, auth_client, project
    ):
        """The trace drawer's display for everyone is a view of its own, so
        setting it leaves the person's "Default View" of the list alone."""

        def create(name, tab_type, display):
            response = auth_client.post(
                f"{BASE_URL}/",
                {
                    "project_id": str(project.id),
                    "name": name,
                    "tab_type": tab_type,
                    "visibility": "project",
                    "config": {"display": display, "filters": []},
                },
                format="json",
            )
            assert response.status_code == 200, response.json()
            return response.json()["result"]

        listed = create("Default View", "traces", {"viewMode": "graph"})
        drawer = create(
            "Default trace drawer view", "trace_drawer", {"viewMode": "timeline"}
        )
        assert drawer["tab_type"] == "trace_drawer"
        # The drawer goes by the time a default was set.
        assert drawer["updated_at"]

        response = auth_client.get(f"{BASE_URL}/", {"project_id": str(project.id)})
        views = {v["id"]: v for v in response.json()["result"]["custom_views"]}
        assert views[listed["id"]]["config"]["display"] == {"viewMode": "graph"}
        assert views[drawer["id"]]["visibility"] == "project"
        assert views[drawer["id"]]["config"]["display"] == {"viewMode": "timeline"}

    @pytest.mark.django_db
    def test_trace_drawer_default_keeps_its_span_filters(self, auth_client, project):
        """The drawer's filter rows are no list filters, so they are stored as
        part of its display, when a default is set and when it is replaced."""

        def display(value):
            row = {
                "field": "status",
                "fieldName": "Status",
                "fieldType": "categorical",
                "operator": "equals",
                "value": [value],
            }
            return {"viewMode": "timeline", "spanTypeFilter": None, "filters": [row]}

        def stored():
            response = auth_client.get(f"{BASE_URL}/", {"project_id": str(project.id)})
            [view] = response.json()["result"]["custom_views"]
            return view["config"]

        response = auth_client.post(
            f"{BASE_URL}/",
            {
                "project_id": str(project.id),
                "name": "Default trace drawer view",
                "tab_type": "trace_drawer",
                "visibility": "project",
                "config": {"display": display("ERROR")},
            },
            format="json",
        )
        assert response.status_code == 200, response.json()
        assert stored() == {"display": display("ERROR")}

        view_id = response.json()["result"]["id"]
        response = auth_client.put(
            f"{BASE_URL}/{view_id}/?project_id={project.id}",
            {"visibility": "project", "config": {"display": display("OK")}},
            format="json",
        )
        assert response.status_code == 200, response.json()
        assert stored() == {"display": display("OK")}

    # -----------------------------------------------------------------
    # Duplicate-name rejection
    # -----------------------------------------------------------------

    @pytest.mark.django_db
    def test_create_rejects_duplicate_name(self, auth_client, project, saved_view):
        """Re-using a name in the same project returns 400, not a silent upsert."""
        response = auth_client.post(
            f"{BASE_URL}/",
            {
                "project_id": str(project.id),
                "name": saved_view.name,  # "Error Traces"
                "tab_type": "traces",
            },
            format="json",
        )
        assert response.status_code == 400
        assert "already exists" in str(response.json())

    @pytest.mark.django_db
    def test_create_duplicate_does_not_overwrite_existing(
        self, auth_client, project, saved_view
    ):
        """Regression: the rejected create must leave the original view intact
        (the old handler silently overwrote its config)."""
        original_config = dict(saved_view.config)
        response = auth_client.post(
            f"{BASE_URL}/",
            {
                "project_id": str(project.id),
                "name": saved_view.name,
                "tab_type": "spans",
                "config": {"filters": []},
            },
            format="json",
        )
        assert response.status_code == 400
        saved_view.refresh_from_db()
        assert saved_view.config == original_config
        assert saved_view.tab_type == "traces"
        # No second row was created.
        assert (
            SavedView.objects.filter(
                project=project, created_by=saved_view.created_by, name=saved_view.name
            ).count()
            == 1
        )

    @pytest.mark.django_db
    def test_create_rejects_duplicate_name_across_tab_types(
        self, auth_client, project, saved_view
    ):
        """Project-scoped names are unique per project regardless of tab_type
        (mirrors unique_saved_view_name_per_user_project)."""
        response = auth_client.post(
            f"{BASE_URL}/",
            {
                "project_id": str(project.id),
                "name": saved_view.name,  # exists as a "traces" view
                "tab_type": "voice",
            },
            format="json",
        )
        assert response.status_code == 400
        assert "already exists" in str(response.json())

    @pytest.mark.django_db
    def test_create_allows_same_name_for_different_user(
        self, other_auth_client, project, saved_view
    ):
        """Uniqueness is scoped per user — a different user may reuse the name.
        (Documents current per-user scope; cross-user dedup is out of scope.)"""
        response = other_auth_client.post(
            f"{BASE_URL}/",
            {
                "project_id": str(project.id),
                "name": saved_view.name,
                "tab_type": "traces",
            },
            format="json",
        )
        assert response.status_code == 200

    @pytest.mark.django_db
    def test_create_allows_reusing_name_after_soft_delete(
        self, auth_client, project, saved_view
    ):
        """A soft-deleted view's name is free to reuse (constraint is deleted=False)."""
        saved_view.delete()  # soft delete
        response = auth_client.post(
            f"{BASE_URL}/",
            {
                "project_id": str(project.id),
                "name": saved_view.name,
                "tab_type": "traces",
            },
            format="json",
        )
        assert response.status_code == 200

    @pytest.mark.django_db
    def test_create_workspace_scoped_rejects_duplicate_same_tab_type(
        self, auth_client, workspace, user
    ):
        SavedView.objects.create(
            project=None,
            workspace=workspace,
            created_by=user,
            name="Power Users",
            tab_type="users",
            visibility="personal",
            position=0,
        )
        response = auth_client.post(
            f"{BASE_URL}/",
            {"name": "Power Users", "tab_type": "users"},
            format="json",
        )
        assert response.status_code == 400
        assert "already exists" in str(response.json())

    @pytest.mark.django_db
    def test_create_workspace_scoped_allows_duplicate_across_tab_types(
        self, auth_client, workspace, user
    ):
        """Workspace-scoped uniqueness IS per tab_type
        (unique_saved_view_name_per_user_workspace)."""
        SavedView.objects.create(
            project=None,
            workspace=workspace,
            created_by=user,
            name="My View",
            tab_type="users",
            visibility="personal",
            position=0,
        )
        response = auth_client.post(
            f"{BASE_URL}/",
            {"name": "My View", "tab_type": "user_detail"},
            format="json",
        )
        assert response.status_code == 200

    @pytest.mark.django_db
    def test_config_accepts_all_valid_keys(self, auth_client, project):
        response = auth_client.post(
            f"{BASE_URL}/",
            {
                "project_id": str(project.id),
                "name": "Full Config",
                "tab_type": "traces",
                "config": {
                    "filters": [_filter(value="OK")],
                    "columns": [{"key": "name", "width": 200}],
                    "sort": {"field": "cost", "direction": "asc"},
                    "display": {"density": "compact"},
                },
            },
            format="json",
        )
        assert response.status_code == 200
        config = response.json()["result"]["config"]
        assert "filters" in config
        assert "columns" in config
        assert "sort" in config
        assert "display" in config

    @pytest.mark.django_db
    def test_create_rejects_legacy_filter_shape(self, auth_client, project):
        response = auth_client.post(
            f"{BASE_URL}/",
            {
                "project_id": str(project.id),
                "name": "Legacy Filter Shape",
                "tab_type": "traces",
                "config": {
                    "filters": [
                        {
                            "columnId": "status",
                            "filterConfig": {
                                "colType": "SYSTEM_METRIC",
                                "filterType": "text",
                                "filterOp": "equals",
                                "filterValue": "ERROR",
                            },
                        }
                    ],
                },
            },
            format="json",
        )

        assert response.status_code == 400
        assert "config" in str(response.json())

    @pytest.mark.django_db
    def test_create_accepts_canonical_compare_filter_keys(self, auth_client, project):
        response = auth_client.post(
            f"{BASE_URL}/",
            {
                "project_id": str(project.id),
                "name": "Compare View",
                "tab_type": "traces",
                "config": {
                    "extra_filters": [_filter("status")],
                    "compare_filters": [
                        _filter("latency_ms", "number", "greater_than", 1)
                    ],
                    "compare_date_filter": {"start": "2026-01-01", "end": "2026-01-02"},
                    "compare_extra_filters": [],
                },
            },
            format="json",
        )

        assert response.status_code == 200
        config = response.json()["result"]["config"]
        assert config["extra_filters"][0]["column_id"] == "status"
        assert "extraFilters" not in config

    @pytest.mark.django_db
    def test_create_rejects_legacy_saved_view_config_keys(self, auth_client, project):
        response = auth_client.post(
            f"{BASE_URL}/",
            {
                "project_id": str(project.id),
                "name": "Legacy Config",
                "tab_type": "traces",
                "config": {"extraFilters": [_filter("status")]},
            },
            format="json",
        )

        assert response.status_code == 400
        assert "extraFilters" in str(response.json())

    @pytest.mark.django_db
    def test_create_rejects_legacy_user_view_filters_object(self, auth_client, project):
        response = auth_client.post(
            f"{BASE_URL}/",
            {
                "project_id": str(project.id),
                "name": "Legacy User View",
                "tab_type": "users",
                "config": {
                    "filters": {
                        "extraFilters": [_filter("status")],
                        "dateFilter": {"dateOption": "Last 7 days"},
                    }
                },
            },
            format="json",
        )

        assert response.status_code == 400
        assert "Filters must be a list" in str(response.json())

    @pytest.mark.django_db
    def test_create_accepts_canonical_user_view_config(self, auth_client, project):
        response = auth_client.post(
            f"{BASE_URL}/",
            {
                "project_id": str(project.id),
                "name": "Users View",
                "tab_type": "users",
                "config": {
                    "display": {"dateFilter": {"dateOption": "Last 7 days"}},
                    "extra_filters": [_filter("status")],
                },
            },
            format="json",
        )

        assert response.status_code == 200
        config = response.json()["result"]["config"]
        assert config["extra_filters"][0]["column_id"] == "status"
        assert config["display"]["dateFilter"]["dateOption"] == "Last 7 days"


def _metric_filter(filter_type="number", filter_op="greater_than", value="2.50"):
    identity = f"metric_field:{uuid.uuid4()}"
    return {
        "column_id": identity,
        "property_id": identity,
        "display_name": "Synthetic metric",
        "source": "sessions",
        "filter_config": {
            "col_type": "METRIC_FIELD",
            "filter_type": filter_type,
            "filter_op": filter_op,
            "filter_value": value,
        },
    }


def _legacy_filter_families():
    filters = [_filter()]
    for family in ("SPAN_ATTRIBUTE", "EVAL_METRIC", "ANNOTATION", "VOICE_ANNOTATION"):
        item = _filter(f"synthetic_{family.lower()}", value="selected")
        item["filter_config"]["col_type"] = family
        filters.append(item)
    return filters


class TestSavedViewMetricFilters:
    @pytest.mark.parametrize(
        "key", ["filters", "compare_filters", "extra_filters", "compare_extra_filters"]
    )
    def test_persistence_is_structural_and_does_not_resolve_or_compile(
        self, key, monkeypatch
    ):
        from tracer.serializers.saved_view import validate_saved_view_config

        def forbidden(*args, **kwargs):
            pytest.fail("Stored filters must not resolve metadata or compile SQL")

        for name in (
            "resolve_metric_field",
            "validate_scoped_metric_filter",
            "build_metric_membership",
        ):
            monkeypatch.setattr(
                f"tracer.services.derived_metrics.predicates.{name}", forbidden
            )
        config = {key: [_metric_filter()]}
        assert validate_saved_view_config(deepcopy(config)) == config

    @pytest.mark.django_db
    @pytest.mark.parametrize(
        "key", ["filters", "compare_filters", "extra_filters", "compare_extra_filters"]
    )
    @pytest.mark.parametrize(
        "filter_type,op,value,updated_value",
        [
            ("number", "between", ["1.25", 3], [2, "4.50"]),
            ("boolean", "equals", "Resolved", "Not resolved"),
            ("text", "in", ["alpha", "beta"], ["gamma"]),
        ],
    )
    def test_create_read_update_round_trip(
        self, auth_client, project, key, filter_type, op, value, updated_value
    ):
        # No metric definition is needed to store a chip. Reads must authorize it
        # later; persisting its display label cannot grant metadata authority.
        config = {
            key: [_metric_filter(filter_type, op, value), *_legacy_filter_families()],
            "display": {"density": "compact"},
        }
        response = auth_client.post(
            f"{BASE_URL}/",
            {
                "project_id": str(project.id),
                "name": "Metric chip round trip",
                "tab_type": "sessions",
                "config": deepcopy(config),
            },
            format="json",
        )
        assert response.status_code == 200, response.json()
        assert response.json()["result"]["config"] == config
        view = SavedView.objects.get(id=response.json()["result"]["id"])
        assert view.config == config
        response = auth_client.get(_view_url(view), format="json")
        assert response.status_code == 200
        assert response.json()["result"]["config"] == config

        updated = deepcopy(config)
        updated[key][0]["filter_config"]["filter_value"] = updated_value
        response = auth_client.patch(
            _view_url(view), {"config": updated}, format="json"
        )
        assert response.status_code == 200, response.json()
        assert response.json()["result"]["config"] == updated
        view.refresh_from_db()
        assert view.config == updated
        response = auth_client.get(_view_url(view), format="json")
        assert response.status_code == 200
        assert response.json()["result"]["config"] == updated
        response = auth_client.get(
            f"{BASE_URL}/?project_id={project.id}", format="json"
        )
        assert response.status_code == 200
        assert response.json()["result"]["custom_views"][0]["config"] == updated

    @pytest.mark.django_db
    @pytest.mark.parametrize(
        "invalidated",
        [
            "context",
            "project",
            "organization",
            "workspace",
            "revoked",
            "no_active",
            "version",
            "grain",
            "missing",
        ],
    )
    def test_loaded_chip_is_revalidated_against_active_scope_and_definition(
        self, auth_client, observe_project, workspace, invalidated
    ):
        from tracer.models.derived_metric import DerivedMetric, DerivedMetricVersion
        from tracer.serializers.filters import FilterListField

        metric = DerivedMetric.objects.create(
            organization=workspace.organization,
            workspace=workspace,
            project=observe_project,
            name="Synthetic saved field",
        )
        active = DerivedMetricVersion.objects.create(
            metric=metric,
            version=1,
            formula="x",
            inputs=[],
            selection_unit="session",
            weighting="none",
            definition_hash="1" * 64,
            value_type="number",
        )
        draft = DerivedMetricVersion.objects.create(
            metric=metric,
            version=2,
            formula="x",
            inputs=[],
            selection_unit="session",
            weighting="none",
            definition_hash="2" * 64,
            value_type="boolean",
        )
        DerivedMetric.objects.filter(pk=metric.id).update(active_version=active)
        item = _metric_filter()
        item["column_id"] = item["property_id"] = f"metric_field:{metric.id}"
        response = auth_client.post(
            f"{BASE_URL}/",
            {
                "project_id": str(observe_project.id),
                "name": "Scoped metric view",
                "tab_type": "sessions",
                "config": {"filters": [item]},
            },
            format="json",
        )
        assert response.status_code == 200, response.json()
        view = SavedView.objects.get(id=response.json()["result"]["id"])
        response = auth_client.get(_view_url(view), format="json")
        assert response.status_code == 200
        stored = response.json()["result"]["config"]["filters"]
        field = FilterListField()
        field._context = {
            "project_id": observe_project.id,
            "organization_id": workspace.organization_id,
            "workspace_id": workspace.id,
            "metric_filter_context": "sessions",
        }
        # A newer draft must not override the active version used at runtime.
        assert field.run_validation(deepcopy(stored)) == [item]
        if invalidated == "context":
            field._context = {}
        elif invalidated in {"project", "organization", "workspace"}:
            field._context[f"{invalidated}_id"] = uuid.uuid4()
        elif invalidated == "revoked":
            DerivedMetric.objects.filter(pk=metric.id).update(deleted=True)
        elif invalidated == "no_active":
            DerivedMetric.objects.filter(pk=metric.id).update(active_version=None)
        elif invalidated == "version":
            DerivedMetric.objects.filter(pk=metric.id).update(active_version=draft)
        elif invalidated == "grain":
            field._context["metric_filter_context"] = "spans"
        else:
            stored[0]["column_id"] = stored[0]["property_id"] = (
                f"metric_field:{uuid.uuid4()}"
            )
        with pytest.raises(serializers.ValidationError):
            field.run_validation(deepcopy(stored))

    @pytest.mark.django_db
    @pytest.mark.parametrize("operation", ["create", "update"])
    @pytest.mark.parametrize(
        "invalid",
        [
            "identity",
            "property",
            "family",
            "type",
            "operator",
            "value",
            "range",
            "metadata",
            "sql",
            "persistence_context",
        ],
    )
    def test_invalid_metric_payload_does_not_change_saved_views(
        self, auth_client, project, saved_view, operation, invalid
    ):
        item = _metric_filter()
        config = item["filter_config"]
        if invalid == "identity":
            item["column_id"] = item["property_id"] = "metric_field:invalid"
        elif invalid == "property":
            item["property_id"] = f"metric_field:{uuid.uuid4()}"
        elif invalid == "family":
            config["col_type"] = "SPAN_ATTRIBUTE"
        elif invalid == "type":
            config["filter_type"] = "map"
        elif invalid == "operator":
            config["filter_op"] = "gt"
        elif invalid == "value":
            config["filter_value"] = True
        elif invalid == "range":
            config.update(filter_op="between", filter_value=[3, 1])
        elif invalid == "metadata":
            item["version_id"] = str(uuid.uuid4())
        elif invalid == "sql":
            config["sql"] = "SELECT 1"
        else:
            item["metric_filter_persistence"] = True
        original = deepcopy(saved_view.config)
        payload = {"config": {"filters": [item]}}
        if operation == "create":
            payload.update(
                project_id=str(project.id), name="Invalid metric", tab_type="sessions"
            )
            response = auth_client.post(f"{BASE_URL}/", payload, format="json")
        else:
            response = auth_client.patch(_view_url(saved_view), payload, format="json")
        assert response.status_code == 400
        assert "config" in str(response.json())
        saved_view.refresh_from_db()
        assert saved_view.config == original
        assert SavedView.objects.count() == 1


class TestSavedViewRetrieve:
    @pytest.mark.django_db
    def test_retrieve_saved_view(self, auth_client, saved_view):
        response = auth_client.get(_view_url(saved_view), format="json")
        assert response.status_code == 200
        data = response.json()["result"]
        assert data["name"] == "Error Traces"
        assert "config" in data  # Detail includes config

    @pytest.mark.django_db
    def test_retrieve_nonexistent_returns_error(self, auth_client):
        fake_id = uuid.uuid4()
        response = auth_client.get(f"{BASE_URL}/{fake_id}/", format="json")
        assert response.status_code == 404


class TestSavedViewUpdate:
    @pytest.mark.django_db
    def test_update_saved_view(self, auth_client, saved_view):
        response = auth_client.put(
            _view_url(saved_view),
            {
                "name": "Critical Errors",
                "config": {
                    "filters": [
                        _filter(),
                        _filter(
                            "latency_ms",
                            filter_type="number",
                            filter_op="greater_than",
                            value=10000,
                        ),
                    ],
                },
            },
            format="json",
        )
        assert response.status_code == 200
        data = response.json()["result"]
        assert data["name"] == "Critical Errors"
        assert len(data["config"]["filters"]) == 2

    @pytest.mark.django_db
    def test_partial_update_name_only(self, auth_client, saved_view):
        response = auth_client.patch(
            _view_url(saved_view),
            {"name": "Renamed View"},
            format="json",
        )
        assert response.status_code == 200
        assert response.json()["result"]["name"] == "Renamed View"

    @pytest.mark.django_db
    def test_partial_update_visibility(self, auth_client, saved_view):
        response = auth_client.patch(
            _view_url(saved_view),
            {"visibility": "project"},
            format="json",
        )
        assert response.status_code == 200
        assert response.json()["result"]["visibility"] == "project"

    @pytest.mark.django_db
    def test_update_rejects_create_only_fields(self, auth_client, saved_view):
        response = auth_client.put(
            _view_url(saved_view),
            {
                "name": "Critical Errors",
                "tab_type": "spans",
                "project_id": str(saved_view.project_id),
            },
            format="json",
        )

        assert response.status_code == 400
        assert "tab_type" in str(response.json())

    @pytest.mark.django_db
    def test_update_rejects_rename_to_existing_name(
        self, auth_client, project, workspace, user, saved_view
    ):
        """Renaming onto another view's name in the same scope returns 400."""
        other = SavedView.objects.create(
            project=project,
            workspace=workspace,
            created_by=user,
            name="Latency View",
            tab_type="traces",
            visibility="personal",
            position=2,
        )
        response = auth_client.patch(
            _view_url(other),
            {"name": saved_view.name},  # "Error Traces"
            format="json",
        )
        assert response.status_code == 400
        assert "already exists" in str(response.json())
        other.refresh_from_db()
        assert other.name == "Latency View"

    @pytest.mark.django_db
    def test_update_allows_rename_to_unique_name(self, auth_client, saved_view):
        response = auth_client.patch(
            _view_url(saved_view),
            {"name": "Totally Unique Name"},
            format="json",
        )
        assert response.status_code == 200
        assert response.json()["result"]["name"] == "Totally Unique Name"

    @pytest.mark.django_db
    def test_update_same_name_is_allowed(self, auth_client, saved_view):
        """Saving without changing the name (e.g. editing config) must not
        trip the duplicate guard against the view's own row."""
        response = auth_client.patch(
            _view_url(saved_view),
            {"name": saved_view.name, "visibility": "project"},
            format="json",
        )
        assert response.status_code == 200
        assert response.json()["result"]["visibility"] == "project"

    @pytest.mark.django_db
    def test_update_workspace_scoped_rejects_rename_to_existing_name(
        self, auth_client, workspace, user
    ):
        """Workspace-scoped rename collision (per tab_type) returns 400."""
        SavedView.objects.create(
            project=None,
            workspace=workspace,
            created_by=user,
            name="Power Users",
            tab_type="users",
            visibility="personal",
            position=0,
        )
        target = SavedView.objects.create(
            project=None,
            workspace=workspace,
            created_by=user,
            name="Casual Users",
            tab_type="users",
            visibility="personal",
            position=1,
        )
        response = auth_client.patch(
            _workspace_view_url(target),
            {"name": "Power Users"},
            format="json",
        )
        assert response.status_code == 400
        assert "already exists" in str(response.json())

    @pytest.mark.django_db
    def test_update_workspace_scoped_allows_rename_across_tab_types(
        self, auth_client, workspace, user
    ):
        """A name taken in a different workspace tab_type bucket is free to use."""
        SavedView.objects.create(
            project=None,
            workspace=workspace,
            created_by=user,
            name="Shared Name",
            tab_type="users",
            visibility="personal",
            position=0,
        )
        target = SavedView.objects.create(
            project=None,
            workspace=workspace,
            created_by=user,
            name="Detail View",
            tab_type="user_detail",
            visibility="personal",
            position=1,
        )
        response = auth_client.patch(
            _workspace_view_url(target),
            {"name": "Shared Name"},
            format="json",
        )
        assert response.status_code == 200
        assert response.json()["result"]["name"] == "Shared Name"


class TestSavedViewDelete:
    @pytest.mark.django_db
    def test_delete_saved_view(self, auth_client, project, saved_view):
        response = auth_client.delete(_view_url(saved_view), format="json")
        assert response.status_code == 200

        # Verify it's gone from list
        list_response = auth_client.get(
            f"{BASE_URL}/?project_id={project.id}", format="json"
        )
        custom_views = list_response.json()["result"]["custom_views"]
        assert len(custom_views) == 0

    @pytest.mark.django_db
    def test_soft_delete_preserves_record(self, auth_client, saved_view):
        auth_client.delete(_view_url(saved_view), format="json")

        # Record still exists in DB (soft deleted)
        view = SavedView.all_objects.get(id=saved_view.id)
        assert view.deleted is True


# =====================================================================
# Custom Actions
# =====================================================================


class TestSavedViewDuplicate:
    @pytest.mark.django_db
    def test_duplicate_view(self, auth_client, project, saved_view):
        response = auth_client.post(
            _view_url(saved_view, "duplicate/"),
            {"name": "Error Traces v2"},
            format="json",
        )
        assert response.status_code == 200
        data = response.json()["result"]
        assert data["name"] == "Error Traces v2"
        assert data["tab_type"] == saved_view.tab_type
        assert data["visibility"] == "personal"
        assert data["config"] == saved_view.config
        assert data["id"] != str(saved_view.id)

    @pytest.mark.django_db
    def test_duplicate_default_name(self, auth_client, saved_view):
        response = auth_client.post(
            _view_url(saved_view, "duplicate/"),
            {},
            format="json",
        )
        assert response.status_code == 200
        assert response.json()["result"]["name"] == "Error Traces (Copy)"

    @pytest.mark.django_db
    def test_duplicate_twice_uniquifies_copy_name(self, auth_client, saved_view):
        """Repeat duplicates auto-uniquify instead of colliding."""
        first = auth_client.post(_view_url(saved_view, "duplicate/"), {}, format="json")
        assert first.status_code == 200
        assert first.json()["result"]["name"] == "Error Traces (Copy)"

        second = auth_client.post(
            _view_url(saved_view, "duplicate/"), {}, format="json"
        )
        assert second.status_code == 200
        assert second.json()["result"]["name"] == "Error Traces (Copy 2)"

    @pytest.mark.django_db
    def test_duplicate_with_explicit_taken_name_fails(self, auth_client, saved_view):
        """An explicit requested name that collides is rejected like create/update."""
        response = auth_client.post(
            _view_url(saved_view, "duplicate/"),
            {"name": saved_view.name},
            format="json",
        )
        assert response.status_code == 400
        assert "already exists" in str(response.json())

    @pytest.mark.django_db
    def test_duplicate_strips_requested_name_before_collision_check(
        self, auth_client, saved_view
    ):
        """A padded name normalizes to the existing one and is rejected, not
        saved as a look-alike duplicate."""
        response = auth_client.post(
            _view_url(saved_view, "duplicate/"),
            {"name": f"  {saved_view.name}  "},
            format="json",
        )
        assert response.status_code == 400
        assert "already exists" in str(response.json())

    @pytest.mark.django_db
    def test_duplicate_rejects_blank_name(self, auth_client, saved_view):
        response = auth_client.post(
            _view_url(saved_view, "duplicate/"),
            {"name": "   "},
            format="json",
        )
        assert response.status_code == 400
        assert "empty" in str(response.json()).lower()

    @pytest.mark.django_db
    def test_duplicate_rejects_non_string_name(self, auth_client, saved_view):
        """A non-string name is rejected (mirrors create/update), not coerced
        or crashed on the collision check."""
        for bad in (123, [saved_view.name], {"x": 1}):
            response = auth_client.post(
                _view_url(saved_view, "duplicate/"),
                {"name": bad},
                format="json",
            )
            assert response.status_code == 400, bad
            assert "string" in str(response.json()).lower(), bad

    @pytest.mark.django_db
    def test_duplicate_shared_view_becomes_personal(self, auth_client, shared_view):
        response = auth_client.post(
            _view_url(shared_view, "duplicate/"),
            {"name": "My Copy"},
            format="json",
        )
        assert response.status_code == 200
        assert response.json()["result"]["visibility"] == "personal"


class TestSavedViewReorder:
    @pytest.mark.django_db
    def test_reorder_views(self, auth_client, project, workspace, user):
        # Create 3 views
        views = []
        for i in range(3):
            v = SavedView.objects.create(
                project=project,
                workspace=workspace,
                created_by=user,
                name=f"View {i}",
                tab_type="traces",
                position=i,
            )
            views.append(v)

        # Reverse the order
        response = auth_client.post(
            f"{BASE_URL}/reorder/",
            {
                "project_id": str(project.id),
                "order": [
                    {"id": str(views[2].id), "position": 0},
                    {"id": str(views[1].id), "position": 1},
                    {"id": str(views[0].id), "position": 2},
                ],
            },
            format="json",
        )
        assert response.status_code == 200

        # Source positions never change; ordering is personal.
        views[0].refresh_from_db()
        views[1].refresh_from_db()
        views[2].refresh_from_db()
        assert views[0].position == 0
        assert views[1].position == 1
        assert views[2].position == 2
        assert response.json()["result"]["tab_order"]["order"] == [
            str(v.id) for v in reversed(views)
        ]

    @pytest.mark.django_db
    def test_reorder_with_invalid_ids_fails(self, auth_client, project):
        response = auth_client.post(
            f"{BASE_URL}/reorder/",
            {
                "project_id": str(project.id),
                "order": [
                    {"id": str(uuid.uuid4()), "position": 0},
                ],
            },
            format="json",
        )
        assert response.status_code == 400


# =====================================================================
# Permissions
# =====================================================================


class TestSavedViewPermissions:
    @pytest.mark.django_db
    def test_unauthenticated_request_fails(self, api_client, project):
        response = api_client.get(f"{BASE_URL}/?project_id={project.id}", format="json")
        assert response.status_code in (401, 403)

    @pytest.mark.django_db
    def test_other_user_can_see_shared_views(
        self, other_auth_client, project, shared_view
    ):
        response = other_auth_client.get(
            f"{BASE_URL}/?project_id={project.id}", format="json"
        )
        data = response.json()["result"]
        names = [v["name"] for v in data["custom_views"]]
        assert "Shared Errors" in names

    @pytest.mark.django_db
    def test_other_user_cannot_see_personal_views(
        self, other_auth_client, project, saved_view
    ):
        response = other_auth_client.get(
            f"{BASE_URL}/?project_id={project.id}", format="json"
        )
        data = response.json()["result"]
        names = [v["name"] for v in data["custom_views"]]
        assert "Error Traces" not in names


class TestSavedViewWorkspaceScope:
    @pytest.mark.django_db
    def test_workspace_scoped_views_remain_personal_on_update(
        self, auth_client, workspace
    ):
        response = auth_client.post(
            f"{BASE_URL}/",
            {
                "name": "Workspace Sessions",
                "tab_type": "sessions",
                "visibility": "project",
                "config": {"display": {"density": "compact"}},
            },
            format="json",
        )
        assert response.status_code == 200
        data = response.json()["result"]
        assert data["project"] is None
        assert data["visibility"] == "personal"

        view_id = data["id"]
        patch_response = auth_client.patch(
            f"{BASE_URL}/{view_id}/",
            {"name": "Workspace Sessions Updated", "visibility": "project"},
            format="json",
        )
        assert patch_response.status_code == 200
        updated = patch_response.json()["result"]
        assert updated["name"] == "Workspace Sessions Updated"
        assert updated["visibility"] == "personal"

        saved_view = SavedView.no_workspace_objects.get(id=view_id)
        assert saved_view.workspace_id == workspace.id
        assert saved_view.project_id is None
        assert saved_view.visibility == "personal"

        list_response = auth_client.get(f"{BASE_URL}/?tab_type=sessions", format="json")
        assert list_response.status_code == 200
        ids = [view["id"] for view in list_response.json()["result"]["custom_views"]]
        assert view_id in ids

    @pytest.mark.django_db
    def test_same_org_other_workspace_project_views_are_hidden_and_unchanged(
        self, auth_client, other_workspace_project, other_workspace, user
    ):
        hidden_view = SavedView.no_workspace_objects.create(
            project=other_workspace_project,
            workspace=other_workspace,
            created_by=user,
            name="Hidden Other Workspace",
            tab_type="traces",
            visibility="personal",
            position=0,
            config={"display": {"viewMode": "list"}},
        )

        list_response = auth_client.get(
            f"{BASE_URL}/?project_id={other_workspace_project.id}", format="json"
        )
        assert list_response.status_code == 404

        create_response = auth_client.post(
            f"{BASE_URL}/",
            {
                "project_id": str(other_workspace_project.id),
                "name": "Should Not Create",
                "tab_type": "traces",
            },
            format="json",
        )
        assert create_response.status_code == 404

        detail_response = auth_client.get(_view_url(hidden_view), format="json")
        assert detail_response.status_code == 404

        patch_response = auth_client.patch(
            _view_url(hidden_view),
            {"expected_revision": 1, "name": "Leaked Update"},
            format="json",
        )
        assert patch_response.status_code == 404

        duplicate_response = auth_client.post(
            _view_url(hidden_view, "duplicate/"),
            {"name": "Leaked Duplicate"},
            format="json",
        )
        assert duplicate_response.status_code == 404

        reorder_response = auth_client.post(
            f"{BASE_URL}/reorder/",
            {
                "expected_revision": 0,
                "project_id": str(other_workspace_project.id),
                "order": [{"id": str(hidden_view.id), "position": 9}],
            },
            format="json",
        )
        assert reorder_response.status_code == 400

        delete_response = auth_client.delete(
            _view_url(hidden_view) + "&expected_revision=1", format="json"
        )
        assert delete_response.status_code == 404

        hidden_view.refresh_from_db()
        assert hidden_view.name == "Hidden Other Workspace"
        assert hidden_view.position == 0
        assert hidden_view.deleted is False
        assert (
            SavedView.no_workspace_objects.filter(
                name="Should Not Create", project=other_workspace_project
            ).count()
            == 0
        )
        assert (
            SavedView.no_workspace_objects.filter(
                name="Leaked Duplicate", project=other_workspace_project
            ).count()
            == 0
        )

    @pytest.mark.django_db
    def test_workspace_scoped_duplicate_position_uses_same_tab_bucket(
        self, auth_client, workspace, user
    ):
        sessions_view = SavedView.objects.create(
            project=None,
            workspace=workspace,
            created_by=user,
            name="Sessions View",
            tab_type="sessions",
            visibility="personal",
            position=0,
        )
        SavedView.objects.create(
            project=None,
            workspace=workspace,
            created_by=user,
            name="Traces View",
            tab_type="traces",
            visibility="personal",
            position=5,
        )

        response = auth_client.post(
            _workspace_view_url(sessions_view, "duplicate/"),
            {"name": "Sessions View Copy"},
            format="json",
        )

        assert response.status_code == 200
        data = response.json()["result"]
        assert data["position"] == 1
        assert data["tab_type"] == "sessions"
        assert data["visibility"] == "personal"


# =====================================================================
# Edge Cases
# =====================================================================


class TestSavedViewEdgeCases:
    @pytest.mark.django_db
    def test_empty_config_is_valid(self, auth_client, project):
        response = auth_client.post(
            f"{BASE_URL}/",
            {
                "project_id": str(project.id),
                "name": "Minimal View",
                "tab_type": "traces",
                "config": {},
            },
            format="json",
        )
        assert response.status_code == 200

    @pytest.mark.django_db
    def test_no_config_defaults_to_empty_dict(self, auth_client, project):
        response = auth_client.post(
            f"{BASE_URL}/",
            {
                "project_id": str(project.id),
                "name": "No Config View",
                "tab_type": "spans",
            },
            format="json",
        )
        assert response.status_code == 200
        assert response.json()["result"]["config"] == {}

    @pytest.mark.django_db
    def test_deleted_views_excluded_from_list(self, auth_client, project, saved_view):
        # Delete the view
        auth_client.delete(_view_url(saved_view), format="json")

        # List should be empty
        response = auth_client.get(
            f"{BASE_URL}/?project_id={project.id}", format="json"
        )
        assert len(response.json()["result"]["custom_views"]) == 0

    @pytest.mark.django_db
    def test_created_by_populated_on_response(self, auth_client, project, user):
        response = auth_client.post(
            f"{BASE_URL}/",
            {
                "project_id": str(project.id),
                "name": "Creator Test",
                "tab_type": "traces",
            },
            format="json",
        )
        assert response.status_code == 200
        created_by = response.json()["result"]["created_by"]
        assert created_by["email"] == user.email
        assert created_by["name"] == user.name

    @pytest.mark.django_db
    def test_list_ordered_by_position(self, auth_client, project, workspace, user):
        SavedView.objects.create(
            project=project,
            workspace=workspace,
            created_by=user,
            name="Third",
            tab_type="traces",
            position=2,
        )
        SavedView.objects.create(
            project=project,
            workspace=workspace,
            created_by=user,
            name="First",
            tab_type="traces",
            position=0,
        )
        SavedView.objects.create(
            project=project,
            workspace=workspace,
            created_by=user,
            name="Second",
            tab_type="traces",
            position=1,
        )

        response = auth_client.get(
            f"{BASE_URL}/?project_id={project.id}", format="json"
        )
        views = response.json()["result"]["custom_views"]
        names = [v["name"] for v in views]
        assert names == ["First", "Second", "Third"]


@pytest.mark.django_db
class TestSavedViewDisplayTemplate:
    def test_create_retrieve_list_update_and_duplicate_persist_display_template(
        self, auth_client, project
    ):
        template_cfg = {
            "enabled": True,
            "mode": "template",
            "template": "{{name}} :: {{input}} -> {{output}}",
            "fields": ["name", "status", "input", "output"],
            "match_field": "name",
            "match_value": "chat",
            "fallback_mode": "raw",
        }
        create_resp = auth_client.post(
            f"{BASE_URL}/",
            {
                "project_id": str(project.id),
                "name": "Templated Traces",
                "tab_type": "traces",
                "visibility": "project",
                "config": {
                    "display": {"viewMode": "graph"},
                    "display_template": template_cfg,
                },
            },
            format="json",
        )
        assert create_resp.status_code == status.HTTP_200_OK, create_resp.json()
        created = create_resp.json()["result"]
        view_id = created["id"]
        assert created["config"]["display_template"] == template_cfg

        # Survives list (page reload) and retrieve (reopen).
        list_resp = auth_client.get(f"{BASE_URL}/", {"project_id": str(project.id)})
        assert list_resp.status_code == status.HTTP_200_OK
        listed = next(
            v for v in list_resp.json()["result"]["custom_views"] if v["id"] == view_id
        )
        assert listed["config"]["display_template"] == template_cfg

        detail_resp = auth_client.get(
            f"{BASE_URL}/{view_id}/", {"project_id": str(project.id)}
        )
        assert detail_resp.status_code == status.HTTP_200_OK
        assert (
            detail_resp.json()["result"]["config"]["display_template"] == template_cfg
        )

        # Update to structured mode and verify persistence.
        updated_cfg = {
            "enabled": True,
            "mode": "structured",
            "template": "",
            "fields": ["name", "model", "latency"],
            "match_field": "",
            "match_value": "",
            "fallback_mode": "raw",
        }
        patch_resp = auth_client.patch(
            f"{BASE_URL}/{view_id}/?project_id={project.id}",
            {"config": {"display_template": updated_cfg}},
            format="json",
        )
        assert patch_resp.status_code == status.HTTP_200_OK, patch_resp.json()
        assert patch_resp.json()["result"]["config"]["display_template"] == updated_cfg

        # Duplicate preserves display_template.
        dup_resp = auth_client.post(
            f"{BASE_URL}/{view_id}/duplicate/?project_id={project.id}",
            {"name": "Templated Traces Copy"},
            format="json",
        )
        assert dup_resp.status_code == status.HTTP_200_OK, dup_resp.json()
        assert dup_resp.json()["result"]["config"]["display_template"] == updated_cfg

        # Clearing display_template with null succeeds.
        clear_resp = auth_client.patch(
            f"{BASE_URL}/{view_id}/?project_id={project.id}",
            {"config": {"display_template": None}},
            format="json",
        )
        assert clear_resp.status_code == status.HTTP_200_OK
        assert clear_resp.json()["result"]["config"]["display_template"] is None

    @pytest.mark.parametrize(
        "bad_template",
        [
            "not-an-object",
            {"unknown_key": True},
            {"enabled": "yes"},
            {"mode": "eval"},
            {"fallback_mode": "drop"},
            {"enabled": True, "mode": "template", "template": "{{name"},
            {"enabled": True, "mode": "template", "template": "name}}"},
            {"enabled": True, "mode": "template", "template": "{{}}"},
            {"enabled": True, "mode": "template", "template": "bad\x00value"},
            {"enabled": True, "mode": "template", "template": "x" * 4001},
            {"enabled": True, "mode": "structured", "fields": "name"},
            {"enabled": True, "mode": "structured", "fields": [""]},
            {
                "enabled": True,
                "mode": "structured",
                "fields": [f"f{i}" for i in range(21)],
            },
        ],
    )
    def test_rejects_invalid_display_template_payloads(
        self, auth_client, project, bad_template
    ):
        resp = auth_client.post(
            f"{BASE_URL}/",
            {
                "project_id": str(project.id),
                "name": "Invalid Template View",
                "tab_type": "traces",
                "config": {"display_template": bad_template},
            },
            format="json",
        )
        assert resp.status_code == status.HTTP_400_BAD_REQUEST

    def test_rejects_display_template_on_workspace_scoped_view(self, auth_client):
        resp = auth_client.post(
            f"{BASE_URL}/",
            {
                "name": "Workspace View With Template",
                "tab_type": "users",
                "config": {
                    "display_template": {
                        "enabled": True,
                        "mode": "template",
                        "template": "{{name}}",
                    }
                },
            },
            format="json",
        )
        assert resp.status_code == status.HTTP_400_BAD_REQUEST

    def test_rejects_display_template_on_spans_view(self, auth_client, project):
        resp = auth_client.post(
            f"{BASE_URL}/",
            {
                "project_id": str(project.id),
                "name": "Spans View With Template",
                "tab_type": "spans",
                "config": {
                    "display_template": {
                        "enabled": True,
                        "mode": "template",
                        "template": "{{name}} -> {{output}}",
                    }
                },
            },
            format="json",
        )
        assert resp.status_code == status.HTTP_400_BAD_REQUEST
        assert not SavedView.objects.filter(
            project=project, name="Spans View With Template"
        ).exists()

    @pytest.mark.parametrize("tab_type", ["spans", "voice"])
    def test_update_rejects_display_template_on_non_trace_view(
        self, auth_client, project, tab_type
    ):
        create_resp = auth_client.post(
            f"{BASE_URL}/",
            {
                "project_id": str(project.id),
                "name": f"{tab_type} view",
                "tab_type": tab_type,
                "config": {"display": {"viewMode": "graph"}},
            },
            format="json",
        )
        assert create_resp.status_code == status.HTTP_200_OK, create_resp.json()
        view_id = create_resp.json()["result"]["id"]

        reject_resp = auth_client.patch(
            f"{BASE_URL}/{view_id}/?project_id={project.id}",
            {
                "config": {
                    "display_template": {
                        "enabled": True,
                        "mode": "template",
                        "template": "{{name}}",
                    }
                }
            },
            format="json",
        )
        assert reject_resp.status_code == status.HTTP_400_BAD_REQUEST

        # A stale template can still be cleared.
        clear_resp = auth_client.patch(
            f"{BASE_URL}/{view_id}/?project_id={project.id}",
            {"config": {"display_template": None}},
            format="json",
        )
        assert clear_resp.status_code == status.HTTP_200_OK, clear_resp.json()
        assert clear_resp.json()["result"]["config"]["display_template"] is None
