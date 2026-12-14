"""Bindings made on a harness environment's run turn `data_injection.call_context` on.

The harness's picks and a person's add by name both pass the flag; a live binding and the eval template
itself are never changed. The flag goes in `run_config.data_injection`, the one place the judge reads a
binding's data injection, on top of the data injection the eval would otherwise run with.
"""

import pytest

from simulate.services import harness_evals
from simulate.services.harness_evals import (
    bind_eval_config,
    create_selected_eval_configs,
)
from simulate.tests.test_hosted_harness_eval_selection import _template

pytestmark = [pytest.mark.integration]


def _run_test(organization, workspace, name, modality="voice"):
    from simulate.services.alk_simulate_ingestion import provision_alk_sim_run_test

    run_test, _scenarios, _agent = provision_alk_sim_run_test(
        organization,
        workspace=workspace,
        name=name,
        personas=[{"name": "Customer", "situation": "Asks", "outcome": "Answered"}],
        modality=modality,
    )
    return run_test


@pytest.mark.django_db
def test_the_harness_s_own_selection_turns_call_context_on(organization, workspace):
    template = _template(
        "conversation_coherence", ["conversation"], tags=("Agents",), eval_type="agent"
    )
    run_test = _run_test(organization, workspace, "harness-own")

    [config] = create_selected_eval_configs(
        run_test, ["conversation_coherence"], "voice"
    )

    assert config.config["run_config"]["data_injection"] == {"call_context": True}
    assert config.config["required_keys"] == ["conversation"]
    template.refresh_from_db()
    assert "data_injection" not in template.config


@pytest.mark.django_db
def test_the_flag_goes_where_the_reader_looks_first(organization, workspace):
    template = _template(
        "conversation_coherence", ["conversation"], tags=("Agents",), eval_type="agent"
    )
    template.config = {
        "required_keys": ["conversation"],
        "run_config": {"data_injection": {"full_row": True}},
    }
    template.save(update_fields=["config"])
    run_test = _run_test(organization, workspace, "nested")

    config = bind_eval_config(run_test, template, {"conversation": "transcript"})

    assert config.config["run_config"]["data_injection"] == {
        "full_row": True,
        "call_context": True,
    }
    assert "data_injection" not in config.config


@pytest.mark.django_db
def test_the_template_s_own_data_injection_is_kept_with_call_context_on(
    organization, workspace
):
    template = _template(
        "conversation_coherence", ["conversation"], tags=("Agents",), eval_type="agent"
    )
    template.config = {
        "required_keys": ["conversation"],
        "data_injection": {"full_row": True, "call_context": False},
    }
    template.save(update_fields=["config"])
    run_test = _run_test(organization, workspace, "template-flags")

    config = bind_eval_config(run_test, template, {"conversation": "transcript"})

    assert config.config["run_config"]["data_injection"] == {
        "full_row": True,
        "call_context": True,
    }
    template.refresh_from_db()
    assert template.config["data_injection"] == {
        "full_row": True,
        "call_context": False,
    }


@pytest.mark.django_db
def test_a_revived_harness_binding_keeps_the_flag(organization, workspace):
    template = _template(
        "conversation_coherence", ["conversation"], tags=("Agents",), eval_type="agent"
    )
    run_test = _run_test(organization, workspace, "revived")
    first = bind_eval_config(run_test, template, {"conversation": "transcript"})
    first.delete()

    again = bind_eval_config(run_test, template, {"conversation": "transcript"})

    assert again.id == first.id
    assert again.config["run_config"]["data_injection"] == {"call_context": True}


@pytest.mark.django_db
def test_the_harness_choosing_an_eval_a_person_bound_leaves_it_unchanged(
    organization, workspace
):
    # A person's eval and the harness's pick of the same template share one binding row. A live binding keeps
    # the config it was saved with (here the person unticked the call context) when the harness picks the
    # same eval afterwards.
    template = _template(
        "conversation_coherence", ["conversation"], tags=("Agents",), eval_type="agent"
    )
    run_test = _run_test(organization, workspace, "chosen-again")
    before = harness_evals.add_selected_eval(
        run_test, "conversation_coherence", "voice"
    )
    before.config = {
        **{k: v for k, v in before.config.items() if k != "run_config"},
        "threshold": 0.7,
    }
    before.save(update_fields=["config"])
    kept = (dict(before.config), dict(before.mapping))

    again = bind_eval_config(run_test, template, {"conversation": "other"})

    again.refresh_from_db()
    assert again.id == before.id
    assert (again.config, again.mapping) == kept
    assert "run_config" not in again.config


@pytest.mark.django_db
def test_a_person_adding_an_eval_by_name_binds_with_the_flag(organization, workspace):
    _template(
        "no_misselling", ["conversation"], tags=("Conversation",), eval_type="agent"
    )
    run_test = _run_test(organization, workspace, "person-adds")

    config = harness_evals.add_selected_eval(run_test, "no_misselling", "voice")

    assert config.config["run_config"]["data_injection"] == {"call_context": True}


@pytest.mark.django_db
@pytest.mark.parametrize(
    "eval_type, model", [("code", None), ("llm", None), ("agent", "jev-latest")]
)
def test_the_harness_binds_an_eval_that_takes_no_call_context_as_on_dev(
    organization, workspace, eval_type, model
):
    template = _template("plain_check", ["conversation"], tags=(), eval_type=eval_type)
    template.model = model
    template.save(update_fields=["model"])
    run_test = _run_test(organization, workspace, f"plain-{eval_type}")

    config = bind_eval_config(run_test, template, {"conversation": "transcript"})

    assert config.config == template.config
