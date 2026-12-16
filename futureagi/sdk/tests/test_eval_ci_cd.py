"""
SDK CI/CD Evaluations API Tests

Tests for SDK CI/CD evaluation endpoints that allow running evaluations via pipelines.
Note: These endpoints use APIKeyAuthentication which accepts both JWT and API key auth.
"""

from unittest.mock import patch

import pytest
from rest_framework import status
from rest_framework.test import APIClient, APIRequestFactory, force_authenticate


@pytest.fixture
def api_key(organization, user, db):
    """Create an API key for testing SDK endpoints."""
    from accounts.models import OrgApiKey

    api_key, _ = OrgApiKey.objects.get_or_create(
        organization=organization,
        user=user,
        defaults={
            "api_key": "test_api_key_12345",
            "secret_key": "test_secret_key_67890",
            "name": "Test API Key",
            "enabled": True,
            "type": "user",
        },
    )
    return api_key


@pytest.fixture
def sdk_client(api_client, api_key):
    """API client with SDK API key headers."""
    api_client.credentials(
        HTTP_X_API_KEY=api_key.api_key,
        HTTP_X_SECRET_KEY=api_key.secret_key,
    )
    return api_client


@pytest.fixture
def observe_project(organization, db):
    """Create an observe project for testing."""
    from tracer.models.project import Project

    project, _ = Project.objects.get_or_create(
        name="test-cicd-project",
        organization=organization,
        trace_type="observe",
        defaults={
            "model_type": "GenerativeLLM",
        },
    )
    return project


@pytest.fixture
def eval_template(db):
    """Create an eval template for testing."""
    from model_hub.models.evals_metric import EvalTemplate

    template, _ = EvalTemplate.objects.get_or_create(
        name="Test CICD Eval Template",
        defaults={
            "description": "A test evaluation template for CI/CD",
            "eval_id": 999001,  # Must be an integer
            "eval_tags": ["test", "cicd"],
            "config": {
                "eval_type_id": "TestEval",
                "required_keys": ["input", "output"],
                "optional_keys": [],
            },
            "owner": "system",
            "organization": None,  # System template
        },
    )
    EvalTemplate.all_objects.filter(pk=template.pk).update(
        organization=None,
        workspace=None,
    )
    template.refresh_from_db()
    return template


@pytest.mark.integration
@pytest.mark.api
class TestCICDEvaluationsPostAPI:
    """Tests for POST /sdk/api/v1/evaluate-pipeline/ endpoint."""

    def test_create_evaluation_run_unauthenticated(self, api_client):
        """Unauthenticated request fails.

        NOTE: Due to missing permission_classes on view, validation runs first.
        Returns 400 for validation errors before authentication fails.
        This is a known bug - should return 401/403.
        """
        response = api_client.post(
            "/sdk/api/v1/evaluate-pipeline/",
            {
                "project_name": "test-project",
                "version": "v1.0.0",
                "eval_data": [],
            },
            format="json",
        )
        # 400 is current behavior (validation error before auth check)
        # Should return 401/403 if proper permission_classes were added
        assert response.status_code in [
            status.HTTP_400_BAD_REQUEST,
            status.HTTP_401_UNAUTHORIZED,
            status.HTTP_403_FORBIDDEN,
            status.HTTP_500_INTERNAL_SERVER_ERROR,
        ]

    def test_create_evaluation_run_missing_project_name(self, auth_client):
        """Request without project_name fails."""
        response = auth_client.post(
            "/sdk/api/v1/evaluate-pipeline/",
            {
                "version": "v1.0.0",
                "eval_data": [{"eval_template": "Test", "inputs": {"input": ["test"]}}],
            },
            format="json",
        )
        assert response.status_code == status.HTTP_400_BAD_REQUEST
        payload = response.json()
        assert payload["result"] == "Validation failed"
        assert payload["message"] == "Validation failed"
        assert "project_name" in payload["errors"]

    def test_create_evaluation_run_missing_version(self, auth_client, observe_project):
        """Request without version fails."""
        response = auth_client.post(
            "/sdk/api/v1/evaluate-pipeline/",
            {
                "project_name": observe_project.name,
                "eval_data": [{"eval_template": "Test", "inputs": {"input": ["test"]}}],
            },
            format="json",
        )
        assert response.status_code == status.HTTP_400_BAD_REQUEST

    def test_create_evaluation_run_empty_eval_data(self, auth_client, observe_project):
        """Request with empty eval_data fails."""
        response = auth_client.post(
            "/sdk/api/v1/evaluate-pipeline/",
            {
                "project_name": observe_project.name,
                "version": "v1.0.0",
                "eval_data": [],
            },
            format="json",
        )
        assert response.status_code == status.HTTP_400_BAD_REQUEST

    def test_create_evaluation_run_missing_eval_data(
        self, auth_client, observe_project
    ):
        """Request without eval_data fails."""
        response = auth_client.post(
            "/sdk/api/v1/evaluate-pipeline/",
            {
                "project_name": observe_project.name,
                "version": "v1.0.0",
            },
            format="json",
        )
        assert response.status_code == status.HTTP_400_BAD_REQUEST

    def test_create_evaluation_run_invalid_project(self, auth_client):
        """Request with non-existent project fails."""
        response = auth_client.post(
            "/sdk/api/v1/evaluate-pipeline/",
            {
                "project_name": "nonexistent-project",
                "version": "v1.0.0",
                "eval_data": [{"eval_template": "Test", "inputs": {"input": ["test"]}}],
            },
            format="json",
        )
        assert response.status_code == status.HTTP_400_BAD_REQUEST

    def test_create_evaluation_run_invalid_eval_template(
        self, auth_client, observe_project
    ):
        """Request with non-existent eval_template fails."""
        response = auth_client.post(
            "/sdk/api/v1/evaluate-pipeline/",
            {
                "project_name": observe_project.name,
                "version": "v1.0.0",
                "eval_data": [
                    {
                        "eval_template": "NonExistentTemplate",
                        "inputs": {"input": ["test"]},
                    }
                ],
            },
            format="json",
        )
        assert response.status_code == status.HTTP_400_BAD_REQUEST

    def test_create_evaluation_run_missing_required_keys(
        self, auth_client, observe_project, eval_template
    ):
        """Request with missing required keys in inputs fails."""
        response = auth_client.post(
            "/sdk/api/v1/evaluate-pipeline/",
            {
                "project_name": observe_project.name,
                "version": "v1.0.0",
                "eval_data": [
                    {
                        "eval_template": eval_template.name,
                        "inputs": {"input": ["test"]},  # Missing 'output' key
                    }
                ],
            },
            format="json",
        )
        assert response.status_code == status.HTTP_400_BAD_REQUEST

    def test_create_evaluation_run_extra_keys(
        self, auth_client, observe_project, eval_template
    ):
        """Request with unexpected keys in inputs fails."""
        response = auth_client.post(
            "/sdk/api/v1/evaluate-pipeline/",
            {
                "project_name": observe_project.name,
                "version": "v1.0.0",
                "eval_data": [
                    {
                        "eval_template": eval_template.name,
                        "inputs": {
                            "input": ["test"],
                            "output": ["result"],
                            "extra_key": ["not allowed"],
                        },
                    }
                ],
            },
            format="json",
        )
        assert response.status_code == status.HTTP_400_BAD_REQUEST

    def test_create_evaluation_run_mismatched_list_lengths(
        self, auth_client, observe_project, eval_template
    ):
        """Request with mismatched list lengths fails."""
        response = auth_client.post(
            "/sdk/api/v1/evaluate-pipeline/",
            {
                "project_name": observe_project.name,
                "version": "v1.0.0",
                "eval_data": [
                    {
                        "eval_template": eval_template.name,
                        "inputs": {
                            "input": ["test1", "test2"],
                            "output": ["result"],  # Different length
                        },
                    }
                ],
            },
            format="json",
        )
        assert response.status_code == status.HTTP_400_BAD_REQUEST

    def test_create_evaluation_run_non_list_inputs(
        self, auth_client, observe_project, eval_template
    ):
        """Request with non-list input values fails."""
        response = auth_client.post(
            "/sdk/api/v1/evaluate-pipeline/",
            {
                "project_name": observe_project.name,
                "version": "v1.0.0",
                "eval_data": [
                    {
                        "eval_template": eval_template.name,
                        "inputs": {
                            "input": "not a list",  # Should be a list
                            "output": "also not a list",
                        },
                    }
                ],
            },
            format="json",
        )
        assert response.status_code == status.HTTP_400_BAD_REQUEST


@pytest.mark.integration
@pytest.mark.api
class TestCICDEvaluationsStartAfterCommit:
    """The workflow must start only once the pipeline's rows are committed."""

    def _post(self, auth_client, observe_project, eval_template):
        return auth_client.post(
            "/sdk/api/v1/evaluate-pipeline/",
            {
                "project_name": observe_project.name,
                "version": "v1.0.0",
                "eval_data": [
                    {
                        "eval_template": eval_template.name,
                        "inputs": {"input": ["a", "b"], "output": ["c", "d"]},
                    }
                ],
            },
            format="json",
        )

    def test_start_runs_only_after_commit(
        self,
        auth_client,
        observe_project,
        eval_template,
        django_capture_on_commit_callbacks,
    ):
        from unittest.mock import patch

        from model_hub.models.evaluation import Evaluation
        from sdk.utils.async_evaluations import EVAL_BATCH_MAX_CONCURRENT

        with (
            patch(
                "tfc.temporal.evaluations.start_evaluation_batch_workflow"
            ) as mock_start,
            django_capture_on_commit_callbacks(execute=True) as callbacks,
        ):
            response = self._post(auth_client, observe_project, eval_template)
            assert response.status_code == status.HTTP_200_OK, response.content
            # Rows exist, but nothing has been started before the commit.
            assert Evaluation.objects.filter(eval_template=eval_template).count() == 2
            mock_start.assert_not_called()

        assert len(callbacks) == 1
        mock_start.assert_called_once()
        assert (
            mock_start.call_args.kwargs["max_concurrent"] == EVAL_BATCH_MAX_CONCURRENT
        )
        started = set(mock_start.call_args.kwargs["evaluation_ids"])
        assert started == {
            str(pk)
            for pk in Evaluation.objects.filter(
                eval_template=eval_template
            ).values_list("id", flat=True)
        }

    def test_start_failure_marks_rows_failed_and_request_succeeds(
        self,
        auth_client,
        observe_project,
        eval_template,
        django_capture_on_commit_callbacks,
    ):
        from unittest.mock import patch

        from model_hub.models.evaluation import Evaluation, StatusChoices
        from sdk.utils.async_evaluations import START_FAILURE_MESSAGE

        with (
            patch(
                "tfc.temporal.evaluations.start_evaluation_batch_workflow",
                side_effect=RuntimeError("temporal down"),
            ),
            django_capture_on_commit_callbacks(execute=True),
        ):
            response = self._post(auth_client, observe_project, eval_template)

        assert response.status_code == status.HTTP_200_OK, response.content
        rows = list(Evaluation.objects.filter(eval_template=eval_template))
        assert len(rows) == 2
        assert all(r.status == StatusChoices.FAILED for r in rows)
        assert all(r.error_message == START_FAILURE_MESSAGE for r in rows)


@pytest.mark.integration
@pytest.mark.api
class TestCICDEvaluationsGetAPI:
    """Tests for GET /sdk/api/v1/evaluate-pipeline/ endpoint."""

    def test_get_evaluation_runs_unauthenticated(self, api_client):
        """Unauthenticated request fails.

        NOTE: Currently returns 500 due to missing permission_classes on view.
        Should return 401/403. This is a known bug.
        """
        response = api_client.get(
            "/sdk/api/v1/evaluate-pipeline/?project_name=test&versions=v1.0.0"
        )
        # 500 is current buggy behavior - should be 401/403
        assert response.status_code in [
            status.HTTP_401_UNAUTHORIZED,
            status.HTTP_403_FORBIDDEN,
            status.HTTP_500_INTERNAL_SERVER_ERROR,
        ]

    def test_get_evaluation_runs_missing_project_name(self, auth_client):
        """Request without project_name fails."""
        response = auth_client.get("/sdk/api/v1/evaluate-pipeline/?versions=v1.0.0")
        assert response.status_code == status.HTTP_400_BAD_REQUEST

    def test_get_evaluation_runs_missing_versions(self, auth_client, observe_project):
        """Request without versions fails."""
        response = auth_client.get(
            f"/sdk/api/v1/evaluate-pipeline/?project_name={observe_project.name}"
        )
        assert response.status_code == status.HTTP_400_BAD_REQUEST

    def test_get_evaluation_runs_empty_versions(self, auth_client, observe_project):
        """Request with empty versions fails."""
        response = auth_client.get(
            f"/sdk/api/v1/evaluate-pipeline/?project_name={observe_project.name}&versions="
        )
        assert response.status_code == status.HTTP_400_BAD_REQUEST

    def test_get_evaluation_runs_nonexistent_version(
        self, auth_client, observe_project
    ):
        """Request with non-existent version fails."""
        response = auth_client.get(
            f"/sdk/api/v1/evaluate-pipeline/?project_name={observe_project.name}&versions=nonexistent-version"
        )
        assert response.status_code == status.HTTP_400_BAD_REQUEST

    def test_get_evaluation_runs_with_api_key(self, sdk_client, observe_project):
        """API key authenticated request can attempt to get evaluation runs."""
        response = sdk_client.get(
            f"/sdk/api/v1/evaluate-pipeline/?project_name={observe_project.name}&versions=v1.0.0"
        )
        # Returns 400 because version doesn't exist, but auth succeeded
        assert response.status_code == status.HTTP_400_BAD_REQUEST

    def test_deleted_project_runs_do_not_answer_for_a_reused_name(
        self, auth_client, user, workspace, eval_template
    ):
        """A recreated project's v1 is returned alone, with its own score."""
        from unittest.mock import patch

        from tracer.models.project import Project
        from tracer.services.project_deletion import soft_delete_projects

        url = "/sdk/api/v1/evaluate-pipeline/?project_name=checkout&versions=v1"
        old_project = _observe_project(user, workspace, "checkout")
        _completed_ci_run(old_project, user, workspace, eval_template, 1.0)

        with patch("tracer.services.project_deletion.publish_project_invalidation"):
            soft_delete_projects(Project.objects.filter(pk=old_project.pk), "observe")

        response = auth_client.get(url)
        assert response.status_code == status.HTTP_400_BAD_REQUEST

        new_project = _observe_project(user, workspace, "checkout")
        new_run = _completed_ci_run(new_project, user, workspace, eval_template, 0.0)

        response = auth_client.get(url)
        assert response.status_code == status.HTTP_200_OK
        runs = response.json()["result"]["evaluation_runs"]
        assert [run["id"] for run in runs] == [str(new_run.id)]
        assert runs[0]["results_summary"] == {eval_template.name: 0.0}


def _observe_project(user, workspace, name):
    from tracer.models.project import Project

    return Project.objects.create(
        name=name,
        organization=user.organization,
        workspace=workspace,
        trace_type="observe",
        model_type="GenerativeLLM",
    )


def _completed_ci_run(project, user, workspace, eval_template, score, version="v1"):
    """Store a finished CI run whose single score eval returned *score*."""
    from model_hub.models.evaluation import Evaluation, StatusChoices
    from tracer.models.eval_ci_cd import EvaluationResult, EvaluationRun

    run = EvaluationRun.objects.create(
        project=project,
        version=version,
        organization=user.organization,
        workspace=workspace,
    )
    evaluation = Evaluation.objects.create(
        user=user,
        organization=user.organization,
        workspace=workspace,
        eval_template=eval_template,
        status=StatusChoices.COMPLETED,
        output_float=score,
    )
    EvaluationResult.objects.create(
        evaluation_run=run,
        evaluation=evaluation,
        organization=user.organization,
        workspace=workspace,
    )
    return run


@pytest.mark.integration
def test_run_summaries_are_keyed_by_run_not_version(user, workspace, eval_template):
    """Two runs sharing a version each keep their own score."""
    from sdk.utils.cicd_evaluations import get_evaluation_runs_summaries

    passing = _completed_ci_run(
        _observe_project(user, workspace, "ci-a"), user, workspace, eval_template, 1.0
    )
    failing = _completed_ci_run(
        _observe_project(user, workspace, "ci-b"), user, workspace, eval_template, 0.0
    )

    summaries = get_evaluation_runs_summaries([passing, failing])

    assert summaries == {
        passing.id: {eval_template.name: 100.0},
        failing.id: {eval_template.name: 0.0},
    }


CICD_PIPELINE_URL = "/sdk/api/v1/evaluate-pipeline/"


def _create_cicd_template(
    name,
    organization,
    workspace,
    *,
    eval_id,
    owner="user",
    required_keys=None,
    deleted=False,
):
    from model_hub.models.evals_metric import EvalTemplate
    from tfc.middleware.workspace_context import (
        clear_workspace_context,
        set_workspace_context,
    )

    clear_workspace_context()
    if workspace is not None and organization is not None:
        set_workspace_context(workspace=workspace, organization=organization)
    try:
        template = EvalTemplate.no_workspace_objects.create(
            name=name,
            description=f"CI template {name}",
            eval_id=eval_id,
            eval_tags=["test", "cicd"],
            config={
                "eval_type_id": "TestEval",
                "required_keys": required_keys or ["text"],
                "optional_keys": [],
                "custom_eval": owner == "user",
            },
            owner=owner,
            organization=organization,
            workspace=workspace,
            deleted=deleted,
        )
        EvalTemplate.all_objects.filter(pk=template.pk).update(
            organization=organization,
            workspace=workspace,
            deleted=deleted,
        )
        template.refresh_from_db()
        return template
    finally:
        clear_workspace_context()


def _create_observe_project(name, organization, workspace):
    from model_hub.models.ai_model import AIModel
    from tfc.middleware.workspace_context import clear_workspace_context
    from tracer.models.project import Project

    clear_workspace_context()
    project = Project.no_workspace_objects.create(
        name=name,
        organization=organization,
        workspace=workspace,
        model_type=AIModel.ModelTypes.GENERATIVE_LLM,
        trace_type="observe",
    )
    Project.all_objects.filter(pk=project.pk).update(
        organization=organization,
        workspace=workspace,
    )
    project.refresh_from_db()
    return project


def _post_cicd_pipeline(key, *, project_name, version, eval_template, inputs):
    from accounts.tests.legacy_org_helpers import key_headers
    from tfc.middleware.workspace_context import clear_workspace_context

    clear_workspace_context()
    try:
        with patch("tfc.temporal.evaluations.start_evaluation_workflow"):
            return APIClient().post(
                CICD_PIPELINE_URL,
                {
                    "project_name": project_name,
                    "version": version,
                    "eval_data": [
                        {
                            "eval_template": eval_template,
                            "inputs": inputs,
                        }
                    ],
                },
                format="json",
                **key_headers(key),
            )
    finally:
        clear_workspace_context()


@pytest.fixture
def cicd_workspaces(db):
    from accounts.models.workspace import Workspace
    from accounts.tests.legacy_org_helpers import org_with_workspace, user_key
    from accounts.tests.test_rbac_regressions import _make_workspace_user
    from tfc.constants.levels import Level
    from tfc.constants.roles import OrganizationRoles
    from tfc.middleware.workspace_context import clear_workspace_context

    clear_workspace_context()
    org, ws_default = org_with_workspace("CICD Scope Org")
    founder = ws_default.created_by
    ws_red = Workspace.no_workspace_objects.create(
        name="Red Workspace",
        organization=org,
        is_default=False,
        is_active=True,
        created_by=founder,
    )
    ws_blue = Workspace.no_workspace_objects.create(
        name="Blue Workspace",
        organization=org,
        is_default=False,
        is_active=True,
        created_by=founder,
    )
    red_user = _make_workspace_user(
        org,
        ws_red,
        org_role=OrganizationRoles.MEMBER,
        org_level=Level.MEMBER,
        ws_role=OrganizationRoles.WORKSPACE_MEMBER,
        ws_level=Level.WORKSPACE_MEMBER,
        prefix="red-writer",
    )
    blue_user = _make_workspace_user(
        org,
        ws_blue,
        org_role=OrganizationRoles.MEMBER,
        org_level=Level.MEMBER,
        ws_role=OrganizationRoles.WORKSPACE_MEMBER,
        ws_level=Level.WORKSPACE_MEMBER,
        prefix="blue-writer",
    )
    default_user = _make_workspace_user(
        org,
        ws_default,
        org_role=OrganizationRoles.MEMBER,
        org_level=Level.MEMBER,
        ws_role=OrganizationRoles.WORKSPACE_MEMBER,
        ws_level=Level.WORKSPACE_MEMBER,
        prefix="default-writer",
    )
    red_key = user_key(red_user, org, ws_red)
    blue_key = user_key(blue_user, org, ws_blue)
    default_key = user_key(default_user, org, ws_default)
    red_project = _create_observe_project("red-observe", org, ws_red)
    blue_project = _create_observe_project("blue-observe", org, ws_blue)
    default_project = _create_observe_project("default-observe", org, ws_default)
    clear_workspace_context()
    return {
        "org": org,
        "ws_default": ws_default,
        "ws_red": ws_red,
        "ws_blue": ws_blue,
        "red_user": red_user,
        "blue_user": blue_user,
        "default_user": default_user,
        "red_key": red_key,
        "blue_key": blue_key,
        "default_key": default_key,
        "red_project": red_project,
        "blue_project": blue_project,
        "default_project": default_project,
    }


@pytest.mark.integration
@pytest.mark.api
@pytest.mark.django_db
class TestCICDEvaluationsWorkspaceScope:
    """CI evaluation template lookup and persistence stay within workspace scope."""

    def test_sibling_workspace_private_template_rejected_and_leaves_no_rows(
        self, cicd_workspaces
    ):
        from model_hub.models.evaluation import Evaluation
        from tracer.models.eval_ci_cd import EvaluationResult, EvaluationRun

        org = cicd_workspaces["org"]
        ws_red = cicd_workspaces["ws_red"]
        ws_blue = cicd_workspaces["ws_blue"]
        red_template = _create_cicd_template(
            "quality-check", org, ws_red, eval_id=991001
        )

        red_resp = _post_cicd_pipeline(
            cicd_workspaces["red_key"],
            project_name=cicd_workspaces["red_project"].name,
            version="red-v1",
            eval_template="quality-check",
            inputs={"text": ["sample"]},
        )
        assert red_resp.status_code == status.HTTP_200_OK, red_resp.content
        run_id = red_resp.json()["result"]["evaluation_run_id"]
        run = EvaluationRun.no_workspace_objects.get(id=run_id)
        assert run.organization_id == org.id
        assert run.workspace_id == ws_red.id

        results = list(
            EvaluationResult.no_workspace_objects.select_related("evaluation").filter(
                evaluation_run=run
            )
        )
        assert len(results) == 1
        assert results[0].organization_id == org.id
        assert results[0].workspace_id == ws_red.id
        assert results[0].evaluation.eval_template_id == red_template.id
        assert results[0].evaluation.organization_id == org.id
        assert results[0].evaluation.workspace_id == ws_red.id

        blue_resp = _post_cicd_pipeline(
            cicd_workspaces["blue_key"],
            project_name=cicd_workspaces["blue_project"].name,
            version="blue-v1",
            eval_template="quality-check",
            inputs={"text": ["sample"]},
        )
        assert blue_resp.status_code == status.HTTP_400_BAD_REQUEST, blue_resp.content
        assert "eval_data.0.eval_template" in blue_resp.json()["errors"]
        assert not EvaluationRun.no_workspace_objects.filter(
            project=cicd_workspaces["blue_project"]
        ).exists()
        assert not Evaluation.no_workspace_objects.filter(
            user=cicd_workspaces["blue_user"]
        ).exists()
        assert not EvaluationResult.no_workspace_objects.filter(
            workspace=ws_blue
        ).exists()

    def test_same_named_custom_templates_resolve_independently_per_workspace(
        self, cicd_workspaces
    ):
        from tracer.models.eval_ci_cd import EvaluationResult

        org = cicd_workspaces["org"]
        ws_red = cicd_workspaces["ws_red"]
        ws_blue = cicd_workspaces["ws_blue"]
        red_template = _create_cicd_template(
            "quality-check", org, ws_red, eval_id=991002
        )
        blue_template = _create_cicd_template(
            "quality-check", org, ws_blue, eval_id=991003
        )

        red_resp = _post_cicd_pipeline(
            cicd_workspaces["red_key"],
            project_name=cicd_workspaces["red_project"].name,
            version="red-same-v1",
            eval_template="quality-check",
            inputs={"text": ["sample-red"]},
        )
        assert red_resp.status_code == status.HTTP_200_OK, red_resp.content
        red_run_id = red_resp.json()["result"]["evaluation_run_id"]
        [red_result] = EvaluationResult.no_workspace_objects.select_related(
            "evaluation"
        ).filter(evaluation_run_id=red_run_id)
        assert red_result.workspace_id == ws_red.id
        assert red_result.evaluation.eval_template_id == red_template.id
        assert red_result.evaluation.workspace_id == ws_red.id

        blue_resp = _post_cicd_pipeline(
            cicd_workspaces["blue_key"],
            project_name=cicd_workspaces["blue_project"].name,
            version="blue-same-v1",
            eval_template="quality-check",
            inputs={"text": ["sample-blue"]},
        )
        assert blue_resp.status_code == status.HTTP_200_OK, blue_resp.content
        blue_run_id = blue_resp.json()["result"]["evaluation_run_id"]
        [blue_result] = EvaluationResult.no_workspace_objects.select_related(
            "evaluation"
        ).filter(evaluation_run_id=blue_run_id)
        assert blue_result.workspace_id == ws_blue.id
        assert blue_result.evaluation.eval_template_id == blue_template.id
        assert blue_result.evaluation.workspace_id == ws_blue.id

    def test_global_builtin_works_and_inaccessible_template_controls_rejected(
        self, cicd_workspaces
    ):
        from accounts.models import Organization
        from model_hub.models.evaluation import Evaluation
        from tracer.models.eval_ci_cd import EvaluationResult, EvaluationRun

        org = cicd_workspaces["org"]
        ws_red = cicd_workspaces["ws_red"]
        ws_blue = cicd_workspaces["ws_blue"]
        other_org = Organization.objects.create(name="CICD Other Org")

        global_template = _create_cicd_template(
            "global-ci-check", None, None, eval_id=991004, owner="system"
        )
        _create_cicd_template(
            "orgless-user-check", None, None, eval_id=991005, owner="user"
        )
        _create_cicd_template(
            "ws-system-check", None, ws_red, eval_id=991006, owner="system"
        )
        _create_cicd_template(
            "other-org-sys-check", other_org, None, eval_id=991007, owner="system"
        )
        _create_cicd_template(
            "deleted-blue-check",
            org,
            ws_blue,
            eval_id=991008,
            owner="user",
            deleted=True,
        )

        for key_name, proj_name, ws_name, ver in (
            ("red_key", "red_project", "ws_red", "red-global-v1"),
            ("blue_key", "blue_project", "ws_blue", "blue-global-v1"),
        ):
            resp = _post_cicd_pipeline(
                cicd_workspaces[key_name],
                project_name=cicd_workspaces[proj_name].name,
                version=ver,
                eval_template=global_template.name,
                inputs={"text": ["sample"]},
            )
            assert resp.status_code == status.HTTP_200_OK, resp.content
            run_id = resp.json()["result"]["evaluation_run_id"]
            [result] = EvaluationResult.no_workspace_objects.select_related(
                "evaluation"
            ).filter(evaluation_run_id=run_id)
            assert result.evaluation.eval_template_id == global_template.id
            assert result.evaluation.workspace_id == cicd_workspaces[ws_name].id

        blocked_names = (
            "orgless-user-check",
            "ws-system-check",
            "other-org-sys-check",
            "deleted-blue-check",
        )
        for idx, blocked_name in enumerate(blocked_names):
            resp = _post_cicd_pipeline(
                cicd_workspaces["blue_key"],
                project_name=cicd_workspaces["blue_project"].name,
                version=f"blue-blocked-{idx}",
                eval_template=blocked_name,
                inputs={"text": ["sample"]},
            )
            assert resp.status_code == status.HTTP_400_BAD_REQUEST, resp.content
            assert not EvaluationRun.no_workspace_objects.filter(
                project=cicd_workspaces["blue_project"],
                version=f"blue-blocked-{idx}",
            ).exists()

        blue_eval_count = Evaluation.no_workspace_objects.filter(
            user=cicd_workspaces["blue_user"]
        ).count()
        assert blue_eval_count == 1

    def test_legacy_null_workspace_template_visible_only_in_default_workspace(
        self, cicd_workspaces
    ):
        from tracer.models.eval_ci_cd import EvaluationResult, EvaluationRun

        org = cicd_workspaces["org"]
        ws_default = cicd_workspaces["ws_default"]
        legacy_template = _create_cicd_template(
            "legacy-org-check", org, None, eval_id=991009, owner="user"
        )

        default_resp = _post_cicd_pipeline(
            cicd_workspaces["default_key"],
            project_name=cicd_workspaces["default_project"].name,
            version="default-legacy-v1",
            eval_template="legacy-org-check",
            inputs={"text": ["sample"]},
        )
        assert default_resp.status_code == status.HTTP_200_OK, default_resp.content
        run_id = default_resp.json()["result"]["evaluation_run_id"]
        [result] = EvaluationResult.no_workspace_objects.select_related(
            "evaluation"
        ).filter(evaluation_run_id=run_id)
        assert result.evaluation.eval_template_id == legacy_template.id
        assert result.evaluation.workspace_id == ws_default.id

        blue_resp = _post_cicd_pipeline(
            cicd_workspaces["blue_key"],
            project_name=cicd_workspaces["blue_project"].name,
            version="blue-legacy-v1",
            eval_template="legacy-org-check",
            inputs={"text": ["sample"]},
        )
        assert blue_resp.status_code == status.HTTP_400_BAD_REQUEST, blue_resp.content
        assert not EvaluationRun.no_workspace_objects.filter(
            project=cicd_workspaces["blue_project"]
        ).exists()

    def test_ambiguous_template_returns_400_without_run(self, cicd_workspaces):
        from model_hub.models.evals_metric import EvalTemplate
        from model_hub.models.evaluation import Evaluation
        from tracer.models.eval_ci_cd import EvaluationRun

        org = cicd_workspaces["org"]
        ws_default = cicd_workspaces["ws_default"]
        _create_cicd_template(
            "ambiguous-ci-check", org, ws_default, eval_id=991010, owner="user"
        )
        EvalTemplate.all_objects.bulk_create(
            [
                EvalTemplate(
                    name="ambiguous-ci-check",
                    description="Legacy duplicate",
                    eval_id=991011,
                    eval_tags=["test"],
                    config={
                        "eval_type_id": "TestEval",
                        "required_keys": ["text"],
                        "optional_keys": [],
                        "custom_eval": True,
                    },
                    owner="user",
                    organization=org,
                    workspace=None,
                )
            ]
        )

        resp = _post_cicd_pipeline(
            cicd_workspaces["default_key"],
            project_name=cicd_workspaces["default_project"].name,
            version="default-ambig-v1",
            eval_template="ambiguous-ci-check",
            inputs={"text": ["sample"]},
        )
        assert resp.status_code == status.HTTP_400_BAD_REQUEST, resp.content
        assert "eval_data.0.eval_template" in resp.json()["errors"]
        assert not EvaluationRun.no_workspace_objects.filter(
            project=cicd_workspaces["default_project"]
        ).exists()
        assert not Evaluation.no_workspace_objects.filter(
            user=cicd_workspaces["default_user"]
        ).exists()

    def test_cross_workspace_project_submission_rejected(self, cicd_workspaces):
        from tracer.models.eval_ci_cd import EvaluationRun

        global_template = _create_cicd_template(
            "cross-proj-global", None, None, eval_id=991012, owner="system"
        )
        resp = _post_cicd_pipeline(
            cicd_workspaces["blue_key"],
            project_name=cicd_workspaces["red_project"].name,
            version="blue-to-red-v1",
            eval_template=global_template.name,
            inputs={"text": ["sample"]},
        )
        assert resp.status_code == status.HTTP_400_BAD_REQUEST, resp.content
        assert "project_name" in resp.json()["errors"]
        assert not EvaluationRun.no_workspace_objects.filter(
            project=cicd_workspaces["red_project"]
        ).exists()

    def test_creation_uses_validated_template_without_second_name_lookup(
        self, cicd_workspaces
    ):
        from sdk.serializers.eval_ci_cd import CICDJobSerializer
        from sdk.utils.cicd_evaluations import create_evaluation_run
        from tfc.middleware.workspace_context import clear_workspace_context
        from tracer.models.eval_ci_cd import EvaluationResult

        org = cicd_workspaces["org"]
        ws_red = cicd_workspaces["ws_red"]
        ws_blue = cicd_workspaces["ws_blue"]
        red_template = _create_cicd_template(
            "quality-check", org, ws_red, eval_id=991013
        )
        _create_cicd_template("quality-check", org, ws_blue, eval_id=991014)

        request = APIRequestFactory().post(CICD_PIPELINE_URL, {}, format="json")
        force_authenticate(request, user=cicd_workspaces["red_user"])
        request.user = cicd_workspaces["red_user"]
        request.organization = org
        request.workspace = ws_red

        clear_workspace_context()
        serializer = CICDJobSerializer(
            data={
                "project_name": cicd_workspaces["red_project"].name,
                "version": "red-no-requery-v1",
                "eval_data": [
                    {
                        "eval_template": "quality-check",
                        "inputs": {"text": ["sample"]},
                    }
                ],
            },
            context={"request": request},
        )
        assert serializer.is_valid(), serializer.errors
        resolved = serializer.validated_data["eval_data"][0]["eval_template_obj"]
        assert resolved.id == red_template.id

        with (
            patch(
                "sdk.utils.cicd_evaluations.EvalTemplate.no_workspace_objects.filter",
                side_effect=AssertionError("unexpected template lookup during create"),
            ),
            patch(
                "sdk.utils.cicd_evaluations.EvalTemplate.no_workspace_objects.get",
                side_effect=AssertionError("unexpected template lookup during create"),
            ),
            patch("tfc.temporal.evaluations.start_evaluation_workflow"),
        ):
            run = create_evaluation_run(
                serializer.validated_data, cicd_workspaces["red_user"]
            )

        assert run.workspace_id == ws_red.id
        assert run.organization_id == org.id
        [result] = EvaluationResult.no_workspace_objects.select_related(
            "evaluation"
        ).filter(evaluation_run=run)
        assert result.workspace_id == ws_red.id
        assert result.evaluation.eval_template_id == red_template.id
        assert result.evaluation.workspace_id == ws_red.id
        assert result.evaluation.organization_id == org.id
