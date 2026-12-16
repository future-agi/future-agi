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
        """Request with non-existent version answers 404."""
        response = auth_client.get(
            f"/sdk/api/v1/evaluate-pipeline/?project_name={observe_project.name}&versions=nonexistent-version"
        )
        assert response.status_code == status.HTTP_404_NOT_FOUND
        assert "nonexistent-version" in response.json()["result"]

    def test_get_evaluation_runs_with_api_key(self, sdk_client, observe_project):
        """API key authenticated request can attempt to get evaluation runs."""
        response = sdk_client.get(
            f"/sdk/api/v1/evaluate-pipeline/?project_name={observe_project.name}&versions=v1.0.0"
        )
        # 404 because the version doesn't exist, but auth succeeded.
        assert response.status_code == status.HTTP_404_NOT_FOUND


GATE_PASS_FAIL = "cicd-gate-pass-fail"
GATE_SCORE = "cicd-gate-score"
GATE_CHOICES = "cicd-gate-choices"


def _gate_template(organization, workspace, name, output, eval_id, choices=None):
    from model_hub.models.choices import OwnerChoices
    from model_hub.models.evals_metric import EvalTemplate

    return EvalTemplate.no_workspace_objects.create(
        name=name,
        organization=organization,
        workspace=workspace,
        owner=OwnerChoices.USER.value,
        eval_id=eval_id,
        config={
            "output": output,
            "eval_type_id": "DeterministicEvaluator",
            "required_keys": ["input", "output"],
            "optional_keys": [],
        },
        choices=choices or [],
    )


@pytest.fixture
def gate_templates(organization, workspace):
    return {
        "pass_fail": _gate_template(
            organization, workspace, GATE_PASS_FAIL, "Pass/Fail", 999101
        ),
        "score": _gate_template(organization, workspace, GATE_SCORE, "score", 999102),
        "choices": _gate_template(
            organization,
            workspace,
            GATE_CHOICES,
            "choices",
            999103,
            choices=["good", "bad"],
        ),
    }


@pytest.fixture
def no_eval_dispatch():
    """Create the run without starting evaluation workflows."""
    from unittest.mock import patch

    with patch("sdk.utils.cicd_evaluations.create_evaluations") as dispatch:
        yield dispatch


def _eval_item(name):
    return {"eval_template": name, "inputs": {"input": ["q"], "output": ["a"]}}


def _gated_payload(project, version="v2", **extra):
    payload = {
        "project_name": project.name,
        "version": version,
        "eval_data": [_eval_item(GATE_PASS_FAIL), _eval_item(GATE_SCORE)],
    }
    payload.update(extra)
    return payload


def _make_run(project, organization, version, eval_data=None):
    from accounts.models.workspace import Workspace
    from tracer.models.eval_ci_cd import EvaluationRun

    return EvaluationRun.objects.create(
        project=project,
        version=version,
        organization=organization,
        workspace=Workspace.objects.get(organization=organization, is_default=True),
        eval_data=eval_data or {},
    )


def _add_results(run, template, user, outcomes, status="completed"):
    """Link one finished evaluation per outcome to the run."""
    from model_hub.models.evaluation import Evaluation
    from tracer.models.eval_ci_cd import EvaluationResult

    for outcome in outcomes:
        fields = {}
        if isinstance(outcome, bool):
            fields["output_bool"] = outcome
        elif outcome is not None:
            fields["output_float"] = outcome
        evaluation = Evaluation.objects.create(
            user=user,
            organization=run.organization,
            workspace=run.workspace,
            eval_template=template,
            status=status,
            **fields,
        )
        EvaluationResult.objects.create(
            evaluation_run=run,
            evaluation=evaluation,
            organization=run.organization,
            workspace=run.workspace,
        )


def _get_runs(client, project, versions):
    response = client.get(
        "/sdk/api/v1/evaluate-pipeline/",
        {"project_name": project.name, "versions": versions},
    )
    assert response.status_code == status.HTTP_200_OK, response.json()
    result = response.json()["result"]
    assert result["status"] == "completed"
    return {run["version"]: run for run in result["evaluation_runs"]}


def _pass_fail_gate(minimum, baseline_version=None, **extra):
    threshold = {
        "eval_template": GATE_PASS_FAIL,
        "min_pass_rate": minimum,
        "metric": "pass_rate",
    }
    threshold.update(extra)
    return {"gate": {"thresholds": [threshold], "baseline_version": baseline_version}}


@pytest.mark.integration
@pytest.mark.api
class TestCICDEvaluationGatePostAPI:
    """Thresholds and baseline_version on POST /sdk/api/v1/evaluate-pipeline/."""

    def test_request_without_thresholds_is_unchanged(
        self, auth_client, observe_project, gate_templates, no_eval_dispatch
    ):
        from tracer.models.eval_ci_cd import EvaluationRun

        response = auth_client.post(
            "/sdk/api/v1/evaluate-pipeline/",
            _gated_payload(observe_project, version="plain"),
            format="json",
        )

        assert response.status_code == status.HTTP_200_OK, response.json()
        assert set(response.json()["result"]) == {
            "message",
            "project_name",
            "version",
            "evaluation_run_id",
        }
        run = EvaluationRun.objects.get(project=observe_project, version="plain")
        assert run.eval_data == {}
        no_eval_dispatch.assert_called_once()

    def test_thresholds_and_baseline_are_stored_on_the_run(
        self,
        auth_client,
        observe_project,
        organization,
        gate_templates,
        no_eval_dispatch,
    ):
        from tracer.models.eval_ci_cd import EvaluationRun

        _make_run(observe_project, organization, "v1")
        response = auth_client.post(
            "/sdk/api/v1/evaluate-pipeline/",
            _gated_payload(
                observe_project,
                thresholds=[
                    {"eval_template": GATE_PASS_FAIL, "min_pass_rate": 80},
                    {
                        "eval_template": GATE_SCORE,
                        "min_average_score": 70,
                        "max_regression": 5,
                    },
                ],
                baseline_version="v1",
            ),
            format="json",
        )

        assert response.status_code == status.HTTP_200_OK, response.json()
        run = EvaluationRun.objects.get(project=observe_project, version="v2")
        gate = run.eval_data["gate"]
        assert gate["baseline_version"] == "v1"
        assert gate["thresholds"] == [
            {
                "eval_template": GATE_PASS_FAIL,
                "min_pass_rate": 80.0,
                "metric": "pass_rate",
            },
            {
                "eval_template": GATE_SCORE,
                "min_average_score": 70.0,
                "max_regression": 5.0,
                "metric": "average_score",
            },
        ]

    @pytest.mark.parametrize(
        "extra",
        [
            pytest.param({"thresholds": []}, id="empty-thresholds"),
            pytest.param(
                {"thresholds": [{"eval_template": GATE_PASS_FAIL}]},
                id="no-metric",
            ),
            pytest.param(
                {
                    "thresholds": [
                        {"eval_template": GATE_PASS_FAIL, "min_pass_rate": 101}
                    ]
                },
                id="pass-rate-over-100",
            ),
            pytest.param(
                {
                    "thresholds": [
                        {"eval_template": GATE_SCORE, "min_average_score": -1}
                    ]
                },
                id="negative-score",
            ),
            pytest.param(
                {
                    "thresholds": [
                        {"eval_template": GATE_PASS_FAIL, "min_pass_rate": "high"}
                    ]
                },
                id="non-numeric",
            ),
            pytest.param(
                {
                    "thresholds": [
                        {"eval_template": GATE_PASS_FAIL, "min_pass_rate": "nan"}
                    ]
                },
                id="nan",
            ),
            pytest.param(
                {
                    "thresholds": [
                        {"eval_template": GATE_SCORE, "min_average_score": "inf"}
                    ]
                },
                id="infinite",
            ),
            pytest.param(
                {
                    "thresholds": [
                        {
                            "eval_template": GATE_PASS_FAIL,
                            "min_pass_rate": 50,
                            "min_average_score": 50,
                        }
                    ]
                },
                id="two-minimums",
            ),
            pytest.param(
                {
                    "thresholds": [
                        {"eval_template": GATE_PASS_FAIL, "min_average_score": 50}
                    ]
                },
                id="wrong-metric-for-pass-fail",
            ),
            pytest.param(
                {"thresholds": [{"eval_template": GATE_SCORE, "min_pass_rate": 50}]},
                id="wrong-metric-for-score",
            ),
            pytest.param(
                {
                    "thresholds": [
                        {"eval_template": "Not Submitted", "min_pass_rate": 50}
                    ]
                },
                id="eval-not-in-eval-data",
            ),
            pytest.param(
                {
                    "thresholds": [
                        {"eval_template": GATE_PASS_FAIL, "min_pass_rate": 50},
                        {"eval_template": GATE_PASS_FAIL, "min_pass_rate": 60},
                    ]
                },
                id="duplicate-eval",
            ),
            pytest.param(
                {
                    "thresholds": [
                        {"eval_template": GATE_PASS_FAIL, "max_regression": 5}
                    ]
                },
                id="regression-without-baseline",
            ),
            pytest.param({"baseline_version": "v2"}, id="baseline-is-version"),
            pytest.param(
                {"thresholds": [{"min_pass_rate": 50}]}, id="no-eval-template"
            ),
            pytest.param(
                {
                    "thresholds": [
                        {
                            "eval_template": GATE_PASS_FAIL,
                            "min_pass_rate": 50,
                            "max_regresion": 5,
                        }
                    ]
                },
                id="unknown-field",
            ),
        ],
    )
    def test_invalid_gate_is_rejected(
        self, auth_client, observe_project, gate_templates, no_eval_dispatch, extra
    ):
        from tracer.models.eval_ci_cd import EvaluationRun

        response = auth_client.post(
            "/sdk/api/v1/evaluate-pipeline/",
            _gated_payload(observe_project, **extra),
            format="json",
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST, response.json()
        errors = response.json()["errors"]
        # The gate fields are known: the request is refused by their own
        # validation, not as unknown fields as before they existed.
        for field in ("thresholds", "baseline_version"):
            assert errors.get(field) != ["Unknown field."], errors
        assert not EvaluationRun.objects.filter(
            project=observe_project, version="v2"
        ).exists()
        no_eval_dispatch.assert_not_called()

    def test_unknown_baseline_version_answers_404(
        self,
        auth_client,
        observe_project,
        organization,
        gate_templates,
        no_eval_dispatch,
    ):
        from tracer.models.eval_ci_cd import EvaluationRun

        _make_run(observe_project, organization, "v1")
        response = auth_client.post(
            "/sdk/api/v1/evaluate-pipeline/",
            _gated_payload(observe_project, baseline_version="does-not-exist"),
            format="json",
        )

        assert response.status_code == status.HTTP_404_NOT_FOUND, response.json()
        assert "does-not-exist" in response.json()["result"]
        assert not EvaluationRun.objects.filter(
            project=observe_project, version="v2"
        ).exists()
        no_eval_dispatch.assert_not_called()

    def test_unknown_threshold_field_is_named(
        self, auth_client, observe_project, gate_templates, no_eval_dispatch
    ):
        payload = _gated_payload(
            observe_project,
            thresholds=[
                {
                    "eval_template": GATE_PASS_FAIL,
                    "min_pass_rate": 50,
                    "max_regresion": 5,
                }
            ],
        )

        response = auth_client.post(
            "/sdk/api/v1/evaluate-pipeline/", payload, format="json"
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert response.json()["errors"]["thresholds.0.max_regresion"] == [
            "Unknown field."
        ]

    def test_choices_evals_cannot_be_gated(
        self, auth_client, observe_project, gate_templates, no_eval_dispatch
    ):
        payload = _gated_payload(
            observe_project,
            thresholds=[{"eval_template": GATE_CHOICES, "min_pass_rate": 50}],
        )
        payload["eval_data"].append(_eval_item(GATE_CHOICES))

        response = auth_client.post(
            "/sdk/api/v1/evaluate-pipeline/", payload, format="json"
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert "thresholds" in response.json()["errors"]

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
        assert response.status_code == status.HTTP_404_NOT_FOUND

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


@pytest.mark.integration
@pytest.mark.api
class TestCICDEvaluationGateGetAPI:
    """The verdict on GET /sdk/api/v1/evaluate-pipeline/."""

    def test_run_without_a_gate_has_no_verdict(
        self, auth_client, observe_project, organization, user, gate_templates
    ):
        run = _make_run(observe_project, organization, "plain")
        _add_results(run, gate_templates["pass_fail"], user, [True, False])

        runs = _get_runs(auth_client, observe_project, "plain")

        assert set(runs["plain"]) == {"id", "project", "version", "results_summary"}
        assert runs["plain"]["results_summary"] == {GATE_PASS_FAIL: 50.0}

    def test_thresholds_met_pass(
        self, auth_client, observe_project, organization, user, gate_templates
    ):
        run = _make_run(observe_project, organization, "v2", _pass_fail_gate(75))
        _add_results(run, gate_templates["pass_fail"], user, [True, True, True, False])

        verdict = _get_runs(auth_client, observe_project, "v2")["v2"]["verdict"]

        assert verdict["status"] == "pass"
        assert verdict["passed"] is True
        check = verdict["checks"][0]
        assert check["value"] == 75.0
        assert check["min_value"] == 75.0
        assert check["completed_count"] == 4
        assert check["failed_count"] == 0

    def test_thresholds_not_met_fail(
        self, auth_client, observe_project, organization, user, gate_templates
    ):
        run = _make_run(observe_project, organization, "v2", _pass_fail_gate(80))
        _add_results(run, gate_templates["pass_fail"], user, [True, False])

        verdict = _get_runs(auth_client, observe_project, "v2")["v2"]["verdict"]

        assert verdict["status"] == "fail"
        assert verdict["checks"][0]["reasons"] == ["50.0 is below the minimum of 80.0."]

    def test_errored_evaluations_fail_the_gate(
        self, auth_client, observe_project, organization, user, gate_templates
    ):
        run = _make_run(observe_project, organization, "v2", _pass_fail_gate(50))
        _add_results(run, gate_templates["pass_fail"], user, [True])
        _add_results(run, gate_templates["pass_fail"], user, [None], status="failed")

        verdict = _get_runs(auth_client, observe_project, "v2")["v2"]["verdict"]

        assert verdict["status"] == "fail"
        assert verdict["checks"][0]["failed_count"] == 1
        assert verdict["checks"][0]["value"] == 100.0

    def test_gated_run_without_results_fails(
        self, auth_client, observe_project, organization, gate_templates
    ):
        _make_run(observe_project, organization, "v2", _pass_fail_gate(0))

        verdict = _get_runs(auth_client, observe_project, "v2")["v2"]["verdict"]

        assert verdict["status"] == "fail"
        assert verdict["checks"][0]["reasons"] == ["No completed results."]

    def test_diff_against_the_baseline(
        self, auth_client, observe_project, organization, user, gate_templates
    ):
        baseline = _make_run(observe_project, organization, "v1")
        _add_results(baseline, gate_templates["pass_fail"], user, [True, False])
        _add_results(baseline, gate_templates["score"], user, [0.9, 0.7])
        run = _make_run(
            observe_project,
            organization,
            "v2",
            _pass_fail_gate(50, baseline_version="v1", max_regression=0),
        )
        _add_results(run, gate_templates["pass_fail"], user, [True, True])
        _add_results(run, gate_templates["score"], user, [0.6, 0.6])

        runs = _get_runs(auth_client, observe_project, "v2")
        verdict = runs["v2"]["verdict"]

        assert "v1" not in runs
        assert verdict["status"] == "pass"
        assert verdict["baseline_version"] == "v1"
        assert verdict["baseline_found"] is True
        assert verdict["checks"][0]["baseline_value"] == 50.0
        assert verdict["checks"][0]["delta"] == 50.0
        diff = {entry["eval_template"]: entry for entry in verdict["baseline_diff"]}
        assert diff[GATE_PASS_FAIL]["delta"] == 50.0
        assert diff[GATE_SCORE]["value"] == 60.0
        assert diff[GATE_SCORE]["baseline_value"] == 80.0
        assert diff[GATE_SCORE]["delta"] == -20.0

    def test_regression_from_the_baseline_fails(
        self, auth_client, observe_project, organization, user, gate_templates
    ):
        baseline = _make_run(observe_project, organization, "v1")
        _add_results(baseline, gate_templates["pass_fail"], user, [True, True])
        run = _make_run(
            observe_project,
            organization,
            "v2",
            _pass_fail_gate(0, baseline_version="v1", max_regression=10),
        )
        _add_results(run, gate_templates["pass_fail"], user, [True, False])

        verdict = _get_runs(auth_client, observe_project, "v2")["v2"]["verdict"]

        assert verdict["status"] == "fail"
        assert verdict["checks"][0]["delta"] == -50.0

    def test_unfinished_baseline_keeps_the_run_processing(
        self, auth_client, observe_project, organization, user, gate_templates
    ):
        baseline = _make_run(observe_project, organization, "v1")
        _add_results(
            baseline, gate_templates["pass_fail"], user, [None], status="pending"
        )
        run = _make_run(
            observe_project,
            organization,
            "v2",
            _pass_fail_gate(0, baseline_version="v1"),
        )
        _add_results(run, gate_templates["pass_fail"], user, [True])

        response = auth_client.get(
            "/sdk/api/v1/evaluate-pipeline/",
            {"project_name": observe_project.name, "versions": "v2"},
        )

        assert response.status_code == status.HTTP_200_OK
        assert response.json()["result"]["status"] == "processing"

    def test_posted_gate_is_applied_when_results_arrive(
        self,
        auth_client,
        observe_project,
        user,
        gate_templates,
        no_eval_dispatch,
    ):
        from tracer.models.eval_ci_cd import EvaluationRun

        response = auth_client.post(
            "/sdk/api/v1/evaluate-pipeline/",
            _gated_payload(
                observe_project,
                thresholds=[
                    {"eval_template": GATE_PASS_FAIL, "min_pass_rate": 90},
                    {"eval_template": GATE_SCORE, "min_average_score": 50},
                ],
            ),
            format="json",
        )
        assert response.status_code == status.HTTP_200_OK, response.json()
        run = EvaluationRun.objects.get(project=observe_project, version="v2")
        _add_results(run, gate_templates["pass_fail"], user, [True, False])
        _add_results(run, gate_templates["score"], user, [0.8])

        verdict = _get_runs(auth_client, observe_project, "v2")["v2"]["verdict"]

        assert verdict["status"] == "fail"
        checks = {check["eval_template"]: check for check in verdict["checks"]}
        assert checks[GATE_PASS_FAIL]["passed"] is False
        assert checks[GATE_SCORE]["passed"] is True
        assert checks[GATE_SCORE]["value"] == 80.0
        assert checks[GATE_SCORE]["metric"] == "average_score"
        assert checks[GATE_SCORE]["usable_count"] == 1

    def test_score_from_part_of_the_completed_evaluations_fails(
        self, auth_client, observe_project, organization, user, gate_templates
    ):
        # Nine completed evaluations hold no score; the average skips them,
        # so the summary alone would read 90 and pass.
        run = _make_run(observe_project, organization, "v2", _score_gate(50))
        _add_results(run, gate_templates["score"], user, [None] * 9 + [0.9])

        runs = _get_runs(auth_client, observe_project, "v2")
        verdict = runs["v2"]["verdict"]

        assert runs["v2"]["results_summary"][GATE_SCORE] == pytest.approx(90.0)
        assert verdict["status"] == "fail"
        assert verdict["passed"] is False
        check = verdict["checks"][0]
        assert check["value"] == 90.0
        assert check["completed_count"] == 10
        assert check["usable_count"] == 1
        assert check["reasons"] == [
            "9 of 10 completed evaluation(s) have no finite score."
        ]

    def test_pass_rate_with_results_missing_fails(
        self, auth_client, observe_project, organization, user, gate_templates
    ):
        run = _make_run(observe_project, organization, "v2", _pass_fail_gate(10))
        _add_results(run, gate_templates["pass_fail"], user, [True] + [None] * 9)

        verdict = _get_runs(auth_client, observe_project, "v2")["v2"]["verdict"]

        check = verdict["checks"][0]
        assert verdict["status"] == "fail"
        assert check["value"] == 10.0
        assert check["completed_count"] == 10
        assert check["usable_count"] == 1
        assert check["reasons"] == [
            "9 of 10 completed evaluation(s) have no Pass/Fail result."
        ]

    def test_nan_score_fails_and_is_left_out_of_the_summary(
        self, auth_client, observe_project, organization, user, gate_templates
    ):
        run = _make_run(observe_project, organization, "v2", _score_gate(50))
        _add_results(run, gate_templates["score"], user, [0.9, float("nan")])

        runs = _get_runs(auth_client, observe_project, "v2")
        verdict = runs["v2"]["verdict"]

        # The NaN average has no JSON form, so it is not reported as a value.
        assert GATE_SCORE not in runs["v2"]["results_summary"]
        assert verdict["status"] == "fail"
        check = verdict["checks"][0]
        assert check["value"] is None
        assert check["completed_count"] == 2
        assert check["usable_count"] == 1
        assert check["reasons"] == [
            "1 of 2 completed evaluation(s) have no finite score.",
            "No finite result value.",
        ]


def _score_gate(minimum):
    return {
        "gate": {
            "thresholds": [
                {
                    "eval_template": GATE_SCORE,
                    "min_average_score": minimum,
                    "metric": "average_score",
                }
            ],
            "baseline_version": None,
        }
    }


@pytest.fixture
def other_org_project(user):
    """An observe project with the caller's project name, in another organization.

    Every row names its organization and workspace, so nothing is stamped from
    the caller's workspace context.
    """
    from accounts.models import Organization
    from accounts.models.workspace import Workspace
    from tracer.models.project import Project

    other_org = Organization.objects.create(name="other-cicd-org")
    other_workspace = Workspace.objects.create(
        name="other-cicd-workspace", organization=other_org, created_by=user
    )
    return Project.no_workspace_objects.create(
        name="test-cicd-project",
        organization=other_org,
        workspace=other_workspace,
        trace_type="observe",
        model_type="GenerativeLLM",
    )


def _other_org_run(project, version):
    from tracer.models.eval_ci_cd import EvaluationRun

    return EvaluationRun.no_workspace_objects.create(
        project=project,
        version=version,
        organization=project.organization,
        workspace=project.workspace,
        eval_data=_pass_fail_gate(0),
    )


@pytest.mark.integration
@pytest.mark.api
class TestCICDEvaluationTenancy:
    """Another organization's runs answer as if they did not exist."""

    def test_other_org_version_answers_404(
        self,
        auth_client,
        observe_project,
        organization,
        user,
        gate_templates,
        other_org_project,
    ):
        assert other_org_project.name == observe_project.name
        assert other_org_project.organization_id != organization.id
        _other_org_run(other_org_project, "shared-v1")
        own = _make_run(observe_project, organization, "own-v1")
        _add_results(own, gate_templates["pass_fail"], user, [True])

        # The caller's own run is readable: the 404 below is the org boundary.
        assert set(_get_runs(auth_client, observe_project, "own-v1")) == {"own-v1"}

        response = auth_client.get(
            "/sdk/api/v1/evaluate-pipeline/",
            {"project_name": observe_project.name, "versions": "shared-v1"},
        )
        assert response.status_code == status.HTTP_404_NOT_FOUND, response.json()

        mixed = auth_client.get(
            "/sdk/api/v1/evaluate-pipeline/",
            {"project_name": observe_project.name, "versions": "own-v1,shared-v1"},
        )
        assert mixed.status_code == status.HTTP_404_NOT_FOUND, mixed.json()
        assert mixed.json()["result"] == (
            "Evaluation runs not found for versions: shared-v1"
        )

    def test_other_org_version_as_baseline_answers_404(
        self,
        auth_client,
        observe_project,
        gate_templates,
        other_org_project,
        no_eval_dispatch,
    ):
        from tracer.models.eval_ci_cd import EvaluationRun

        _other_org_run(other_org_project, "shared-v1")

        response = auth_client.post(
            "/sdk/api/v1/evaluate-pipeline/",
            _gated_payload(observe_project, baseline_version="shared-v1"),
            format="json",
        )

        assert response.status_code == status.HTTP_404_NOT_FOUND, response.json()
        assert not EvaluationRun.objects.filter(
            project=observe_project, version="v2"
        ).exists()
        no_eval_dispatch.assert_not_called()


THROTTLE_RATE = "2/min"


@pytest.fixture
def throttle_cache(settings):
    """A cache of this module's own, and a low read rate for the throttle."""
    from django.core.cache import cache

    settings.CACHES = {
        "default": {
            "BACKEND": "django.core.cache.backends.locmem.LocMemCache",
            "LOCATION": "sdk-cicd-evaluations-read-throttle",
        }
    }
    settings.SDK_CICD_EVALUATIONS_READ_THROTTLE_RATE = THROTTLE_RATE
    cache.clear()
    yield
    cache.clear()


def _key_client(organization, user, suffix):
    from accounts.models import OrgApiKey
    from conftest import WorkspaceAwareAPIClient

    key = OrgApiKey.objects.create(
        organization=organization,
        user=user,
        api_key=f"cicd_throttle_api_key_{suffix}",
        secret_key=f"cicd_throttle_secret_key_{suffix}",
        name=f"CICD throttle key {suffix}",
        enabled=True,
        type="user",
    )
    client = WorkspaceAwareAPIClient()
    client.credentials(HTTP_X_API_KEY=key.api_key, HTTP_X_SECRET_KEY=key.secret_key)
    return client


@pytest.mark.integration
@pytest.mark.api
class TestCICDEvaluationsReadThrottle:
    """GET and HEAD are rate limited per organization and API key; POST is not."""

    def _read(self, client, project):
        return client.get(
            "/sdk/api/v1/evaluate-pipeline/",
            {"project_name": project.name, "versions": "v1"},
        )

    def test_reads_over_the_rate_answer_429_with_retry_after(
        self,
        throttle_cache,
        observe_project,
        organization,
        user,
        gate_templates,
    ):
        run = _make_run(observe_project, organization, "v1")
        _add_results(run, gate_templates["pass_fail"], user, [True])
        first_key = _key_client(organization, user, "first")
        second_key = _key_client(organization, user, "second")

        responses = [self._read(first_key, observe_project) for _ in range(3)]

        # The throttle counts before the view runs, so only the third differs.
        codes = [r.status_code for r in responses]
        assert codes[0] != 429 and codes[1] != 429, codes
        assert codes[2] == 429, codes
        assert int(responses[2]["Retry-After"]) > 0
        # Another key of the same organization keeps its own allowance.
        assert self._read(second_key, observe_project).status_code != 429

    def test_head_reads_share_the_get_allowance(
        self, throttle_cache, observe_project, organization, user
    ):
        client = _key_client(organization, user, "head")
        params = {"project_name": observe_project.name, "versions": "v1"}

        codes = [
            client.head("/sdk/api/v1/evaluate-pipeline/", params).status_code
            for _ in range(2)
        ]
        codes.append(self._read(client, observe_project).status_code)

        assert codes[0] != 429 and codes[1] != 429, codes
        assert codes[2] == 429, codes

    def test_submitting_is_not_throttled(
        self, throttle_cache, observe_project, organization, user
    ):
        client = _key_client(organization, user, "post")

        codes = [
            client.post(
                "/sdk/api/v1/evaluate-pipeline/",
                {"project_name": observe_project.name, "version": "v1"},
                format="json",
            ).status_code
            for _ in range(3)
        ]

        # Each request is refused for its missing eval_data, never for the rate.
        assert codes == [400, 400, 400]
