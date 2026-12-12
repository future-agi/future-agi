"""
Evaluator instance creation.

Extracted from EvaluationRunner._create_eval_instance(), _prepare_eval_config(),
_prepare_futureagi_config(), _resolve_version(), _apply_version_overrides().

These functions take explicit parameters instead of reading from `self`.
"""

from typing import Any

import structlog

from agentic_eval.core_evals.run_prompt.litellm_models import InvalidCustomModelKeyError
from evaluations.constants import SERVING_EMBEDDING_EVAL_TYPES
from model_hub.utils.custom_model_credentials import PROVIDER_UNKNOWN

logger = structlog.get_logger(__name__)
_DEFAULT_MODEL = object()
_UNSET_VERSION = object()

#: ``create_eval_instance(managed_judge_billing=...)``: the caller settles a
#: managed judge's provider cost only through the credit meter and bills
#: no second amount for it (EvaluationRunner without the legacy combined
#: billing). Any other caller gets the visible cut refusal for a managed judge
#: (each of them bills the evaluation's LLM cost again).
MANAGED_JUDGE_SINGLE_METER = "dsx_single_meter"

#: Refusal for a pinned version whose model needs a key or provider the
#: organization does not have. Raised before the evaluator is built.
PINNED_VERSION_MODEL_KEY_MESSAGE = (
    "This evaluation's saved version uses a different model than its key "
    "allows. Pick a key for that model or unpin the version."
)

#: Refusal for an LLM-as-a-judge evaluator with no model. Raised before the
#: evaluator is built.
JUDGE_MODEL_REQUIRED_MESSAGE = (
    "This evaluation has no model set. Pick a model for it and run it again."
)

#: Binding config key and values marking whether a version pin was selected
#: explicitly by the user or auto-pinned from an in-place binding edit.
PIN_SOURCE_KEY = "pin_source"
PIN_SOURCE_EXPLICIT = "explicit"
PIN_SOURCE_AUTO = "auto"
VALID_PIN_SOURCES = frozenset({PIN_SOURCE_EXPLICIT, PIN_SOURCE_AUTO})


def mark_pin_source(config, source):
    """Return a shallow copy of ``config`` with ``pin_source`` set or cleared.

    ``source`` must be ``"explicit"``, ``"auto"``, or ``None`` (clears the marker).
    """
    if source is not None and source not in VALID_PIN_SOURCES:
        raise ValueError(
            f"Invalid pin source {source!r}; expected 'explicit', 'auto', or None."
        )
    updated = dict(config) if isinstance(config, dict) else {}
    if source is None:
        updated.pop(PIN_SOURCE_KEY, None)
    else:
        updated[PIN_SOURCE_KEY] = source
    return updated


def pin_source_for_metric(metric):
    """Return ``"explicit"``, ``"auto"``, or ``None`` for a metric's live pin."""
    pinned = getattr(metric, "pinned_version", None)
    pinned_id = getattr(metric, "pinned_version_id", None)
    if pinned_id is None and pinned is None:
        return None
    if pinned is not None and getattr(pinned, "deleted", False):
        return None
    config = getattr(metric, "config", None)
    if isinstance(config, dict):
        marked = config.get(PIN_SOURCE_KEY)
        if marked in VALID_PIN_SOURCES:
            return marked
        if config.get("version_pin"):
            return PIN_SOURCE_EXPLICIT
    return PIN_SOURCE_AUTO


def resolve_pin_metadata(metric):
    """Pin identity and explicit/auto origin for a metric binding."""
    source = pin_source_for_metric(metric)
    if source is None:
        return {
            "pinned_version_id": None,
            "version_number": None,
            "pin_source": None,
        }
    pinned = getattr(metric, "pinned_version", None)
    pinned_id = getattr(metric, "pinned_version_id", None)
    if pinned_id is None and pinned is not None:
        pinned_id = getattr(pinned, "id", None)
    return {
        "pinned_version_id": str(pinned_id) if pinned_id is not None else None,
        "version_number": getattr(pinned, "version_number", None),
        "pin_source": source,
    }


class _PinnedTemplateView:
    """Snapshot-backed view of ``eval_template`` for a pinned version run.

    Configuration fields come strictly from ``resolved_version`` and its
    ``config_snapshot`` so later edits to the live ``eval_template`` are
    ignored. Identity and tenant attributes still delegate to ``eval_template``.
    """

    def __init__(self, eval_template, resolved_version):
        from copy import deepcopy

        self._template = eval_template
        snapshot = getattr(resolved_version, "config_snapshot", None)
        live_config = getattr(eval_template, "config", None) or {}
        if isinstance(snapshot, dict) and snapshot:
            cfg = deepcopy(snapshot)
            if "eval_type_id" not in cfg and "eval_type_id" in live_config:
                cfg["eval_type_id"] = live_config["eval_type_id"]
            self.config = cfg
            self.criteria = (
                resolved_version.criteria
                if getattr(resolved_version, "criteria", None) is not None
                else cfg.get("rule_prompt", "")
            )
            self.model = getattr(resolved_version, "model", None) or cfg.get("model")
            ver_threshold = getattr(resolved_version, "pass_threshold", None)
            self.pass_threshold = (
                ver_threshold
                if ver_threshold is not None
                else cfg.get("pass_threshold")
            )
            ver_scores = getattr(resolved_version, "choice_scores", None)
            self.choice_scores = (
                deepcopy(ver_scores)
                if ver_scores is not None
                else deepcopy(cfg.get("choice_scores"))
            )
            if "choices" in cfg:
                self.choices = deepcopy(cfg["choices"])
            elif isinstance(self.choice_scores, dict) and self.choice_scores:
                self.choices = list(self.choice_scores.keys())
            else:
                self.choices = []
            self.multi_choice = bool(cfg.get("multi_choice", False))
            self.output_type_normalized = getattr(
                resolved_version, "output_type_normalized", None
            )
        else:
            self.config = deepcopy(live_config)
            self.criteria = getattr(eval_template, "criteria", "")
            self.model = getattr(resolved_version, "model", None) or getattr(
                eval_template, "model", None
            )
            ver_threshold = getattr(resolved_version, "pass_threshold", None)
            self.pass_threshold = (
                ver_threshold
                if ver_threshold is not None
                else getattr(eval_template, "pass_threshold", None)
            )
            ver_scores = getattr(resolved_version, "choice_scores", None)
            self.choice_scores = (
                deepcopy(ver_scores)
                if ver_scores is not None
                else deepcopy(getattr(eval_template, "choice_scores", None))
            )
            self.choices = deepcopy(getattr(eval_template, "choices", None))
            self.multi_choice = bool(getattr(eval_template, "multi_choice", False))
            self.output_type_normalized = getattr(
                resolved_version, "output_type_normalized", None
            )

    def __getattr__(self, name):
        return getattr(self._template, name)


# Per-evaluator allow-list for per-binding ``run_config`` overrides. Caps
# the runtime-tunable surface — both evaluators accept ``**kwargs`` so
# unknown keys would silently pass through rather than raise. ``model`` is
# excluded from CustomPromptEvaluator: ``prepare_eval_config`` derives
# api_key / provider from the resolved model upstream (see line ~301-320),
# and overwriting ``config["model"]`` after that derivation would leave
# stale auth on the config dict. ``error_localizer_enabled`` is handled at
# the surface-runner layer (Temporal activities, inline-eval polling,
# dataset runner), not on the evaluator instance — kept out of both
# allow-lists.
_RUNTIME_ALLOWED_KEYS = {
    "JevEvaluator": {
        "pass_threshold",
        "reverse_output",
        "choice_scores",
        "output_type",
        "choices",
        "jev_mapping",
        # Keep unsupported binding settings visible to typed validation instead
        # of silently dropping them on SDK/worker entry points.
        "multi_choice",
        "agent_mode",
        "check_internet",
        "knowledge_base_id",
        "knowledge_bases",
        "tools",
        "data_injection",
        "messages",
        "few_shot_examples",
        "ground_truth_few_shot",
        "input_data_types",
    },
    "AgentEvaluator": {
        "model",
        "agent_mode",
        "check_internet",
        "knowledge_base_id",
        "knowledge_bases",
        "tools",
        "data_injection",
        "summary",
        "pass_threshold",
        "output_type",
        "choices",
        "choice_scores",
        "reverse_output",
        "multi_choice",
    },
    "CustomPromptEvaluator": {
        "check_internet",
        "multi_choice",
        "pass_threshold",
        "output_type",
        "choices",
        "choice_scores",
        "reverse_output",
        "knowledge_base_id",
        "knowledge_bases",
    },
}


def version_number_from_runtime_config(runtime_config):
    """Extract an explicit integer version number from a binding's runtime config.

    Tasks (CustomEvalConfig) and simulations (SimulateEvalConfig) persist their
    explicit version pin inside their JSON config (``config.version_pin`` or
    ``config.run_config.version_pin``, e.g. ``"v2"``) without requiring a new
    foreign-key column. Moving aliases like ``"latest"`` or empty values return
    ``None`` so unpinned runs continue using the live template.
    """
    if not isinstance(runtime_config, dict):
        return None
    run_cfg = runtime_config.get("run_config")
    raw_pin = (
        run_cfg.get("version_pin")
        if isinstance(run_cfg, dict) and run_cfg.get("version_pin") not in (None, "")
        else runtime_config.get("version_pin")
    )
    if raw_pin is None or isinstance(raw_pin, bool):
        return None
    if isinstance(raw_pin, int):
        return raw_pin if raw_pin > 0 else None
    if isinstance(raw_pin, str):
        cleaned = raw_pin.strip().lower()
        if cleaned.startswith("v"):
            cleaned = cleaned[1:]
        if cleaned.isdigit():
            num = int(cleaned)
            return num if num > 0 else None
    return None


def resolve_version(eval_template, version_number=None, organization=None):
    """
    The live version ``version_number`` names, or None.

    Only an explicit number resolves: callers pass one for a version the
    binding pins. With no number the run uses the live template, so the
    template's default version is not looked up here.

    Extracted from EvaluationRunner._resolve_version (eval_runner.py:1630).
    """
    if version_number is None:
        return None
    from django.db import models

    from model_hub.models.evals_metric import EvalTemplateVersion

    if organization is None:
        organization = getattr(eval_template, "organization", None)

    # A lookup error is not swallowed: a pinned run must not quietly fall
    # back to the live template.
    return (
        EvalTemplateVersion.all_objects.filter(
            eval_template=eval_template,
            version_number=version_number,
            deleted=False,
        )
        .filter(
            models.Q(organization__isnull=True) | models.Q(organization=organization)
        )
        .first()
    )

    if organization is None:
        organization = getattr(eval_template, "organization", None)

    if version_number is not None:
        candidate = (
            EvalTemplateVersion.all_objects.filter(
                eval_template_id=eval_template.pk,
                version_number=version_number,
            )
            .filter(
                models.Q(organization__isnull=True)
                | models.Q(organization=organization)
            )
            .order_by("deleted")
            .first()
        )
        if candidate is None:
            raise EvalTemplateVersion.DoesNotExist(
                f"EvalTemplateVersion {version_number} not found for template {eval_template.pk}"
            )
        if candidate.deleted:
            return EvalTemplateVersion.objects.get_default(eval_template)
        return candidate

    return EvalTemplateVersion.objects.get_default(eval_template)


def _pinned_model_choice(
    eval_template, version_model, *, model, model_override, keep_model, binding_model
):
    """(pinned_model, crosses_model) for a run whose version names a model.

    pinned_model is the version's model when it is the model that runs: not
    for a playground selection, a Jev selection or a caller that keeps its
    own model (keep_model). crosses_model says it replaces another model, or
    differs from the live template's model (whose stored provider belongs to
    that model), so provider and key must be found for it.
    """
    template_model = (eval_template.config or {}).get("model")
    supplied_model = None if model is _DEFAULT_MODEL else model
    effective_model = (
        model_override
        or binding_model
        or supplied_model
        or version_model
        or template_model
    )
    jev_selection = any(
        isinstance(value, str) and value.lower().startswith("jev-")
        for value in (template_model, version_model, effective_model)
    )
    if not version_model or jev_selection or model_override or keep_model:
        return None, False
    replaced = "turing_large" if model is _DEFAULT_MODEL else (model or template_model)
    crosses = version_model != replaced or version_model != template_model
    return version_model, crosses


def _judge_scope(eval_template, organization_id=None, workspace_id=None):
    """The organization and workspace a judge's key is looked up for."""
    org_id = organization_id or (
        str(eval_template.organization.id)
        if getattr(eval_template, "organization", None)
        else None
    )
    ws_id = workspace_id or (
        str(eval_template.workspace.id)
        if getattr(eval_template, "workspace", None)
        else None
    )
    return org_id, ws_id


def _require_pinned_model_key(model, organization_id, workspace_id):
    """Refuse a pinned model the organization has no key or route for."""
    from model_hub.models.choices import ModelChoices

    keyless = {
        ModelChoices.TURING_LARGE.value,
        ModelChoices.TURING_SMALL.value,
        ModelChoices.TURING_FLASH.value,
    }
    if not model or model in keyless:
        return
    try:
        _get_api_key(model, organization_id, workspace_id, allow_managed=True)
    except ValueError:
        raise ValueError(PINNED_VERSION_MODEL_KEY_MESSAGE) from None


def pinned_run_choice(
    eval_template,
    *,
    version_number,
    model=_DEFAULT_MODEL,
    runtime_config=None,
    organization_id=None,
    keep_model=False,
):
    """(pinned_model, crosses_model) as create_eval_instance will choose them.

    pinned_model is the pinned version's model when that is the model the
    evaluator runs, else None (no version number, no model on the version,
    a Jev selection or a caller that keeps its own model). Runners use it to
    limit-check, debit and record the model that actually runs, and to refuse
    a pinned model with no key before anything is charged.
    """
    if version_number is None or eval_template is None:
        return None, False
    if organization_id:
        from accounts.models.organization import Organization

        org = Organization.objects.filter(id=organization_id).first()
    else:
        org = getattr(eval_template, "organization", None)
    resolved = resolve_version(eval_template, version_number, org)
    binding = runtime_config or {}
    binding_model = (binding.get("run_config") or {}).get("model") or binding.get(
        "model"
    )
    return _pinned_model_choice(
        eval_template,
        getattr(resolved, "model", None),
        model=model,
        model_override=None,
        keep_model=keep_model,
        binding_model=binding_model,
    )


def charged_model_for_metric(metric):
    """The model a run of ``metric`` is limit-checked and charged under.

    The model that actually runs: the metric's live pin's model when the
    engine runs it (the same choice as pinned_run_choice, which the runner
    makes), else the metric's own model exactly as before. For callers that
    check usage limits before a runner exists.
    """
    card = getattr(metric, "model", None)
    if getattr(metric, "pinned_version_id", None) is None:
        return card
    pinned = metric.pinned_version
    if pinned is None or getattr(pinned, "deleted", False):
        return card
    organization_id = getattr(metric, "organization_id", None)
    pinned_model, _ = pinned_run_choice(
        metric.template,
        version_number=pinned.version_number,
        model=card,
        runtime_config=metric.config,
        organization_id=str(organization_id) if organization_id else None,
    )
    return pinned_model or card


def refuse_pinned_model_without_key(
    eval_template,
    *,
    version_number,
    model=_DEFAULT_MODEL,
    runtime_config=None,
    organization_id=None,
    workspace_id=None,
    keep_model=False,
    choice=None,
):
    """Refuse, before anything is charged, a pinned model with no key.

    The same model choice create_eval_instance makes (``choice`` when the
    caller already has it from pinned_run_choice). Runners call this before
    their up-front debit, so a refused evaluator leaves no charge and no
    refund. The lookup is the one an unpinned evaluator naming that model
    gets (_get_api_key with allow_managed): a stored key, else a managed
    route the gateway admits, else the refusal. Only the LLM-as-judge
    evaluator looks a key up before it runs, pinned or not, so only it is
    checked here; an agent evaluator finds its own key when it runs, pinned
    or not, and Turing models need none.
    """
    if version_number is None or eval_template is None:
        return
    eval_type_id = (eval_template.config or {}).get("eval_type_id", "")
    if eval_type_id != "CustomPromptEvaluator":
        return
    pinned_model, crosses_model = choice or pinned_run_choice(
        eval_template,
        version_number=version_number,
        model=model,
        runtime_config=runtime_config,
        organization_id=organization_id,
        keep_model=keep_model,
    )
    if crosses_model:
        _require_pinned_model_key(
            pinned_model, *_judge_scope(eval_template, organization_id, workspace_id)
        )


def apply_version_overrides(
    config, resolved_version, criteria=None, saved_choices=False, preserve_model=False
):
    """
    Apply prompt overrides from the resolved version to the config.

    Returns (config, criteria) where criteria may be updated from the version.

    The version's saved choice definition (choices, choice_scores,
    multi_choice and output type) replaces the live one only with
    ``saved_choices``, which callers set for a version the binding pins. A
    default version resolved for an unpinned run keeps the template's live
    choices, which the template editor changes in place.

    Extracted from EvaluationRunner._apply_version_overrides (eval_runner.py:1678).
    """
    if not resolved_version:
        return config, criteria

    from model_hub.utils.prompt_migration import prompt_messages_to_flat_config

    flat = prompt_messages_to_flat_config(resolved_version.prompt_messages or [])

    if flat.get("system_prompt") is not None:
        config["system_prompt"] = flat["system_prompt"]
    if flat.get("rule_prompt") is not None:
        config["rule_prompt"] = flat["rule_prompt"]
    if flat.get("criteria") is not None and criteria is None:
        criteria_text = flat["criteria"]
        required_keys = config.get("required_keys", [])
        for i, key in enumerate(required_keys):
            criteria_text = criteria_text.replace(
                f"{{{{{key}}}}}", f"{{{{variable_{i + 1}}}}}"
            )
        criteria = criteria_text

    if resolved_version.model and not preserve_model:
        config["model"] = resolved_version.model

    from evaluations.engine.version_choices import version_choice_config

    if saved_choices and "output_type" in config:
        config.update(version_choice_config(None, resolved_version))
    return config, criteria


#: Turn names in a version's prompt messages that were derived from a flat
#: config (system evaluations and backfilled versions). Such versions apply
#: through prompt_messages_to_flat_config in apply_version_overrides.
_NAMED_PROMPT_TURNS = frozenset({"eval_prompt", "criteria"})


def pinned_version_prompt(resolved_version):
    """The prompt a version saved, or None when it applies as before.

    A version whose prompt messages name their turns (eval_prompt, criteria)
    applies through apply_version_overrides. A version saved from the
    evaluation editor, or saved with the evaluation when it was created,
    names no turn: its prompt is the config it saved (config_snapshot), the
    one the evaluation ran with when the version was saved. A snapshot with
    no rule prompt also applies as before.

    Its system prompt is the snapshot's own. The editor's System turn is
    sent as the rule prompt, and the editor never stores a system prompt,
    so a version it saved runs the judge's generated system message, as the
    evaluation did.
    """
    if resolved_version is None:
        return None
    turns = getattr(resolved_version, "prompt_messages", None) or []
    if any(
        isinstance(turn, dict) and turn.get("name") in _NAMED_PROMPT_TURNS
        for turn in turns
    ):
        return None
    snapshot = getattr(resolved_version, "config_snapshot", None)
    if not isinstance(snapshot, dict):
        return None
    rule_prompt = snapshot.get("rule_prompt")
    if not isinstance(rule_prompt, str) or not rule_prompt:
        return None
    saved = snapshot.get("messages")
    messages = (
        [turn for turn in saved if isinstance(turn, dict)]
        if isinstance(saved, list)
        else []
    )
    examples = snapshot.get("few_shot_examples")
    return {
        "rule_prompt": rule_prompt,
        "system_prompt": snapshot.get("system_prompt"),
        "messages": messages,
        "few_shot_examples": examples if isinstance(examples, list) else [],
    }


def apply_pinned_version_prompt(config, resolved_version, eval_template):
    """Run the prompt an explicitly pinned version saved.

    ``resolved_version`` is the version a binding pins (create_eval_instance
    resolves one only for an explicit version number). Its saved prompt
    (pinned_version_prompt) replaces both the prompt the binding copied and
    the live template's: the rule prompt of an LLM-as-judge or agent
    evaluator, and for an LLM-as-judge also the system prompt, the extra
    turns and the few-shot examples; a version saved without turns or
    examples runs none. Model, threshold and choices are not changed here.
    """
    eval_type_id = (eval_template.config or {}).get("eval_type_id", "")
    if eval_type_id not in ("CustomPromptEvaluator", "AgentEvaluator"):
        return config
    prompt = pinned_version_prompt(resolved_version)
    if prompt is None:
        return config
    config["rule_prompt"] = prompt["rule_prompt"]
    if eval_type_id != "CustomPromptEvaluator":
        return config
    config["system_prompt"] = prompt["system_prompt"]
    if prompt["messages"]:
        config["messages"] = prompt["messages"]
    else:
        config.pop("messages", None)
    from model_hub.utils.few_shot_examples import expand_static_few_shot_examples

    examples = expand_static_few_shot_examples(
        prompt["few_shot_examples"],
        organization=getattr(eval_template, "organization", None),
    )
    if examples:
        config["few_shot_examples"] = examples
    else:
        config.pop("few_shot_examples", None)
    return config


def resolve_pass_threshold(
    eval_template,
    runtime_config: dict | None = None,
    resolved_version=None,
) -> float:
    """Priority: runtime_config[run_config][pass_threshold] > runtime_config[pass_threshold] > resolved_version.pass_threshold > eval_template.pass_threshold > 0.5."""
    if isinstance(runtime_config, dict):
        run_config = runtime_config.get("run_config") or {}
        if (
            isinstance(run_config, dict)
            and run_config.get("pass_threshold") is not None
        ):
            return float(run_config["pass_threshold"])
        if runtime_config.get("pass_threshold") is not None:
            return float(runtime_config["pass_threshold"])

    if resolved_version is not None:
        version_threshold = getattr(resolved_version, "pass_threshold", None)
        if version_threshold is not None:
            return float(version_threshold)

    template_threshold = getattr(eval_template, "pass_threshold", None)
    if template_threshold is not None:
        return float(template_threshold)

    return 0.5


def resolve_binding_model(
    runtime_config: dict | None,
    eval_template,
) -> str | None:
    """Priority: runtime_config[run_config][model] > runtime_config[model] > eval_template.config[model]."""
    if isinstance(runtime_config, dict):
        run_config = runtime_config.get("run_config") or {}
        if isinstance(run_config, dict):
            nested = run_config.get("model")
            if nested:
                return nested
        top_level = runtime_config.get("model")
        if top_level:
            return top_level

    template_config = getattr(eval_template, "config", None) or {}
    return template_config.get("model")


SUMMARY_TEMPLATE_UNAVAILABLE_MESSAGE = (
    "Summary template is unavailable. Choose another summary."
)


class SummaryTemplateUnavailable(ValueError):
    """A playground run names a saved summary template it cannot use."""


def resolve_summary_config(summary, organization_id, *, strict=False):
    """The summary the agent evaluator runs for the editor's ``custom:<id>``.

    The evaluator takes inline custom criteria, not a saved-template id. With
    ``strict`` (the eval playground request) the id resolves to the saved
    template's criteria in the caller's organization; a malformed, missing,
    deleted, other-organization or empty template raises
    SummaryTemplateUnavailable before anything is billed. Every other run logs
    a warning and keeps the concise summary it has always produced. Presets and
    inline summaries are returned unchanged.
    """
    summary_type = summary.get("type") if isinstance(summary, dict) else None
    if not isinstance(summary_type, str) or not summary_type.startswith("custom:"):
        return summary

    template_id = summary_type.removeprefix("custom:")
    if not strict:
        logger.warning(
            "summary_template_not_applied",
            summary_template_id=template_id,
            fallback="concise",
        )
        return {"type": "concise"}

    from uuid import UUID

    try:
        UUID(template_id)
    except ValueError:
        raise SummaryTemplateUnavailable(SUMMARY_TEMPLATE_UNAVAILABLE_MESSAGE) from None

    template = None
    if organization_id:
        from model_hub.models.eval_summary_template import EvalSummaryTemplate

        template = EvalSummaryTemplate.objects.filter(
            id=template_id, organization_id=organization_id
        ).first()
    if template is None or not (template.criteria or "").strip():
        raise SummaryTemplateUnavailable(SUMMARY_TEMPLATE_UNAVAILABLE_MESSAGE)
    return {"type": "custom", "custom": template.criteria}


def choice_score_override(runtime_config: dict | None) -> dict | None:
    """The binding's per-evaluation choice score edit, or None.

    Priority: runtime_config[run_config][choice_scores] > runtime_config[choice_scores]
    (observe and simulate bindings store the edit at the top level). Only a
    non-empty dict is an override.
    """
    if not isinstance(runtime_config, dict):
        return None
    run_config = runtime_config.get("run_config")
    if isinstance(run_config, dict):
        nested = run_config.get("choice_scores")
        if isinstance(nested, dict) and nested:
            return nested
    top_level = runtime_config.get("choice_scores")
    if isinstance(top_level, dict) and top_level:
        return top_level
    return None


_CHOICE_SCORES_UNSET = object()


def resolve_choice_scores(
    eval_template,
    runtime_config: dict | None = None,
    *,
    base_scores=_CHOICE_SCORES_UNSET,
):
    """Overlay named binding scores on the selected live or saved choice map.

    Omitting ``base_scores`` preserves the two-argument live-template API.
    An explicitly supplied None or empty saved map must not fall back to live
    scores. Without an override the selected map is returned unchanged.
    """
    if base_scores is _CHOICE_SCORES_UNSET:
        base_scores = getattr(eval_template, "choice_scores", None)
    override = choice_score_override(runtime_config)
    if override is None:
        return base_scores
    base = base_scores if isinstance(base_scores, dict) else {}
    return {**base, **override}


_OPENROUTER_VENDOR_MAP: dict[str, str] = {
    "openai": "openai",
    "anthropic": "anthropic",
    "gemini": "google",
    "mistral": "mistralai",
    "deepseek": "deepseek",
    "xai": "x-ai",
    "cohere": "cohere",
    "cohere_chat": "cohere",
    "perplexity": "perplexity",
    "groq": "groq",
}


def _to_openrouter_model_slug(model: str, provider: str) -> str | None:
    """Convert a direct provider model id (e.g. ``gpt-4o-mini``) to an OpenRouter slug."""
    if not isinstance(model, str) or not model.strip():
        return None
    cleaned = model.strip()
    if cleaned.startswith("openrouter/"):
        return cleaned
    vendor = _OPENROUTER_VENDOR_MAP.get((provider or "").strip().lower())
    if not vendor:
        return None
    if "/" in cleaned:
        return f"openrouter/{cleaned}"
    return f"openrouter/{vendor}/{cleaned}"


def _get_credentials_and_model(model, organization_id, workspace_id=None):
    """Resolve ``(api_key, credential_provider, resolved_model)`` for an eval judge.

    First resolves the direct provider's saved credential (custom model,
    ``model_hub.ApiKey``, or AI Gateway BYOK). When the direct provider has no
    key configured (``MissingProviderKeyError``) and the org/workspace has an
    active ``openrouter`` credential, transparently routes the judge through
    OpenRouter with the matching ``openrouter/<vendor>/<model>`` slug.
    """
    from agentic_eval.core_evals.run_prompt.litellm_models import (
        LiteLLMModelManager,
        MissingProviderKeyError,
    )

    model_manager = LiteLLMModelManager(
        model,
        organization_id=organization_id,
        exclude_providers="custom",
        workspace_id=workspace_id,
    )
    try:
        api_key = model_manager.get_api_key(
            organization_id=organization_id, workspace_id=workspace_id
        )
        resolved_model = model_manager.resolved_model_name or model
        credential_provider = model_manager.credential_provider
    except MissingProviderKeyError as missing_exc:
        if type(missing_exc) is not MissingProviderKeyError:
            raise
        openrouter_model = _to_openrouter_model_slug(model, missing_exc.provider)
        if not openrouter_model or not organization_id:
            raise
        try:
            api_key = model_manager.get_provider_api_key(
                organization_id, "openrouter", workspace_id
            )
        except MissingProviderKeyError:
            raise missing_exc from None
        resolved_model = openrouter_model
        credential_provider = "openrouter"

    if not api_key:
        raise ValueError(f"No API key found for organization {organization_id}")
    if not credential_provider:
        # Saved credentials with no provider can't be sent to a known provider.
        raise InvalidCustomModelKeyError("", PROVIDER_UNKNOWN)

    return api_key, credential_provider, resolved_model


def _get_credentials(model, organization_id, workspace_id=None):
    """
    The saved credentials for the model and the provider they belong to.

    Extracted from EvaluationRunner._get_api_key (eval_runner.py:1869). The
    provider comes from the saved credentials (custom model or provider key),
    not from the template, so the call goes to the provider they are for.
    """
    api_key, credential_provider, _resolved_model = _get_credentials_and_model(
        model, organization_id, workspace_id
    )
    return api_key, credential_provider


_DEFAULT_GET_CREDENTIALS = _get_credentials


def _get_api_key(model, organization_id, workspace_id=None, *, allow_managed=False):
    api_key, _provider, _resolved = _get_credentials_and_model(
        model, organization_id, workspace_id
    )
    return api_key


def builds_llm_judge(eval_class):
    """True when ``eval_class`` is the LLM-as-a-judge evaluator class."""
    from agentic_eval.core_evals.fi_evals.llm.custom_prompt_evaluator.evaluator import (
        CustomPromptEvaluator,
    )

    return isinstance(eval_class, type) and issubclass(
        eval_class, CustomPromptEvaluator
    )


def _judge_settings(config):
    """The model an LLM-as-a-judge config runs and the settings found for it."""
    return (config.get("model"), config.get("api_key"), config.get("model_route"))


def _settle_judge_model(
    config, eval_template, prepared_settings, organization_id, workspace_id
):
    """The LLM-as-a-judge evaluator runs ``config["model"]`` with the settings
    found for that model, whatever the template's current type.

    ``prepared_settings`` are the model and settings prepare_eval_config found
    when the template's current type is LLM-as-a-judge (else None); a config
    that still carries them is unchanged. Any other model is prepared here
    exactly as prepare_eval_config prepares one: a Turing model runs on the
    Turing client with no key; any other model gets the stored key for it,
    else a managed route, else the usual refusal; its provider is that
    model's own. A config with no model is refused.
    """
    model = config.get("model")
    if not model:
        raise ValueError(JUDGE_MODEL_REQUIRED_MESSAGE)
    if _judge_settings(config) == prepared_settings:
        return config
    from model_hub.models.choices import ModelChoices

    if model in {
        ModelChoices.TURING_LARGE.value,
        ModelChoices.TURING_SMALL.value,
        ModelChoices.TURING_FLASH.value,
    }:
        config["api_key"] = None
        config["provider"] = "turing"
        config.pop("model_route", None)
        return config
    try:
        from model_hub.services.model_route import is_managed_route_binding
    except ImportError:

        def is_managed_route_binding(_v):
            return False

    from model_hub.utils.llm_providers import get_provider_for_model

    org_id, ws_id = _judge_scope(eval_template, organization_id, workspace_id)
    credential = _get_api_key(model, org_id, ws_id, allow_managed=True)
    if is_managed_route_binding(credential):
        config["api_key"] = None
        config["model_route"] = credential
    else:
        config["api_key"] = credential
        config.pop("model_route", None)
    config["provider"] = get_provider_for_model(model, org_id, ws_id)
    return config


def _rebind_judge_route(config):
    return config


def _require_single_meter_judge(config, managed_judge_billing):
    return None


def _get_futureagi_model_config(model="turing_large"):
    """
    Get model and provider configuration for FutureAGI evals.

    Returns (model_name, provider) tuple.

    Extracted from EvaluationRunner._get_futureagi_model_config (eval_runner.py:2397).
    """
    from agentic_eval.core.utils.model_config import ModelConfigs
    from model_hub.models.choices import ModelChoices
    from tfc.utils.model_names import base_model_name

    futureagi_model_configs = {
        ModelChoices.TURING_LARGE.value: ModelConfigs.TURING_LARGE,
        ModelChoices.TURING_SMALL.value: ModelConfigs.TURING_SMALL,
        ModelChoices.TURING_FLASH.value: ModelConfigs.TURING_FLASH,
        ModelChoices.PROTECT.value: ModelConfigs.PROTECT,
        ModelChoices.PROTECT_FLASH.value: ModelConfigs.PROTECT_FLASH,
    }

    # A provider-prefixed model id runs as its base model, as it is metered.
    cfg = futureagi_model_configs.get(base_model_name(model), ModelConfigs.TURING_LARGE)
    return cfg.model_name, cfg.provider


def _prepare_futureagi_config(config, eval_template, model="turing_large", kb_id=None):
    """
    Prepare configuration for FutureAGI (DeterministicEvaluator, RankingEvaluator).

    Extracted from EvaluationRunner._prepare_futureagi_config (eval_runner.py:1883).
    """
    from model_hub.models.choices import OwnerChoices

    config["api_key"] = None
    if kb_id:
        config["knowledge_base_id"] = str(kb_id)

    if eval_template.owner == OwnerChoices.USER.value:
        model = eval_template.model if eval_template.model else model
    refuse_decision_model(model)

    llm_model, provider = _get_futureagi_model_config(model=model)
    config["model"] = llm_model
    config["provider"] = provider

    eval_type_id = eval_template.config.get("eval_type_id", "")

    if eval_type_id == "DeterministicEvaluator":
        if "rule_prompt" not in config:
            config["choices"] = eval_template.choices
            config["rule_prompt"] = eval_template.criteria
            config["multi_choice"] = eval_template.multi_choice
            config["custom_eval"] = eval_template.config.get("custom_eval", False)

        config["model_type"] = model

        if "param_modalities" in eval_template.config:
            config["param_modalities"] = eval_template.config["param_modalities"]
        if "required_keys" in eval_template.config:
            config["required_keys"] = eval_template.config["required_keys"]

    criteria = None
    if config.get("criteria"):
        criteria = config.pop("criteria")

    return config, criteria


def _resolve_eval_tenant_ids(
    eval_template: Any,
    organization_id: Any,
    workspace_id: Any,
) -> tuple[str | None, str | None]:
    template_org_id = getattr(eval_template, "organization_id", None)
    if template_org_id is None:
        template_org = getattr(eval_template, "organization", None)
        template_org_id = (
            getattr(template_org, "id", None) if template_org is not None else None
        )
    resolved_org_id = (
        str(organization_id)
        if organization_id
        else (str(template_org_id) if template_org_id is not None else None)
    )

    template_ws_id = getattr(eval_template, "workspace_id", None)
    if template_ws_id is None:
        template_ws = getattr(eval_template, "workspace", None)
        template_ws_id = (
            getattr(template_ws, "id", None) if template_ws is not None else None
        )
    same_org_as_template = not organization_id or (
        template_org_id is not None and str(template_org_id) == str(organization_id)
    )
    resolved_ws_id = (
        str(workspace_id)
        if workspace_id
        else (
            str(template_ws_id)
            if template_ws_id is not None and same_org_as_template
            else None
        )
    )
    return resolved_org_id, resolved_ws_id


def prepare_eval_config(
    eval_template,
    config,
    model="turing_large",
    organization_id=None,
    workspace_id=None,
    kb_id=None,
    is_futureagi=False,
    criteria_override=None,
    model_override=None,
    missing_key_message=None,
):
    """
    Prepare evaluation configuration based on eval type.

    Returns (config, criteria) where criteria may be extracted from config.

    ``missing_key_message`` replaces the error when no key can be found for
    ``model``; create_eval_instance sets it for a pinned version's model, so
    that evaluator is refused before anything is sent.

    Extracted from EvaluationRunner._prepare_eval_config (eval_runner.py:1760).
    """
    from model_hub.models.choices import ModelChoices

    eval_type_id = eval_template.config.get("eval_type_id", "")

    # CustomCodeEval — the code string, and the language the template was
    # saved with, which the run uses only for code that shows neither language
    # (detect_code_language).
    if eval_type_id == "CustomCodeEval":
        stored_language = eval_template.config.get("language")
        config = {
            "code": eval_template.config.get("code") or config.get("code", ""),
            "stored_language": (
                stored_language if isinstance(stored_language, str) else None
            ),
        }
        return config, criteria_override

    # AgentEvaluator — multi-turn reasoning via Falcon AI AgentLoop
    if eval_type_id == "AgentEvaluator":
        config["rule_prompt"] = (
            config["rule_prompt"]
            if "rule_prompt" in config
            else eval_template.config.get("rule_prompt")
        )
        config["model"] = model or eval_template.config.get("model")
        refuse_decision_model(config["model"])
        raw_output = eval_template.config.get("output")
        if eval_template.choice_scores and raw_output != "Pass/Fail":
            config["output_type"] = "choices"
        else:
            config["output_type"] = raw_output
        config["choices"] = eval_template.choices or (
            list(eval_template.choice_scores.keys())
            if eval_template.choice_scores
            else []
        )
        config["choice_scores"] = eval_template.choice_scores
        config["pass_threshold"] = (
            eval_template.pass_threshold
            if eval_template.pass_threshold is not None
            else 0.5
        )
        config["reverse_output"] = bool(
            eval_template.config.get("reverse_output", False)
        )
        config["check_internet"] = eval_template.config.get("check_internet", False)
        config["knowledge_base_id"] = eval_template.config.get("knowledge_base_id")
        config["agent_mode"] = eval_template.config.get("agent_mode", "agent")
        config["tools"] = eval_template.config.get("tools", {})
        config["knowledge_bases"] = eval_template.config.get("knowledge_bases", [])
        config["data_injection"] = eval_template.config.get("data_injection", {})
        config["summary"] = eval_template.config.get("summary", {"type": "concise"})
        config["multi_choice"] = bool(getattr(eval_template, "multi_choice", False))
        # Pass org/workspace context for tool and provider-key resolution
        config["organization_id"], config["workspace_id"] = _resolve_eval_tenant_ids(
            eval_template, organization_id, workspace_id
        )

    # CustomPromptEvaluator — LLM-as-judge
    elif eval_type_id == "CustomPromptEvaluator":
        template_model_cfg = eval_template.config.get("model")
        model_switched = bool(
            model and template_model_cfg and model != template_model_cfg
        )
        config["provider"] = (
            None if model_switched else eval_template.config.get("provider")
        )
        config["fractional_score"] = eval_template.config.get("fractional_score", False)
        config["rule_prompt"] = (
            config["rule_prompt"]
            if "rule_prompt" in config
            else eval_template.config.get("rule_prompt")
        )
        config["system_prompt"] = (
            config["system_prompt"]
            if "system_prompt" in config
            else eval_template.config.get("system_prompt")
        )
        raw_output = eval_template.config.get("output")
        if eval_template.choice_scores and raw_output != "Pass/Fail":
            config["output_type"] = "choices"
        else:
            config["output_type"] = raw_output
        # Multi-message and few-shot support
        if eval_template.config.get("messages"):
            config["messages"] = eval_template.config.get("messages")
        if eval_template.config.get("few_shot_examples"):
            from model_hub.utils.few_shot_examples import (
                expand_static_few_shot_examples,
            )

            config["few_shot_examples"] = expand_static_few_shot_examples(
                eval_template.config.get("few_shot_examples"),
                organization=organization_id or eval_template.organization,
                workspace_id=(
                    workspace_id
                    if organization_id is not None or workspace_id is not None
                    else getattr(eval_template, "workspace_id", None)
                ),
            )

        # Resolve model
        raw_model = model or eval_template.config.get("model")
        refuse_decision_model(raw_model)
        futureagi_models = {
            ModelChoices.TURING_LARGE.value,
            ModelChoices.TURING_SMALL.value,
            ModelChoices.TURING_FLASH.value,
        }
        config["model"] = raw_model
        if raw_model in futureagi_models:
            config["api_key"] = None
            config["provider"] = "turing"
        else:
            org_id, ws_id = _resolve_eval_tenant_ids(
                eval_template, organization_id, workspace_id
            )
            config["organization_id"] = str(org_id) if org_id is not None else None
            config["workspace_id"] = str(ws_id) if ws_id is not None else None
            try:
                if _get_credentials is _DEFAULT_GET_CREDENTIALS:
                    (
                        config["api_key"],
                        credential_provider,
                        resolved_model,
                    ) = _get_credentials_and_model(raw_model, org_id, ws_id)
                    config["model"] = resolved_model
                else:
                    config["api_key"], credential_provider = _get_credentials(
                        raw_model, org_id, ws_id
                    )
            except ValueError:
                if missing_key_message is None:
                    raise
                raise ValueError(missing_key_message) from None
            if config.get("provider") and config["provider"] != credential_provider:
                logger.warning(
                    "eval_provider_overridden_by_credentials",
                    template_provider=config["provider"],
                    credential_provider=credential_provider,
                )
            config["provider"] = credential_provider

        config["check_internet"] = eval_template.config.get("check_internet", False)
        config["multi_choice"] = eval_template.config.get("multi_choice")
        config["choices"] = eval_template.choices or (
            list(eval_template.choice_scores.keys())
            if eval_template.choice_scores
            else []
        )
        config["choice_scores"] = eval_template.choice_scores
        config["multi_choice"] = bool(getattr(eval_template, "multi_choice", False))

    # FutureAGI evals (DeterministicEvaluator, RankingEvaluator)
    if is_futureagi:
        config, extracted_criteria = _prepare_futureagi_config(
            config, eval_template, model=model, kb_id=kb_id
        )
        if extracted_criteria:
            criteria_override = extracted_criteria

    return config, criteria_override


def _get_typesafe_api_key(organization_id, workspace_id=None):
    """The org's TypeSafe key from Settings -> AI Providers. Jev is bring your
    own key only, so a missing key fails like any other provider's."""
    from agentic_eval.core_evals.run_prompt.litellm_models import LiteLLMModelManager
    from model_hub.models.choices import LiteLlmModelProvider

    return LiteLLMModelManager("jev").get_provider_api_key(
        organization_id, LiteLlmModelProvider.TYPESAFE.value, workspace_id
    )


def _get_decision_api_key(model, organization_id, workspace_id):
    from agentic_eval.core_evals.run_prompt.litellm_models import (
        LiteLLMModelManager,
        MissingProviderKeyError,
    )
    from ee.decisions.errors import DecisionGatewayError
    from ee.jev.client import JevGatewayError
    from evaluations.decision_models import get_decision_model

    provider = get_decision_model(model).connection
    try:
        return LiteLLMModelManager(model).get_provider_api_key(
            organization_id, provider, workspace_id
        )
    except MissingProviderKeyError:
        raise DecisionGatewayError(
            provider, JevGatewayError("JEV_KEY_MISSING")
        ) from None


def prepare_jev_config(
    eval_template,
    config,
    effective_model,
    resolved_version,
    runtime_config,
    api_key=None,
):
    """Build an effective typed config. The org's TypeSafe key is added only
    after the mapping validates, so no frame that can raise JevMappingError
    holds it; callers that can, hand it to JevEvaluator directly."""
    from copy import deepcopy

    from ee.jev.mapping import validate_jev_mapping

    snapshot = getattr(resolved_version, "config_snapshot", None)
    if resolved_version and isinstance(snapshot, dict) and snapshot:
        effective = deepcopy(snapshot)
        live_config = eval_template.config or {}
        if "eval_type_id" not in effective and "eval_type_id" in live_config:
            effective["eval_type_id"] = live_config["eval_type_id"]
    else:
        effective = deepcopy(eval_template.config or {})
        if resolved_version:
            effective.update(deepcopy(snapshot or {}))
    effective.update(config)
    effective, _ = apply_version_overrides(effective, resolved_version)
    effective.pop("api_key", None)
    from evaluations.decision_models import get_decision_model

    effective["model"] = effective_model
    spec = get_decision_model(effective_model)
    effective["provider"] = spec.connection if spec else "typesafe"
    effective["output_type"] = effective.get(
        "output_type", effective.get("output", "Pass/Fail")
    )
    effective["choice_scores"] = (
        getattr(resolved_version, "choice_scores", None)
        if resolved_version
        else eval_template.choice_scores
    )
    effective["choices"] = (
        effective.get("choices")
        or list(effective["choice_scores"] or {})
        or eval_template.choices
    )
    effective["multi_choice"] = bool(
        effective.get("multi_choice") or getattr(eval_template, "multi_choice", False)
    )
    effective["pass_threshold"] = resolve_pass_threshold(
        eval_template, runtime_config, resolved_version
    )
    for key, value in ((runtime_config or {}).get("run_config") or {}).items():
        if key in _RUNTIME_ALLOWED_KEYS["JevEvaluator"] and value is not None:
            effective[key] = value
    mapping = validate_jev_mapping(
        eval_template,
        output=effective["output_type"],
        choice_scores=effective["choice_scores"],
        multi_choice=effective["multi_choice"],
        config=effective,
    )
    effective["jev_mapping"] = mapping.to_dict()
    for key in ("organization_id", "workspace_id", "user_id"):
        effective.pop(key, None)
    if api_key is not None:
        effective["api_key"] = api_key
    return effective


def reject_jev_without_code():
    """Refuse a Jev run in a build without Jev's code (ee/ stripped) with a
    clear error, instead of failing on the import."""
    from tfc.ee_gates import JEV_UNAVAILABLE_MESSAGE, jev_available

    if jev_available():
        return
    from tfc.capabilities.errors import CapabilityDenied
    from tfc.licensing.types import DenialReason

    raise CapabilityDenied(
        feature_id="jev_models",
        reason_code=DenialReason.EE_CODE_UNAVAILABLE.value,
        detail=JEV_UNAVAILABLE_MESSAGE,
    )


def refuse_decision_model(model):
    """An ordinary evaluator is never given a decision model.

    Called wherever the model handed to an ordinary evaluator is picked, and
    once on the finished config. A decision model there means the
    configuration names one model in one field and a different one in
    another, so it is refused instead of being run on either.
    """
    from evaluations.decision_models import has_decision_prefix, is_decision_model

    if not (is_decision_model(model) or has_decision_prefix(model)):
        return
    reject_jev_without_code()
    from ee.decisions.errors import DecisionMappingError

    raise DecisionMappingError(
        "DECISION_MODEL_CONFLICT",
        "model",
        "This configuration names two different models. Choose one model "
        "for it and save it again.",
    )


def reject_unknown_jev_model(model):
    """Raise JEV_MODEL_UNKNOWN for a jev-* ID that is not a supported Jev model."""
    from evaluations.decision_models import get_decision_model
    from tfc.ee_gates import is_jev_model

    if isinstance(model, str) and model.lower().startswith("decision/"):
        if get_decision_model(model) is None:
            reject_jev_without_code()
            from ee.decisions.errors import DecisionMappingError

            raise DecisionMappingError(
                "DECISION_MODEL_UNKNOWN",
                "model",
                "Select a supported decision model and connection.",
            )
        return
    if (
        isinstance(model, str)
        and model.lower().startswith("jev-")
        and not is_jev_model(model)
    ):
        reject_jev_without_code()
        from ee.jev.mapping import JevMappingError

        raise JevMappingError(
            "JEV_MODEL_UNKNOWN",
            "model",
            f"Model {model!r} is not a supported Jev evaluator model. Supported: "
            "jev-1.13.0, jev-1.14.0, jev-latest.",
        )


def create_eval_instance(
    eval_class,
    eval_template,
    config=None,
    model=_DEFAULT_MODEL,
    kb_id=None,
    runtime_config=None,
    organization_id=None,
    workspace_id=None,
    version_number=None,
    is_futureagi=False,
    saved_choices=False,
    managed_judge_billing=None,
    preview_current_definition=False,
    model_override=None,
    strict_summary=False,
    keep_model=False,
    use_working_copy=False,
    resolved_version=_UNSET_VERSION,
):
    """
    Create an evaluator instance ready to call .run().

    This is the single entry point for evaluator instantiation. It:
    1. Resolves the template version and applies the rollout switch
    2. Prepares the eval config based on eval_type_id
    3. Applies binding runtime overrides
    4. Handles function eval params normalization
    5. Instantiates the evaluator class

    ``saved_choices`` runs the resolved version's saved choice definition; only
    a binding that pins that version sets it (EvaluationRunner). Every other
    run, including Observe evaluations, keeps the template's live choices.

    ``preview_current_definition`` lets standalone Jev playground runs test the
    live template saved by the editor, not the default version's definition.
    Explicit version pins and saved-choice bindings still use their version.

    ``version_number`` names a version the binding pins; only then does a
    version apply. The pinned version's model runs unless ``keep_model`` is
    set (a composite child or jury seat whose link already chose its model).
    Provider and key are prepared for the model that runs; when the
    organization has none for a pinned version's model, the evaluator is
    refused with ``PINNED_VERSION_MODEL_KEY_MESSAGE`` before it is built.

    ``strict_summary`` (the eval playground request only) runs an agent
    evaluator's saved summary template and refuses one it cannot use; every
    other caller falls back to the concise summary (resolve_summary_config).

    ``managed_judge_billing``: ``MANAGED_JUDGE_SINGLE_METER`` from a caller
    whose only debit for a managed judge is the settle (EvaluationRunner
    without the legacy combined billing). For every other caller a judge that
    would run on Future AGI credits is refused with a visible line before the
    evaluator is built; BYOK judges are unchanged.

    Extracted from EvaluationRunner._create_eval_instance (eval_runner.py:1711).

    Returns: (eval_instance, criteria) where criteria may be set by version or config.
    """
    from model_hub.services.eval_template_as_of import (
        is_template_version_copy,
    )
    from model_hub.utils.function_eval_params import (
        has_function_params_schema,
        normalize_eval_runtime_config,
    )

    if use_working_copy and version_number is not None:
        raise ValueError("Cannot specify version_number when use_working_copy=True.")

    # The evaluator's settings are prepared on a copy: the settings the caller
    # hands in (a binding's own settings among them) are left as given.
    config = dict(config or {})

    # Only an unpinned playground selection overrides the default-version model.
    # Resolve it before provider/key preparation, never by mutating a saved version.
    if (
        version_number is None
        and not preview_current_definition
        and not use_working_copy
    ):
        version_number = version_number_from_runtime_config(runtime_config)
    if version_number is not None:
        model_override = None
    if model_override:
        model = model_override

    org = None
    if organization_id:
        from accounts.models.organization import Organization

        org = Organization.objects.filter(id=organization_id).first()
    elif eval_template.organization:
        org = eval_template.organization

    definition_version = None
    if use_working_copy:
        resolved_version = None
    elif resolved_version is _UNSET_VERSION:
        if is_template_version_copy(eval_template):
            resolved_version = None
        else:
            resolved_version = resolve_version(eval_template, version_number, org)
    # A pinned run reads configuration solely from the pinned version's snapshot
    # so later edits on the live template do not leak into execution.
    effective_template = (
        _PinnedTemplateView(eval_template, resolved_version)
        if resolved_version is not None and not is_template_version_copy(eval_template)
        else eval_template
    )

    from tfc.ee_gates import is_jev_model

    template_model = (effective_template.config or {}).get("model")
    version_model = getattr(resolved_version, "model", None)
    binding = runtime_config or {}
    # A run_config that is not an object is read as none, so an evaluator
    # that reads no run_config runs whatever its shape.
    binding_run_config = binding.get("run_config")
    binding_model = (
        binding_run_config.get("model")
        if isinstance(binding_run_config, dict)
        else None
    ) or binding.get("model")
    supplied_model = None if model is _DEFAULT_MODEL else model
    effective_model = (
        model_override
        or binding_model
        or supplied_model
        or version_model
        or template_model
    )
    # An unsupported jev-* ID fails closed before any chat, Turing or BYOK logic:
    # the direct engine path (SDK and other callers) never reaches the view-level
    # validate_jev_binding guard, so the rejection has to live here.
    from evaluations.decision_models import (
        has_decision_prefix,
        is_decision_model,
        uses_jev_billing,
    )

    reject_unknown_jev_model(effective_model)
    if is_decision_model(effective_model):
        from tfc.capabilities import service as capability_service

        reject_jev_without_code()
        if uses_jev_billing(effective_model):
            capability_service.check_or_raise(
                "jev_models", org_id=str(org.id) if org is not None else organization_id
            )
        if is_jev_model(effective_model):
            from ee.evals.llm.jev_evaluator.evaluator import JevEvaluator

            evaluator_class = JevEvaluator
        else:
            from ee.decisions.evaluator import DecisionEvaluator

            evaluator_class = DecisionEvaluator

        if kb_id:
            config = {**config, "knowledge_base_id": str(kb_id)}
        org_id, ws_id = _resolve_eval_tenant_ids(
            effective_template, organization_id, workspace_id
        )
        # Validated first; the key is looked up only then and goes straight
        # to the evaluator.
        try:
            jev_config = prepare_jev_config(
                effective_template,
                config,
                effective_model,
                definition_version,
                runtime_config,
            )
        except ValueError as exc:
            from ee.jev.mapping import JevMappingError

            if isinstance(exc, JevMappingError) and not is_jev_model(effective_model):
                from ee.decisions.errors import mapping_error

                raise mapping_error(exc) from None
            raise
        if is_jev_model(effective_model):
            return evaluator_class(
                **jev_config, api_key=_get_typesafe_api_key(org_id, ws_id)
            ), None
        return evaluator_class(
            **jev_config,
            api_key=_get_decision_api_key(effective_model, org_id, ws_id),
        ), None

    jev_selection = any(
        has_decision_prefix(value) for value in (template_model, effective_model)
    )
    # A pinned version's model is the model that runs, unless a playground
    # selection or the caller (keep_model) chose one.
    pinned_model, crosses_model = _pinned_model_choice(
        effective_template,
        version_model,
        model=model,
        model_override=model_override,
        keep_model=keep_model,
        binding_model=binding_model,
    )
    if jev_selection:
        model = effective_model
    elif pinned_model:
        model = pinned_model
    elif (
        binding_model
        and not has_decision_prefix(supplied_model)
        and not model_override
        and not keep_model
    ):
        model = binding_model
    elif model is _DEFAULT_MODEL:
        model = "turing_large"

    # Prepare config based on eval type. When the pinned version's model
    # replaces another one, its provider and key are found for that model
    # (not taken from the live template), or the evaluator is refused.
    config, criteria = prepare_eval_config(
        eval_template=effective_template,
        config=config,
        model=model,
        organization_id=organization_id,
        workspace_id=workspace_id,
        kb_id=kb_id,
        is_futureagi=is_futureagi,
        model_override=pinned_model if crosses_model else model_override,
        missing_key_message=(
            PINNED_VERSION_MODEL_KEY_MESSAGE if crosses_model else None
        ),
    )
    # The model and settings an LLM-as-a-judge config was prepared with.
    prepared_judge_settings = (
        _judge_settings(config)
        if isinstance(config, dict)
        and effective_template.config.get("eval_type_id", "") == "CustomPromptEvaluator"
        else None
    )

    # Apply version overrides. The model was chosen above, before provider
    # and key were prepared, so the version does not change it here.
    config, criteria = apply_version_overrides(
        config,
        resolved_version,
        criteria,
        saved_choices=saved_choices,
        preserve_model=True,
    )
    # A version saved from the editor names no prompt turn; the prompt it
    # saved runs ahead of the binding's copy and the live template.
    config = apply_pinned_version_prompt(config, resolved_version, effective_template)
    if jev_selection:
        config["model"] = effective_model

    from agentic_eval.core_evals.fi_evals.eval_type import is_function_eval

    _template_config = effective_template.config or {}
    if not _template_config.get("function_eval") and not is_function_eval(
        _template_config.get("eval_type_id", "")
    ):
        config["pass_threshold"] = resolve_pass_threshold(
            effective_template, runtime_config, resolved_version
        )

    # Runtime override merge.
    #
    # Priority (lowest to highest): template default → UserEvalMetric.run_config
    #                              → API-level runtime_config.run_config
    #
    # The caller passes the merged binding config (UserEvalMetric.config /
    # CustomEvalConfig.config / SimulateEvalConfig.config) as `runtime_config`,
    # so any `run_config` sub-dict it contains holds the user's per-attachment
    # toggles from the EvalPicker (model, agent_mode, check_internet, tools,
    # knowledge_bases, data_injection, summary, pass_threshold, choice_scores,
    # multi_choice, reverse_output, error_localizer_enabled).
    #
    # We use an explicit `is not None` check rather than truthy `or` so that
    # explicit False / 0 / "" overrides survive (e.g. check_internet=False on
    # a binding when the template default is True).
    eval_type_id_for_overrides = effective_template.config.get("eval_type_id", "")
    _allowed = _RUNTIME_ALLOWED_KEYS.get(eval_type_id_for_overrides)
    if _allowed and isinstance(runtime_config, dict):
        _overrides = runtime_config.get("run_config")
        if isinstance(_overrides, dict):
            for key, value in _overrides.items():
                # A playground selection or an explicitly pinned version's
                # model is the model that runs; the binding's does not
                # replace it.
                if key == "model" and (
                    model_override or (pinned_model and version_number is not None)
                ):
                    continue
                # The shared resolver overlays scores on the selected base below;
                # replacing the base here would lose its unspecified labels.
                if key in _allowed and key != "choice_scores" and value is not None:
                    config[key] = value
    # Version selection happened first. Pass/fail and stored scores now apply
    # the same partial overlay, including an explicitly empty/None saved map.
    if _allowed and "choice_scores" in _allowed and "choice_scores" in config:
        config["choice_scores"] = resolve_choice_scores(
            effective_template, runtime_config, base_scores=config["choice_scores"]
        )

    # After the binding's own summary override, before anything is billed.
    if eval_type_id_for_overrides == "AgentEvaluator" and "summary" in config:
        config["summary"] = resolve_summary_config(
            config["summary"], organization_id, strict=strict_summary
        )

    # Handle function eval params normalization — but NOT CustomCodeEval
    # which already got its config ({"code": ..., "stored_language": ...})
    # from prepare_eval_config.
    # Overwriting it with function_params_schema defaults would lose the code
    # and pass unexpected kwargs to the constructor.
    eval_type_id_check = effective_template.config.get("eval_type_id", "")
    if (
        has_function_params_schema(effective_template.config)
        and eval_type_id_check != "CustomCodeEval"
    ):
        normalized = normalize_eval_runtime_config(
            effective_template.config, runtime_config
        )
        config = normalized.get("params", {})
    if (
        effective_template.config.get("function_eval")
        and not has_function_params_schema(effective_template.config)
        and eval_type_id_check != "CustomCodeEval"
    ):
        # A copy, so the template's own settings are left as they are.
        template_settings = effective_template.config.get("config")
        config = (
            dict(template_settings)
            if isinstance(template_settings, dict)
            else template_settings
        )

    # Add knowledge base if provided
    if kb_id and config:
        config["knowledge_base_id"] = str(kb_id) if kb_id else None

    # Remove org/workspace for evaluators that don't accept them
    eval_type_id = _template_config.get("eval_type_id", "")
    if eval_type_id == "DeterministicEvaluator":
        if config is None:
            config = {}
        template_org = getattr(effective_template, "organization", None)
        template_ws = getattr(effective_template, "workspace", None)
        resolved_org = organization_id
        if not resolved_org:
            if template_org is not None:
                resolved_org = template_org.id
            else:
                resolved_org = getattr(effective_template, "organization_id", None)
        if organization_id is not None or workspace_id is not None:
            resolved_ws = workspace_id
        elif template_ws is not None:
            resolved_ws = template_ws.id
        else:
            resolved_ws = getattr(effective_template, "workspace_id", None)
        config["organization_id"] = str(resolved_org) if resolved_org else None
        config["workspace_id"] = str(resolved_ws) if resolved_ws else None
        config.pop("user_id", None)
    elif config and eval_type_id not in ("AgentEvaluator", "CustomPromptEvaluator"):
        config.pop("organization_id", None)
        config.pop("workspace_id", None)
        config.pop("user_id", None)
    elif config and eval_type_id == "CustomPromptEvaluator":
        config.pop("user_id", None)

    # Pass template_format only to evaluators that support it (via **kwargs)
    if config and eval_type_id in ("AgentEvaluator", "CustomPromptEvaluator"):
        if "template_format" not in config:
            config["template_format"] = effective_template.config.get(
                "template_format", "mustache"
            )
    elif config:
        config.pop("template_format", None)

    # Their params arrive as run kwargs and their constructors take none, so
    # nothing a binding stores here (the legacy configure form keeps
    # similarity_threshold and match_all in its "config") may reach them.
    # A binding pinned to a system version seeded before SYSTEM_EVALS_VERSION
    # 29 resolves CustomCodeEval from that version's snapshot: its code scored
    # the same but cannot reach serving, so the backend function runs instead.
    if eval_type_id in SERVING_EMBEDDING_EVAL_TYPES:
        if getattr(eval_template, "owner", None) == "system":
            from evaluations.engine.registry import get_eval_class

            eval_class = get_eval_class(eval_type_id)
        return eval_class(), criteria

    # Code that calls model serving (a user's copy of a built-in embedding
    # eval) can never reach it from the code sandbox. Every surface builds its
    # evaluator here before it preprocesses the inputs, so the refusal comes
    # before the name-keyed serving preflight: a copy that kept the built-in's
    # name would otherwise report serving as down. custom_code_eval refuses
    # the same code too, for callers that build CustomCodeEval elsewhere.
    if eval_type_id == "CustomCodeEval" and isinstance(config, dict):
        from agentic_eval.core_evals.fi_evals.function.internal_service_code import (
            refuse_internal_service_code,
        )

        refuse_internal_service_code(config.get("code"))

        from agentic_eval.core_evals.fi_utils.custom_code_pause import (
            refuse_paused_template_code,
        )

        # A paused deployment refuses code that is not this built-in template's
        # own here, before the run is charged or any input is prepared.
        refuse_paused_template_code(eval_template, config.get("code"))

    # The LLM-as-a-judge evaluator is built only with the settings found for
    # its own model, whatever the template's current type (a binding's
    # pinned version can name this evaluator for a template that now runs as
    # an agent evaluator), and only with a model set.
    if isinstance(config, dict) and config and builds_llm_judge(eval_class):
        config = _settle_judge_model(
            config,
            eval_template,
            prepared_judge_settings,
            organization_id,
            workspace_id,
        )

    # One key: a managed judge is bound to the model it will run (the
    # version overrides above may have changed config["model"]). Nothing
    # is admitted here.
    if isinstance(config, dict) and config.get("model_route") is not None:
        config = _rebind_judge_route(config)
        _require_single_meter_judge(config, managed_judge_billing)

    # Instantiate
    if not config and not is_futureagi:
        return eval_class(), criteria

    return eval_class(**config), criteria
