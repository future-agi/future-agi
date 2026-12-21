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
from django.test import override_settings

from evaluations.decision_models import is_decision_model
from evaluations.engine import instance
from evaluations.engine.instance import create_eval_instance
from model_hub.models.choices import OwnerChoices
from model_hub.models.evals_metric import EvalTemplate, EvalTemplateVersion
from tfc.capabilities.errors import CapabilityDenied
from tfc.ee_gates import JEV_MODEL_IDS

pytestmark = [pytest.mark.requires_ee, pytest.mark.django_db]

ORDINARY = "gpt-4o"
DECISION_MODELS = ["jev-1.14.0", "decision/openai/gpt-6-luna"]
# Prefixed like a decision model, but not in the decision catalogue.
PREFIXED_ONLY = ["jev-9.9.9", "decision/nowhere/model"]
CODE = "DECISION_MODEL_CONFLICT"


@pytest.fixture
def resolutions():
    """What the real version resolver returned, call by call."""
    seen = []
    real = instance.resolve_version

    def record(*args, **kwargs):
        resolved = real(*args, **kwargs)
        seen.append(resolved)
        return resolved

    with patch("evaluations.engine.instance.resolve_version", side_effect=record):
        yield seen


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


def conflict_error():
    """The typed error the refusal raises (enterprise code only)."""
    return pytest.importorskip("ee.decisions.errors").DecisionMappingError


def refused(exc_info):
    assert exc_info.value.code == CODE
    assert exc_info.value.field == "model"


# --- refused -----------------------------------------------------------------


@pytest.mark.parametrize("enabled", [0, 1])
@pytest.mark.parametrize(
    "version", [None, ""], ids=["no version", "version model empty"]
)
@pytest.mark.parametrize("decision_model", DECISION_MODELS)
def test_agent_evaluator_with_disagreeing_model_fields_is_refused(
    organization, workspace, decision_model, version, enabled, resolutions
):
    template = saved_template(
        organization,
        workspace,
        "AgentEvaluator",
        version=version,
        config={"model": ORDINARY, "agent_mode": "quick"},
    )
    eval_class = Mock(name="AgentEvaluator")
    with (
        override_settings(EVAL_BUILD_FROM_VERSION_ENABLED=enabled),
        pytest.raises(conflict_error()) as exc_info,
    ):
        create_eval_instance(
            eval_class,
            template,
            model=decision_model,
            runtime_config={"model": ORDINARY},
        )
    refused(exc_info)
    eval_class.assert_not_called()
    # The resolver runs only when building from saved versions is enabled.
    assert len(resolutions) == (1 if enabled else 0)
    default = EvalTemplateVersion.objects.get_default(template)
    if version is None:
        assert default is None
    else:
        assert default is not None and default.model == ""


@pytest.mark.parametrize("decision_model", DECISION_MODELS + PREFIXED_ONLY)
def test_agent_evaluator_given_a_decision_model_is_refused_when_its_run_setting_names_another(
    organization, workspace, decision_model
):
    # The run setting overwrites the built config's model, so only the
    # refusal where the agent's model is picked can see the one it was given.
    template = saved_template(
        organization,
        workspace,
        "AgentEvaluator",
        config={"model": ORDINARY, "agent_mode": "quick"},
    )
    eval_class = Mock(name="AgentEvaluator")
    with pytest.raises(conflict_error()) as exc_info:
        create_eval_instance(
            eval_class,
            template,
            model=decision_model,
            runtime_config={"run_config": {"model": ORDINARY}},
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
            "evaluations.engine.instance._get_credentials_and_model",
            side_effect=AssertionError("a key was looked up"),
        ),
        pytest.raises(conflict_error()) as exc_info,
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
        pytest.raises(conflict_error()) as exc_info,
    ):
        create_eval_instance(
            eval_class, template, model="turing_large", is_futureagi=True
        )
    refused(exc_info)
    eval_class.assert_not_called()


# A user-owned FutureAGI template takes its own model column over the binding's
# model. Its default version's config is the row's, unchanged; only the version's
# model column differs from the row's.
COLUMN_MODEL = "turing_small"
BINDING_MODEL = "turing_large"


def build_futureagi(eval_class, template, enabled):
    with override_settings(EVAL_BUILD_FROM_VERSION_ENABLED=enabled):
        create_eval_instance(
            eval_class,
            template,
            model=BINDING_MODEL,
            runtime_config={"model": BINDING_MODEL},
            is_futureagi=True,
        )


@pytest.mark.parametrize("enabled", [0, 1])
@pytest.mark.parametrize("decision_model", DECISION_MODELS)
def test_futureagi_template_whose_version_model_column_disagrees_is_refused_when_built_from_its_version(
    organization, workspace, decision_model, enabled, resolutions
):
    template = saved_template(
        organization,
        workspace,
        "DeterministicEvaluator",
        model=COLUMN_MODEL,
        version=decision_model,
    )
    assert EvalTemplateVersion.objects.get_default(template).model == decision_model
    eval_class = Mock(name="DeterministicEvaluator")
    if enabled:
        with pytest.raises(conflict_error()) as exc_info:
            build_futureagi(eval_class, template, enabled)
        refused(exc_info)
        eval_class.assert_not_called()
    else:
        build_futureagi(eval_class, template, enabled)
        assert eval_class.call_args.kwargs["model_type"] == COLUMN_MODEL
    assert len(resolutions) == (1 if enabled else 0)


@pytest.mark.parametrize("enabled", [0, 1])
@pytest.mark.parametrize("decision_model", DECISION_MODELS)
def test_futureagi_template_whose_row_model_column_disagrees_is_built_on_its_version_model(
    organization, workspace, decision_model, enabled, resolutions
):
    template = saved_template(
        organization,
        workspace,
        "DeterministicEvaluator",
        model=decision_model,
        version=COLUMN_MODEL,
    )
    assert EvalTemplateVersion.objects.get_default(template).model == COLUMN_MODEL
    eval_class = Mock(name="DeterministicEvaluator")
    if enabled:
        build_futureagi(eval_class, template, enabled)
        assert eval_class.call_args.kwargs["model_type"] == COLUMN_MODEL
    else:
        with pytest.raises(conflict_error()) as exc_info:
            build_futureagi(eval_class, template, enabled)
        refused(exc_info)
        eval_class.assert_not_called()
    assert len(resolutions) == (1 if enabled else 0)


@pytest.mark.parametrize("field", ["model", "model_type"])
def test_a_finished_config_that_names_a_decision_model_is_refused(
    organization, workspace, field
):
    # A function eval whose stored config is used whole.
    template = saved_template(
        organization,
        workspace,
        "SomeFunctionEval",
        config={"function_eval": True, "config": {field: "jev-1.14.0"}},
    )
    eval_class = Mock(name="function evaluator")
    with pytest.raises(conflict_error()) as exc_info:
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


MESSAGE = (
    "This configuration names two different models. Choose one model "
    "for it and save it again."
)


@pytest.mark.parametrize("decision_model", DECISION_MODELS)
def test_the_error_for_disagreeing_model_fields_reaches_the_caller_with_its_own_code(
    decision_model,
):
    from tfc.ee_gates import describe_jev_error

    jev_mapping_error = pytest.importorskip("ee.jev.mapping").JevMappingError

    with pytest.raises(conflict_error()) as exc_info:
        instance.refuse_decision_model(decision_model)
    described = describe_jev_error(exc_info.value)
    assert described["code"] == CODE
    assert described["attr"] == "model"
    assert described["message"] == MESSAGE

    # The same code on the Jev mapping error would reach the caller as a
    # generic mapping error, not as its own code.
    generic = describe_jev_error(jev_mapping_error(CODE, "model", MESSAGE))
    assert generic["code"] == "JEV_MAPPING_INVALID"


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

# Each branch of the preparation, and the line that picks the model it hands to
# its evaluator (None: it picks none). The refusal must be the very next line,
# on that same value. A branch the test can't name, or a new one, fails here.
BRANCHES = {
    "ToolCallErrorRecovery": None,
    "CustomCodeEval": None,
    "AgentEvaluator": (
        'config["model"] = model or eval_template.config.get("model")',
        'refuse_decision_model(config["model"])',
    ),
    "CustomPromptEvaluator": (
        'raw_model = model or eval_template.config.get("model")',
        "refuse_decision_model(raw_model)",
    ),
    "is_futureagi": (
        "model = eval_template.model if eval_template.model else model",
        "refuse_decision_model(model)",
    ),
}
MODEL_ASSIGNMENT = re.compile(r'^(\w*model|config\["model(_type)?"\]) = ')
CONDITION = re.compile(r"^\s*(?:if|elif)\b(.*):\s*$", re.M)


def _branches(source):
    names = []
    for condition in CONDITION.findall(source):
        if "eval_type_id" in condition:
            named = re.fullmatch(r'\s*eval_type_id == "(\w+)"\s*', condition)
            assert named, f"a branch this test can't place: {condition.strip()}"
            names.append(named.group(1))
        elif condition.strip() == "is_futureagi":
            names.append("is_futureagi")
    return names


def _lines(source):
    return [line.strip() for line in source.splitlines() if line.strip()]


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
    for name, pick in BRANCHES.items():
        body = futureagi if name == "is_futureagi" else _branch_body(source, name)
        lines = _lines(body)
        if pick is None:
            # A branch that picks no model assigns none.
            assert not any(MODEL_ASSIGNMENT.match(line) for line in lines), name
            assert not any(
                line.startswith("refuse_decision_model(") for line in lines
            ), name
            continue
        picked, refusal = pick
        assert picked in lines, name
        assert lines[lines.index(picked) + 1] == refusal, name


def test_the_futureagi_refusal_comes_before_the_model_is_mapped():
    lines = _lines(inspect.getsource(instance._prepare_futureagi_config))
    refusal = lines.index("refuse_decision_model(model)")
    mapping = next(
        i for i, line in enumerate(lines) if "_get_futureagi_model_config(" in line
    )
    assert refusal < mapping
