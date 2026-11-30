"""Tests for POST /sdk/api/v1/evaluate-pipeline/verdict/.

The route is read-only: it resolves a project and its evaluation runs inside
the API key's tenant, then gates the candidate version's summaries against
thresholds and an optional baseline.
"""

import json
import uuid
from unittest.mock import MagicMock, patch

import pytest
from rest_framework import status

VERDICT_URL = "/sdk/api/v1/evaluate-pipeline/verdict/"
SCORE_TEMPLATE = "Verdict Score Template"
PASS_FAIL_TEMPLATE = "Verdict Pass Fail Template"
CHOICES_TEMPLATE = "Verdict Choices Template"


@pytest.fixture
def api_key(organization, user, db):
    from accounts.models import OrgApiKey

    api_key, _ = OrgApiKey.objects.get_or_create(
        organization=organization,
        user=user,
        defaults={
            "api_key": "test_verdict_api_key",
            "secret_key": "test_verdict_secret_key",
            "name": "Verdict API Key",
            "enabled": True,
            "type": "user",
        },
    )
    return api_key


@pytest.fixture
def sdk_client(api_client, api_key):
    api_client.credentials(
        HTTP_X_API_KEY=api_key.api_key,
        HTTP_X_SECRET_KEY=api_key.secret_key,
    )
    return api_client


def _make_template(name, output, eval_id, choices=None):
    from model_hub.models.evals_metric import EvalTemplate

    template, _ = EvalTemplate.objects.get_or_create(
        name=name,
        defaults={
            "description": f"{name} for verdict tests",
            "eval_id": eval_id,
            "eval_tags": ["test", "cicd"],
            "config": {
                "eval_type_id": "TestEval",
                "required_keys": ["output"],
                "optional_keys": [],
                "output": output,
            },
            "choices": choices,
            "owner": "system",
            "organization": None,
        },
    )
    return template


@pytest.fixture
def score_template(db):
    return _make_template(SCORE_TEMPLATE, "score", 999101)


@pytest.fixture
def pass_fail_template(db):
    return _make_template(PASS_FAIL_TEMPLATE, "Pass/Fail", 999102)


@pytest.fixture
def choices_template(db):
    return _make_template(CHOICES_TEMPLATE, "choices", 999103, choices=["a", "b"])


def _make_project(organization, workspace, name="verdict-project"):
    from model_hub.models.ai_model import AIModel
    from tracer.models.project import Project

    return Project.no_workspace_objects.create(
        name=name,
        organization=organization,
        workspace=workspace,
        trace_type="observe",
        model_type=AIModel.ModelTypes.GENERATIVE_LLM,
    )


@pytest.fixture
def project(organization, workspace):
    return _make_project(organization, workspace)


def _make_run(project, version, results, user):
    """An evaluation run with one Evaluation row per ``results`` entry.

    Each entry is ``(template, status, value)``. ``value`` is a float for a
    score template and a bool for a Pass/Fail template.
    """
    from model_hub.models.evaluation import Evaluation
    from tracer.models.eval_ci_cd import EvaluationResult, EvaluationRun

    run = EvaluationRun.no_workspace_objects.create(
        project=project,
        version=version,
        organization=project.organization,
        workspace=project.workspace,
    )
    for template, eval_status, value in results:
        output = (template.config or {}).get("output")
        evaluation = Evaluation.no_workspace_objects.create(
            user=user,
            organization=project.organization,
            workspace=project.workspace,
            eval_template=template,
            status=eval_status,
            output_float=value if output == "score" else None,
            output_bool=value if output == "Pass/Fail" else None,
            output_str_list=value if output == "choices" else None,
        )
        EvaluationResult.no_workspace_objects.create(
            evaluation_run=run,
            evaluation=evaluation,
            organization=project.organization,
            workspace=project.workspace,
        )
    return run


def _done(template, *values):
    return [(template, "completed", value) for value in values]


def _post(client, **body):
    return client.post(VERDICT_URL, body, format="json")


def _result(response):
    assert response.status_code == status.HTTP_200_OK, response.content
    payload = response.json()
    assert payload["status"] is True
    return payload["result"]


@pytest.mark.integration
@pytest.mark.api
class TestVerdictOutcomes:
    def test_pass(self, sdk_client, project, user, score_template, pass_fail_template):
        _make_run(
            project,
            "v1",
            _done(score_template, 0.8, 0.8) + _done(pass_fail_template, True, True),
            user,
        )
        candidate = _make_run(
            project,
            "v2",
            _done(score_template, 0.8, 0.9) + _done(pass_fail_template, True, False),
            user,
        )

        result = _result(
            _post(
                sdk_client,
                project_name=project.name,
                candidate_version="v2",
                baseline_version="v1",
                gates=[
                    {"eval_template": SCORE_TEMPLATE, "min": 80, "max_drop": 0},
                    {"eval_template": PASS_FAIL_TEMPLATE, "min": 50},
                ],
            )
        )

        assert result["status"] == "completed"
        assert result["verdict"] == "pass"
        assert result["candidate"] == {"version": "v2", "id": str(candidate.id)}
        assert result["baseline"]["version"] == "v1"
        score_gate, pass_fail_gate = result["gates"]
        assert score_gate == {
            "eval_template": SCORE_TEMPLATE,
            "candidate": 85.0,
            "baseline": 80.0,
            "delta": 5.0,
            "min": 80.0,
            "max_drop": 0.0,
            "passed": True,
            "reason": "met",
        }
        assert pass_fail_gate["candidate"] == 50.0
        assert pass_fail_gate["passed"] is True

    def test_fail_on_min(self, sdk_client, project, user, score_template):
        _make_run(project, "v2", _done(score_template, 0.6, 0.7), user)

        result = _result(
            _post(
                sdk_client,
                project_name=project.name,
                candidate_version="v2",
                gates=[{"eval_template": SCORE_TEMPLATE, "min": 70}],
            )
        )

        assert result["verdict"] == "fail"
        assert result["baseline"] is None
        (gate,) = result["gates"]
        assert gate["candidate"] == 65.0
        assert gate["passed"] is False
        assert gate["reason"] == "below_min"

    def test_float_noise_does_not_fail_an_exact_min(
        self, sdk_client, project, user, score_template
    ):
        # 0.29 * 100 is 28.999999999999996 in floating point.
        _make_run(project, "v2", _done(score_template, 0.29), user)

        result = _result(
            _post(
                sdk_client,
                project_name=project.name,
                candidate_version="v2",
                gates=[{"eval_template": SCORE_TEMPLATE, "min": 29}],
            )
        )

        assert result["verdict"] == "pass"

    def test_fail_on_max_drop(
        self, sdk_client, project, user, score_template, pass_fail_template
    ):
        _make_run(
            project, "v1", _done(pass_fail_template, True, True, True, True), user
        )
        _make_run(
            project, "v2", _done(pass_fail_template, True, True, True, False), user
        )

        result = _result(
            _post(
                sdk_client,
                project_name=project.name,
                candidate_version="v2",
                baseline_version="v1",
                gates=[{"eval_template": PASS_FAIL_TEMPLATE, "max_drop": 10}],
            )
        )

        assert result["verdict"] == "fail"
        (gate,) = result["gates"]
        assert gate["candidate"] == 75.0
        assert gate["baseline"] == 100.0
        assert gate["delta"] == -25.0
        assert gate["passed"] is False
        assert gate["reason"] == "drop_exceeds_max"

    def test_fail_wins_over_inconclusive(
        self, sdk_client, project, user, score_template, pass_fail_template
    ):
        _make_run(project, "v1", _done(score_template, 0.9), user)
        _make_run(project, "v2", _done(score_template, 0.1), user)
        _make_run(project, "v3", _done(pass_fail_template, True), user)

        result = _result(
            _post(
                sdk_client,
                project_name=project.name,
                candidate_version="v2",
                gates=[
                    {"eval_template": SCORE_TEMPLATE, "min": 50},
                    {"eval_template": PASS_FAIL_TEMPLATE, "min": 50},
                ],
            )
        )

        assert [gate["passed"] for gate in result["gates"]] == [False, None]
        assert result["verdict"] == "fail"

    def test_below_min_fails_even_without_a_baseline_for_max_drop(
        self, sdk_client, project, user, score_template
    ):
        _make_run(project, "v2", _done(score_template, 0.1), user)

        result = _result(
            _post(
                sdk_client,
                project_name=project.name,
                candidate_version="v2",
                gates=[{"eval_template": SCORE_TEMPLATE, "min": 50, "max_drop": 5}],
            )
        )

        assert result["verdict"] == "fail"
        assert result["gates"][0]["reason"] == "below_min"


@pytest.mark.integration
@pytest.mark.api
class TestVerdictInconclusive:
    def test_missing_template_result(
        self, sdk_client, project, user, score_template, pass_fail_template
    ):
        # The template has results in the project (v1), but not for v2.
        _make_run(project, "v1", _done(pass_fail_template, True), user)
        _make_run(project, "v2", _done(score_template, 0.9), user)

        result = _result(
            _post(
                sdk_client,
                project_name=project.name,
                candidate_version="v2",
                gates=[{"eval_template": PASS_FAIL_TEMPLATE, "min": 50}],
            )
        )

        assert result["verdict"] == "inconclusive"
        (gate,) = result["gates"]
        assert gate["candidate"] is None
        assert gate["passed"] is None
        assert gate["reason"] == "candidate_missing_result"

    def test_zero_samples(self, sdk_client, project, user, score_template):
        # Every evaluation of the template failed, so nothing completed.
        _make_run(
            project,
            "v2",
            [(score_template, "failed", None), (score_template, "failed", None)],
            user,
        )

        result = _result(
            _post(
                sdk_client,
                project_name=project.name,
                candidate_version="v2",
                gates=[{"eval_template": SCORE_TEMPLATE, "min": 0}],
            )
        )

        assert result["verdict"] == "inconclusive"
        assert result["gates"][0]["reason"] == "candidate_zero_samples"
        assert result["gates"][0]["passed"] is None

    def test_baseline_zero_samples(self, sdk_client, project, user, score_template):
        _make_run(project, "v1", [(score_template, "failed", None)], user)
        _make_run(project, "v2", _done(score_template, 0.9), user)

        result = _result(
            _post(
                sdk_client,
                project_name=project.name,
                candidate_version="v2",
                baseline_version="v1",
                gates=[{"eval_template": SCORE_TEMPLATE, "max_drop": 5}],
            )
        )

        assert result["verdict"] == "inconclusive"
        assert result["gates"][0]["reason"] == "baseline_zero_samples"

    def test_max_drop_without_baseline(self, sdk_client, project, user, score_template):
        _make_run(project, "v2", _done(score_template, 0.9), user)

        response = _post(
            sdk_client,
            project_name=project.name,
            candidate_version="v2",
            gates=[{"eval_template": SCORE_TEMPLATE, "min": 50, "max_drop": 5}],
        )

        result = _result(response)
        assert result["verdict"] == "inconclusive"
        (gate,) = result["gates"]
        assert gate["candidate"] == 90.0
        assert gate["baseline"] is None
        assert gate["passed"] is None
        assert gate["reason"] == "baseline_required"


@pytest.mark.integration
@pytest.mark.api
class TestVerdictOutputTypeQuery:
    """The output-type lookup runs once per poll: one row per template, never one per evaluation, read from the database."""

    def test_many_evaluations_across_two_runs_give_one_row(
        self, project, user, score_template
    ):
        from sdk.utils.cicd_verdict import (
            project_template_output_types,
            template_output_rows,
        )

        _make_run(project, "v1", _done(score_template, 0.9, 0.8, 0.7), user)
        _make_run(project, "v2", _done(score_template, 0.6, 0.5), user)

        query = template_output_rows(project, [SCORE_TEMPLATE])
        assert "ORDER BY" not in str(query.query)
        assert len(list(query)) == 1
        assert project_template_output_types(project, [SCORE_TEMPLATE]) == {
            SCORE_TEMPLATE: "score"
        }

    @staticmethod
    def _organization_template(project, name, output, eval_id, **extra):
        from model_hub.models.evals_metric import EvalTemplate

        return EvalTemplate(
            name=name,
            description=f"{output} output",
            eval_id=eval_id,
            eval_tags=["test", "cicd"],
            config={
                "eval_type_id": "TestEval",
                "required_keys": ["output"],
                "optional_keys": [],
                "output": output,
            },
            owner="user",
            organization=project.organization,
            **extra,
        )

    def test_a_soft_deleted_template_is_left_out_as_the_summaries_leave_it_out(
        self, sdk_client, project, user
    ):
        from model_hub.models.evals_metric import EvalTemplate
        from sdk.utils.cicd_verdict import (
            project_template_output_types,
            run_sample_counts,
            template_output_rows,
        )

        # EvalTemplate.clean() keeps a live organization template's name unique, but not against a
        # soft-deleted one (the product never hard-deletes), whose results stay in the run. The score
        # summaries read templates through a manager that hides deleted rows, so the verdict leaves the
        # retired template's results out of its type check and its sample counts as well.
        shared = "verdict-shared-template"
        retired = self._organization_template(
            project, shared, "choices", 999105, choices=["a", "b"]
        )
        retired.save()
        EvalTemplate.objects.filter(id=retired.id).update(deleted=True)
        current = self._organization_template(project, shared, "score", 999106)
        current.save()
        run = _make_run(
            project, "v2", _done(retired, ["a"], ["b"]) + _done(current, 0.9, 0.7), user
        )

        assert len(list(template_output_rows(project, [shared]))) == 1
        assert project_template_output_types(project, [shared]) == {shared: "score"}
        assert run_sample_counts([run], [shared]) == {(run.id, shared): (2, 2)}
        result = _result(
            _post(
                sdk_client,
                project_name=project.name,
                candidate_version="v2",
                gates=[{"eval_template": shared, "min": 50}],
            )
        )
        assert result["verdict"] == "pass"
        assert result["gates"][0]["candidate"] == 80.0

    def test_a_retired_template_cannot_make_a_failing_run_pass(
        self, sdk_client, project, user
    ):
        from model_hub.models.evals_metric import EvalTemplate
        from sdk.utils.cicd_verdict import run_sample_counts

        # The retired template scored perfectly; the live one under the same name scores 20. Only the
        # live results are scored, counted and type-checked, so the gate fails on 20.
        shared = "verdict-retired-score"
        retired = self._organization_template(project, shared, "score", 999109)
        retired.save()
        EvalTemplate.objects.filter(id=retired.id).update(deleted=True)
        current = self._organization_template(project, shared, "score", 999110)
        current.save()
        run = _make_run(
            project, "v2", _done(retired, 1.0, 1.0, 1.0) + _done(current, 0.2), user
        )

        assert run_sample_counts([run], [shared]) == {(run.id, shared): (1, 1)}
        result = _result(
            _post(
                sdk_client,
                project_name=project.name,
                candidate_version="v2",
                gates=[{"eval_template": shared, "min": 50}],
            )
        )
        assert result["verdict"] == "fail"
        assert result["gates"][0]["candidate"] == 20.0
        assert result["gates"][0]["reason"] == "below_min"

    def test_same_named_live_templates_of_different_types_are_refused(
        self, sdk_client, project, user
    ):
        from model_hub.models.evals_metric import EvalTemplate
        from sdk.utils.cicd_verdict import template_output_rows

        # Two live templates under one name: rows from before EvalTemplate.clean() enforced unique names
        # (bulk_create skips clean(), as those rows did). Their types differ, so the name is not gateable.
        shared = "verdict-legacy-template"
        score, choices = EvalTemplate.objects.bulk_create(
            [
                self._organization_template(project, shared, "score", 999107),
                self._organization_template(
                    project, shared, "choices", 999108, choices=["a"]
                ),
            ]
        )
        _make_run(project, "v2", _done(score, 0.9) + _done(choices, ["a"]), user)

        assert len(list(template_output_rows(project, [shared]))) == 2
        response = _post(
            sdk_client,
            project_name=project.name,
            candidate_version="v2",
            gates=[{"eval_template": shared, "min": 1}],
        )
        assert response.status_code == status.HTTP_400_BAD_REQUEST, response.content
        assert response.json()["code"] == "eval_template_not_numeric"


@pytest.mark.integration
@pytest.mark.api
class TestVerdictContractNulls:
    """Inconclusive and no-baseline verdicts send nulls. The response contract, the
    serializer the OpenAPI spec is generated from, accepts each one."""

    @staticmethod
    def _matches_contract(payload):
        from sdk.serializers.contracts import SDKCICDVerdictResponseSerializer

        serializer = SDKCICDVerdictResponseSerializer(data=payload)
        assert serializer.is_valid(), serializer.errors

    def test_an_inconclusive_verdict_without_a_baseline_version(
        self, sdk_client, project, user, score_template
    ):
        _make_run(project, "v2", _done(score_template, 0.9), user)

        response = _post(
            sdk_client,
            project_name=project.name,
            candidate_version="v2",
            gates=[{"eval_template": SCORE_TEMPLATE, "max_drop": 5}],
        )

        assert response.status_code == status.HTTP_200_OK, response.content
        payload = response.json()
        result = payload["result"]
        assert result["verdict"] == "inconclusive"
        assert result["baseline"] is None
        (gate,) = result["gates"]
        assert gate["candidate"] == 90.0
        assert [gate[field] for field in ("baseline", "delta", "min", "passed")] == [
            None,
            None,
            None,
            None,
        ]
        assert gate["reason"] == "baseline_required"
        self._matches_contract(payload)

    def test_a_gate_whose_candidate_has_no_result(
        self, sdk_client, project, user, score_template, pass_fail_template
    ):
        _make_run(project, "v1", _done(pass_fail_template, True), user)
        _make_run(project, "v2", _done(score_template, 0.9), user)

        response = _post(
            sdk_client,
            project_name=project.name,
            candidate_version="v2",
            gates=[{"eval_template": PASS_FAIL_TEMPLATE, "min": 50}],
        )

        assert response.status_code == status.HTTP_200_OK, response.content
        payload = response.json()
        (gate,) = payload["result"]["gates"]
        assert [
            gate[field]
            for field in ("candidate", "baseline", "delta", "max_drop", "passed")
        ] == [None, None, None, None, None]
        assert gate["min"] == 50
        self._matches_contract(payload)

    def test_a_decided_verdict_with_a_baseline_still_matches(
        self, sdk_client, project, user, score_template
    ):
        _make_run(project, "v1", _done(score_template, 0.9), user)
        _make_run(project, "v2", _done(score_template, 0.8), user)

        response = _post(
            sdk_client,
            project_name=project.name,
            candidate_version="v2",
            baseline_version="v1",
            gates=[{"eval_template": SCORE_TEMPLATE, "max_drop": 5}],
        )

        assert response.status_code == status.HTTP_200_OK, response.content
        payload = response.json()
        assert payload["result"]["verdict"] == "fail"
        assert payload["result"]["baseline"]["version"] == "v1"
        self._matches_contract(payload)

    def test_the_contract_refuses_a_null_reason(self):
        from sdk.serializers.contracts import SDKCICDVerdictResponseSerializer

        gate = {
            "eval_template": SCORE_TEMPLATE,
            "candidate": None,
            "baseline": None,
            "delta": None,
            "min": None,
            "max_drop": None,
            "passed": None,
            "reason": None,
        }
        payload = {
            "status": True,
            "result": {
                "message": "Verdict computed.",
                "status": "completed",
                "verdict": "inconclusive",
                "baseline": None,
                "gates": [gate],
            },
        }
        serializer = SDKCICDVerdictResponseSerializer(data=payload)
        assert not serializer.is_valid()


@pytest.mark.integration
@pytest.mark.api
class TestVerdictProcessing:
    def test_processing_and_polling_creates_nothing(
        self, sdk_client, project, user, score_template
    ):
        from model_hub.models.evaluation import Evaluation
        from tracer.models.eval_ci_cd import EvaluationResult, EvaluationRun

        _make_run(project, "v1", _done(score_template, 0.9), user)
        _make_run(
            project,
            "v2",
            _done(score_template, 0.9) + [(score_template, "pending", None)],
            user,
        )

        def counts():
            return (
                Evaluation.all_objects.count(),
                EvaluationResult.all_objects.count(),
                EvaluationRun.all_objects.count(),
            )

        before = counts()
        with (
            patch("sdk.utils.cicd_evaluations._handle_async_eval") as start_eval,
            patch("sdk.utils.cicd_evaluations.create_evaluation_run") as create_run,
        ):
            for _ in range(3):
                result = _result(
                    _post(
                        sdk_client,
                        project_name=project.name,
                        candidate_version="v2",
                        baseline_version="v1",
                        gates=[{"eval_template": SCORE_TEMPLATE, "min": 50}],
                    )
                )
                assert result["status"] == "processing"
                assert "verdict" not in result

        assert counts() == before
        start_eval.assert_not_called()
        create_run.assert_not_called()

    def test_processing_baseline_also_blocks_the_verdict(
        self, sdk_client, project, user, score_template
    ):
        _make_run(project, "v1", [(score_template, "processing", None)], user)
        _make_run(project, "v2", _done(score_template, 0.9), user)

        result = _result(
            _post(
                sdk_client,
                project_name=project.name,
                candidate_version="v2",
                baseline_version="v1",
                gates=[{"eval_template": SCORE_TEMPLATE, "max_drop": 5}],
            )
        )

        assert result["status"] == "processing"


@pytest.mark.integration
@pytest.mark.api
class TestVerdictTenancy:
    def _not_found_body(self, response):
        assert response.status_code == status.HTTP_404_NOT_FOUND, response.content
        return response.json()

    def test_unknown_project_and_version_share_one_404(
        self, sdk_client, project, user, score_template
    ):
        _make_run(project, "v1", _done(score_template, 0.9), user)
        gates = [{"eval_template": SCORE_TEMPLATE, "min": 50}]

        unknown_project = self._not_found_body(
            _post(
                sdk_client,
                project_name="no-such-project",
                candidate_version="v1",
                gates=gates,
            )
        )
        unknown_candidate = self._not_found_body(
            _post(
                sdk_client,
                project_name=project.name,
                candidate_version="v404",
                gates=gates,
            )
        )
        unknown_baseline = self._not_found_body(
            _post(
                sdk_client,
                project_name=project.name,
                candidate_version="v1",
                baseline_version="v404",
                gates=gates,
            )
        )

        assert unknown_project == unknown_candidate == unknown_baseline
        assert unknown_project["code"] == "not_found"

    def test_other_tenants_projects_are_404(
        self, sdk_client, organization, user, score_template
    ):
        from accounts.models import Organization
        from accounts.models.workspace import Workspace

        suffix = uuid.uuid4().hex[:8]
        shared_name = f"shared-verdict-project-{suffix}"
        gates = [{"eval_template": SCORE_TEMPLATE, "min": 0}]

        # Same name in another organization.
        other_org = Organization.objects.create(name=f"Other Org {suffix}")
        other_org_workspace = Workspace.no_workspace_objects.create(
            name=f"Other Org Workspace {suffix}",
            organization=other_org,
            is_default=True,
            is_active=True,
            created_by=user,
        )
        other_org_project = _make_project(other_org, other_org_workspace, shared_name)
        _make_run(other_org_project, "v1", _done(score_template, 0.9), user)

        # Same name in another, non-default workspace of the caller's org.
        sibling_workspace = Workspace.no_workspace_objects.create(
            name=f"Sibling Workspace {suffix}",
            organization=organization,
            is_default=False,
            is_active=True,
            created_by=user,
        )
        sibling_project = _make_project(organization, sibling_workspace, shared_name)
        _make_run(sibling_project, "v1", _done(score_template, 0.9), user)

        reference = self._not_found_body(
            _post(
                sdk_client,
                project_name=f"never-created-{suffix}",
                candidate_version="v1",
                gates=gates,
            )
        )
        cross_tenant = self._not_found_body(
            _post(
                sdk_client,
                project_name=shared_name,
                candidate_version="v1",
                gates=gates,
            )
        )

        assert cross_tenant == reference

        # Each tenant on its own: an org-only copy and a sibling-only copy.
        sibling_project.delete()
        assert (
            self._not_found_body(
                _post(
                    sdk_client,
                    project_name=shared_name,
                    candidate_version="v1",
                    gates=gates,
                )
            )
            == reference
        )

    def test_sibling_workspace_project_alone_is_404(
        self, sdk_client, organization, user, score_template
    ):
        from accounts.models.workspace import Workspace

        suffix = uuid.uuid4().hex[:8]
        sibling_workspace = Workspace.no_workspace_objects.create(
            name=f"Sibling Only Workspace {suffix}",
            organization=organization,
            is_default=False,
            is_active=True,
            created_by=user,
        )
        name = f"sibling-only-{suffix}"
        sibling_project = _make_project(organization, sibling_workspace, name)
        _make_run(sibling_project, "v1", _done(score_template, 0.9), user)

        response = _post(
            sdk_client,
            project_name=name,
            candidate_version="v1",
            gates=[{"eval_template": SCORE_TEMPLATE, "min": 0}],
        )

        assert response.status_code == status.HTTP_404_NOT_FOUND
        assert response.json()["message"] == "Project or version not found."


@pytest.mark.integration
@pytest.mark.api
class TestVerdictValidation:
    @pytest.fixture
    def seeded(self, project, user, score_template):
        _make_run(project, "v2", _done(score_template, 0.9), user)
        return project

    def _errors(self, response, code="invalid"):
        assert response.status_code == status.HTTP_400_BAD_REQUEST, response.content
        payload = response.json()
        assert payload["status"] is False
        assert payload["type"] == "validation_error"
        assert payload["code"] == code
        return payload["errors"]

    @pytest.mark.parametrize(
        "bad_value",
        [-1, 100.5, True, False, "50", None, [50], {"v": 50}],
    )
    @pytest.mark.parametrize("field", ["min", "max_drop"])
    def test_bad_gate_values(self, sdk_client, seeded, field, bad_value):
        errors = self._errors(
            _post(
                sdk_client,
                project_name=seeded.name,
                candidate_version="v2",
                gates=[{"eval_template": SCORE_TEMPLATE, field: bad_value}],
            )
        )
        assert any(key.startswith("gates.0") for key in errors), errors

    def test_nan_is_rejected(self, sdk_client, seeded):
        response = sdk_client.post(
            VERDICT_URL,
            data=json.dumps(
                {
                    "project_name": seeded.name,
                    "candidate_version": "v2",
                    "gates": [{"eval_template": SCORE_TEMPLATE, "min": "NAN"}],
                }
            ).replace('"NAN"', "NaN"),
            content_type="application/json",
        )
        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert response.json()["code"] == "parse_error"

    @pytest.mark.parametrize("huge", [10**400, -(10**400)])
    @pytest.mark.parametrize("field", ["min", "max_drop"])
    def test_a_huge_integer_is_a_400_not_a_500(self, sdk_client, seeded, field, huge):
        errors = self._errors(
            _post(
                sdk_client,
                project_name=seeded.name,
                candidate_version="v2",
                gates=[{"eval_template": SCORE_TEMPLATE, field: huge}],
            )
        )
        assert any(key.startswith("gates.0") for key in errors), errors

    def test_a_huge_integer_is_out_of_range_in_the_field(self):
        from sdk.serializers.contracts import SDKCICDVerdictGateSerializer

        serializer = SDKCICDVerdictGateSerializer(
            data={"eval_template": SCORE_TEMPLATE, "min": 10**400}
        )
        assert not serializer.is_valid()
        assert serializer.errors["min"] == ["Must be between 0 and 100."]

    def test_nan_float_is_rejected_by_the_field(self):
        from sdk.serializers.contracts import SDKCICDVerdictGateSerializer

        for value in (float("nan"), float("inf")):
            serializer = SDKCICDVerdictGateSerializer(
                data={"eval_template": SCORE_TEMPLATE, "min": value}
            )
            assert not serializer.is_valid()
            assert "min" in serializer.errors

    def test_bounds_are_inclusive(self, sdk_client, seeded):
        result = _result(
            _post(
                sdk_client,
                project_name=seeded.name,
                candidate_version="v2",
                gates=[
                    {"eval_template": SCORE_TEMPLATE, "min": 0},
                    {"eval_template": SCORE_TEMPLATE, "min": 100},
                ],
            )
        )
        assert [gate["passed"] for gate in result["gates"]] == [True, False]

    def test_more_than_50_gates(self, sdk_client, seeded):
        errors = self._errors(
            _post(
                sdk_client,
                project_name=seeded.name,
                candidate_version="v2",
                gates=[{"eval_template": SCORE_TEMPLATE, "min": 1}] * 51,
            )
        )
        assert "gates.non_field_errors" in errors

    def test_50_gates_are_accepted(self, sdk_client, seeded):
        result = _result(
            _post(
                sdk_client,
                project_name=seeded.name,
                candidate_version="v2",
                gates=[{"eval_template": SCORE_TEMPLATE, "min": 1}] * 50,
            )
        )
        assert len(result["gates"]) == 50

    def test_gate_with_neither_field(self, sdk_client, seeded):
        errors = self._errors(
            _post(
                sdk_client,
                project_name=seeded.name,
                candidate_version="v2",
                gates=[{"eval_template": SCORE_TEMPLATE}],
            )
        )
        assert "gates.0.non_field_errors" in errors

    def test_empty_gates(self, sdk_client, seeded):
        errors = self._errors(
            _post(
                sdk_client,
                project_name=seeded.name,
                candidate_version="v2",
                gates=[],
            )
        )
        assert "gates.non_field_errors" in errors

    def test_unknown_fields(self, sdk_client, seeded):
        top = self._errors(
            _post(
                sdk_client,
                project_name=seeded.name,
                candidate_version="v2",
                gates=[{"eval_template": SCORE_TEMPLATE, "min": 1}],
                threshold=5,
            )
        )
        assert top["threshold"] == ["Unknown field."]

        nested = self._errors(
            _post(
                sdk_client,
                project_name=seeded.name,
                candidate_version="v2",
                gates=[{"eval_template": SCORE_TEMPLATE, "min": 1, "minimum": 5}],
            )
        )
        assert nested["gates.0.minimum"] == ["Unknown field."]

    def test_missing_required_fields(self, sdk_client, seeded):
        errors = self._errors(_post(sdk_client, gates=[]))
        assert {"project_name", "candidate_version"} <= set(errors)

    def test_template_without_results_in_project(
        self, sdk_client, seeded, pass_fail_template
    ):
        errors = self._errors(
            _post(
                sdk_client,
                project_name=seeded.name,
                candidate_version="v2",
                gates=[
                    {"eval_template": SCORE_TEMPLATE, "min": 1},
                    {"eval_template": PASS_FAIL_TEMPLATE, "min": 1},
                ],
            ),
            code="eval_template_no_results",
        )
        assert list(errors) == ["gates.1.eval_template"]

    def test_choices_template_is_not_gateable(
        self, sdk_client, project, user, choices_template
    ):
        _make_run(project, "v2", _done(choices_template, ["a"]), user)

        errors = self._errors(
            _post(
                sdk_client,
                project_name=project.name,
                candidate_version="v2",
                gates=[{"eval_template": CHOICES_TEMPLATE, "min": 1}],
            ),
            code="eval_template_not_numeric",
        )
        assert list(errors) == ["gates.0.eval_template"]

    def test_unauthenticated(self, api_client):
        response = _post(
            api_client,
            project_name="p",
            candidate_version="v",
            gates=[{"eval_template": SCORE_TEMPLATE, "min": 1}],
        )
        assert response.status_code in (
            status.HTTP_401_UNAUTHORIZED,
            status.HTTP_403_FORBIDDEN,
        )


@pytest.mark.integration
@pytest.mark.api
class TestVerdictReadOnlyAccess:
    def test_view_is_exempt_from_the_workspace_write_check(self):
        from sdk.views.eval_ci_cd import CICDEvaluationsView, CICDEvaluationVerdictView

        assert getattr(CICDEvaluationVerdictView, "workspace_write_exempt", False)
        assert not getattr(CICDEvaluationsView, "workspace_write_exempt", False)

    def test_view_only_member_key_gets_a_verdict(
        self, api_client, api_key, project, user, score_template
    ):
        from accounts.models.workspace import WorkspaceMembership
        from tfc.constants.roles import OrganizationRoles

        _make_run(project, "v2", _done(score_template, 0.9), user)
        from accounts.models.organization_membership import OrganizationMembership

        WorkspaceMembership.objects.filter(user=user).update(
            role=OrganizationRoles.WORKSPACE_VIEWER, level=1
        )

        OrganizationMembership.no_workspace_objects.filter(user=user).update(
            role=OrganizationRoles.MEMBER_VIEW_ONLY, level=1
        )
        user.organization_role = OrganizationRoles.MEMBER_VIEW_ONLY
        user.save(update_fields=["organization_role"])
        api_client.credentials(
            HTTP_X_API_KEY=api_key.api_key, HTTP_X_SECRET_KEY=api_key.secret_key
        )

        result = _result(
            _post(
                api_client,
                project_name=project.name,
                candidate_version="v2",
                gates=[{"eval_template": SCORE_TEMPLATE, "min": 50}],
            )
        )
        assert result["verdict"] == "pass"


@pytest.mark.integration
@pytest.mark.api
class TestVerdictRateLimit:
    def test_carries_the_sdk_views_throttles(self):
        from sdk.views.eval_ci_cd import CICDEvaluationsView, CICDEvaluationVerdictView

        assert list(CICDEvaluationVerdictView().get_throttles()) == []
        assert [type(t) for t in CICDEvaluationVerdictView().get_throttles()] == [
            type(t) for t in CICDEvaluationsView().get_throttles()
        ]
        assert (
            CICDEvaluationVerdictView.throttle_classes
            == CICDEvaluationsView.throttle_classes
        )

    def test_org_rate_limit_middleware_covers_the_route(self):
        # tfc.settings.settings installs RateLimitMiddleware for every route
        # when ee.usage is present (the test settings trim MIDDLEWARE). The
        # route is not on its skip list, so an over-limit org gets a 429.
        pytest.importorskip("ee.usage.middleware.rate_limit")
        from django.http import HttpResponse
        from django.test import RequestFactory

        from ee.usage.middleware.rate_limit import (
            RATE_LIMIT_SKIP_PREFIXES,
            RateLimitMiddleware,
        )
        from ee.usage.services.rate_limiter import RateLimitResult

        assert not VERDICT_URL.startswith(RATE_LIMIT_SKIP_PREFIXES)

        request = RequestFactory().post(VERDICT_URL)
        request.user = MagicMock(is_authenticated=True)
        request.organization = MagicMock(id="org-verdict")
        middleware = RateLimitMiddleware(lambda _request: HttpResponse("OK"))

        with patch(
            "ee.usage.services.rate_limiter.RateLimiter.check",
            return_value=RateLimitResult(
                allowed=False, reason="Too many requests", retry_after=30
            ),
        ) as check:
            response = middleware(request)

        check.assert_called_once_with("org-verdict", "api")
        assert response.status_code == status.HTTP_429_TOO_MANY_REQUESTS
        assert response["Retry-After"] == "30"


@pytest.mark.integration
@pytest.mark.api
class TestMergeOutputTypes:
    """A name backed by templates of different output types is never gateable,
    whatever order the rows come back in."""

    @pytest.mark.parametrize(
        "pairs",
        [
            [("t", "score"), ("t", "choices"), ("t", "score")],
            [("t", "choices"), ("t", "score"), ("t", "score")],
            [("t", "score"), ("t", "score"), ("t", "choices")],
            [("t", "score"), ("t", "choices"), ("t", "choices"), ("t", "score")],
        ],
    )
    def test_a_mixed_name_maps_to_none_in_any_order(self, pairs):
        from sdk.utils.cicd_verdict import merge_output_types

        assert merge_output_types(pairs) == {"t": None}

    def test_a_name_with_one_type_keeps_it(self):
        from sdk.utils.cicd_verdict import merge_output_types

        assert merge_output_types(
            [("a", "score"), ("a", "score"), ("b", "Pass/Fail"), ("c", "choices")]
        ) == {"a": "score", "b": "Pass/Fail", "c": "choices"}

    def test_the_view_refuses_a_mixed_name(
        self, sdk_client, project, user, score_template
    ):
        _make_run(project, "v2", _done(score_template, 0.9), user)
        with patch(
            "sdk.views.eval_ci_cd.project_template_output_types",
            return_value={SCORE_TEMPLATE: None},
        ):
            response = _post(
                sdk_client,
                project_name=project.name,
                candidate_version="v2",
                gates=[{"eval_template": SCORE_TEMPLATE, "min": 1}],
            )
        assert response.status_code == status.HTTP_400_BAD_REQUEST, response.content
        assert response.json()["code"] == "eval_template_not_numeric"
