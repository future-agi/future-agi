"""A test run of an unsaved Function evaluation runs what the request holds.

Without a ``template_id`` the request names no saved evaluation. Its own code runs,
or its own settings with the rules of a built-in function.
"""

from unittest import mock

import pytest

from accounts.models.workspace import Workspace
from agentic_eval.core_evals.fi_utils.sandbox import SandboxResponse
from model_hub.models.choices import OwnerChoices
from model_hub.models.evals_metric import EvalTemplate

pytestmark = pytest.mark.django_db

TEST_EVALUATION = "/model-hub/test-evaluation/"
SAVED_CODE = "def evaluate(output, **kwargs):\n    return False\n"
CALLERS_CODE = "def evaluate(output, **kwargs):\n    return True\n"


@pytest.fixture
def sibling_workspace(organization, user):
    return Workspace.no_workspace_objects.create(
        name="Sibling workspace",
        organization=organization,
        created_by=user,
        is_default=False,
        is_active=True,
    )


@pytest.fixture
def run_eval_func():
    with (
        mock.patch("tfc.ee_gates.ee_model_gate_for_template", return_value=None),
        mock.patch(
            "model_hub.views.separate_evals.run_eval_func",
            return_value={"output": "Passed", "reason": "Grounded."},
        ) as run,
    ):
        yield run


def saved_evaluation(name, workspace, *, owner=OwnerChoices.USER, **config):
    return EvalTemplate.no_workspace_objects.create(
        name=name,
        organization=workspace.organization,
        workspace=workspace,
        owner=owner.value,
        eval_type="code",
        visible_ui=True,
        config={"output": "Pass/Fail", "required_keys": ["output"], **config},
    )


def unsaved(config, eval_type_id="CustomCodeEval"):
    return {
        "name": "try-my-check",
        "template_type": "Function",
        "eval_type_id": eval_type_id,
        "model": "",
        "output_type": "Pass/Fail",
        "required_keys": ["output"],
        "config": {"mapping": {"output": "hello"}, **config},
    }


@pytest.mark.parametrize("own_workspace", [True, False], ids=["own", "sibling"])
@pytest.mark.parametrize(
    "config",
    [{"config": {"code": CALLERS_CODE}}, {"code": CALLERS_CODE}],
    ids=["nested", "flat"],
)
def test_the_code_of_the_request_runs(
    auth_client, workspace, sibling_workspace, own_workspace, config
):
    saved_evaluation(
        "saved-check",
        workspace if own_workspace else sibling_workspace,
        eval_type_id="CustomCodeEval",
        code=SAVED_CODE,
    )
    seen = []

    def execute(self, *args, **kwargs):
        seen.append(self.code)
        return SandboxResponse(
            {"status": "success", "data": True}, actual_language="python"
        )

    with mock.patch(
        "agentic_eval.core_evals.fi_evals.function.functions.CodeExecution.execute",
        execute,
    ):
        response = auth_client.post(TEST_EVALUATION, unsaved(config), format="json")

    assert response.status_code == 200, response.json()
    assert response.json()["result"]["output"] == "Passed"
    assert [code.strip() for code in seen] == [CALLERS_CODE.strip()]


@pytest.mark.parametrize("code", [None, "", "  \n"], ids=["none", "empty", "blank"])
def test_a_code_evaluation_without_code_runs_nothing(
    auth_client, sibling_workspace, run_eval_func, code
):
    saved_evaluation(
        "saved-check",
        sibling_workspace,
        eval_type_id="CustomCodeEval",
        code=SAVED_CODE,
    )
    config = {"config": {} if code is None else {"code": code}}

    response = auth_client.post(TEST_EVALUATION, unsaved(config), format="json")

    assert response.status_code == 400
    assert "template_id" in str(response.json())
    run_eval_func.assert_not_called()


@pytest.mark.parametrize("owner", [OwnerChoices.USER, OwnerChoices.SYSTEM])
def test_a_built_in_function_takes_no_rules_from_a_saved_evaluation(
    auth_client, sibling_workspace, run_eval_func, owner
):
    """The model's default owner is "system", so the owner alone proves nothing."""
    saved = saved_evaluation(
        "saved-contains", sibling_workspace, owner=owner, eval_type_id="Contains"
    )

    response = auth_client.post(
        TEST_EVALUATION,
        unsaved({"config": {"keyword": "hello"}}, eval_type_id="Contains"),
        format="json",
    )

    assert response.status_code == 200, response.json()
    assert run_eval_func.call_args.args[2].id != saved.id


def test_a_built_in_function_is_still_found_by_its_type(auth_client, run_eval_func):
    built_in = EvalTemplate.no_workspace_objects.create(
        name="built-in-word-count",
        owner=OwnerChoices.SYSTEM.value,
        eval_type="code",
        config={
            "output": "Pass/Fail",
            "required_keys": ["output"],
            "eval_type_id": "BuiltInWordCountFixture",
            "function_params_schema": {
                "min_words": {"type": "integer", "default": None, "nullable": True}
            },
        },
    )
    # The test context fills in its own scope. A built-in belongs to nobody.
    EvalTemplate.no_workspace_objects.filter(pk=built_in.pk).update(
        organization=None, workspace=None
    )

    response = auth_client.post(
        TEST_EVALUATION,
        unsaved({"config": {}}, eval_type_id="BuiltInWordCountFixture"),
        format="json",
    )

    assert response.status_code == 200, response.json()
    assert run_eval_func.call_args.args[2].id == built_in.id
