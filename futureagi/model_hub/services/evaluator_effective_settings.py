"""The settings an evaluator binding really runs with, in one form.

One evaluator can be bound to an experiment by the experiment wizard, the Manage
evals drawer, the API or the SDK, and each stores it in its own shape. The API may
store a column mapping and nothing else; the drawer also sends back the evaluator's
own definition and every run option at its default. Those bindings score alike, so
a comparison has to take them for one evaluator.

``effective_settings`` writes any binding in the shape of the simplest one: a
setting stays only when it changes what the binding would run without it. The
precedence is the engine's (``evaluations.engine.instance.create_eval_instance``).
Whenever the engine's answer is not certain the setting stays, so two evaluators
that may score differently are never taken for one. The simplest binding is its own
canonical form, so the identities already sealed for such bindings stay valid.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from agentic_eval.core_evals.fi_evals.eval_type import is_function_eval
from agentic_eval.core_evals.fi_utils.fi_code_execution import CodeExecution
from common.utils.data_injection import normalize as data_injection_flags
from evaluations.constants import FUTUREAGI_EVAL_TYPES
from evaluations.decision_models import has_decision_prefix
from evaluations.engine.instance import _RUNTIME_ALLOWED_KEYS
from evaluations.run_settings import run_settings
from model_hub.models.choices import ModelChoices, OwnerChoices
from model_hub.models.evals_metric import CompositeEvalChild
from model_hub.services.eval_template_as_of import (
    COMPOSITE,
    resolve_version_snapshot_field,
)
from model_hub.services.experiment_eval_pins import pinned_config
from model_hub.utils.composite_execution import resolve_child_weights
from model_hub.utils.function_eval_params import (
    _unwrap_schema_scalar,
    has_function_params_schema,
)

DEFAULT_MODEL = ModelChoices.TURING_LARGE.value
_AGENT = "AgentEvaluator"
_PROMPT = "CustomPromptEvaluator"
_DETERMINISTIC = "DeterministicEvaluator"
_CODE = "CustomCodeEval"
_TREE = "DecisionTreeEvaluator"

# What an evaluator runs with when neither the binding nor its definition says.
_RUN_DEFAULTS = {
    "agent_mode": "agent",
    "language": "python",
    "pass_threshold": 0.5,
    "summary": {"type": "concise"},
    "template_format": "mustache",
}
# Read from the template's or version's own columns, not from its config.
_COLUMNS = (
    "choice_scores",
    "choices",
    "error_localizer_enabled",
    "multi_choice",
    "pass_threshold",
)
# Read from ``run_config``, else beside the mapping, whatever the evaluator's type.
_RUN_KEYS = frozenset({"error_localizer_enabled", "higher_is_better", "pass_threshold"})
# Read beside the mapping by the runner, but not the same as in ``run_config``.
_READ_AT_TOP_LEVEL = frozenset({"choice_scores", "data_injection"})
# What each evaluator takes from the binding's own ``config``. The engine replaces
# every other key there with the definition's, or never reads it.
_READ_FROM_CONFIG = {
    _AGENT: frozenset(
        {
            "few_shot_examples",
            "kb_binding",
            "model_params",
            "reasoning_effort",
            "rule_prompt",
            "template_format",
        }
    ),
    _PROMPT: frozenset(
        {
            "few_shot_examples",
            "knowledge_base_id",
            "messages",
            "model_params",
            "reasoning_effort",
            "rule_prompt",
            "system_prompt",
            "template_format",
        }
    ),
    _DETERMINISTIC: frozenset(
        {
            "check_internet",
            "choices",
            "custom_eval",
            "few_shots",
            "input",
            "input_type",
            "knowledge_base_id",
            "multi_choice",
            "rule_prompt",
        }
    ),
    _CODE: frozenset({"code", "code_language", "language"}),
    _TREE: frozenset(),
}
# Read by the deterministic evaluator only when the binding also names a prompt.
_WITH_OWN_PROMPT = ("choices", "custom_eval", "multi_choice")
# Given to an evaluator only by its binding, even when the definition has a value.
_BINDING_ONLY = {
    _AGENT: frozenset({"kb_binding"}),
    _PROMPT: frozenset({"knowledge_base_id"}),
    _DETERMINISTIC: frozenset(
        {"check_internet", "few_shots", "input", "input_type", "knowledge_base_id"}
    ),
}
_OUTPUT_NAMES = {
    "pass_fail": "Pass/Fail",
    "percentage": "score",
    "deterministic": "choices",
}
# Handled by name below, or a note that never reaches the evaluator: the reason
# column only shows the explanation next to the score.
_NAMED = frozenset(
    {
        "config",
        "description",
        "mapping",
        "params",
        "pin_source",
        "reason_column",
        "run_config",
    }
)


@dataclass(frozen=True)
class EffectiveSettings:
    config: Any
    model: Any
    error_localizer: bool


def _is_empty(value):
    """An unset setting and its empty form run the same; ``0`` is a value."""
    return (
        value is None
        or value is False
        or (isinstance(value, (str, list, dict, tuple)) and not value)
    )


def _is_text(value):
    return isinstance(value, str) and bool(value.strip())


def _normal(key, value):
    """``value`` as the engine reads it, for the settings that have several spellings."""
    if isinstance(value, str) and key != "pass_threshold":
        return value.strip()
    if key == "pass_threshold":
        try:
            return float(value)
        except (TypeError, ValueError):
            return value
    if key == "data_injection" and isinstance(value, dict):
        flags = data_injection_flags(value)
        only_variables = [
            value[name] for name in ("variables_only", "variablesOnly") if name in value
        ]
        named = {flag: True for flag, on in flags.items() if on}
        named.pop("variables_only", None)
        # Asking for more than the variables is not the same as saying nothing.
        if any(not wanted for wanted in only_variables):
            named["variables_only"] = False
        return named
    if key == "tools" and value and not isinstance(value, dict):
        # The agent reads connectors from an object only; a list turns none on.
        return {"unread": value}
    if key == "tools" and value:
        if "connectors" in value:
            names = [str(name) for name in value.get("connectors") or []]
        else:
            names = [str(k) for k, on in value.items() if on and k != "internet"]
        return names + (["internet"] if value.get("internet") else [])
    if key == "summary" and isinstance(value, dict):
        return {name: item for name, item in value.items() if item}
    return value


def _turns(messages):
    """The turns the prompt judge sends: it skips system messages and blank ones."""
    if not isinstance(messages, list):
        return messages
    return [
        message
        for message in messages
        if not isinstance(message, dict)
        or (message.get("role") != "system" and _is_text(message.get("content")))
    ]


def _same(key, left, right):
    left, right = _normal(key, left), _normal(key, right)
    return left == right or (_is_empty(left) and _is_empty(right))


class _Definition:
    """One reading of an evaluator's saved definition."""

    def __init__(self, kind, config, columns, model, criteria):
        self.kind = kind
        self.config = config
        self.columns = columns
        self.criteria = criteria
        self.model = config.get("model") or model or DEFAULT_MODEL
        self.column_model = model
        specs = config.get("config")
        self.specs = specs if isinstance(specs, dict) else {}

    def default(self, key, *, decision=False):
        """What runs when the binding does not name ``key``."""
        config, columns = self.config, self.columns
        if key == "choices":
            scored = list(columns["choice_scores"] or {})
            if decision:
                return config.get("choices") or scored or columns["choices"]
            if self.kind == _DETERMINISTIC:
                return columns["choices"]
            return columns["choices"] or scored
        if key == "multi_choice" and decision:
            return config.get("multi_choice") or columns["multi_choice"]
        if key in _COLUMNS:
            value = columns[key]
        elif key in _BINDING_ONLY.get(self.kind, ()) and not decision:
            value = None
        elif key == "rule_prompt" and self.kind == _DETERMINISTIC:
            value = self.criteria
        elif key in ("language", "code_language") and self.kind == _CODE:
            code = config.get("code")
            value = config.get("language") or config.get("code_language")
            if not value and isinstance(code, str):
                value = CodeExecution(code=code).detect_language(code)
        elif key == "output_type":
            value = config.get("output")
            if decision:
                value = config.get("output_type") or value
            elif columns["choice_scores"] and value != "Pass/Fail":
                value = "choices"
        else:
            value = config.get(key)
        return _RUN_DEFAULTS.get(key) if value is None else value

    def runs(self, key, value, *, decision=False):
        """Whether ``value`` is what runs when the binding does not name ``key``."""
        default = self.default(key, decision=decision)
        if key == "messages" and not decision:
            return _same(key, _turns(value), _turns(default))
        return _same(key, value, default)

    def states(self, key, value):
        """Whether ``value`` is only a copy of what the definition says for ``key``."""
        copies = [
            source[key]
            for source in (self.config, self.specs, self.columns)
            if key in source
        ]
        if key == "output":
            copies.append(_OUTPUT_NAMES.get(self.columns["output_type_normalized"]))
        elif key == "rule_prompt":
            copies.append(self.criteria)
        return any(_same(key, value, copied) for copied in copies)


def _definitions(template, version, *, pinned):
    """Every reading of the definition a run of this binding can use.

    A pinned binding runs its version, laid over the template or on its own. An
    unpinned one runs the template or, once versions are built from, the version it
    resolved. They agree unless the template drifted from its version.
    """
    row = run_settings(template.config or {})
    names = (*_COLUMNS, "output_type_normalized")
    row_columns = {name: getattr(template, name, None) for name in names}

    def reading(config, columns, model, criteria):
        kind = config.get("eval_type_id") or row.get("eval_type_id") or ""
        return _Definition(kind, config, columns, model, criteria)

    readings = []
    if version is not None:
        saved = run_settings(version.config_snapshot or {})
        overlaid, own = dict(row_columns), dict(row_columns)
        for name in names:
            value = getattr(version, name, None)
            if value is not None and name not in ("choices", "multi_choice"):
                overlaid[name] = value
            value = resolve_version_snapshot_field(version, name)
            if value is not None:
                own[name] = value
        model = version.model or template.model
        criteria = version.criteria or template.criteria
        readings += [
            reading({**row, **saved}, overlaid, model, criteria),
            reading(saved or row, own, model, criteria),
        ]
    if not pinned:
        readings.append(reading(row, row_columns, template.model, template.criteria))
    return readings


class InheritedSettings:
    """What the bindings of one evaluator version run when they name no setting."""

    def __init__(self, template, version, *, pinned):
        self.pinned = pinned
        self.version = version
        self.template = template
        self.composite = template.template_type == COMPOSITE
        self.definitions = _definitions(template, version, pinned=pinned)
        self.links = None
        self.children: list[list[_Definition]] | None = None
        if self.composite:
            self._load_children()

    def _load_children(self):
        saved = getattr(self.version, "config_snapshot", None) or {}
        if (self.template.config or {}).get("jury") or saved.get("jury"):
            # A jury can run the children saved with it, so nothing is assumed.
            return
        self.links = list(
            CompositeEvalChild.objects.filter(parent=self.template, deleted=False)
            .select_related("child", "pinned_version")
            .order_by("order")
        )
        self.children = [
            _definitions(
                link.child,
                link.pinned_version,
                pinned=link.pinned_version is not None,
            )
            for link in self.links
            # A child with run options of its own never sees the composite's.
            if "run_config" not in (link.config or {})
        ]

    @property
    def kind(self):
        """The evaluator's type, or none when its readings disagree on it."""
        kinds = {definition.kind for definition in self.definitions}
        return kinds.pop() if len(kinds) == 1 else ""

    def reads_from_config(self):
        """What the evaluator takes from the binding's ``config``; None if unknown."""
        if all(
            d.config.get("function_eval") or has_function_params_schema(d.config)
            for d in self.definitions
        ):
            # Built from its definition and ``params`` alone, unless it runs code.
            return _READ_FROM_CONFIG.get(self.kind, frozenset())
        return _READ_FROM_CONFIG.get(self.kind)

    def uses_model(self):
        """Whether the evaluator asks a model at all."""
        return not all(
            d.kind == _CODE or d.config.get("function_eval") or is_function_eval(d.kind)
            for d in self.definitions
        )

    def inherits(self, key, value, *, read, decision=False):
        """Whether the binding runs the same without ``key`` set to ``value``.

        ``read`` says the engine takes ``key`` from there. Then every reading must
        give the same value; a setting never read only has to repeat one of them.
        """
        if all(d.runs(key, value, decision=decision) for d in self.definitions):
            return True
        return not read and any(d.states(key, value) for d in self.definitions)

    def children_inherit(self, key, value):
        """A composite hands its run options to its children, over their own."""
        if self.children is None:
            return False
        return all(
            d.runs(key, value) for definitions in self.children for d in definitions
        )


def _models(metric, binding_model, inherited):
    """The model names a run of this binding can ask, by the engine's precedence."""
    version_model = inherited.version.model if inherited.pinned else None
    names = set()
    for definition in inherited.definitions:
        if (
            definition.kind in FUTUREAGI_EVAL_TYPES
            and inherited.template.owner == OwnerChoices.USER.value
            and definition.column_model
        ):
            names.add(definition.column_model)
            continue
        chosen = metric.model or definition.model
        names.add(binding_model or chosen)
        # The dataset runner puts a pinned version's model before the binding's
        # own column; the experiment runner does not.
        names.add(binding_model or version_model or chosen)
    if inherited.kind == _TREE:
        # A tree asks the judges its own nodes name.
        return [DEFAULT_MODEL]
    if not inherited.uses_model():
        # Only a decision model replaces the code; any other name is not read.
        names = {name if has_decision_prefix(name) else DEFAULT_MODEL for name in names}
    return sorted(names)


def _names_version(label, version):
    return isinstance(label, str) and label.lower() == f"v{version.version_number}"


def _composite_settings(metric, config, inherited):
    """A composite's own form: it has no prompt or judge, only options and weights."""
    run_config, inner = config["run_config"], config["config"]
    localizer = run_config.get("error_localizer_enabled")
    asked = bool(metric.error_localizer or localizer)
    kept_run = {
        key: _normal(key, value)
        for key, value in run_config.items()
        if key != "error_localizer_enabled"
        and not inherited.children_inherit(key, value)
    }
    forwarded = _RUN_KEYS | _READ_AT_TOP_LEVEL | {"model"}
    weights = None
    if inherited.links:
        weights = resolve_child_weights(inherited.links, None)
    out = {}
    for key, value in config.items():
        if key in _NAMED:
            continue
        if key == "composite_weight_overrides" and weights is not None:
            same = isinstance(value, dict) and (
                resolve_child_weights(inherited.links, value) == weights
            )
        elif key == "error_localizer_enabled":
            asked, same = asked or bool(value), True
        elif key in forwarded:
            same = inherited.children_inherit(key, value)
        else:
            same = inherited.inherits(key, value, read=False)
        if not same:
            out[key] = value
    if kept_run:
        out["run_config"] = kept_run
    if kept_inner := {key: value for key, value in inner.items() if value is not None}:
        out["config"] = kept_inner
    overrides = metric.composite_weight_overrides
    if overrides:
        resolved = (
            resolve_child_weights(inherited.links, overrides)
            if weights is not None
            else overrides
        )
        if resolved != weights:
            # Not the key above: only the binding's own column changes the score.
            out["child_weights"] = resolved
    if asked and inherited.inherits("error_localizer_enabled", True, read=True):
        asked = False
    return out, metric.model or DEFAULT_MODEL, asked


def _single_settings(metric, config, inherited):
    run_config, inner = config["run_config"], config["config"]
    models = _models(metric, run_config.get("model") or config.get("model"), inherited)
    decision = any(has_decision_prefix(name) for name in models)
    kind = inherited.kind
    # A decision model runs its own evaluator, whatever the definition's type.
    allowed = _RUNTIME_ALLOWED_KEYS.get("JevEvaluator" if decision else kind, ())
    run_keys = (_RUN_KEYS | set(allowed)) - {"model"}
    own_prompt = kind == _DETERMINISTIC and "rule_prompt" in inner
    if own_prompt:
        # With a prompt of its own it takes none of these from the definition.
        inner = {**dict.fromkeys(_WITH_OWN_PROMPT), **inner}

    # The value of each run option, from the first place the engine looks.
    options = {}
    for key in run_keys:
        layers = [run_config]
        if key in _RUN_KEYS:
            layers.append(config)
        if key == "higher_is_better":
            layers.append(inner)
        value = next(
            (layer[key] for layer in layers if layer.get(key) is not None), None
        )
        if key == "error_localizer_enabled" and metric.error_localizer:
            value = True
        if value is not None:
            options[key] = value

    def inherits(key, value, *, read):
        return inherited.inherits(key, value, read=read, decision=decision)

    def is_noise(key, value, *, read):
        if key == "version_pin":
            return _names_version(value, inherited.version)
        if key == "model" and value in models:
            return True
        # Repeating the option that runs adds nothing to it.
        if key in options and _same(key, value, options[key]):
            return True
        return inherits(key, value, read=read)

    kept_run = {
        key: _normal(key, value)
        for key, value in options.items()
        if not inherits(key, value, read=True)
    }
    if (
        "reasoning_effort" in run_config
        and "reasoning_effort" in run_keys
        and run_config["reasoning_effort"] is None
        and any(
            d.config.get("reasoning_effort") is not None
            or (
                isinstance(d.config.get("model_params"), dict)
                and d.config["model_params"].get("reasoning_effort") is not None
            )
            for d in inherited.definitions
        )
    ):
        kept_run["reasoning_effort"] = None
    for key, value in run_config.items():
        if key not in run_keys and key != "model":
            if not is_noise(key, value, read=False):
                kept_run[key] = _normal(key, value)

    asked = kept_run.get("error_localizer_enabled") is True
    if asked:
        # Each writer keeps this switch in another place; the column is the oldest.
        del kept_run["error_localizer_enabled"]

    reads = inherited.reads_from_config()
    specs = inherited.definitions[0].specs if kind == _CODE else {}
    kept_inner = {}
    for key, value in inner.items():
        if isinstance(specs.get(key), dict):
            # A code evaluator's own argument: its default, unless the binding sets it.
            argument = _unwrap_schema_scalar(value)
            if not all(
                _same(key, argument, _unwrap_schema_scalar(d.specs.get(key)))
                for d in inherited.definitions
            ):
                kept_inner[key] = argument
            continue
        # Of an evaluator not listed above, any setting may reach its constructor.
        if reads is None and not decision:
            noise = _is_empty(value) or (key == "model" and value in models)
        else:
            noise = is_noise(key, value, read=decision or key in reads)
        if not noise:
            kept_inner[key] = _normal(key, value)
    if own_prompt and any(key in kept_inner for key in _WITH_OWN_PROMPT):
        # The prompt, even unchanged, is what makes the evaluator read them.
        kept_inner["rule_prompt"] = _normal("rule_prompt", inner["rule_prompt"])

    out = {}
    for key, value in config.items():
        if key in _NAMED or key == "model":
            continue
        # The wizard's own name for the pass mark, which it also sends as one.
        known = "pass_threshold" if key == "threshold" else key
        if is_noise(known, value, read=known in _READ_AT_TOP_LEVEL):
            continue
        if key in _RUN_KEYS and key in options:
            # ``run_config`` names the same option and wins.
            continue
        out[key] = _normal(known, value)
    if kept_run:
        out["run_config"] = kept_run
    if kept_inner:
        out["config"] = kept_inner
    return out, models[0] if len(models) == 1 else models, asked


def effective_settings(metric, inherited):
    """``metric``'s settings in their one form, for a comparison only.

    ``metric.config`` must already be free of credentials. Nothing is changed.
    """
    config = metric.config or {}
    if not isinstance(config, dict) or not all(
        isinstance(config.get(name) or {}, dict)
        for name in ("config", "mapping", "run_config")
    ):
        return EffectiveSettings(metric.config, metric.model, metric.error_localizer)
    config = {
        **config,
        "config": config.get("config") or {},
        "run_config": config.get("run_config") or {},
    }
    settings = _composite_settings if inherited.composite else _single_settings
    out, model, error_localizer = settings(metric, config, inherited)
    mapping = config.get("mapping") or {}
    if not inherited.composite:
        # An input mapped to nothing is an input that is not mapped.
        mapping = {k: v for k, v in mapping.items() if v is not None and v != ""}
    out["mapping"] = mapping
    out["reason_column"] = True
    if config.get("params"):
        out["params"] = config["params"]
    if inherited.pinned:
        out = pinned_config(out, inherited.version)
    return EffectiveSettings(out, model, error_localizer)
