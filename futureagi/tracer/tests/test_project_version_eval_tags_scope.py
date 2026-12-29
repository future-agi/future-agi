"""Project version eval_tags and span eval runners stay scoped to the span's project.

Covers both the write boundary (``ProjectVersionSerializer`` via POST/PUT/PATCH,
including preserving edits and project moves when a stored tag points to a
later-deleted own-project config) and the execution boundary
(``eval_observation_span_runner`` try/except branches,
``evaluate_observation_span``, ``evaluate_observation_span_observe``,
``_execute_evaluation`` and ``_execute_composite_on_span``).
"""

import json
import uuid
from types import SimpleNamespace

import pytest
from django.conf import settings
from rest_framework import status

from accounts.models.organization import Organization
from accounts.models.workspace import Workspace
from model_hub.models.choices import StatusType
from model_hub.models.evals_metric import EvalTemplate
from tfc.middleware.workspace_context import clear_workspace_context
from tracer.models.custom_eval_config import CustomEvalConfig
from tracer.models.observation_span import EvalLogger
from tracer.models.project import Project
from tracer.models.project_version import ProjectVersion
from tracer.utils import eval as eval_module

pytestmark = [pytest.mark.unit, pytest.mark.django_db]

VERSION_LIST_URL = "/tracer/project-version/"


def _tag(config_id, value="llm"):
    return {
        "type": "OBSERVATION_SPAN_TYPE",
        "value": value,
        "custom_eval_config_id": str(config_id),
    }


def _make_other_org_config(project):
    other_org = Organization.objects.create(name=f"Other Org {uuid.uuid4().hex[:8]}")
    other_workspace = Workspace.no_workspace_objects.create(
        name=f"Other Workspace {uuid.uuid4().hex[:8]}",
        organization=other_org,
        is_default=True,
        is_active=True,
    )
    other_project = Project.no_workspace_objects.create(
        name=f"Other Project {uuid.uuid4().hex[:8]}",
        organization=other_org,
        workspace=other_workspace,
        model_type=project.model_type,
        trace_type="experiment",
    )
    other_template = EvalTemplate.no_workspace_objects.create(
        name=f"Other Template {uuid.uuid4().hex[:8]}",
        description="Other org template",
        organization=other_org,
        workspace=other_workspace,
        config={"type": "pass_fail", "criteria": "Other org criteria"},
    )
    return CustomEvalConfig.no_workspace_objects.create(
        name=f"other-org-config-{uuid.uuid4().hex[:8]}",
        project=other_project,
        eval_template=other_template,
        mapping={"input": "input", "output": "output"},
    )


def _make_sibling_project(organization, workspace, project):
    return Project.objects.create(
        name=f"Sibling Project {uuid.uuid4().hex[:8]}",
        organization=organization,
        workspace=workspace,
        model_type=project.model_type,
        trace_type="experiment",
    )


class TestProjectVersionEvalTagsWriteScope:
    def test_post_refuses_other_organizations_eval_config(self, auth_client, project):
        other_config = _make_other_org_config(project)
        name = f"Cross Org Run {uuid.uuid4().hex[:8]}"

        response = auth_client.post(
            VERSION_LIST_URL,
            {
                "project": str(project.id),
                "name": name,
                "eval_tags": [_tag(other_config.id)],
            },
            format="json",
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert not ProjectVersion._base_manager.filter(name=name).exists()

    def test_patch_and_put_refuse_other_organizations_eval_config(
        self, auth_client, project, project_version
    ):
        other_config = _make_other_org_config(project)
        detail_url = f"{VERSION_LIST_URL}{project_version.id}/"

        patch_resp = auth_client.patch(
            detail_url,
            {"eval_tags": [_tag(other_config.id)]},
            format="json",
        )
        assert patch_resp.status_code == status.HTTP_400_BAD_REQUEST

        put_resp = auth_client.put(
            detail_url,
            {
                "project": str(project.id),
                "name": "Updated Run",
                "eval_tags": [_tag(other_config.id)],
            },
            format="json",
        )
        assert put_resp.status_code == status.HTTP_400_BAD_REQUEST

        project_version.refresh_from_db()
        assert project_version.eval_tags == []

    def test_write_refuses_other_project_config_in_same_organization(
        self, auth_client, organization, workspace, project, eval_template
    ):
        sibling_project = _make_sibling_project(organization, workspace, project)
        sibling_config = CustomEvalConfig.objects.create(
            name=f"sibling-config-{uuid.uuid4().hex[:8]}",
            project=sibling_project,
            eval_template=eval_template,
            mapping={"input": "input", "output": "output"},
        )
        name = f"Same Org Other Project {uuid.uuid4().hex[:8]}"

        response = auth_client.post(
            VERSION_LIST_URL,
            {
                "project": str(project.id),
                "name": name,
                "eval_tags": [_tag(sibling_config.id)],
            },
            format="json",
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert not ProjectVersion._base_manager.filter(name=name).exists()

    def test_write_refuses_newly_sent_deleted_own_project_config(
        self, auth_client, project, project_version, custom_eval_config
    ):
        custom_eval_config.deleted = True
        custom_eval_config.save(update_fields=["deleted"])

        post_resp = auth_client.post(
            VERSION_LIST_URL,
            {
                "project": str(project.id),
                "name": f"Deleted Tag Create {uuid.uuid4().hex[:8]}",
                "eval_tags": [_tag(custom_eval_config.id)],
            },
            format="json",
        )
        assert post_resp.status_code == status.HTTP_400_BAD_REQUEST

        patch_resp = auth_client.patch(
            f"{VERSION_LIST_URL}{project_version.id}/",
            {"eval_tags": [_tag(custom_eval_config.id)]},
            format="json",
        )
        assert patch_resp.status_code == status.HTTP_400_BAD_REQUEST

    def test_write_refuses_json_string_and_invalid_uuid_eval_tags(
        self, auth_client, project
    ):
        other_config = _make_other_org_config(project)

        string_resp = auth_client.post(
            VERSION_LIST_URL,
            {
                "project": str(project.id),
                "name": f"String Tags {uuid.uuid4().hex[:8]}",
                "eval_tags": json.dumps([_tag(other_config.id)]),
            },
            format="json",
        )
        assert string_resp.status_code == status.HTTP_400_BAD_REQUEST

        bad_uuid_resp = auth_client.post(
            VERSION_LIST_URL,
            {
                "project": str(project.id),
                "name": f"Bad UUID Tags {uuid.uuid4().hex[:8]}",
                "eval_tags": [_tag("not-a-uuid")],
            },
            format="json",
        )
        assert bad_uuid_resp.status_code == status.HTTP_400_BAD_REQUEST

    def test_write_accepts_own_projects_active_eval_config(
        self, auth_client, project, custom_eval_config
    ):
        name = f"Own Config Run {uuid.uuid4().hex[:8]}"
        tag = _tag(custom_eval_config.id)

        response = auth_client.post(
            VERSION_LIST_URL,
            {
                "project": str(project.id),
                "name": name,
                "eval_tags": [tag],
            },
            format="json",
        )

        assert response.status_code == status.HTTP_200_OK, response.data
        created = ProjectVersion._base_manager.get(name=name)
        assert created.eval_tags == [tag]

    def test_edit_and_project_move_prune_stored_deleted_own_project_config(
        self,
        auth_client,
        organization,
        workspace,
        project,
        project_version,
        custom_eval_config,
    ):
        stale_tag = _tag(custom_eval_config.id)
        project_version.eval_tags = [stale_tag]
        project_version.save(update_fields=["eval_tags"])
        custom_eval_config.deleted = True
        custom_eval_config.save(update_fields=["deleted"])
        detail_url = f"{VERSION_LIST_URL}{project_version.id}/"

        # PATCH editing another field succeeds and prunes the deleted tag.
        patch_resp = auth_client.patch(
            detail_url,
            {"name": "Renamed After Config Delete"},
            format="json",
        )
        assert patch_resp.status_code == status.HTTP_200_OK, patch_resp.data
        project_version.refresh_from_db()
        assert project_version.name == "Renamed After Config Delete"
        assert project_version.eval_tags == []

        # PUT echoing back the stored deleted tag also succeeds and prunes it.
        project_version.eval_tags = [stale_tag]
        project_version.save(update_fields=["eval_tags"])
        put_resp = auth_client.put(
            detail_url,
            {
                "project": str(project.id),
                "name": "Put After Config Delete",
                "eval_tags": [stale_tag],
            },
            format="json",
        )
        assert put_resp.status_code == status.HTTP_200_OK, put_resp.data
        project_version.refresh_from_db()
        assert project_version.name == "Put After Config Delete"
        assert project_version.eval_tags == []

        # Moving the version to another project prunes the source project's deleted tag.
        sibling_project = _make_sibling_project(organization, workspace, project)
        project_version.eval_tags = [stale_tag]
        project_version.save(update_fields=["eval_tags"])
        move_resp = auth_client.patch(
            detail_url,
            {"project": str(sibling_project.id)},
            format="json",
        )
        assert move_resp.status_code == status.HTTP_200_OK, move_resp.data
        project_version.refresh_from_db()
        assert project_version.project_id == sibling_project.id
        assert project_version.eval_tags == []

    def test_project_move_refuses_stored_active_config_from_source_project(
        self,
        auth_client,
        organization,
        workspace,
        project,
        project_version,
        custom_eval_config,
    ):
        sibling_project = _make_sibling_project(organization, workspace, project)
        project_version.eval_tags = [_tag(custom_eval_config.id)]
        project_version.save(update_fields=["eval_tags"])

        response = auth_client.patch(
            f"{VERSION_LIST_URL}{project_version.id}/",
            {"project": str(sibling_project.id)},
            format="json",
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        project_version.refresh_from_db()
        assert project_version.project_id == project.id

    def test_patch_name_succeeds_when_stored_eval_tag_has_non_uuid_id(
        self, auth_client, project_version
    ):
        legacy_tag = _tag("not-a-uuid")
        project_version.eval_tags = [legacy_tag]
        project_version.save(update_fields=["eval_tags"])

        response = auth_client.patch(
            f"{VERSION_LIST_URL}{project_version.id}/",
            {"name": "Renamed With Legacy Tag"},
            format="json",
        )

        assert response.status_code == status.HTTP_200_OK, response.data
        project_version.refresh_from_db()
        assert project_version.name == "Renamed With Legacy Tag"
        assert project_version.eval_tags == [legacy_tag]

    def test_patch_name_prunes_stored_json_string_deleted_own_project_config(
        self, auth_client, project_version, custom_eval_config
    ):
        stale_tag = _tag(custom_eval_config.id)
        project_version.eval_tags = json.dumps([stale_tag])
        project_version.save(update_fields=["eval_tags"])
        custom_eval_config.deleted = True
        custom_eval_config.save(update_fields=["deleted"])

        response = auth_client.patch(
            f"{VERSION_LIST_URL}{project_version.id}/",
            {"name": "Renamed With Legacy String Tag"},
            format="json",
        )

        assert response.status_code == status.HTTP_200_OK, response.data
        project_version.refresh_from_db()
        assert project_version.name == "Renamed With Legacy String Tag"
        assert project_version.eval_tags == []

    def test_patch_name_refuses_stored_active_config_from_other_project(
        self,
        auth_client,
        organization,
        workspace,
        project,
        project_version,
        eval_template,
    ):
        sibling_project = _make_sibling_project(organization, workspace, project)
        sibling_config = CustomEvalConfig.objects.create(
            name=f"sibling-config-{uuid.uuid4().hex[:8]}",
            project=sibling_project,
            eval_template=eval_template,
            mapping={"input": "input", "output": "output"},
        )
        original_name = project_version.name
        project_version.eval_tags = [_tag(sibling_config.id)]
        project_version.save(update_fields=["eval_tags"])

        response = auth_client.patch(
            f"{VERSION_LIST_URL}{project_version.id}/",
            {"name": "Renamed With Foreign Tag"},
            format="json",
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        project_version.refresh_from_db()
        assert project_version.name == original_name


class TestEvalRunnerProjectConfigScope:
    @pytest.fixture(autouse=True)
    def _postgres_source(self, monkeypatch):
        monkeypatch.setattr(
            settings, "EVAL_SPAN_READ_SOURCE", "postgres", raising=False
        )

    def test_live_span_runner_skips_other_organizations_config_and_runs_own_config(
        self, monkeypatch, project, observation_span, custom_eval_config
    ):
        clear_workspace_context()
        other_config = _make_other_org_config(project)
        observation_span.eval_status = StatusType.RUNNING.value
        observation_span.save(update_fields=["eval_status"])

        evaluated = []

        def _record(span_id, config_id, project_id=None, **_kwargs):
            evaluated.append((span_id, str(config_id), str(project_id)))
            return True

        monkeypatch.setattr(eval_module, "evaluate_observation_span", _record)

        eval_module.eval_observation_span_runner._original_func(
            observation_span.id,
            [_tag(other_config.id), _tag(custom_eval_config.id)],
        )

        assert evaluated == [
            (observation_span.id, str(custom_eval_config.id), str(project.id))
        ]
        assert not EvalLogger.all_objects.filter(
            custom_eval_config=other_config
        ).exists()
        observation_span.refresh_from_db()
        assert observation_span.eval_status == StatusType.COMPLETED.value

    def test_live_span_runner_runs_each_config_once(
        self, monkeypatch, project, observation_span, custom_eval_config
    ):
        """A version keeps every copy of a tag that its client sent."""
        clear_workspace_context()
        other = CustomEvalConfig.objects.create(
            name="Second eval of the version",
            project=project,
            eval_template=custom_eval_config.eval_template,
            config={},
            mapping={},
            filters={},
        )
        evaluated = []

        def _record(_span_id, config_id, **_kwargs):
            evaluated.append(uuid.UUID(str(config_id)))
            if len(evaluated) == 1:
                raise RuntimeError("the first evaluation fails")
            return True

        monkeypatch.setattr(eval_module, "evaluate_observation_span", _record)

        eval_module.eval_observation_span_runner._original_func(
            observation_span.id,
            [
                # A tag for another span type does not use up the config's run.
                {**_tag(custom_eval_config.id), "value": "tool"},
                _tag(custom_eval_config.id),
                _tag(other.id),
                _tag(custom_eval_config.id),
                _tag(str(custom_eval_config.id).upper()),
                _tag(other.id),
            ],
        )

        assert evaluated == [custom_eval_config.id, other.id]
        errors = EvalLogger.objects.filter(observation_span=observation_span)
        assert [e.custom_eval_config_id for e in errors] == [custom_eval_config.id]

    def test_live_span_runner_treats_foreign_and_missing_config_ids_identically(
        self, monkeypatch, project, observation_span
    ):
        clear_workspace_context()
        other_config = _make_other_org_config(project)
        evaluated = []
        monkeypatch.setattr(
            eval_module,
            "evaluate_observation_span",
            lambda *args, **kwargs: evaluated.append((args, kwargs)),
        )

        for config_id in (other_config.id, uuid.uuid4()):
            observation_span.eval_status = StatusType.RUNNING.value
            observation_span.save(update_fields=["eval_status"])

            eval_module.eval_observation_span_runner._original_func(
                observation_span.id, [_tag(config_id)]
            )

            observation_span.refresh_from_db()
            assert observation_span.eval_status == StatusType.COMPLETED.value

        assert evaluated == []
        assert not EvalLogger.all_objects.filter(
            observation_span=observation_span
        ).exists()

    def test_runner_except_branch_never_loads_out_of_project_config(
        self, monkeypatch, project, observation_span
    ):
        clear_workspace_context()
        other_config = _make_other_org_config(project)
        observation_span.eval_status = StatusType.RUNNING.value
        observation_span.save(update_fields=["eval_status"])

        # Bypass the pre-loop filter to exercise the except branch directly.
        monkeypatch.setattr(
            eval_module,
            "_project_eval_config_ids",
            lambda _tags, _project_id: {other_config.id},
        )

        def _boom(*_args, **_kwargs):
            raise RuntimeError("boom")

        monkeypatch.setattr(eval_module, "evaluate_observation_span", _boom)

        eval_module.eval_observation_span_runner._original_func(
            observation_span.id, [_tag(other_config.id)]
        )

        assert not EvalLogger.all_objects.filter(
            observation_span=observation_span, custom_eval_config=other_config
        ).exists()
        observation_span.refresh_from_db()
        assert observation_span.eval_status == StatusType.COMPLETED.value

    @pytest.mark.parametrize(
        "entry_point",
        [
            pytest.param(eval_module.evaluate_observation_span, id="experiment"),
            pytest.param(eval_module.evaluate_observation_span_observe, id="observe"),
        ],
    )
    def test_evaluate_observation_span_refuses_cross_project_config(
        self, monkeypatch, project, observation_span, entry_point
    ):
        clear_workspace_context()
        other_config = _make_other_org_config(project)
        called = []
        monkeypatch.setattr(
            eval_module, "_process_mapping", lambda *args, **kwargs: called.append(args)
        )

        with pytest.raises(ValueError, match="does not exist"):
            entry_point._original_func(
                observation_span.id,
                other_config.id,
                project_id=project.id,
            )

        assert called == []
        assert not EvalLogger.all_objects.filter(
            observation_span=observation_span, custom_eval_config=other_config
        ).exists()

    def test_execute_evaluation_and_composite_refuse_cross_project_config(
        self, project, observation_span
    ):
        clear_workspace_context()
        other_config = _make_other_org_config(project)

        with pytest.raises(ValueError, match="Custom eval config not found"):
            eval_module._execute_evaluation(
                observation_span_id=observation_span.id,
                custom_eval_config_id=other_config.id,
                eval_task_id=None,
                type=eval_module.EXPERIMENT,
                run_params={"input": "hello", "output": "world"},
                observation_span=observation_span,
                project_id=project.id,
            )

        with pytest.raises(ValueError, match="Span composite eval load failed"):
            eval_module._execute_composite_on_span(
                observation_span_id=observation_span.id,
                custom_eval_config_id=other_config.id,
                eval_task_id=None,
                run_params={"input": "hello", "output": "world"},
                observation_span=observation_span,
                project_id=project.id,
            )

        assert not EvalLogger.all_objects.filter(
            observation_span=observation_span, custom_eval_config=other_config
        ).exists()

    def test_execute_evaluation_fails_closed_when_project_unknown(
        self, monkeypatch, project, observation_span, custom_eval_config
    ):
        clear_workspace_context()
        eval_calls = []
        monkeypatch.setattr(
            "evaluations.engine.run_eval",
            lambda *args, **kwargs: eval_calls.append((args, kwargs)),
        )
        projectless_span = SimpleNamespace(
            id=observation_span.id,
            project=project,
            project_id=None,
        )

        with pytest.raises(ValueError, match="Custom eval config not found"):
            eval_module._execute_evaluation(
                observation_span_id=observation_span.id,
                custom_eval_config_id=custom_eval_config.id,
                eval_task_id=None,
                type=eval_module.EXPERIMENT,
                run_params={"input": "hello", "output": "world"},
                observation_span=projectless_span,
                project_id=None,
            )

        assert eval_calls == []
        assert not EvalLogger.all_objects.filter(
            custom_eval_config=custom_eval_config
        ).exists()

    def test_execute_composite_on_span_fails_closed_when_project_unknown(
        self, monkeypatch, project, observation_span, custom_eval_config
    ):
        clear_workspace_context()
        composite_calls = []
        monkeypatch.setattr(
            "model_hub.utils.composite_execution.execute_composite_children_sync",
            lambda *args, **kwargs: composite_calls.append((args, kwargs)),
        )
        projectless_span = SimpleNamespace(
            id=observation_span.id,
            project=project,
            project_id=None,
        )

        with pytest.raises(ValueError, match="Span composite eval load failed"):
            eval_module._execute_composite_on_span(
                observation_span_id=observation_span.id,
                custom_eval_config_id=custom_eval_config.id,
                eval_task_id=None,
                run_params={"input": "hello", "output": "world"},
                observation_span=projectless_span,
                project_id=None,
            )

        assert composite_calls == []
        assert not EvalLogger.all_objects.filter(
            custom_eval_config=custom_eval_config
        ).exists()
