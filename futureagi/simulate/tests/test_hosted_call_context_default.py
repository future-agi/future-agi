"""Any eval a person adds to a harness environment's run gets each hosted call's context by default.

The add endpoint the environment page uses, an eval group applied to the run, and an add by name all turn
`data_injection.call_context` on, unless the request chose its data injection itself (ticked or unticked).
A run test no harness environment owns, and any binding that already exists, are left as they were.
"""

from __future__ import annotations

import pytest

from model_hub.models.eval_groups import EvalGroup
from model_hub.services.eval_group import apply_eval_group_to_simulate
from simulate.models import SimulateEvalConfig
from simulate.services.harness_evals import add_selected_eval, with_hosted_call_context

from . import test_harness_environment_evals as _env_evals
from .test_harness_binding_call_context import _run_test

# Re-bound so pytest registers the fixtures, as test_harness_person_evals does.
env_client = _env_evals.env_client
environment = _env_evals.environment
_template = _env_evals._template

pytestmark = [pytest.mark.integration]


def _add(client, environment, workspace, template, *, name, config):
    return client.post(
        f"/simulate/run-tests/{environment.run_test_id}/eval-configs/",
        {
            "evaluations_config": [
                {
                    "template_id": str(template.id),
                    "name": name,
                    "mapping": {"output": "call.transcript"},
                    "config": config,
                    "error_localizer": False,
                    "filters": [],
                }
            ]
        },
        format="json",
        HTTP_X_WORKSPACE_ID=str(workspace.id),
    )


def _bound(environment, name):
    return SimulateEvalConfig.objects.get(
        run_test_id=environment.run_test_id, name=name
    )


@pytest.mark.django_db
def test_an_eval_added_without_a_choice_gets_the_call_context(
    env_client, environment, workspace
):
    template = _template("person_check", ["output"], tags=())

    response = _add(
        env_client, environment, workspace, template, name="mine", config={}
    )

    assert response.status_code == 201, response.content
    assert _bound(environment, "mine").config["data_injection"] == {
        "call_context": True
    }
    template.refresh_from_db()
    assert "data_injection" not in (template.config or {})


@pytest.mark.django_db
def test_an_unticked_call_context_stays_off(env_client, environment, workspace):
    template = _template("person_check", ["output"], tags=())
    unticked = {"run_config": {"data_injection": {"variables_only": True}}}

    response = _add(
        env_client, environment, workspace, template, name="mine", config=unticked
    )

    assert response.status_code == 201, response.content
    config = _bound(environment, "mine").config
    assert config["run_config"]["data_injection"] == {"variables_only": True}
    assert "data_injection" not in config


@pytest.mark.django_db
def test_a_ticked_call_context_is_stored_as_sent(env_client, environment, workspace):
    template = _template("person_check", ["output"], tags=())
    ticked = {
        "run_config": {"data_injection": {"call_context": True, "full_row": True}}
    }

    response = _add(
        env_client, environment, workspace, template, name="mine", config=ticked
    )

    assert response.status_code == 201, response.content
    config = _bound(environment, "mine").config
    assert config["run_config"]["data_injection"] == {
        "call_context": True,
        "full_row": True,
    }
    assert "data_injection" not in config


@pytest.mark.django_db
def test_adding_an_eval_leaves_the_bindings_already_there_unchanged(
    env_client, environment, workspace
):
    first = _template("first_check", ["output"], tags=())
    second = _template("second_check", ["output"], tags=())
    unticked = {"run_config": {"data_injection": {"variables_only": True}}}
    _add(env_client, environment, workspace, first, name="first", config=unticked)
    before = dict(_bound(environment, "first").config)

    _add(env_client, environment, workspace, second, name="second", config={})

    assert _bound(environment, "first").config == before


@pytest.mark.django_db
def test_an_eval_group_applied_to_a_harness_run_gets_the_call_context(
    environment, user, workspace
):
    template = _template("grouped_check", ["output"], tags=())
    group = EvalGroup.objects.create(
        name="my group",
        organization=user.organization,
        workspace=workspace,
        created_by=user,
    )
    group.eval_templates.add(template)

    apply_eval_group_to_simulate(
        group,
        {"simulate_id": str(environment.run_test_id)},
        {"output": "call.transcript"},
        user,
        [],
        workspace,
        {},
    )

    (config,) = SimulateEvalConfig.objects.filter(
        run_test_id=environment.run_test_id, eval_group=group
    )
    assert config.config["data_injection"] == {"call_context": True}


@pytest.mark.django_db
def test_an_eval_added_by_name_gets_the_call_context(
    organization, workspace, environment
):
    _template("no_misselling", ["conversation"], tags=("Conversation",))

    config = add_selected_eval(environment.run_test, "no_misselling", "voice")

    assert config.config["data_injection"] == {"call_context": True}


@pytest.mark.django_db
def test_a_run_test_no_harness_environment_owns_is_unchanged(organization, workspace):
    run_test = _run_test(organization, workspace, "not-hosted")

    assert with_hosted_call_context(run_test.id, {"params": {}}) == {"params": {}}
