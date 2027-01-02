"""One evaluator is one comparison column, whichever client added it.

The experiment wizard, the Manage evals drawer and the API each save the same
evaluator in their own shape. The payload builders below write what each client
sends, so an unedited evaluator must get one key from all of them, while an edit
that changes the score must still get its own.
"""

import copy
import uuid
from itertools import combinations
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from model_hub.models.choices import ModelChoices
from model_hub.models.evals_metric import (
    CompositeEvalChild,
    EvalTemplate,
    EvalTemplateVersion,
    UserEvalMetric,
)
from model_hub.models.experiments import ExperimentRun
from model_hub.serializers.experiments import EvalMetricEntrySerializer
from model_hub.services.evaluator_comparison_identity import (
    _identity,
    comparison_keys,
)
from model_hub.services.experiment_eval_pins import binding_model
from model_hub.services.experiment_run_writes import _digest
from model_hub.tests.recorded_experiments import (
    make_dataset,
    make_experiment,
    run_code_evals_locally,
)
from model_hub.tests.test_experiment_additional_eval_catalog import (
    add_eval,
    added_run,
    score,
)
from model_hub.utils.function_eval_params import normalize_eval_runtime_config
from model_hub.views.eval_runner import EvaluationRunner
from model_hub.views.experiments import _create_eval_metrics_inline

pytestmark = pytest.mark.django_db

TURING_LARGE = ModelChoices.TURING_LARGE.value
CODE = """
def evaluate(output=None, expected=None, **kwargs):
    return {"score": 0.9 if output == expected else 0.2, "reason": "compared"}
"""
PROMPT = "Is {{output}} polite, and does it match {{expected}}?"
OUTPUT_NAMES = {
    "pass_fail": "Pass/Fail",
    "percentage": "score",
    "deterministic": "choices",
}
SCORES = {"Yes": 1.0, "Partly": 0.5, "No": 0.0}

# How each kind of evaluator is saved by the evaluator editor (or seeded).
TEMPLATES = {
    "code": {
        "eval_type": "code",
        "output_type_normalized": "percentage",
        "config": {
            "output": "score",
            "eval_type_id": "CustomCodeEval",
            "code": CODE,
            "language": "python",
            "required_keys": [],
            "custom_eval": True,
            "few_shot_examples": [],
            "template_format": "mustache",
            "pass_threshold": 0.5,
            "choice_scores": None,
            "error_localizer_enabled": False,
        },
    },
    "llm": {
        "eval_type": "llm",
        "output_type_normalized": "pass_fail",
        "model": TURING_LARGE,
        "criteria": PROMPT,
        "choices": ["Passed", "Failed"],
        "config": {
            "output": "Pass/Fail",
            "eval_type_id": "CustomPromptEvaluator",
            "required_keys": ["output", "expected"],
            "rule_prompt": PROMPT,
            "system_prompt": PROMPT,
            "custom_eval": True,
            "check_internet": False,
            "few_shot_examples": [],
            "choices": ["Passed", "Failed"],
            "template_format": "mustache",
            "pass_threshold": 0.5,
            "choice_scores": None,
            "error_localizer_enabled": False,
        },
    },
    "llm_choices": {
        "eval_type": "llm",
        "output_type_normalized": "deterministic",
        "model": "gpt-4o",
        "criteria": PROMPT,
        "choices": list(SCORES),
        "choice_scores": SCORES,
        "pass_threshold": 0.7,
        "config": {
            "output": "choices",
            "eval_type_id": "CustomPromptEvaluator",
            "required_keys": ["output", "expected"],
            "rule_prompt": PROMPT,
            "system_prompt": None,
            "custom_eval": True,
            "check_internet": False,
            "few_shot_examples": [{"input": "hi", "output": "Yes"}],
            "choices": list(SCORES),
            "choices_map": {"Yes": "pass", "Partly": "neutral", "No": "fail"},
            "multi_choice": False,
            "template_format": "mustache",
            "pass_threshold": 0.7,
            "choice_scores": SCORES,
            "error_localizer_enabled": False,
        },
    },
    "agent": {
        "eval_type": "agent",
        "output_type_normalized": "percentage",
        "model": "turing_small",
        "criteria": PROMPT,
        "config": {
            "output": "score",
            "eval_type_id": "AgentEvaluator",
            "required_keys": ["output", "expected"],
            "rule_prompt": PROMPT,
            "instructions": PROMPT,
            "custom_eval": True,
            "check_internet": True,
            "agent_mode": "quick",
            "model": "turing_small",
            "tools": {"3f0c": True},
            "knowledge_bases": ["kb-1"],
            "data_injection": {"full_row": True},
            "summary": {"type": "long"},
            "few_shot_examples": [],
            "template_format": "mustache",
            "pass_threshold": 0.5,
            "choice_scores": None,
            "error_localizer_enabled": True,
        },
        "error_localizer_enabled": True,
    },
    "built_in_code": {
        "owner": "system",
        "eval_type": "code",
        "output_type_normalized": "pass_fail",
        "config": {
            # One of the seeded evaluators whose output name is not its type's.
            "output": "score",
            "eval_type_id": "CustomCodeEval",
            "required_keys": ["output"],
            "config": {"case_sensitive": {"type": "boolean", "default": True}},
            "function_params_schema": {
                "min_words": {"type": "integer", "required": True, "minimum": 0},
                "max_words": {"type": "integer", "default": 50},
            },
            "code": CODE,
        },
    },
    "built_in_agent": {
        "owner": "system",
        "eval_type": "agent",
        "output_type_normalized": "pass_fail",
        "criteria": PROMPT + "\n",
        "choices": ["Passed", "Failed"],
        "config": {
            "output": "Pass/Fail",
            "eval_type_id": "AgentEvaluator",
            "required_keys": ["output", "expected"],
            "rule_prompt": PROMPT,
            "config": {"check_internet": {"type": "boolean", "default": False}},
        },
    },
    "tree": {
        "eval_type": "dag",
        "output_type_normalized": "percentage",
        "criteria": "1. Is it polite? yes: 1, no: 0",
        "model": "gpt-4o",
        "config": {
            "output": "score",
            "eval_type_id": "DecisionTreeEvaluator",
            "required_keys": ["output"],
            "dag": {"nodes": [{"id": "n1", "kind": "leaf", "score": 1}], "edges": []},
        },
    },
    "legacy_deterministic": {
        "eval_type": "llm",
        "output_type_normalized": "deterministic",
        "criteria": PROMPT,
        "choices": ["Yes", "No"],
        "config": {
            "output": "choices",
            "eval_type_id": "DeterministicEvaluator",
            "required_keys": ["output", "expected"],
            "choices": ["Yes", "No"],
            "custom_eval": True,
        },
    },
}
# A tree's version saves the tree alone, not the rest of its template's config.
SAVED = {
    "tree": {
        "dag": TEMPLATES["tree"]["config"]["dag"],
        "config": {"dag": TEMPLATES["tree"]["config"]["dag"]},
    }
}
KINDS = list(TEMPLATES)
JUDGED = ("llm", "llm_choices", "agent", "built_in_agent")
PARAMS = {"built_in_code": {"min_words": 1, "max_words": 5}}


def make_template(kind, organization, workspace):
    saved = copy.deepcopy(TEMPLATES[kind])
    scope = {"organization": organization, "workspace": workspace}
    if saved.get("owner") == "system":
        scope = {"organization": None, "workspace": None}
    template = EvalTemplate.no_workspace_objects.create(
        **{"name": f"{kind}-{uuid.uuid4().hex[:8]}", "owner": "user", **saved, **scope}
    )
    # A template made while a workspace is bound is stamped with it.
    EvalTemplate.no_workspace_objects.filter(pk=template.pk).update(**scope)
    template.refresh_from_db()
    version = EvalTemplateVersion.objects.create_version(
        eval_template=template,
        config_snapshot=copy.deepcopy(SAVED.get(kind, template.config)),
        criteria=template.criteria,
        model=template.model,
        make_default=True,
        **scope,
    )
    EvalTemplateVersion.objects.filter(pk=version.pk).update(**scope)
    return template


def editor_config(template, **edits):
    """The definition as the shared editor sends it back (buildEvalTemplateConfig)."""
    saved = template.config
    code = template.eval_type == "code"
    prompt = "" if code else (template.criteria or saved.get("rule_prompt") or "")
    config = {
        **saved,
        "rule_prompt": prompt,
        "output": OUTPUT_NAMES[template.output_type_normalized],
        "pass_threshold": template.pass_threshold,
        "template_format": "mustache",
        "multi_choice": bool(template.multi_choice),
    }
    if code:
        config.update(code=saved.get("code", ""), language="python")
    if template.eval_type == "llm":
        config["messages"] = saved.get("messages") or [
            {"role": "system", "content": prompt}
        ]
        if not config.get("few_shot_examples"):
            config.pop("few_shot_examples", None)
    if not template.choice_scores:
        config.pop("choice_scores", None)
    return {**config, **edits}


def editor_model(template):
    if template.eval_type in ("code", "dag"):
        return ""
    return template.config.get("model") or template.model or TURING_LARGE


def drawer(template, *, model=None, run=None, params=None, **edits):
    """What the Manage evals drawer posts (bindingSavePayload.js)."""
    saved = template.config
    model = editor_model(template) if model is None else model
    run_config = {
        "agent_mode": saved.get("agent_mode") or "agent",
        "summary": saved.get("summary") or {"type": "concise"},
        "knowledge_bases": saved.get("knowledge_bases") or [],
        "tools": {
            "internet": False,
            "connectors": [
                name for name, on in (saved.get("tools") or {}).items() if on
            ],
        }
        if saved.get("tools")
        else {},
        "check_internet": bool(saved.get("check_internet")),
        "multi_choice": bool(template.multi_choice),
        "pass_threshold": template.pass_threshold,
        "data_injection": saved.get("data_injection") or {"variables_only": True},
        "error_localizer_enabled": template.error_localizer_enabled,
        **({"model": model} if model else {}),
        **({"choice_scores": template.choice_scores} if template.choice_scores else {}),
        **(run or {}),
    }
    return {
        "model": model,
        "error_localizer": run_config["error_localizer_enabled"],
        "config": {
            "config": editor_config(template, **edits),
            "run_config": run_config,
            **({"params": params} if params else {}),
        },
    }


def wizard_card(template, *, model=None, run=None, params=None, **edits):
    """What the wizard posts for a card its editor opened (``onAddEval``)."""
    saved = template.config
    config = editor_config(template, **edits)
    model = editor_model(template) if model is None else model
    return {
        **({"model": model} if model else {}),
        "error_localizer": template.error_localizer_enabled,
        "config": {
            **config,
            "threshold": config["pass_threshold"],
            "run_config": {
                "agent_mode": saved.get("agent_mode") or "agent",
                "check_internet": bool(saved.get("check_internet")),
                "summary": saved.get("summary") or {"type": "concise"},
                "knowledge_bases": saved.get("knowledge_bases") or [],
                "data_injection": saved.get("data_injection")
                or {"variables_only": True},
                **(run or {}),
            },
            **(
                {"error_localizer_enabled": True}
                if template.error_localizer_enabled
                else {}
            ),
            **({"params": params} if params else {}),
        },
    }


def plain(template, *, model=None, params=None, **config):
    """What the API and the wizard's quick add post: a mapping, maybe a model."""
    return {
        **({"model": model} if model is not None else {}),
        "config": {**config, **({"params": params} if params else {})},
    }


CLIENTS = {
    "api": plain,
    "api, default model": lambda t, **kw: plain(
        t, model=editor_model(t) or TURING_LARGE, **kw
    ),
    "wizard card": wizard_card,
    "drawer": drawer,
}


@pytest.fixture
def dataset(organization, workspace, user):
    return make_dataset(organization, workspace, user)


@pytest.fixture
def saved(dataset, organization, workspace):
    """The row an endpoint stores for a payload, on ``dataset``."""

    def save(template, payload, *, name="Same eval", mapping=None, **fields):
        config = {
            "mapping": mapping or {"output": "output"},
            "reason_column": True,
            **copy.deepcopy(payload["config"]),
        }
        return UserEvalMetric.no_workspace_objects.create(
            name=name,
            template=template,
            dataset=dataset,
            organization=organization,
            workspace=workspace,
            config=normalize_eval_runtime_config(template.config, config),
            **{
                "model": payload.get("model", ""),
                # add-eval keeps this switch in run_config alone.
                "error_localizer": (
                    payload.get("error_localizer", False)
                    if "run_config" not in payload["config"]
                    or "threshold" in payload["config"]
                    else False
                ),
                **fields,
            },
        )

    return save


def identity(metric, version=None):
    version = version or EvalTemplateVersion.objects.resolve_for_metric(metric)
    return _identity(metric, version, {})


@pytest.mark.parametrize("kind", KINDS)
def test_an_unedited_evaluator_is_one_whichever_client_saved_it(
    kind, organization, workspace, saved
):
    template = make_template(kind, organization, workspace)
    params = PARAMS.get(kind)

    seen = {
        client: identity(saved(template, build(template, params=params)))
        for client, build in CLIENTS.items()
    }

    assert {
        client: found for client, found in seen.items() if found != seen["api"]
    } == {}


@pytest.mark.parametrize("kind", KINDS)
def test_a_pinned_evaluator_is_one_whichever_client_saved_it(
    kind, organization, workspace, saved
):
    template = make_template(kind, organization, workspace)
    params = PARAMS.get(kind)
    version = template.versions.get()

    seen = {
        client: identity(
            saved(template, build(template, params=params), pinned_version=version)
        )
        for client, build in CLIENTS.items()
    }

    assert {
        client: found for client, found in seen.items() if found != seen["api"]
    } == {}
    assert seen["api"]["explicit_pin"] is True
    assert seen["api"] != identity(saved(template, plain(template, params=params)))


@pytest.mark.parametrize("kind", [k for k in KINDS if k != "agent"])
def test_the_simplest_binding_keeps_the_identity_it_was_sealed_with(
    kind, organization, workspace, saved
):
    """Runs already sealed for such a binding stay comparable with new ones."""
    from model_hub.services.native_run_binding import native_evaluator_definition

    template = make_template(kind, organization, workspace)
    model = editor_model(template) or TURING_LARGE
    metric = saved(template, plain(template, model=model, params=PARAMS.get(kind)))

    found = identity(metric)

    assert found["schema"] == 1
    assert found["settings_hash"] == _digest(metric.config)
    assert found["model_hash"] == _digest(metric.model)
    assert found["definition_hash"] == native_evaluator_definition(
        metric, template.versions.get()
    )


# Edits that change a score. Each must differ from the unedited evaluator and
# from every other edit.
RUN_EDITS = {
    "pass mark": {"pass_threshold": 0.8},
    "internet": {"check_internet": "flipped"},
    "connector": {"tools": {"internet": False, "connectors": ["9d1e"]}},
    "connector list": {"tools": ["9d1e"]},
    "knowledge base": {"knowledge_bases": ["kb-9"]},
    "one knowledge base": {"knowledge_base_id": "kb-9"},
    "error localizer": {"error_localizer_enabled": "flipped"},
    "judge options": {"model_params": {"temperature": 0}},
    "choice scores": {"choice_scores": {"Yes": 1.0, "Partly": 0.9, "No": 0.0}},
    "context": {"data_injection": {"span_context": True}},
    "not only the variables": {"data_injection": {"variables_only": False}},
    "summary": {"summary": {"type": "short"}},
    "mode": {"agent_mode": "auto"},
    "several choices": {"multi_choice": True},
}
CONFIG_EDITS = {
    "prompt": {"rule_prompt": "Is {{output}} rude?"},
    "code": {"code": CODE.replace("0.9", "0.7")},
    "examples": {"few_shot_examples": [{"input": "yo", "output": "No"}]},
    "extra turn": {
        "messages": [
            {"role": "system", "content": PROMPT},
            {"role": "user", "content": "Be strict"},
        ]
    },
    "choices": {"choices": ["Good", "Bad"]},
}


def flipped(template, edit):
    now = {
        "check_internet": bool(template.config.get("check_internet")),
        "error_localizer_enabled": template.error_localizer_enabled,
    }
    return {k: (not now[k]) if v == "flipped" else v for k, v in edit.items()}


@pytest.mark.parametrize("kind", KINDS)
def test_every_real_edit_is_another_evaluator(kind, organization, workspace, saved):
    template = make_template(kind, organization, workspace)
    params = PARAMS.get(kind)
    kb_id = uuid.uuid4()
    metrics = {
        "unedited": saved(template, drawer(template, params=params)),
        "name": saved(template, drawer(template, params=params), name="Other"),
        "input": saved(
            template, drawer(template, params=params), mapping={"output": "input"}
        ),
        "second input": saved(
            template,
            drawer(template, params=params),
            mapping={"output": "output", "expected": "expected"},
        ),
        "kb_id": saved(template, drawer(template, params=params), kb_id=kb_id),
    }
    for label, edit in RUN_EDITS.items():
        run = flipped(template, edit)
        metrics[label] = saved(template, drawer(template, params=params, run=run))
    for label, edit in CONFIG_EDITS.items():
        metrics[label] = saved(template, drawer(template, params=params, **edit))
    if kind in JUDGED:
        for model in ("gpt-4o-mini", "claude-sonnet-4"):
            metrics[model] = saved(template, drawer(template, model=model))
    if params:
        metrics["params"] = saved(
            template, drawer(template, params={**params, "min_words": 2})
        )
    seen = {label: identity(metric) for label, metric in metrics.items()}

    same = [pair for pair in combinations(seen, 2) if seen[pair[0]] == seen[pair[1]]]

    assert same == []


@pytest.mark.parametrize("kind", ["code", "llm", "llm_choices", "agent"])
def test_the_same_pass_mark_is_one_evaluator_in_every_client(
    kind, organization, workspace, saved
):
    template = make_template(kind, organization, workspace)
    edited = [
        drawer(template, run={"pass_threshold": 0.8}),
        drawer(template, run={"pass_threshold": 0.8}, pass_threshold=0.8),
        wizard_card(template, pass_threshold=0.8),
        plain(template, run_config={"pass_threshold": 0.8}),
        plain(template, pass_threshold=0.8),
    ]

    seen = [identity(saved(template, payload)) for payload in edited]

    assert all(found == seen[0] for found in seen)
    assert seen[0] != identity(saved(template, plain(template)))


@pytest.mark.parametrize("kind", ["llm", "llm_choices", "built_in_agent"])
def test_the_same_chosen_model_is_one_evaluator_in_every_client(
    kind, organization, workspace, saved
):
    template = make_template(kind, organization, workspace)

    seen = [
        identity(saved(template, build(template, model="gpt-4o-mini")))
        for build in (plain, wizard_card, drawer)
    ]

    assert all(found == seen[0] for found in seen)
    assert seen[0] != identity(saved(template, plain(template)))


def test_an_option_run_config_overrides_is_not_the_one_beside_the_mapping(
    organization, workspace, saved
):
    template = make_template("llm_choices", organization, workspace)
    other = {"Yes": 1.0, "Partly": 0.9, "No": 0.0}

    def scored(**config):
        return identity(saved(template, plain(template, **config)))

    # run_config wins, so the value beside the mapping never runs ...
    assert scored(pass_threshold=0.9, run_config={"pass_threshold": 0.7}) == scored()
    # ... but an empty score map gives way to the one beside the mapping.
    assert scored(choice_scores=other, run_config={"choice_scores": {}}) != scored()


def test_a_setting_the_evaluator_never_reads_is_not_the_one_it_reads(
    organization, workspace, saved
):
    """``config.check_internet`` is replaced by the definition's; run_config's runs."""
    template = make_template("llm", organization, workspace)

    unread = identity(saved(template, plain(template, config={"check_internet": True})))
    runs = identity(
        saved(template, plain(template, run_config={"check_internet": True}))
    )

    assert unread != runs


def test_a_drifted_template_keeps_an_uncertain_setting(organization, workspace, saved):
    """The template and its version disagree, so which one runs is not certain."""
    template = make_template("llm", organization, workspace)
    echoed = drawer(template)
    template.config = {**template.config, "rule_prompt": "Edited in place"}
    template.save(update_fields=["config"])

    assert identity(saved(template, echoed)) != identity(
        saved(template, plain(template))
    )


def test_an_identity_does_not_change_the_binding_it_reads(
    organization, workspace, saved
):
    template = make_template("agent", organization, workspace)
    metric = saved(template, drawer(template))
    before = copy.deepcopy((metric.config, metric.model, metric.error_localizer))
    template_before = copy.deepcopy(metric.template.config)

    identity(metric)

    assert (metric.config, metric.model, metric.error_localizer) == before
    assert metric.template.config == template_before


def test_a_credential_is_never_part_of_the_identity(organization, workspace, saved):
    template = make_template("llm", organization, workspace)
    one, two = (
        saved(template, drawer(template, api_key=key)) for key in ("sk-1", "sk-2")
    )

    assert identity(one) == identity(two) == identity(saved(template, plain(template)))


# --- Against the engine: one identity must mean one evaluator --------------------

# What each evaluator's constructor does something with; it ignores other names.
USED = {
    "AgentEvaluator": {
        "agent_mode",
        "check_internet",
        "choice_scores",
        "choices",
        "data_injection",
        "few_shot_examples",
        "knowledge_base_id",
        "knowledge_bases",
        "model",
        "model_params",
        "multi_choice",
        "output_type",
        "pass_threshold",
        "reasoning_effort",
        "reverse_output",
        "rule_prompt",
        "summary",
        "template_format",
        "tools",
    },
    "CustomPromptEvaluator": {
        "check_internet",
        "choice_scores",
        "choices",
        "few_shot_examples",
        "fractional_score",
        "knowledge_base_id",
        "messages",
        "model",
        "model_params",
        "multi_choice",
        "output_type",
        "pass_threshold",
        "provider",
        "reasoning_effort",
        "rule_prompt",
        "system_prompt",
        "template_format",
    },
    "DeterministicEvaluator": {
        "check_internet",
        "choices",
        "custom_eval",
        "few_shots",
        "input",
        "input_type",
        "knowledge_base_id",
        "model",
        "model_type",
        "multi_choice",
        "provider",
        "rule_prompt",
    },
    "CustomCodeEval": {"code", "language"},
}


def built(metric, monkeypatch):
    """The arguments the engine builds the binding's evaluator with, as they count."""
    from agentic_eval.core_evals.fi_evals.function.wrapper import CustomCodeEval
    from evaluations.constants import FUTUREAGI_EVAL_TYPES
    from evaluations.engine import instance

    monkeypatch.setattr(
        instance, "_get_credentials_and_model", lambda model, *_: ("k", "openai", model)
    )
    kind = metric.template.config["eval_type_id"]
    seen = {}

    class Code(CustomCodeEval):
        def __init__(self, **kwargs):
            seen.update(kwargs)

    def judge(**kwargs):
        seen.update(kwargs)
        return SimpleNamespace(_evaluate=None)

    template = copy.deepcopy(metric.template)
    config = copy.deepcopy(metric.config)
    instance.create_eval_instance(
        eval_class=Code if kind == "CustomCodeEval" else judge,
        eval_template=template,
        config=copy.deepcopy(config.get("config") or {}),
        model=metric.model,
        kb_id=metric.kb_id,
        runtime_config=config,
        is_futureagi=kind in FUTUREAGI_EVAL_TYPES,
    )
    kept = {name: value for name, value in seen.items() if name in USED[kind]}
    # The agent reads connectors from an object, by name.
    if isinstance(tools := kept.pop("tools", None), dict):
        kept["tools"] = sorted(
            tools.get("connectors") or [k for k, v in tools.items() if v is True]
        )
    # The judge has its system message already and skips the ones among the turns.
    kept["messages"] = [
        turn for turn in kept.get("messages") or [] if turn["role"] != "system"
    ]
    if kept.get("data_injection") == {"variables_only": True}:
        del kept["data_injection"]
    if kind == "CustomCodeEval":
        kept["language"] = kept.get("language") or "python"
    return {
        name: value.strip() if isinstance(value, str) else value
        for name, value in kept.items()
        if value not in (None, "", [], {}) and value is not False
    }


@pytest.mark.parametrize("kind", [k for k in KINDS if k != "tree"])
def test_one_identity_is_one_evaluator_to_the_engine(
    kind, organization, workspace, saved, monkeypatch
):
    template = make_template(kind, organization, workspace)
    params = PARAMS.get(kind)
    payloads = {
        client: build(template, params=params) for client, build in CLIENTS.items()
    }
    models = ("gpt-4o-mini", "turing_flash") if kind in JUDGED else ()
    for client, build in (("wizard card", wizard_card), ("drawer", drawer)):
        for label, edit in RUN_EDITS.items():
            run = flipped(template, edit)
            payloads[client, label] = build(template, params=params, run=run)
        for label, edit in CONFIG_EDITS.items():
            payloads[client, label] = build(template, params=params, **edit)
        for model in models:
            payloads[client, model] = build(template, params=params, model=model)
    for name, value in {**RUN_EDITS, **CONFIG_EDITS}.items():
        edit = flipped(template, value)
        payloads["config alone", name] = plain(template, params=params, config=edit)
        payloads["beside the mapping", name] = plain(template, params=params, **edit)

    groups = {}
    for label, payload in payloads.items():
        # The endpoints never store a blank model: the engine would run none.
        model = binding_model(payload.get("model"), template, None)
        metric = saved(template, payload, model=model)
        groups.setdefault(_digest(identity(metric)), {})[label] = built(
            metric, monkeypatch
        )

    assert len(groups) > 10
    for members in groups.values():
        expected = next(iter(members.values()))
        assert {k: v for k, v in members.items() if v != expected} == {}, expected


def test_every_seeded_evaluator_is_one_whichever_client_saved_it(organization):
    """Every built-in a picker offers, as it is seeded; nothing is stored."""
    from model_hub.management.commands.seed_system_evals import load_yaml_evals
    from model_hub.services.eval_template_as_of import VERSION_SNAPSHOT_FIELDS

    split = {}
    offered = [item for item in load_yaml_evals() if item.get("visible_ui", True)]
    assert len(offered) > 100
    for item in offered:
        config = item["config"]
        fields = {
            name: item[name]
            for name in ("choices", "choice_scores", "multi_choice", "pass_threshold")
            if name in item
        }
        kind = config["eval_type_id"]
        template = EvalTemplate(
            name=item["name"],
            owner="system",
            eval_type="agent" if kind == "AgentEvaluator" else "code",
            output_type_normalized=item.get("output_type_normalized"),
            criteria=item.get("criteria") or config.get("rule_prompt") or "",
            config=config,
            **fields,
        )
        version = EvalTemplateVersion(
            eval_template=template,
            version_number=1,
            config_snapshot=copy.deepcopy(config),
            criteria=template.criteria,
            **{f.name: getattr(template, f.name) for f in VERSION_SNAPSHOT_FIELDS},
        )
        seen = []
        for build in CLIENTS.values():
            payload = build(template)
            metric = UserEvalMetric(
                name="Same eval",
                template=template,
                organization=organization,
                model=payload.get("model", ""),
                config={"mapping": {"output": "output"}, **payload["config"]},
            )
            seen.append(_identity(metric, version, {}))
        if any(found != seen[0] for found in seen):
            split[item["name"]] = kind

    assert split == {}


def test_an_unmapped_input_is_the_same_as_none(organization, workspace, saved):
    template = make_template("llm", organization, workspace)
    one, blank, null = (
        saved(template, plain(template), mapping={"output": "output", **extra})
        for extra in ({}, {"expected": ""}, {"expected": None})
    )

    assert identity(one) == identity(blank) == identity(null)


@pytest.fixture
def composite(organization, workspace):
    children = [
        make_template(kind, organization, workspace) for kind in ("code", "llm")
    ]
    parent = EvalTemplate.no_workspace_objects.create(
        name=f"composite-{uuid.uuid4().hex[:8]}",
        owner="user",
        organization=organization,
        workspace=workspace,
        template_type="composite",
        eval_type="llm",
        config={},
    )
    for order, child in enumerate(children):
        CompositeEvalChild.objects.create(
            parent=parent, child=child, order=order, weight=order + 1
        )
    EvalTemplateVersion.objects.create_version(
        eval_template=parent,
        config_snapshot={"aggregation_enabled": True},
        organization=organization,
        workspace=workspace,
        make_default=True,
    )
    return parent, children


def test_an_unedited_composite_is_one_whichever_client_saved_it(composite, saved):
    parent, children = composite
    weights = {str(child.id): order + 1 for order, child in enumerate(children)}
    options = {
        "data_injection": {"variables_only": True},
        "error_localizer_enabled": False,
    }

    api = identity(saved(parent, plain(parent)))
    wizard = identity(saved(parent, plain(parent, composite_weight_overrides=weights)))
    from_drawer = identity(
        saved(
            parent,
            plain(parent, model=TURING_LARGE, config={}, run_config=options),
            composite_weight_overrides=weights,
        )
    )

    assert api == wizard == from_drawer


def test_an_edited_composite_is_another_evaluator(composite, saved):
    parent, children = composite
    first = str(children[0].id)
    edits = {
        "unedited": saved(parent, plain(parent)),
        "weight": saved(parent, plain(parent), composite_weight_overrides={first: 5}),
        # The runner reads weights from the binding's column only.
        "unread weight": saved(
            parent, plain(parent, composite_weight_overrides={first: 5})
        ),
        "context": saved(
            parent, plain(parent, run_config={"data_injection": {"full_row": True}})
        ),
        "pass mark": saved(parent, plain(parent, run_config={"pass_threshold": 0.9})),
        "model": saved(parent, plain(parent, model="gpt-4o")),
    }
    seen = {label: identity(metric) for label, metric in edits.items()}

    assert [p for p in combinations(seen, 2) if seen[p[0]] == seen[p[1]]] == []


def test_a_composite_option_that_overrides_a_child_is_an_edit(
    composite, saved, organization, workspace
):
    parent, _ = composite
    # This child reads the whole row, which "only the variables" takes away.
    CompositeEvalChild.objects.create(
        parent=parent,
        child=make_template("agent", organization, workspace),
        order=2,
    )
    narrowed = plain(parent, run_config={"data_injection": {"variables_only": True}})

    assert identity(saved(parent, narrowed)) != identity(saved(parent, plain(parent)))


@pytest.mark.parametrize(
    ("requested", "own", "pinned", "expected"),
    [
        ("gpt-4o-mini", "gpt-4o", None, "gpt-4o-mini"),
        (None, "gpt-4o", None, "gpt-4o"),
        ("", "gpt-4o", None, "gpt-4o"),
        (None, "gpt-4o", "turing_flash", "turing_flash"),
        (None, None, None, TURING_LARGE),
        ("", "", "", TURING_LARGE),
    ],
)
def test_an_omitted_model_is_the_evaluators_own(requested, own, pinned, expected):
    template = SimpleNamespace(config={}, model=own)
    pin = None if pinned is None else SimpleNamespace(config_snapshot={}, model=pinned)

    assert binding_model(requested, template, pin) == expected


def test_an_echoed_system_prompt_keeps_its_placeholders(dataset):
    """It is filled from the mapping, like the rule prompt, never from a column."""
    runner = EvaluationRunner.__new__(EvaluationRunner)
    runner.replace_column_id = None
    runner.dataset = dataset
    row = dataset.row_set.first()
    prompts = {"rule_prompt": PROMPT, "system_prompt": PROMPT}

    assert runner.update_config_list_values(prompts, row) == prompts


# --- Through the real endpoints -------------------------------------------------


def post_v2(client, dataset, prompt_version, entry):
    """Create an experiment as the wizard and the API do; its run is pinned at once."""
    with patch(
        "tfc.temporal.experiments.start_experiment_v2_workflow", return_value="wf"
    ):
        response = client.post(
            "/model-hub/experiments/v2/",
            {
                "name": f"v2-{uuid.uuid4().hex[:6]}",
                "dataset_id": str(dataset.id),
                "experiment_type": "llm",
                "prompt_config": [
                    {
                        "name": "variant",
                        "prompt_id": str(prompt_version.original_template_id),
                        "prompt_version": str(prompt_version.id),
                        "model": "gpt-4o-mini",
                    }
                ],
                "user_eval_metrics": [entry],
            },
            format="json",
        )
    assert response.status_code == 200, response.data
    return ExperimentRun.no_workspace_objects.get(
        experiment_id=response.data["result"]["experiment_id"]
    )


def entry_for(template, payload, dataset, name="Same eval"):
    return {
        "name": name,
        "template_id": str(template.id),
        **payload,
        "config": {
            **payload["config"],
            "mapping": {"output": "output", "expected": dataset.column_order[1]},
        },
    }


@pytest.mark.parametrize(
    "kind", ["code", "llm", "llm_choices", "built_in_code", "built_in_agent", "tree"]
)
def test_every_endpoint_gives_an_unedited_evaluator_one_key(
    auth_client, organization, workspace, user, prompt_version, dataset, kind
):
    template = make_template(kind, organization, workspace)
    params = PARAMS.get(kind)
    created = [
        post_v2(
            auth_client,
            dataset,
            prompt_version,
            entry_for(template, build(template, params=params), dataset),
        )
        for build in (plain, wizard_card)
    ]
    added = []
    for name, build in (("api", plain), ("drawer", drawer)):
        world = make_experiment(dataset, user, prompt_version, name=name)
        world.record_run(["a1", "a2"])
        payload = entry_for(template, build(template, params=params), dataset)
        metric, start = add_eval(auth_client, world, template, **payload)
        assert metric.model == (
            template.config.get("model") or template.model or TURING_LARGE
        )
        # The run that scores it is pinned at once, as a new experiment's is.
        added.append(added_run(start))

    keys = [list(comparison_keys(run).values()) for run in (*created, *added)]
    identities = [
        run.evaluator_versions[-1]["comparison"]["identity"]
        for run in (*created, *added)
    ]

    assert keys == [keys[0]] * 4
    assert identities == [identities[0]] * 4


# The rows of the live runs that split, w8p2-out-eval on dev-qa-final-1230.
LIVE_CODE = "def evaluate(output=None, **kwargs):\n    return {'score': 0.9 if output == 'a1' else 0.2, 'reason': 'x'}"
LIVE_TEMPLATE = {
    "code": LIVE_CODE,
    "output": "score",
    "language": "python",
    "custom_eval": True,
    "eval_type_id": "CustomCodeEval",
    "required_keys": [],
    "few_shot_examples": [],
}
LIVE_DRAWER = {
    "config": {
        "code": LIVE_CODE,
        "output": "score",
        "language": "python",
        "custom_eval": True,
        "rule_prompt": "",
        "eval_type_id": "CustomCodeEval",
        "multi_choice": False,
        "required_keys": [],
        "pass_threshold": 0.5,
        "template_format": "mustache",
        "few_shot_examples": [],
        "error_localizer_enabled": False,
    },
    "mapping": {"output": "output"},
    "run_config": {
        "tools": {},
        "summary": {"type": "concise"},
        "agent_mode": "agent",
        "multi_choice": False,
        "check_internet": False,
        "data_injection": {"variables_only": True},
        "pass_threshold": 0.5,
        "knowledge_bases": [],
        "error_localizer_enabled": False,
    },
}


@pytest.fixture
def live(
    auth_client, organization, workspace, user, prompt_version, monkeypatch, settings
):
    """One evaluator, unedited: at creation, from the drawer, and over the API.

    Gives the runs that hold its scores: the first experiment's own run, and the
    run that each later addition recorded for the outputs of an ``unscored`` one.
    """
    run_code_evals_locally(monkeypatch, settings)
    template = EvalTemplate.no_workspace_objects.create(
        name=f"w8p2-{uuid.uuid4().hex[:6]}",
        owner="user",
        organization=organization,
        workspace=workspace,
        eval_type="code",
        output_type_normalized="percentage",
        config=LIVE_TEMPLATE,
    )
    EvalTemplateVersion.objects.create_version(
        eval_template=template,
        config_snapshot=LIVE_TEMPLATE,
        organization=organization,
        workspace=workspace,
        make_default=True,
    )
    shared, other = (make_dataset(organization, workspace, user) for _ in range(2))
    worlds = [
        make_experiment(data, user, prompt_version, name=name)
        for data, name in ((shared, "wizard"), (shared, "drawer"), (other, "api"))
    ]
    entry = EvalMetricEntrySerializer(
        data={
            "template_id": str(template.id),
            "name": "w8p2-out-eval",
            "model": TURING_LARGE,
            "config": {"mapping": {"output": "output"}},
        }
    )
    entry.is_valid(raise_exception=True)
    (at_creation,) = _create_eval_metrics_inline(
        eval_entries=[entry.validated_data],
        experiment=worlds[0].experiment,
        snapshot_dataset=worlds[0].snapshot,
        organization=organization,
        user=user,
        workspace=workspace,
    )
    worlds[0].experiment.user_eval_template_ids.add(at_creation)
    outputs = (["a1", "a1"], ["a1", "wrong"], ["no", "wrong"])
    wizard_run = worlds[0].record_run(outputs[0], scores=[0.9, 0.9])
    unscored = [
        world.record_run(out)
        for world, out in zip(worlds[1:], outputs[1:], strict=True)
    ]
    later = [
        add_eval(
            auth_client,
            world,
            template,
            name="w8p2-out-eval",
            config=config,
            **model,
        )
        for world, config, model in (
            (worlds[1], LIVE_DRAWER, {"model": ""}),
            (worlds[2], {"mapping": {"output": "output"}}, {}),
        )
    ]
    runs = [
        wizard_run,
        *(
            score(world, start)
            for world, (_, start) in zip(worlds[1:], later, strict=True)
        ),
    ]
    return worlds, unscored, runs, [at_creation, *(metric for metric, _ in later)]


def test_the_live_wizard_and_drawer_rows_are_ranked_as_one(auth_client, live):
    worlds, unscored, runs, metrics = live
    assert "run_config" in metrics[1].config and "run_config" not in metrics[0].config
    key = str(metrics[0].id)
    assert [list(comparison_keys(run).values()) for run in runs] == [[key]] * 3

    # "Rank by" lists the evaluator once, on each dataset.
    datasets = [str(worlds[0].dataset.id), str(worlds[2].dataset.id)]
    for dataset_id, scored in zip(datasets, (runs[:2], runs[2:]), strict=True):
        catalog = auth_client.get(
            f"/model-hub/datasets/{dataset_id}/runs/?include=metrics"
        ).data["result"]
        (column,) = catalog["metric_defs"]
        assert column["key"] == key
        assert sorted(column["runs"]) == sorted(str(run.id) for run in scored)

    board = auth_client.post(
        "/model-hub/leaderboards/",
        {"name": "live", "dataset_ids": datasets, "columns": [{"key": key}]},
        format="json",
    )
    assert board.status_code == 200, board.data
    board = board.data["result"]
    assert [(row["run_id"], row["values"][key]) for row in board["rows"]] == [
        (str(run.id), pytest.approx(value))
        for run, value in zip(runs, (0.9, 0.55, 0.2), strict=True)
    ]
    # Only the runs that made the outputs, which have no scores, are not ranked.
    assert {row["run_id"] for row in board["unranked"]} == {
        str(run.id) for run in unscored
    }


def test_the_live_wizard_and_drawer_rows_are_compared(auth_client, live):
    worlds, _, runs, metrics = live
    pair = ",".join(str(run.id) for run in runs[:2])
    base = f"/model-hub/datasets/{worlds[0].dataset.id}/results/"

    response = auth_client.get(f"{base}analysis/?runs={pair}")

    assert response.status_code == 200, response.data
    result = response.data["result"]
    assert result["unshared_evaluators"] == []
    (metric,) = result["metrics"]
    assert metric["key"] == str(metrics[0].id)
    (versus,) = metric["vs_baseline"]
    assert versus["availability"]["state"] == "available", versus
    assert (versus["delta"], versus["n"]) == (pytest.approx(-0.35), 2)

    grid = auth_client.get(f"{base}?runs={pair}")
    assert grid.status_code == 200, grid.data


def test_an_edit_in_the_drawer_is_still_ranked_apart(auth_client, live, prompt_version):
    worlds, _, runs, metrics = live
    edited = copy.deepcopy(LIVE_DRAWER)
    edited["run_config"]["pass_threshold"] = 0.8
    world = make_experiment(
        worlds[0].dataset, worlds[0].user, prompt_version, name="edited"
    )
    world.record_run(["a1", "a2"])
    metric, start = add_eval(
        auth_client,
        world,
        metrics[0].template,
        name="w8p2-out-eval",
        config=edited,
        model="",
    )

    # Its key is its own, not the one that the unedited rows share.
    shared = str(metrics[0].id)
    assert [list(comparison_keys(run).values()) for run in runs] == [[shared]] * 3
    assert list(comparison_keys(added_run(start)).values()) == [str(metric.id)]
