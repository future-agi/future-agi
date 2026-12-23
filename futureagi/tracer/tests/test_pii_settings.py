"""Tests for tracer.utils.pii_settings."""

import re
from datetime import timedelta
from unittest import mock

import pytest
from django.core.cache import cache
from django.db.models import Q
from django.utils import timezone

MANAGER = "tracer.models.project.Project.with_simulation"
PUBLISH = "tracer.services.project_deletion.publish_project_invalidation"


@pytest.fixture(autouse=True)
def _clear_cache():
    """Ensure a clean cache for each test."""
    cache.clear()
    yield
    cache.clear()


def _key(name, workspace="default", org="org1"):
    return f"pii_redaction:v3:{org}:{workspace}:{name}"


def _typed_key(name, trace_type="observe", workspace="default", org="org1"):
    """The per-type entry older workers read and write."""
    return f"pii_redaction:v2:{org}:{workspace}:{trace_type}:{name}"


def _rows(projects, rows):
    """Make the mocked manager's workspace-scoped queryset return *rows*."""
    projects.filter.return_value.filter.return_value.values.return_value = rows


def _row(name, enabled):
    return {"name": name, "metadata": {"pii_redaction_enabled": enabled}}


class TestGetPiiSettingsForProjects:
    def test_cache_hit(self):
        from tracer.utils.pii_settings import get_pii_settings_for_projects

        cache.set(_key("proj-a"), False, 300)
        with mock.patch(MANAGER) as projects:
            result = get_pii_settings_for_projects({("proj-a", "observe")}, "org1")

        assert result == {"proj-a": False}
        projects.filter.assert_not_called()

    def test_cache_miss_queries_db(self):
        from tracer.utils.pii_settings import get_pii_settings_for_projects

        with mock.patch(MANAGER) as projects:
            _rows(projects, [_row("proj-a", True), _row("proj-b", False)])
            result = get_pii_settings_for_projects(
                {("proj-a", "observe"), ("proj-b", "observe")}, "org1"
            )

        assert result == {"proj-a": True, "proj-b": False}

    @pytest.mark.parametrize(
        ("workspace_id", "scope", "cached_as"),
        [
            ("ws1", {"workspace_id": "ws1"}, "ws1"),
            (
                None,
                {"workspace__is_default": True, "workspace__is_active": True},
                "default",
            ),
            (
                "null_workspace",
                (
                    Q(workspace__isnull=True)
                    | Q(workspace__is_default=True, workspace__is_active=True)
                ),
                "null",
            ),
        ],
    )
    def test_lookup_is_scoped_to_the_batch_workspace(
        self, workspace_id, scope, cached_as
    ):
        from tracer.utils.pii_settings import (
            NULL_WORKSPACE,
            get_pii_settings_for_projects,
        )

        if workspace_id == "null_workspace":
            workspace_id = NULL_WORKSPACE
        batch = {("proj-a", "observe")}
        with mock.patch(MANAGER) as projects:
            _rows(projects, [])
            get_pii_settings_for_projects(batch, "org1", workspace_id)

        # Every live project of the name is read, hidden ones included, and the
        # lookup is not narrowed by trace type.
        projects.filter.assert_called_once_with(
            deleted=False, name__in={"proj-a"}, organization_id="org1"
        )
        if isinstance(scope, Q):
            projects.filter.return_value.filter.assert_called_once_with(scope)
        else:
            projects.filter.return_value.filter.assert_called_once_with(**scope)
        assert cache.get(_key("proj-a", workspace=cached_as)) is False

    @pytest.mark.parametrize(
        "project_type", [None, "", "unknown", "observe", "experiment"]
    )
    def test_the_project_type_does_not_decide(self, project_type):
        from tracer.utils.pii_settings import get_pii_settings_for_projects

        with mock.patch(MANAGER) as projects:
            _rows(projects, [_row("proj-a", True)])
            result = get_pii_settings_for_projects({("proj-a", project_type)}, "org1")

        assert result == {"proj-a": True}
        assert cache.get(_key("proj-a")) is True

    def test_any_project_with_the_name_and_redaction_on_redacts_it(self):
        from tracer.utils.pii_settings import get_pii_settings_for_projects

        batch = {("proj-a", "observe"), ("proj-b", "experiment")}
        rows = [_row("proj-a", False), _row("proj-a", True), _row("proj-b", False)]
        with mock.patch(MANAGER) as projects:
            _rows(projects, rows)
            result = get_pii_settings_for_projects(batch, "org1")

        assert result == {"proj-a": True, "proj-b": False}
        assert cache.get(_key("proj-a")) is True
        assert cache.get(_key("proj-b")) is False

    def test_a_name_sent_with_both_types_is_read_once(self):
        from tracer.utils.pii_settings import get_pii_settings_for_projects

        batch = {("proj-a", "observe"), ("proj-a", "experiment")}
        with mock.patch(MANAGER) as projects:
            _rows(projects, [_row("proj-a", False), _row("proj-a", True)])
            result = get_pii_settings_for_projects(batch, "org1")

        assert result == {"proj-a": True}
        projects.filter.assert_called_once_with(
            deleted=False, name__in={"proj-a"}, organization_id="org1"
        )
        assert cache.get(_key("proj-a")) is True

    def test_entries_written_by_older_workers_are_not_read(self):
        from tracer.utils.pii_settings import get_pii_settings_for_projects

        # Per-type and name-only entries hold an answer under the older rule.
        older = [
            _typed_key("proj-a"),
            _typed_key("proj-a", "experiment"),
            "pii_redaction:org1:proj-a",
        ]
        for key in older:
            cache.set(key, False, 300)
        with mock.patch(MANAGER) as projects:
            _rows(projects, [_row("proj-a", True)])
            result = get_pii_settings_for_projects({("proj-a", "observe")}, "org1")

        assert result == {"proj-a": True}
        projects.filter.assert_called_once()
        assert cache.get(_key("proj-a")) is True
        # The older entries are left as they were, never given the new meaning.
        assert [cache.get(key) for key in older] == [False] * len(older)

    def test_cache_write_failure_preserves_db_settings(self):
        from tracer.utils.pii_settings import get_pii_settings_for_projects

        with (
            mock.patch(MANAGER) as projects,
            mock.patch.object(
                cache, "set", side_effect=[RuntimeError("cache down"), True]
            ) as cache_set,
        ):
            _rows(projects, [_row("enabled", True), _row("disabled", False)])
            result = get_pii_settings_for_projects(
                {("enabled", "observe"), ("disabled", "observe")}, "org1"
            )

        assert result == {"enabled": True, "disabled": False}
        # A name that is not redacted is cached for a shorter time.
        cache_set.assert_has_calls(
            [
                mock.call(_key("enabled"), True, 300),
                mock.call(_key("disabled"), False, 30),
            ],
            any_order=True,
        )

    def test_cache_miss_project_not_in_db(self):
        from tracer.utils.pii_settings import get_pii_settings_for_projects

        with mock.patch(MANAGER) as projects:
            _rows(projects, [])
            result = get_pii_settings_for_projects({("missing", "observe")}, "org1")

        assert result == {"missing": False}

    def test_db_values_are_cached(self):
        from tracer.utils.pii_settings import get_pii_settings_for_projects

        batch = {("proj-a", "observe")}
        with mock.patch(MANAGER) as projects:
            _rows(projects, [_row("proj-a", False)])
            get_pii_settings_for_projects(batch, "org1")
            # Second call should hit cache, not DB, whatever type it sends.
            result = get_pii_settings_for_projects({("proj-a", "experiment")}, "org1")

        assert result == {"proj-a": False}
        projects.filter.assert_called_once()

    def test_db_error_redacts_only_unresolved_projects_without_caching(self):
        from tracer.utils.pii_settings import get_pii_settings_for_projects

        cache.set(_key("disabled"), False, 300)
        with mock.patch(MANAGER) as projects:
            projects.filter.side_effect = RuntimeError("DB down")
            result = get_pii_settings_for_projects(
                {("unknown", "observe"), ("disabled", "observe")}, "org1"
            )

        assert result == {"unknown": True, "disabled": False}
        assert cache.get(_key("unknown")) is None

    def test_a_non_string_name_matches_its_project_as_a_string(self):
        from tracer.utils.pii_settings import get_pii_settings_for_projects

        with mock.patch(MANAGER) as projects:
            _rows(projects, [_row("123", True)])
            result = get_pii_settings_for_projects({(123, "observe")}, "org1")

        assert result == {"123": True}
        assert cache.get(_key("123")) is True

    def test_null_metadata_defaults_false(self):
        from tracer.utils.pii_settings import get_pii_settings_for_projects

        row = {"name": "proj-a", "metadata": None}
        with mock.patch(MANAGER) as projects:
            _rows(projects, [row])
            result = get_pii_settings_for_projects({("proj-a", "observe")}, "org1")

        assert result == {"proj-a": False}


def _project(organization, workspace, trace_type, enabled, *, newer):
    """Create a project named "support"; *newer* sets which was updated last."""
    from model_hub.models.ai_model import AIModel
    from tracer.models.project import Project

    project = Project.no_workspace_objects.create(
        name="support",
        organization=organization,
        workspace=workspace,
        model_type=AIModel.ModelTypes.GENERATIVE_LLM,
        trace_type=trace_type,
        metadata={"pii_redaction_enabled": enabled},
    )
    updated_at = timezone.now() - timedelta(hours=0 if newer else 1)
    Project.no_workspace_objects.filter(pk=project.pk).update(updated_at=updated_at)
    return project


def _redacts(batch, org_id, workspace_id=None):
    from tracer.utils.pii_settings import get_pii_settings_for_projects

    return get_pii_settings_for_projects(batch, org_id, workspace_id)["support"]


@pytest.fixture
def other_workspace(organization, user):
    from accounts.models.workspace import Workspace

    return Workspace.objects.create(
        name="Other Workspace", organization=organization, created_by=user
    )


@pytest.mark.django_db
class TestSameNamedProjects:
    """The setting is name-wide within an organization and workspace."""

    @pytest.mark.parametrize("by_id", [False, True])
    @pytest.mark.parametrize("enabled_newer", [True, False])
    def test_another_trace_type_with_redaction_on_decides(
        self, organization, workspace, enabled_newer, by_id
    ):
        _project(organization, workspace, "observe", True, newer=enabled_newer)
        _project(organization, workspace, "experiment", False, newer=not enabled_newer)
        org_id = str(organization.id)
        workspace_id = str(workspace.id) if by_id else None
        for _ in range(2):  # the second pass is served from the cache
            assert _redacts({("support", "observe")}, org_id, workspace_id) is True
            assert _redacts({("support", "experiment")}, org_id, workspace_id) is True

    @pytest.mark.parametrize("by_id", [False, True])
    def test_a_single_type_batch_is_redacted_by_another_type_of_the_name(
        self, organization, workspace, by_id
    ):
        # The batch carries only "experiment"; only an "observe" project exists.
        _project(organization, workspace, "observe", True, newer=True)
        org_id = str(organization.id)
        workspace_id = str(workspace.id) if by_id else None
        for _ in range(2):  # the second pass is served from the cache
            assert _redacts({("support", "experiment")}, org_id, workspace_id) is True

    @pytest.mark.parametrize("other_type", ["observe", "experiment"])
    @pytest.mark.parametrize("enabled_newer", [True, False])
    def test_other_workspace_never_decides(
        self, organization, workspace, other_workspace, enabled_newer, other_type
    ):
        _project(organization, other_workspace, other_type, True, newer=enabled_newer)
        _project(organization, workspace, "observe", False, newer=not enabled_newer)
        org_id = str(organization.id)
        batch = {("support", "observe")}
        for _ in range(2):  # the second pass is served from the cache
            assert _redacts(batch, org_id, str(other_workspace.id)) is True
            assert _redacts(batch, org_id, str(workspace.id)) is False
            assert _redacts(batch, org_id) is False

    @pytest.mark.parametrize("by_id", [False, True])
    def test_a_deleted_or_other_organization_project_never_decides(
        self, organization, workspace, by_id
    ):
        from accounts.models import Organization
        from tracer.models.project import Project

        deleted = _project(organization, workspace, "experiment", True, newer=True)
        Project.no_workspace_objects.filter(pk=deleted.pk).update(deleted=True)
        moved = _project(organization, workspace, "experiment", True, newer=True)
        other_org = Organization.objects.create(name="Other Organization")
        Project.no_workspace_objects.filter(pk=moved.pk).update(organization=other_org)
        _project(organization, workspace, "observe", False, newer=False)
        org_id = str(organization.id)
        workspace_id = str(workspace.id) if by_id else None
        for _ in range(2):  # the second pass is served from the cache
            assert _redacts({("support", "observe")}, org_id, workspace_id) is False
            assert _redacts({("support", "experiment")}, org_id, workspace_id) is False

    @pytest.mark.parametrize("other_type", ["observe", "experiment"])
    def test_a_project_without_a_workspace_reads_the_default_workspace(
        self, organization, workspace, other_workspace, other_type
    ):
        from tracer.models.project import Project
        from tracer.utils.pii_settings import (
            get_pii_settings_for_projects,
            project_workspace,
        )

        # ``workspace`` is the default workspace. A legacy project without a
        # workspace is redacted when the name is on there, as before.
        assert workspace.is_default
        legacy = _project(organization, other_workspace, "observe", False, newer=True)
        Project.no_workspace_objects.filter(pk=legacy.pk).update(workspace=None)
        legacy = Project.no_workspace_objects.get(pk=legacy.pk)
        assert legacy.workspace_id is None
        _project(organization, workspace, other_type, True, newer=False)
        org_id = str(organization.id)
        batch = {("support", "observe")}
        for _ in range(2):  # the second pass is served from the cache
            settings = get_pii_settings_for_projects(
                batch, org_id, project_workspace(legacy)
            )
            assert settings["support"] is True

    @pytest.mark.parametrize(
        "where", ["other_workspace", "inactive_default", "other_organization"]
    )
    def test_a_project_without_a_workspace_reads_only_its_default_workspace(
        self, organization, workspace, other_workspace, user, where
    ):
        from accounts.models import Organization
        from accounts.models.workspace import Workspace
        from tracer.models.project import Project
        from tracer.utils.pii_settings import (
            get_pii_settings_for_projects,
            project_workspace,
        )

        legacy = _project(organization, other_workspace, "observe", False, newer=True)
        Project.no_workspace_objects.filter(pk=legacy.pk).update(workspace=None)
        legacy = Project.no_workspace_objects.get(pk=legacy.pk)
        if where == "other_workspace":
            # A non-default workspace of the same organization never decides.
            _project(organization, other_workspace, "experiment", True, newer=False)
        elif where == "inactive_default":
            # A default workspace that is not active never decides.
            _project(organization, workspace, "experiment", True, newer=False)
            Workspace.objects.filter(pk=workspace.pk).update(is_active=False)
        else:
            # Another organization's projects never decide, wherever they are.
            other_org = Organization.objects.create(name="Other Organization")
            other_default = Workspace.objects.create(
                name="Other Default",
                organization=other_org,
                created_by=user,
                is_default=True,
            )
            # One without a workspace (moved out first, so the two live rows of
            # the same name and type never share a workspace) and one in the
            # other organization's default workspace.
            moved = _project(other_org, other_default, "experiment", True, newer=False)
            Project.no_workspace_objects.filter(pk=moved.pk).update(workspace=None)
            _project(other_org, other_default, "experiment", True, newer=False)
        settings = get_pii_settings_for_projects(
            {("support", "observe")}, str(organization.id), project_workspace(legacy)
        )
        assert settings["support"] is False

    def test_a_default_workspace_update_clears_the_no_workspace_entry(
        self, organization, workspace, other_workspace
    ):
        from tracer.models.project import Project
        from tracer.utils.pii_settings import (
            get_pii_settings_for_projects,
            project_workspace,
        )
        from tracer.views.project import ProjectView

        legacy = _project(organization, other_workspace, "observe", False, newer=True)
        Project.no_workspace_objects.filter(pk=legacy.pk).update(workspace=None)
        legacy = Project.no_workspace_objects.get(pk=legacy.pk)
        project = _project(organization, workspace, "experiment", False, newer=False)
        org_id = str(organization.id)
        batch = {("support", "observe")}

        def redacts():
            settings = get_pii_settings_for_projects(
                batch, org_id, project_workspace(legacy)
            )
            return settings["support"]

        assert redacts() is False  # now cached for the projects without one
        project.metadata = {"pii_redaction_enabled": True}
        project.save()
        serializer = mock.Mock(validated_data={})
        serializer.save.return_value = project
        ProjectView().perform_update(serializer)

        # The save in the default workspace clears the no-workspace entry too.
        assert redacts() is True

    def test_disabled_only_name_stays_disabled(
        self, organization, workspace, other_workspace
    ):
        _project(organization, workspace, "observe", False, newer=True)
        _project(organization, workspace, "experiment", False, newer=False)
        _project(organization, other_workspace, "observe", False, newer=False)
        org_id = str(organization.id)
        batch = {("support", "observe"), ("support", "experiment")}
        assert _redacts(batch, org_id) is False
        assert _redacts(batch, org_id, str(other_workspace.id)) is False

    @pytest.mark.parametrize("updated_type", ["observe", "experiment"])
    @pytest.mark.parametrize("by_id", [False, True])
    def test_an_update_clears_the_cached_setting(
        self, organization, workspace, by_id, updated_type
    ):
        from tracer.views.project import ProjectView

        projects = {
            kind: _project(organization, workspace, kind, False, newer=True)
            for kind in ("observe", "experiment")
        }
        org_id = str(organization.id)
        workspace_id = str(workspace.id) if by_id else None
        batch = {("support", "observe")}
        assert _redacts(batch, org_id, workspace_id) is False  # now cached

        project = projects[updated_type]
        project.metadata = {"pii_redaction_enabled": True}
        project.save()
        serializer = mock.Mock(validated_data={})
        serializer.save.return_value = project
        ProjectView().perform_update(serializer)

        assert _redacts(batch, org_id, workspace_id) is True


def _setting(name, org_id, workspace_id):
    from tracer.utils.pii_settings import get_pii_settings_for_projects

    batch = {(name, "observe")}
    return get_pii_settings_for_projects(batch, org_id, workspace_id)[name]


def _named_project(organization, workspace, name, enabled):
    from model_hub.models.ai_model import AIModel
    from tracer.models.project import Project

    return Project.no_workspace_objects.create(
        name=name,
        organization=organization,
        workspace=workspace,
        model_type=AIModel.ModelTypes.GENERATIVE_LLM,
        trace_type="observe",
        metadata={"pii_redaction_enabled": enabled},
    )


@pytest.mark.django_db
class TestProjectWritesClearTheCachedSetting:
    """Creating, renaming or deleting a project changes what its name refers to."""

    def test_a_rename_onto_a_cached_name_applies_the_renamed_project_setting(
        self, auth_client, organization, workspace, django_capture_on_commit_callbacks
    ):
        project = _named_project(organization, workspace, "draft", True)
        org_id = str(organization.id)
        for workspace_id in (None, str(workspace.id)):  # cached before the rename
            assert _setting("support", org_id, workspace_id) is False
            assert _setting("draft", org_id, workspace_id) is True

        with django_capture_on_commit_callbacks(execute=True):
            response = auth_client.post(
                "/tracer/project/update_project_name/",
                {"project_id": str(project.id), "name": "support"},
                format="json",
            )

        assert response.status_code == 200
        for workspace_id in (None, str(workspace.id)):
            assert _setting("support", org_id, workspace_id) is True
            assert _setting("draft", org_id, workspace_id) is False

    def test_a_project_created_on_a_cached_name_applies_its_setting(
        self, auth_client, organization, workspace, django_capture_on_commit_callbacks
    ):
        org_id = str(organization.id)
        for workspace_id in (None, str(workspace.id)):  # cached before the create
            assert _setting("support", org_id, workspace_id) is False

        with django_capture_on_commit_callbacks(execute=True):
            response = auth_client.post(
                "/tracer/project/",
                {
                    "name": "support",
                    "model_type": "GenerativeLLM",
                    "trace_type": "observe",
                    "metadata": {"pii_redaction_enabled": True},
                },
                format="json",
            )

        assert response.status_code == 200
        for workspace_id in (None, str(workspace.id)):
            assert _setting("support", org_id, workspace_id) is True

    @pytest.mark.parametrize("bulk", [True, False])
    def test_a_delete_clears_the_cached_setting(
        self,
        auth_client,
        organization,
        workspace,
        django_capture_on_commit_callbacks,
        bulk,
    ):
        project = _named_project(organization, workspace, "support", True)
        org_id = str(organization.id)
        workspaces = ("default", str(workspace.id))
        keys = [_key("support", workspace=ws, org=org_id) for ws in workspaces]
        for workspace_id in (None, str(workspace.id)):  # cached before the delete
            assert _setting("support", org_id, workspace_id) is True
        assert [cache.get(key) for key in keys] == [True, True]

        with mock.patch(PUBLISH), django_capture_on_commit_callbacks(execute=True):
            if bulk:
                response = auth_client.delete(
                    "/tracer/project/",
                    {"project_ids": [str(project.id)], "project_type": "observe"},
                    format="json",
                )
            else:
                response = auth_client.delete(f"/tracer/project/{project.id}/")

        assert response.status_code == 200
        assert [cache.get(key) for key in keys] == [None, None]
        for workspace_id in (None, str(workspace.id)):
            assert _setting("support", org_id, workspace_id) is False

    def test_updating_pii_settings_persists_metadata_and_clears_cached_setting(
        self, auth_client, organization, workspace, django_capture_on_commit_callbacks
    ):
        project = _named_project(organization, workspace, "support", False)
        project.metadata = {"pii_redaction_enabled": False, "existing_key": "keep"}
        project.save(update_fields=["metadata"])
        org_id = str(organization.id)
        for workspace_id in (None, str(workspace.id)):  # cached before the update
            assert _setting("support", org_id, workspace_id) is False

        custom_rules = [{"name": "acct", "regex": r"ACCT-\d+", "replacement": "[ACCT]"}]
        with (
            mock.patch("tracer.utils.pii_custom_rules.RE2_AVAILABLE", True),
            mock.patch("tracer.utils.pii_custom_rules._re2_compile", re.compile),
            django_capture_on_commit_callbacks(execute=True),
        ):
            response = auth_client.post(
                "/tracer/project/update_project_name/",
                {
                    "project_id": str(project.id),
                    "name": "support",
                    "pii_redaction_enabled": True,
                    "pii_redaction_mode": "hide_io",
                    "pii_custom_rules": custom_rules,
                },
                format="json",
            )

        assert response.status_code == 200
        project.refresh_from_db()
        assert project.metadata == {
            "existing_key": "keep",
            "pii_redaction_enabled": True,
            "pii_redaction_mode": "hide_io",
            "pii_custom_rules": custom_rules,
        }
        for workspace_id in (None, str(workspace.id)):
            assert _setting("support", org_id, workspace_id) is True

        detail = auth_client.get(
            f"/tracer/project/{project.id}/", {"include_has_traces": "false"}
        )
        assert detail.status_code == 200
        assert detail.json()["result"]["metadata"] == project.metadata

    def test_rename_only_update_preserves_existing_pii_metadata(
        self, auth_client, organization, workspace, django_capture_on_commit_callbacks
    ):
        original_metadata = {
            "existing_key": "keep",
            "pii_redaction_enabled": True,
            "pii_redaction_mode": "hide_io",
            "pii_custom_rules": [
                {"name": "acct", "regex": r"ACCT-\d+", "replacement": "[ACCT]"}
            ],
        }
        project = _named_project(organization, workspace, "draft", True)
        project.metadata = dict(original_metadata)
        project.save(update_fields=["metadata"])

        with django_capture_on_commit_callbacks(execute=True):
            response = auth_client.post(
                "/tracer/project/update_project_name/",
                {"project_id": str(project.id), "name": "support"},
                format="json",
            )

        assert response.status_code == 200
        project.refresh_from_db()
        assert project.name == "support"
        assert project.metadata == original_metadata

    @pytest.mark.parametrize(
        "invalid_fields",
        [
            {"pii_redaction_mode": "bogus"},
            {"pii_custom_rules": [{"name": "bad", "regex": "(", "replacement": "[X]"}]},
            {
                "pii_custom_rules": [
                    {"name": f"r{i}", "regex": f"TOK-{i}", "replacement": "[X]"}
                    for i in range(21)
                ]
            },
        ],
    )
    def test_invalid_pii_settings_return_400_without_modifying_metadata(
        self, auth_client, organization, workspace, invalid_fields
    ):
        original_metadata = {"pii_redaction_enabled": False, "existing_key": "keep"}
        project = _named_project(organization, workspace, "support", False)
        project.metadata = dict(original_metadata)
        project.save(update_fields=["metadata"])

        with (
            mock.patch("tracer.utils.pii_custom_rules.RE2_AVAILABLE", True),
            mock.patch("tracer.utils.pii_custom_rules._re2_compile", re.compile),
        ):
            response = auth_client.post(
                "/tracer/project/update_project_name/",
                {"project_id": str(project.id), "name": "support", **invalid_fields},
                format="json",
            )

        assert response.status_code == 400
        project.refresh_from_db()
        assert project.metadata == original_metadata


def _legacy_project(organization, workspace, trace_type, enabled):
    """A live "support" project without a workspace, created in *workspace*."""
    from tracer.models.project import Project

    project = _project(organization, workspace, trace_type, enabled, newer=True)
    Project.no_workspace_objects.filter(pk=project.pk).update(workspace=None)
    return project


@pytest.mark.django_db
class TestWorkspaceFlagsClearTheCachedSetting:
    """The active default workspace decides batches and projects without one."""

    def test_a_new_default_workspace_applies_its_setting_at_once(
        self,
        organization,
        workspace,
        other_workspace,
        django_capture_on_commit_callbacks,
    ):
        from tracer.utils.pii_settings import NULL_WORKSPACE

        _legacy_project(organization, other_workspace, "observe", False)
        _project(organization, other_workspace, "experiment", True, newer=False)
        org_id = str(organization.id)
        batch = {("support", "observe")}
        # Cached while the workspace with redaction on is not the default one.
        assert _redacts(batch, org_id, NULL_WORKSPACE) is False
        assert _redacts(batch, org_id) is False

        with django_capture_on_commit_callbacks(execute=True):
            workspace.is_default = False
            workspace.save()
            other_workspace.is_default = True
            other_workspace.save()

        assert _redacts(batch, org_id, NULL_WORKSPACE) is True
        assert _redacts(batch, org_id) is True

    def test_a_demoted_default_workspace_stops_deciding_on_commit(
        self,
        organization,
        workspace,
        other_workspace,
        django_capture_on_commit_callbacks,
    ):
        from tracer.utils.pii_settings import NULL_WORKSPACE

        _legacy_project(organization, other_workspace, "observe", False)
        _project(organization, workspace, "experiment", True, newer=False)
        org_id = str(organization.id)
        batch = {("support", "observe")}
        assert _redacts(batch, org_id, NULL_WORKSPACE) is True  # now cached
        assert _redacts(batch, org_id) is True
        workspaces = ("null", "default")
        keys = [_key("support", workspace=ws, org=org_id) for ws in workspaces]

        with django_capture_on_commit_callbacks(execute=True):
            workspace.is_default = False
            workspace.save()
            # Nothing is cleared before the write commits.
            assert [cache.get(key) for key in keys] == [True, True]

        assert [cache.get(key) for key in keys] == [None, None]
        assert _redacts(batch, org_id, NULL_WORKSPACE) is False
        assert _redacts(batch, org_id) is False

    @pytest.mark.parametrize("active", [True, False])
    def test_an_active_flag_change_applies_at_once(
        self,
        organization,
        workspace,
        other_workspace,
        django_capture_on_commit_callbacks,
        active,
    ):
        from accounts.models.workspace import Workspace
        from tracer.utils.pii_settings import NULL_WORKSPACE

        _legacy_project(organization, other_workspace, "observe", False)
        _project(organization, workspace, "experiment", True, newer=False)
        if active:
            Workspace.objects.filter(pk=workspace.pk).update(is_active=False)
            workspace.refresh_from_db()
        org_id = str(organization.id)
        batch = {("support", "observe")}
        # Cached under the flag before the change.
        assert _redacts(batch, org_id, NULL_WORKSPACE) is (not active)
        assert _redacts(batch, org_id) is (not active)

        with django_capture_on_commit_callbacks(execute=True):
            workspace.is_active = active
            workspace.save()

        assert _redacts(batch, org_id, NULL_WORKSPACE) is active
        assert _redacts(batch, org_id) is active

    def test_a_change_in_another_organization_clears_only_its_entries(
        self, organization, workspace, user, django_capture_on_commit_callbacks
    ):
        from accounts.models import Organization
        from accounts.models.workspace import Workspace
        from tracer.utils.pii_settings import NULL_WORKSPACE

        other_org = Organization.objects.create(name="Other Organization")
        other_default = Workspace.objects.create(
            name="Other Default",
            organization=other_org,
            created_by=user,
            is_default=True,
        )
        _project(organization, workspace, "observe", True, newer=True)
        _project(other_org, other_default, "observe", True, newer=True)
        org_id, other_org_id = str(organization.id), str(other_org.id)
        batch = {("support", "observe")}
        for org in (org_id, other_org_id):  # now cached for both organizations
            assert _redacts(batch, org, NULL_WORKSPACE) is True
            assert _redacts(batch, org) is True
        workspaces = ("null", "default")
        kept = [_key("support", workspace=ws, org=org_id) for ws in workspaces]
        cleared = [_key("support", workspace=ws, org=other_org_id) for ws in workspaces]

        with django_capture_on_commit_callbacks(execute=True):
            other_default.is_active = False
            other_default.save()

        assert [cache.get(key) for key in cleared] == [None, None]
        assert [cache.get(key) for key in kept] == [True, True]
        assert _redacts(batch, other_org_id, NULL_WORKSPACE) is False
        assert _redacts(batch, org_id, NULL_WORKSPACE) is True


class TestInvalidatePiiCache:
    def test_invalidate_clears_every_entry_for_the_name(self):
        from tracer.utils.pii_settings import invalidate_pii_cache

        cleared = [
            "pii_redaction:org1:proj-a",
            _key("proj-a"),
            _key("proj-a", workspace="ws1"),
            _typed_key("proj-a"),
            _typed_key("proj-a", "experiment"),
            _typed_key("proj-a", workspace="ws1"),
            _typed_key("proj-a", "experiment", workspace="ws1"),
            # The no-workspace entry also reads the default workspace.
            _key("proj-a", workspace="null"),
        ]
        kept = [
            _key("proj-b"),
            _key("proj-a", workspace="ws2"),
            _key("proj-a", org="org2"),
            _typed_key("proj-a", workspace="ws2"),
        ]
        for key in cleared + kept:
            cache.set(key, True, 300)

        invalidate_pii_cache("org1", "proj-a", "ws1")

        assert [cache.get(key) for key in cleared] == [None] * len(cleared)
        assert [cache.get(key) for key in kept] == [True] * len(kept)

    def test_invalidate_without_a_workspace_clears_the_no_workspace_entry(self):
        from tracer.utils.pii_settings import invalidate_pii_cache

        cleared = [
            "pii_redaction:org1:proj-a",
            _key("proj-a"),
            _key("proj-a", workspace="null"),
            _typed_key("proj-a"),
        ]
        kept = [_key("proj-a", workspace="ws1"), _key("proj-b", workspace="null")]
        for key in cleared + kept:
            cache.set(key, True, 300)

        invalidate_pii_cache("org1", "proj-a")

        assert [cache.get(key) for key in cleared] == [None] * len(cleared)
        assert [cache.get(key) for key in kept] == [True] * len(kept)

    def test_invalidate_nonexistent_key(self):
        from tracer.utils.pii_settings import invalidate_pii_cache

        # Should not raise
        invalidate_pii_cache("org1", "nonexistent")
