"""A configuration whose model fields disagree is refused, not built.

An ordinary evaluator (agent, custom prompt, FutureAGI) is never handed a
decision model. When the model column names a decision model and the
configuration names an ordinary one, the engine raises a typed error with its
own code instead of building an evaluator on either. Every test resolves the
template's version with the real resolver, on saved templates.
"""

import inspect
import re
import uuid
from unittest.mock import Mock, patch

import pytest

pytest.importorskip("ee.decisions.errors")

from ee.decisions.errors import DecisionMappingError  # noqa: E402
from evaluations.decision_models import is_decision_model  # noqa: E402
from evaluations.engine import instance  # noqa: E402
from evaluations.engine.instance import create_eval_instance  # noqa: E402
from model_hub.models.choices import OwnerChoices  # noqa: E402
from model_hub.models.evals_metric import (  # noqa: E402
    EvalTemplate,
    EvalTemplateVersion,
)
from tfc.capabilities.errors import CapabilityDenied  # noqa: E402
from tfc.ee_gates import JEV_MODEL_IDS  # noqa: E402

pytestmark = [pytest.mark.requires_ee, pytest.mark.django_db]

ORDINARY = "gpt-4o"
DECISION_MODELS = ["jev-1.14.0", "decision/openai/gpt-6-luna"]
CODE = "DECISION_MODEL_CONFLICT"


def saved_template(organization, workspace, eval_type, *, version=None, **fields):
    config = {
        "eval_type_id": eval_type,
        "rule_prompt": "Judge {{input}}",
        "output": "Pass/Fail",
        "required_keys": ["input"],
        **fields.pop("config", {}),
    }
    template = EvalTemplate.objects.create(
        name=f"model-fields-{eval_type.lower()}-{uuid.uuid4().hex[:8]}",
        organization=organization,
        workspace=workspace,
        owner=fields.pop("owner", OwnerChoices.USER.value),
        config=config,
        **fields,
    )
    if version is not None:
        EvalTemplateVersion.objects.create_version(
            eval_template=template,
            config_snapshot=dict(config),
            model=version,
            organization=organization,
            workspace=workspace,
        )
    return template


def build(template, **kwargs):
    eval_class = Mock(name="evaluator class")
    instance_, _ = create_eval_instance(eval_class, template, **kwargs)
    return eval_class, instance_


def refused(exc_info):
    assert exc_info.value.code == CODE
    assert exc_info.value.field == "model"


# --- refused -----------------------------------------------------------------


@pytest.mark.parametrize(
    "version", [None, ""], ids=["no version", "version model empty"]
)
@pytest.mark.parametrize("decision_model", DECISION_MODELS)
def test_agent_evaluator_with_disagreeing_model_fields_is_refused(
    organization, workspace, decision_model, version
):
    template = saved_template(
        organization,
        workspace,
        "AgentEvaluator",
        version=version,
        config={"model": ORDINARY, "agent_mode": "quick"},
    )
    eval_class = Mock(name="AgentEvaluator")
    with pytest.raises(DecisionMappingError) as exc_info:
        create_eval_instance(
            eval_class,
            template,
            model=decision_model,
            runtime_config={"model": ORDINARY},
        )
    refused(exc_info)
    eval_class.assert_not_called()


@pytest.mark.parametrize("decision_model", DECISION_MODELS)
def test_custom_prompt_evaluator_with_disagreeing_model_fields_is_refused_before_a_key_lookup(
    organization, workspace, decision_model
):
    template = saved_template(
        organization, workspace, "CustomPromptEvaluator", config={"model": ORDINARY}
    )
    eval_class = Mock(name="CustomPromptEvaluator")
    with (
        patch(
            "evaluations.engine.instance._get_credentials",
            side_effect=AssertionError("a key was looked up"),
        ),
        pytest.raises(DecisionMappingError) as exc_info,
    ):
        create_eval_instance(
            eval_class,
            template,
            model=decision_model,
            runtime_config={"model": ORDINARY},
        )
    refused(exc_info)
    eval_class.assert_not_called()


@pytest.mark.parametrize("decision_model", DECISION_MODELS)
def test_futureagi_template_whose_model_column_disagrees_is_refused_before_the_mapping(
    organization, workspace, decision_model
):
    template = saved_template(
        organization,
        workspace,
        "DeterministicEvaluator",
        model=decision_model,
    )
    eval_class = Mock(name="DeterministicEvaluator")
    with (
        patch(
            "evaluations.engine.instance._get_futureagi_model_config",
            side_effect=AssertionError("the model was mapped"),
        ),
        pytest.raises(DecisionMappingError) as exc_info,
    ):
        create_eval_instance(
            eval_class, template, model="turing_large", is_futureagi=True
        )
    refused(exc_info)
    eval_class.assert_not_called()


def test_a_finished_config_that_names_a_decision_model_is_refused(
    organization, workspace
):
    # A function eval whose stored config is used whole.
    template = saved_template(
        organization,
        workspace,
        "SomeFunctionEval",
        config={"function_eval": True, "config": {"model": "jev-1.14.0"}},
    )
    eval_class = Mock(name="function evaluator")
    with pytest.raises(DecisionMappingError) as exc_info:
        create_eval_instance(eval_class, template, model=ORDINARY)
    refused(exc_info)
    eval_class.assert_not_called()


def test_disagreeing_model_fields_without_decision_code_are_refused_as_unavailable(
    organization, workspace
):
    template = saved_template(
        organization,
        workspace,
        "AgentEvaluator",
        config={"model": ORDINARY, "agent_mode": "quick"},
    )
    eval_class = Mock(name="AgentEvaluator")
    with (
        patch("tfc.ee_gates.jev_available", return_value=False),
        pytest.raises(CapabilityDenied),
    ):
        create_eval_instance(
            eval_class,
            template,
            model="jev-1.14.0",
            runtime_config={"model": ORDINARY},
        )
    eval_class.assert_not_called()


# --- unchanged ---------------------------------------------------------------


def test_every_jev_id_is_a_decision_model_in_the_catalog():
    assert [m for m in JEV_MODEL_IDS if not is_decision_model(m)] == []


def test_agreeing_ordinary_model_fields_build_the_evaluator_on_that_model(
    organization, workspace
):
    template = saved_template(
        organization,
        workspace,
        "AgentEvaluator",
        config={"model": ORDINARY, "agent_mode": "quick"},
    )
    eval_class, _ = build(template, model=ORDINARY, runtime_config={"model": ORDINARY})
    assert eval_class.call_args.kwargs["model"] == ORDINARY


def test_a_template_setting_with_a_decision_model_still_builds_on_the_configured_model(
    organization, workspace
):
    template = saved_template(
        organization,
        workspace,
        "AgentEvaluator",
        config={"model": "jev-1.14.0", "agent_mode": "quick"},
    )
    eval_class, _ = build(
        template,
        model=ORDINARY,
        runtime_config={"run_config": {"model": ORDINARY}},
    )
    assert eval_class.call_args.kwargs["model"] == ORDINARY


def test_a_configured_decision_model_still_builds_the_decision_evaluator(
    organization, workspace
):
    from ee.evals.llm.jev_evaluator.evaluator import JevEvaluator

    template = saved_template(
        organization, workspace, "CustomPromptEvaluator", config={"model": ORDINARY}
    )
    with (
        patch(
            "evaluations.engine.instance._get_typesafe_api_key",
            return_value="org-key",
        ),
        patch("tfc.capabilities.service.check_or_raise"),
    ):
        _, built = build(
            template,
            model="jev-1.14.0",
            runtime_config={"run_config": {"model": "jev-1.14.0"}},
        )
    assert isinstance(built, JevEvaluator)


# --- every branch that picks a model is placed --------------------------------

# Each branch of the preparation, and whether it picks the model an evaluator
# is given. A new branch fails here until it is added, with its pick checked.
BRANCHES = {
    "CustomCodeEval": False,
    "AgentEvaluator": True,
    "CustomPromptEvaluator": True,
    "is_futureagi": True,
}


def _branches(source):
    names = re.findall(r'eval_type_id == "(\w+)"', source)
    if re.search(r"^\s*if is_futureagi:", source, re.M):
        names.append("is_futureagi")
    return names


def _branch_body(source, name):
    marker = (
        "if is_futureagi:" if name == "is_futureagi" else f'eval_type_id == "{name}"'
    )
    start = source.index(marker)
    following = [
        source.index(m, start + len(marker))
        for m in ('eval_type_id == "', "if is_futureagi:")
        if m in source[start + len(marker) :]
    ]
    return source[start : min(following) if following else len(source)]


def test_every_branch_of_the_preparation_is_placed():
    source = inspect.getsource(instance.prepare_eval_config)
    assert sorted(_branches(source)) == sorted(BRANCHES)
    futureagi = inspect.getsource(instance._prepare_futureagi_config)
    for name, picks in BRANCHES.items():
        body = futureagi if name == "is_futureagi" else _branch_body(source, name)
        assert ("refuse_decision_model(" in body) is picks, name
