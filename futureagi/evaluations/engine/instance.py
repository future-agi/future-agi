"""
Evaluator instance creation.

Extracted from EvaluationRunner._create_eval_instance(), _prepare_eval_config(),
_prepare_futureagi_config(), _resolve_version(), _apply_version_overrides().

These functions take explicit parameters instead of reading from `self`.
"""

import structlog

logger = structlog.get_logger(__name__)
_DEFAULT_MODEL = object()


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


def resolve_version(eval_template, version_number=None, organization=None):
    """
    Resolve the eval template version to use.

    Returns the EvalTemplateVersion instance or None.
    Increments usage_count on the resolved version.

    Extracted from EvaluationRunner._resolve_version (eval_runner.py:1630).
    """
    try:
        from django.db import models
        from django.db.utils import DatabaseError, ProgrammingError

        from model_hub.models.evals_metric import EvalTemplateVersion

        if organization is None:
            organization = getattr(eval_template, "organization", None)

        if version_number is not None:
            resolved = (
                EvalTemplateVersion.all_objects.filter(
                    eval_template=eval_template,
                    version_number=version_number,
                    deleted=False,
                )
                .filter(
                    models.Q(organization__isnull=True)
                    | models.Q(organization=organization)
                )
                .first()
            )
        else:
            resolved = EvalTemplateVersion.objects.get_default(eval_template)

        if resolved:
            try:
                EvalTemplateVersion.all_objects.filter(id=resolved.id).update(
                    usage_count=models.F("usage_count") + 1
                )
            except (DatabaseError, ProgrammingError):
                logger.warning(
                    "usage_count_update_failed",
                    version_id=str(resolved.id),
                    exc_info=True,
                )

        return resolved

    except Exception:
        logger.debug("version_resolution_skipped")
        return None


def apply_version_overrides(config, resolved_version, criteria=None):
    """
    Apply prompt overrides from the resolved version to the config.

    Returns (config, criteria) where criteria may be updated from the version.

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

    if resolved_version.model:
        config["model"] = resolved_version.model

    return config, criteria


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


def _get_credentials(model, organization_id, workspace_id=None):
    """
    The saved credentials for the model and the provider they belong to.

    Extracted from EvaluationRunner._get_api_key (eval_runner.py:1869). The
    provider comes from the saved credentials (custom model or provider key),
    not from the template, so the call goes to the provider they are for.
    """
    from agentic_eval.core_evals.run_prompt.litellm_models import (
        InvalidCustomModelKeyError,
        LiteLLMModelManager,
    )
    from model_hub.utils.custom_model_credentials import PROVIDER_UNKNOWN

    model_manager = LiteLLMModelManager(model, exclude_providers="custom")
    api_key = model_manager.get_api_key(
        organization_id=organization_id, workspace_id=workspace_id
    )

    if not api_key:
        raise ValueError(f"No API key found for organization {organization_id}")
    if not model_manager.credential_provider:
        # Saved credentials with no provider can't be sent to a known provider.
        raise InvalidCustomModelKeyError("", PROVIDER_UNKNOWN)

    return api_key, model_manager.credential_provider


def _get_futureagi_model_config(model="turing_large"):
    """
    Get model and provider configuration for FutureAGI evals.

    Returns (model_name, provider) tuple.

    Extracted from EvaluationRunner._get_futureagi_model_config (eval_runner.py:2397).
    """
    from agentic_eval.core.utils.model_config import ModelConfigs
    from model_hub.models.choices import ModelChoices

    futureagi_model_configs = {
        ModelChoices.TURING_LARGE.value: ModelConfigs.TURING_LARGE,
        ModelChoices.TURING_SMALL.value: ModelConfigs.TURING_SMALL,
        ModelChoices.TURING_FLASH.value: ModelConfigs.TURING_FLASH,
        ModelChoices.PROTECT.value: ModelConfigs.PROTECT,
        ModelChoices.PROTECT_FLASH.value: ModelConfigs.PROTECT_FLASH,
    }

    cfg = futureagi_model_configs.get(model, ModelConfigs.TURING_LARGE)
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


def _template_organization_id(eval_template):
    organization_id = getattr(eval_template, "organization_id", None)
    return str(organization_id) if organization_id else None


# The organization, workspace and user an evaluator acts for. The run that
# builds the evaluator sets them; a stored template or binding config never does.
RUN_SCOPE_KEYS: frozenset[str] = frozenset(
    {"organization_id", "workspace_id", "user_id"}
)

# Evaluators whose tools read in an organization and workspace.
_RUN_SCOPED_EVALUATORS: frozenset[str] = frozenset({"AgentEvaluator"})


def apply_run_scope(config, eval_type_id, organization_id, workspace_id):
    """The evaluator config with the run's scope instead of any stored one.

    Every run-scope key the config carries is dropped. An evaluator whose
    tools read in an organization and workspace (the agent evaluator) is then
    given ``organization_id`` and ``workspace_id``; no evaluator is given a
    user. Returns a new dict and leaves ``config`` unchanged. A value that is
    not a dict is returned as it is.
    """
    if not isinstance(config, dict):
        return config
    scoped = {key: value for key, value in config.items() if key not in RUN_SCOPE_KEYS}
    if eval_type_id in _RUN_SCOPED_EVALUATORS:
        scoped["organization_id"] = str(organization_id) if organization_id else None
        scoped["workspace_id"] = str(workspace_id) if workspace_id else None
    return scoped


def evaluator_scope(eval_template, organization_id=None, workspace_id=None):
    """The organization and workspace ids an evaluator acts in.

    The run's when it names either. The template's own (never a stored
    config's) only when the run names neither.
    """
    if organization_id is not None or workspace_id is not None:
        run_organization_id = (
            str(organization_id)
            if organization_id is not None
            else _template_organization_id(eval_template)
        )
        run_workspace_id = str(workspace_id) if workspace_id is not None else None
        return run_organization_id, run_workspace_id
    template_workspace_id = getattr(eval_template, "workspace_id", None)
    run_workspace_id = str(template_workspace_id) if template_workspace_id else None
    return _template_organization_id(eval_template), run_workspace_id


def refused_template_config_keys(config) -> list[str]:
    """Sorted run-scope keys a template config sets.

    Checked at the top level and in the nested ``config`` dict, which the
    engine hands to the evaluator for function evals.
    """
    if not isinstance(config, dict):
        return []
    refused = {key for key in config if key in RUN_SCOPE_KEYS}
    nested = config.get("config")
    if isinstance(nested, dict):
        refused.update(key for key in nested if key in RUN_SCOPE_KEYS)
    return sorted(refused)


def template_config_scope_message(keys) -> str:
    """The 400 message for a template config that sets run-scope keys."""
    return (
        f"An eval template config can't set {', '.join(keys)}. "
        "The run that uses the template sets them."
    )


class ForeignTemplateRefused(ValueError):
    """The template belongs to another organization than the run's.

    Callers that fall back to building an evaluator themselves when the
    engine fails re-raise this one, so a refused template is never run.
    """


def refuse_foreign_template(eval_template, organization_id):
    """Refuse to run another organization's template for this organization.

    Built-in templates have no organization and run anywhere. A run that
    names no organization is not checked here.
    """
    template_org_id = _template_organization_id(eval_template)
    if (
        organization_id is not None
        and template_org_id is not None
        and str(organization_id) != template_org_id
    ):
        raise ForeignTemplateRefused(
            "Eval template is not available to this organization."
        )


def saved_template_scope(template_id):
    """The organization and workspace ids of the saved template ``template_id``.

    Deleted rows count, as they do when a binding reads its template. A
    built-in template gives ``(None, None)``. ``None`` when there is no id or
    no such row: the owner is then unknown, and callers must not run the
    template.
    """
    if not template_id:
        return None
    from model_hub.models.evals_metric import EvalTemplate

    row = (
        EvalTemplate._base_manager.filter(id=template_id)
        .values_list("organization_id", "workspace_id")
        .first()
    )
    return row if row else None


def refuse_fallback_template(
    eval_template, organization_id, resolved=None, saved_scope=None
):
    """Refuse, before a direct fallback path, a template the run may not use.

    For callers that build an evaluator themselves when the engine fails. The
    owner comes from ``resolved`` (the saved row the engine would use), else
    from the template itself. When neither names one (a built-in template,
    or one serialized without its owner), it is read from the saved row by
    id with ``saved_scope`` (``saved_template_scope`` by default). A template
    runs only when its owner is the run's organization or it is positively a
    built-in (a saved row with no organization). A run with no organization
    runs only built-in templates. A failed read or a missing row refuses.
    """
    refusal = "Eval template is not available to this organization."
    for candidate in (resolved, eval_template):
        if candidate is not None and getattr(candidate, "organization_id", None):
            if organization_id is None:
                raise ForeignTemplateRefused(refusal)
            refuse_foreign_template(candidate, organization_id)
            return

    lookup = saved_scope or saved_template_scope
    template_id = getattr(eval_template, "id", None)
    try:
        scope = lookup(template_id)
    except Exception as e:  # noqa: BLE001 - any failed read refuses the template
        logger.warning(
            "eval_template_owner_unreadable",
            template_id=str(template_id),
            error=str(e),
        )
        raise ForeignTemplateRefused(refusal) from e
    if scope is None:
        logger.warning("eval_template_not_saved", template_id=str(template_id))
        raise ForeignTemplateRefused(refusal)
    owner_id, _ = scope
    if owner_id is None:
        return  # a built-in template
    if organization_id is None or str(owner_id) != str(organization_id):
        raise ForeignTemplateRefused(refusal)


def prepare_eval_config(
    eval_template,
    config,
    model="turing_large",
    organization_id=None,
    workspace_id=None,
    kb_id=None,
    is_futureagi=False,
    criteria_override=None,
):
    """
    Prepare evaluation configuration based on eval type.

    Returns (config, criteria) where criteria may be extracted from config.

    Extracted from EvaluationRunner._prepare_eval_config (eval_runner.py:1760).
    """
    from model_hub.models.choices import ModelChoices

    refuse_foreign_template(eval_template, organization_id)
    eval_type_id = eval_template.config.get("eval_type_id", "")

    # CustomCodeEval — only needs the code string
    if eval_type_id == "CustomCodeEval":
        config = {
            "code": eval_template.config.get("code") or config.get("code", ""),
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
        # The agent's tools (traces, knowledge bases, connectors) read in the
        # organization and workspace of the run, as the judge evaluator's
        # credentials and examples do. The template's own ids are used only
        # when the caller gives none. The agent never acts as a user a stored
        # config names; this function is given no user by the run. The
        # caller's dict is updated in place, as for the keys above.
        scoped = apply_run_scope(
            config,
            eval_type_id,
            *evaluator_scope(eval_template, organization_id, workspace_id),
        )
        config.clear()
        config.update(scoped)

    # CustomPromptEvaluator — LLM-as-judge
    elif eval_type_id == "CustomPromptEvaluator":
        config["provider"] = eval_template.config.get("provider")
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
            org_id = organization_id or (
                str(eval_template.organization.id)
                if eval_template.organization
                else None
            )
            ws_id = workspace_id or (
                str(eval_template.workspace.id)
                if getattr(eval_template, "workspace", None)
                else None
            )
            config["api_key"], credential_provider = _get_credentials(
                raw_model, org_id, ws_id
            )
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

    effective = deepcopy(eval_template.config or {})
    if resolved_version:
        effective.update(deepcopy(resolved_version.config_snapshot or {}))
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
    # A decision evaluator acts in no organization or workspace of a stored
    # config: the run's are used only for its key lookup, by the caller.
    effective = apply_run_scope(effective, "JevEvaluator", None, None)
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
):
    """
    Create an evaluator instance ready to call .run().

    This is the single entry point for evaluator instantiation. It:
    1. Resolves the template version
    2. Prepares the eval config based on eval_type_id
    3. Applies version overrides
    4. Handles function eval params normalization
    5. Instantiates the evaluator class

    Extracted from EvaluationRunner._create_eval_instance (eval_runner.py:1711).

    Returns: (eval_instance, criteria) where criteria may be set by version or config.
    """
    from model_hub.utils.function_eval_params import (
        has_function_params_schema,
        normalize_eval_runtime_config,
    )

    if config is None:
        config = {}

    refuse_foreign_template(eval_template, organization_id)

    # Resolve version
    org = None
    if organization_id:
        from accounts.models.organization import Organization

        org = Organization.objects.filter(id=organization_id).first()
    elif eval_template.organization:
        org = eval_template.organization

    resolved_version = resolve_version(eval_template, version_number, org)

    from tfc.ee_gates import is_jev_model

    template_model = (eval_template.config or {}).get("model")
    version_model = getattr(resolved_version, "model", None)
    binding = runtime_config or {}
    binding_model = (binding.get("run_config") or {}).get("model") or binding.get(
        "model"
    )
    supplied_model = None if model is _DEFAULT_MODEL else model
    effective_model = binding_model or supplied_model or version_model or template_model
    # An unsupported jev-* ID fails closed before any chat, Turing or BYOK logic:
    # the direct engine path (SDK and other callers) never reaches the view-level
    # validate_jev_binding guard, so the rejection has to live here (R-06).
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
        org_id = organization_id or (
            str(eval_template.organization.id) if eval_template.organization else None
        )
        ws_id = workspace_id or (
            str(eval_template.workspace.id)
            if getattr(eval_template, "workspace", None)
            else None
        )
        # Validated first; the key is looked up only then and goes straight
        # to the evaluator.
        try:
            jev_config = prepare_jev_config(
                eval_template,
                config,
                effective_model,
                resolved_version,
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
        has_decision_prefix(value)
        for value in (template_model, version_model, effective_model)
    )
    if jev_selection:
        model = effective_model
    elif model is _DEFAULT_MODEL:
        model = "turing_large"

    # Prepare config based on eval type
    config, criteria = prepare_eval_config(
        eval_template=eval_template,
        config=config,
        model=model,
        organization_id=organization_id,
        workspace_id=workspace_id,
        kb_id=kb_id,
        is_futureagi=is_futureagi,
    )

    # Apply version overrides
    config, criteria = apply_version_overrides(config, resolved_version, criteria)
    if jev_selection:
        config["model"] = effective_model

    from agentic_eval.core_evals.fi_evals.eval_type import is_function_eval

    _template_config = eval_template.config or {}
    if not _template_config.get("function_eval") and not is_function_eval(
        _template_config.get("eval_type_id", "")
    ):
        config["pass_threshold"] = resolve_pass_threshold(
            eval_template, runtime_config, resolved_version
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
    eval_type_id_for_overrides = eval_template.config.get("eval_type_id", "")
    _allowed = _RUNTIME_ALLOWED_KEYS.get(eval_type_id_for_overrides)
    if _allowed and runtime_config:
        _overrides = (runtime_config or {}).get("run_config") or {}
        for key, value in _overrides.items():
            if key in _allowed and value is not None:
                config[key] = value

    # Handle function eval params normalization — but NOT CustomCodeEval
    # which already got its config ({"code": ...}) from prepare_eval_config.
    # Overwriting it with function_params_schema defaults would lose the code
    # and pass unexpected kwargs to the constructor.
    eval_type_id_check = eval_template.config.get("eval_type_id", "")
    if (
        has_function_params_schema(eval_template.config)
        and eval_type_id_check != "CustomCodeEval"
    ):
        normalized = normalize_eval_runtime_config(eval_template.config, runtime_config)
        config = normalized.get("params", {})
    if (
        eval_template.config.get("function_eval")
        and not has_function_params_schema(eval_template.config)
        and eval_type_id_check != "CustomCodeEval"
    ):
        config = eval_template.config.get("config")

    # Add knowledge base if provided
    if kb_id and config:
        config["knowledge_base_id"] = str(kb_id) if kb_id else None

    # The run, not a stored config, names the scope an evaluator acts in. The
    # function-eval branches above hand the evaluator a dict taken from the
    # template config, so this is applied to the finished config. Only the
    # agent evaluator is given an organization and workspace; none a user.
    eval_type_id = eval_template.config.get("eval_type_id", "")
    if config:
        config = apply_run_scope(
            config,
            eval_type_id,
            *evaluator_scope(eval_template, organization_id, workspace_id),
        )

    # Pass template_format only to evaluators that support it (via **kwargs)
    if config and eval_type_id in ("AgentEvaluator", "CustomPromptEvaluator"):
        if "template_format" not in config:
            config["template_format"] = eval_template.config.get(
                "template_format", "mustache"
            )
    elif config:
        config.pop("template_format", None)

    if isinstance(config, dict):
        refuse_decision_model(config.get("model"))
        refuse_decision_model(config.get("model_type"))

    # Instantiate
    if not config and not is_futureagi:
        return eval_class(), criteria

    return eval_class(**config), criteria
