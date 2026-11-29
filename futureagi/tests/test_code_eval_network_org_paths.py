"""Code evals carry their organization to the code executor on every path, so
per-organization network settings hold for runs with no request context
(dataset, experiment, online/trace evals and simulations run in workers).

Every path reaches the executor through ``create_eval_instance``:
- tracer span/trace/session evals and the SDK go through ``runner.run_eval`` (R1);
- the playground, dataset evals, experiments and simulations go through
  ``EvaluationRunner._create_eval_instance`` (R2), directly or through
  ``run_eval_func``.
These tests drive both runners with a real code-eval template and read the
``network`` value the executor is asked for.
"""

import json
from types import SimpleNamespace

import pytest

from agentic_eval.core_evals.fi_utils import sandbox
from agentic_eval.core_evals.fi_utils.fi_code_execution import CODE_EVAL_ORG_KEY
from tfc.middleware.workspace_context import clear_workspace_context

CODE = "def evaluate(output, expected, **kwargs):\n    return output == expected\n"
OTHER_ORG = "00000000-0000-4000-8000-0000000000ab"


@pytest.fixture
def template(auth_client):
    from model_hub.models.evals_metric import EvalTemplate

    response = auth_client.post(
        "/model-hub/eval-templates/create-v2/",
        {
            "name": "network-org-path",
            "eval_type": "code",
            "code": CODE,
            "code_language": "python",
            "output_type": "pass_fail",
        },
        format="json",
    )
    assert response.status_code == 200, response.content
    return EvalTemplate.objects.get(id=response.data["result"]["id"])


@pytest.fixture
def executor(monkeypatch):
    """Answer for the code executor and record what each run asked it."""
    requests = []

    class _Answer:
        def __init__(self, network):
            self.network = network

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def read(self, limit):
            return json.dumps(
                {"status": "success", "data": True, "network": self.network}
            ).encode()

    def urlopen(request, timeout):
        body = json.loads(request.data)
        requests.append(body)
        return _Answer(body["network"])

    monkeypatch.setattr(sandbox, "CODE_EXECUTOR_URL", "http://executor.test")
    monkeypatch.setattr(sandbox.urllib.request, "urlopen", urlopen)
    clear_workspace_context()  # no request context, as in a worker
    return requests


def _network_off_except(settings, org_id):
    settings.CODE_EVAL_NETWORK = False
    settings.CODE_EVAL_NETWORK_ENABLED_ORGS = str(org_id)
    settings.CODE_EVAL_NETWORK_DISABLED_ORGS = ""


def _run_r1(template, organization_id):
    from evaluations.engine.runner import EvalRequest, run_eval

    run_eval(
        EvalRequest(
            eval_template=template,
            inputs={"output": "a", "expected": "a"},
            organization_id=organization_id,
        )
    )


def _run_r2(template, organization_id=None, dataset_org=None):
    from evaluations.engine.registry import get_eval_class
    from model_hub.views.eval_runner import EvaluationRunner

    # As the playground and dataset preview build it: no stored metric to load.
    runner = EvaluationRunner(None, organization_id=organization_id, format_output=True)
    runner.eval_template = template
    runner.eval_class = get_eval_class("CustomCodeEval")
    if dataset_org is not None:
        runner.dataset = SimpleNamespace(organization_id=dataset_org, workspace_id=None)
    instance, _ = runner._create_eval_instance(config={})
    instance.run(output="a", expected="a")


@pytest.mark.django_db
class TestOrganizationReachesTheExecutor:
    def test_r1_tracer_and_sdk_evals_allow_listed_org_keeps_network(
        self, settings, template, executor, user
    ):
        _network_off_except(settings, user.organization_id)
        _run_r1(template, str(user.organization_id))
        assert [r["network"] for r in executor] == [True]

    def test_r1_non_listed_org_gets_no_network(
        self, settings, template, executor, user
    ):
        _network_off_except(settings, user.organization_id)
        _run_r1(template, OTHER_ORG)
        assert [r["network"] for r in executor] == [False]

    def test_r2_playground_and_simulate_runner_org(
        self, settings, template, executor, user
    ):
        _network_off_except(settings, user.organization_id)
        _run_r2(template, organization_id=str(user.organization_id))
        assert [r["network"] for r in executor] == [True]

    def test_r2_dataset_and_experiment_runs_use_the_dataset_org(
        self, settings, template, executor, user
    ):
        # Dataset and experiment runners are built without an org and take the
        # dataset's (EvaluationRunner._create_eval_instance).
        _network_off_except(settings, user.organization_id)
        _run_r2(template, organization_id=None, dataset_org=user.organization_id)
        _run_r2(template, organization_id=None, dataset_org=OTHER_ORG)
        assert [r["network"] for r in executor] == [True, False]

    def test_disabled_list_wins_with_the_default_on(
        self, settings, template, executor, user
    ):
        settings.CODE_EVAL_NETWORK = True
        settings.CODE_EVAL_NETWORK_ENABLED_ORGS = ""
        settings.CODE_EVAL_NETWORK_DISABLED_ORGS = str(user.organization_id)
        _run_r1(template, str(user.organization_id))
        _run_r2(template, organization_id=str(user.organization_id))
        assert [r["network"] for r in executor] == [False, False]

    def test_the_org_never_reaches_the_users_code(self, template, executor, user):
        _run_r1(template, str(user.organization_id))
        [request] = executor
        assert CODE_EVAL_ORG_KEY not in request["input_data"]
        assert str(user.organization_id) not in json.dumps(request["input_data"])

    def test_create_eval_instance_falls_back_to_the_template_org(self, template, user):
        from evaluations.engine.instance import create_eval_instance
        from evaluations.engine.registry import get_eval_class

        instance, _ = create_eval_instance(
            eval_class=get_eval_class("CustomCodeEval"), eval_template=template
        )
        assert instance._function_arguments[CODE_EVAL_ORG_KEY] == str(
            template.organization_id
        )


@pytest.mark.django_db
class TestTheOrganizationCannotBeSupplied:
    """Only the organization the run belongs to counts; a template's stored
    config, a run's inputs and the template API cannot set it."""

    def test_a_template_config_naming_an_allowed_org_is_ignored(
        self, settings, template, executor, user
    ):
        _network_off_except(settings, user.organization_id)
        template.config = {
            **template.config,
            "organization_id": str(user.organization_id),
            CODE_EVAL_ORG_KEY: str(user.organization_id),
        }
        template.save(update_fields=["config"])

        _run_r1(template, OTHER_ORG)
        _run_r2(template, organization_id=OTHER_ORG)

        assert [r["network"] for r in executor] == [False, False]

    def test_a_run_input_naming_an_allowed_org_is_ignored(
        self, settings, template, executor, user
    ):
        from evaluations.engine.runner import EvalRequest, run_eval

        _network_off_except(settings, user.organization_id)
        run_eval(
            EvalRequest(
                eval_template=template,
                inputs={
                    "output": "a",
                    "expected": "a",
                    CODE_EVAL_ORG_KEY: str(user.organization_id),
                },
                organization_id=OTHER_ORG,
            )
        )

        [request] = executor
        assert request["network"] is False
        assert CODE_EVAL_ORG_KEY not in request["input_data"]

    def test_the_template_api_rejects_the_reserved_key(self, auth_client, template):
        create = auth_client.post(
            "/model-hub/eval-templates/create-v2/",
            {
                "name": "spoof",
                "eval_type": "code",
                "code": CODE,
                "code_language": "python",
                CODE_EVAL_ORG_KEY: OTHER_ORG,
            },
            format="json",
        )
        update = auth_client.put(
            f"/model-hub/eval-templates/{template.id}/update/",
            {CODE_EVAL_ORG_KEY: OTHER_ORG},
            format="json",
        )
        assert create.status_code == 400
        assert update.status_code in (400, 405)
        template.refresh_from_db()
        assert CODE_EVAL_ORG_KEY not in template.config


@pytest.mark.django_db
def test_the_organization_is_not_logged_with_the_eval_config(template, user):
    from evaluations.engine.instance import create_eval_instance
    from evaluations.engine.registry import get_eval_class

    instance, _ = create_eval_instance(
        eval_class=get_eval_class("CustomCodeEval"),
        eval_template=template,
        organization_id=str(user.organization_id),
    )
    assert instance._function_arguments[CODE_EVAL_ORG_KEY] == str(user.organization_id)
    assert CODE_EVAL_ORG_KEY not in (instance.to_config() or {})
    assert str(user.organization_id) not in json.dumps(instance.to_config() or {})


@pytest.mark.django_db
def test_a_background_evaluation_run_keeps_its_orgs_network_setting(
    settings, template, executor, user, workspace, monkeypatch
):
    """The worker path itself: the SDK evaluation activity, with no request
    context, runs an allow-listed org's code eval with network and a
    non-listed org's without."""
    from model_hub.models.evaluation import Evaluation
    from tfc.temporal.evaluations import activities
    from tfc.temporal.evaluations.activities import _run_single_evaluation_sync

    # The activity drops stale worker connections first; inside the test's
    # transaction that would close the test connection itself.
    monkeypatch.setattr(activities, "close_old_connections", lambda: None)
    _network_off_except(settings, user.organization_id)
    evaluation = Evaluation.objects.create(
        user=user,
        organization=user.organization,
        workspace=workspace,
        eval_template=template,
        input_data={"output": "a", "expected": "a"},
        eval_config={},
    )

    _run_single_evaluation_sync(str(evaluation.id))
    settings.CODE_EVAL_NETWORK_ENABLED_ORGS = OTHER_ORG
    _run_single_evaluation_sync(str(evaluation.id))

    assert [r["network"] for r in executor] == [True, False]
