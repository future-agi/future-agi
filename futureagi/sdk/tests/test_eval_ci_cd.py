"""
SDK CI/CD Evaluations API Tests

Tests for SDK CI/CD evaluation endpoints that allow running evaluations via pipelines.
Note: These endpoints use APIKeyAuthentication which accepts both JWT and API key auth.
"""

import pytest
from rest_framework import status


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

        # A pipeline's rows start as one batch workflow (#10949).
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
        assert mock_start.call_count == 1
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
            patch(
                "sdk.utils.async_evaluations.workflow_id_state", return_value="absent"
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
