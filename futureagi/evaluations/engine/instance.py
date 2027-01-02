"""
Evaluator instance creation.

Extracted from EvaluationRunner._create_eval_instance(), _prepare_eval_config(),
_prepare_futureagi_config(), _resolve_version(), _apply_version_overrides().

These functions take explicit parameters instead of reading from `self`.
"""

import functools
import hashlib
import threading
from typing import Any

import structlog

logger = structlog.get_logger(__name__)
_DEFAULT_MODEL = object()
_UNSET_VERSION = object()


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
        "model_params",
        "reasoning_effort",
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
        # Judge generation params (temperature / max_tokens / reasoning_effort);
        # validated and applied by CustomPromptEvaluator, ignored for built-in judges.
        "model_params",
        "reasoning_effort",
    },
}


def resolve_version(eval_template, version_number=None, organization=None):
    """
    Resolve the eval template version to use without writing to the database.

    Returns the EvalTemplateVersion instance, or None when the template has
    no live version (or is an unsaved/non-model stub). A soft-deleted pin
    falls back to the template's default version. Any other error propagates.
    """
    from django.db import models

    from model_hub.models.evals_metric import EvalTemplate, EvalTemplateVersion

    if not isinstance(eval_template, EvalTemplate) or eval_template.pk is None:
        return None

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


def with_version_config(eval_template, version):
    """The template as ``version`` saw it, as a copy.

    A version with a config snapshot is read the way restoring it reads it:
    the snapshot is the whole config, and the version's criteria, model and
    recorded scoring settings replace the row's. A version saved without a
    snapshot keeps the row's config and takes only what it recorded: its
    criteria, model and non-null scoring settings.

    Returns the template itself when the version changes none of these, so
    the stored template is never changed.
    """
    snapshot = getattr(version, "config_snapshot", None)
    if isinstance(snapshot, dict) and snapshot:
        from model_hub.services.eval_template_as_of import template_as_of_version

        return template_as_of_version(eval_template, version)

    from model_hub.services.eval_template_as_of import VERSION_SNAPSHOT_FIELDS

    criteria = getattr(version, "criteria", None)
    model = getattr(version, "model", None)
    recorded = {}
    for snap in VERSION_SNAPSHOT_FIELDS:
        value = getattr(version, snap.name, None)
        if value is not None:
            recorded[snap.name] = snap.transform(value) if snap.transform else value
    if not criteria and not model and not recorded:
        return eval_template
    from copy import copy

    pinned = copy(eval_template)
    if criteria:
        pinned.criteria = criteria
    if model:
        pinned.model = model
    for name, value in recorded.items():
        setattr(pinned, name, value)
    return pinned


def apply_version_overrides(
    config, resolved_version, criteria=None, *, override_model=True
):
    """
    Apply prompt overrides from the resolved version to the config.

    Returns (config, criteria) where criteria may be updated from the version.
    ``override_model=False`` leaves ``config["model"]`` alone, for a caller
    that chose the model (and its credentials) before building the config.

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

    if override_model and resolved_version.model:
        config["model"] = resolved_version.model

    return config, criteria


def resolve_pass_threshold(
    eval_template,
    runtime_config: dict | None = None,
    resolved_version=None,
) -> float:
    """Priority: runtime_config[run_config][pass_threshold] > runtime_config[pass_threshold] > resolved_version.pass_threshold (or config_snapshot fallback) > eval_template.pass_threshold > 0.5.

    When building from saved versions is enabled and a non-composite template
    has a resolved version whose pass_threshold (and config_snapshot fallback)
    is None, stop at the version and return 0.5 instead of falling through to
    eval_template.pass_threshold.
    """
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
        from model_hub.services.eval_template_as_of import (
            COMPOSITE,
            resolve_version_snapshot_field,
        )

        version_threshold = resolve_version_snapshot_field(
            resolved_version, "pass_threshold"
        )
        if version_threshold is not None:
            return float(version_threshold)
        from evaluations.engine.version_switch import build_from_version_enabled

        if build_from_version_enabled():
            if getattr(eval_template, "template_type", None) != COMPOSITE:
                return 0.5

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
        InvalidCustomModelKeyError,
        LiteLLMModelManager,
        MissingProviderKeyError,
    )
    from model_hub.utils.custom_model_credentials import PROVIDER_UNKNOWN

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
        raise MissingProviderKeyError(
            credential_provider or model_manager.credential_provider or ""
        )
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


def _normalize_code_source(code: str) -> str:
    return code.replace("\r\n", "\n").strip()


# Callers that arrive while the cache is empty wait for one read of the eval
# definitions instead of each parsing every file. `lru_cache` does not do that:
# it runs the function once per concurrent caller.
_system_yaml_code_sources_lock = threading.Lock()
_system_yaml_code_sources_cache: dict[str, str] | None = None


def _system_yaml_code_sources() -> dict[str, str]:
    """Normalized code bodies shipped under model_hub/system_evals/, and the
    earlier ones a user's unchanged copy may still hold.

    Read once per process. A read that raises is not cached.
    """
    global _system_yaml_code_sources_cache  # noqa: PLW0603 - module-level lazy cache
    sources = _system_yaml_code_sources_cache
    if sources is not None:
        return sources

    from agentic_eval.core_evals.fi_evals.function.earlier_builtin_code import (
        EARLIER_BUILTIN_CODE,
    )
    from model_hub.management.commands.seed_system_evals import load_yaml_evals

    with _system_yaml_code_sources_lock:
        sources = _system_yaml_code_sources_cache
        if sources is not None:
            return sources
        sources = {
            _normalize_code_source(body): "embedding_similarity"
            for body in EARLIER_BUILTIN_CODE
        }
        for item in load_yaml_evals():
            cfg = item.get("config")
            if isinstance(cfg, dict):
                body = cfg.get("code")
                if isinstance(body, str) and body.strip():
                    sources[_normalize_code_source(body)] = item["name"]
        _system_yaml_code_sources_cache = sources
        return sources


def _clear_system_yaml_code_sources() -> None:
    global _system_yaml_code_sources_cache  # noqa: PLW0603 - module-level lazy cache
    with _system_yaml_code_sources_lock:
        _system_yaml_code_sources_cache = None


_system_yaml_code_sources.cache_clear = _clear_system_yaml_code_sources  # type: ignore[attr-defined]


# A copied template keeps its code when seeding updates the original. These
# are the normalized bodies from seed 62 and image_properties from seed 63.
# This lookup only chooses preprocessing; it never grants system provenance.
_EARLIER_PREPROCESSORS = {
    "4d762084d077780732a5832d724a6ee2a8f43a58d90b565fe0dad72a07202371": "psnr",
    "92a94816e19eaa95ea5908e08c300125b3765388a138ad6b92ce36a947199dc7": "ssim",
    "62f9961c7a8618714f363d8f8d24fc54d02dde80c83337bc4d7d781ddac4f4e9": "image_properties",
    "50709f68c7ff8268379f34d758a4db60cf6fec59a2721623d32316d447140667": "dead_air_detection",
    "d838c5110f92c43fe292e22bda1762bf01b121ad9cb763541d6415a3589151d9": "audio_signal_metrics",
    "d55d26631b0282c8445fc3d822f3d5ccea6036034369e3ab0ef7580bb500a335": "meteor_score",
    "cd36f03b22b7326ca356e71538cd862059cc4f76e6aa370388c255c72b73d2eb": "image_properties",
}


def copied_builtin_name(evaluator) -> str | None:
    """Identify an unchanged copy by the code actually selected for this run."""
    from agentic_eval.core_evals.fi_evals.function.wrapper import CustomCodeEval

    if not isinstance(evaluator, CustomCodeEval):
        return None
    code = (evaluator.to_config() or {}).get("code")
    if not isinstance(code, str) or not code:
        return None
    source = _normalize_code_source(code)
    return _system_yaml_code_sources().get(source) or _EARLIER_PREPROCESSORS.get(
        hashlib.sha256(source.encode()).hexdigest()
    )


def _matches_db_system_code(eval_template: Any, normalized_code: str) -> bool | None:
    """Return True if any live SYSTEM EvalTemplate holds ``normalized_code``,
    False if confirmed absent, or None if the DB lookup could not complete."""
    from django.db import DatabaseError

    from model_hub.models.choices import OwnerChoices
    from model_hub.models.evals_metric import EvalTemplate

    if not isinstance(eval_template, EvalTemplate):
        return False
    try:
        configs = EvalTemplate.no_workspace_objects.filter(
            owner=OwnerChoices.SYSTEM.value,
            deleted=False,
            config__eval_type_id="CustomCodeEval",
        ).values_list("config", flat=True)
        for cfg in configs:
            if isinstance(cfg, dict):
                body = cfg.get("code")
                if (
                    isinstance(body, str)
                    and _normalize_code_source(body) == normalized_code
                ):
                    return True
        return False
    except (DatabaseError, RuntimeError):
        return None


def resolve_custom_code_spec(
    eval_template: Any,
    caller_config: dict[str, Any] | None = None,
) -> tuple[str, str | None, str]:
    """Resolve ``(code, language, provenance)`` for a ``CustomCodeEval`` run.

    Provenance follows the selected code body, not template ownership alone:
    - System templates with template code stay ``system``.
    - USER rows carrying copied or migrated system code stay ``system``.
    - Caller-supplied override code (e.g. a system shell template with no code)
      is ``user`` unless it matches system code.
    - Empty or ambiguous inputs stay ``unknown`` so consumers keep ERROR logs.
    - Code that calls model serving is ``system`` only on a saved system template
      or as an exact copy: the backend scores ``system`` code of that kind as
      the built-in eval, which must never stand in for code a user changed.

    The code decides the language, as the evaluator page says. The configured
    one counts only when the code could be either: it is "python" for every
    eval created without one, and a built-in can take an input of that name
    (syntax_validation's ``language``).
    """
    from agentic_eval.core_evals.fi_evals.function.internal_service_code import (
        builtin_for_internal_service_code,
    )
    from agentic_eval.core_evals.fi_utils.fi_code_execution import language_of_code
    from agentic_eval.core_evals.fi_utils.sandbox import (
        CODE_PROVENANCE_SYSTEM,
        CODE_PROVENANCE_UNKNOWN,
        CODE_PROVENANCE_USER,
    )
    from model_hub.models.choices import OwnerChoices

    raw_template_config = getattr(eval_template, "config", None)
    template_config = (
        raw_template_config if isinstance(raw_template_config, dict) else {}
    )
    override_config = caller_config if isinstance(caller_config, dict) else {}

    template_code = template_config.get("code")
    if isinstance(template_code, str) and template_code:
        selected_code = template_code
        code_source = "template"
        raw_lang = (
            template_config.get("language")
            or template_config.get("code_language")
            or override_config.get("language")
            or override_config.get("code_language")
        )
    else:
        override_code = override_config.get("code", "")
        selected_code = override_code if isinstance(override_code, str) else ""
        code_source = "override"
        raw_lang = (
            override_config.get("language")
            or override_config.get("code_language")
            or template_config.get("language")
            or template_config.get("code_language")
        )

    selected_language = language_of_code(selected_code) or (
        raw_lang.strip().lower()
        if isinstance(raw_lang, str) and raw_lang.strip()
        else None
    )

    if not selected_code.strip():
        return selected_code, selected_language, CODE_PROVENANCE_UNKNOWN

    normalized = _normalize_code_source(selected_code)
    owner = getattr(eval_template, "owner", None)

    if code_source == "template":
        calls_serving = builtin_for_internal_service_code(selected_code) is not None
        if owner == OwnerChoices.SYSTEM.value:
            # "system" is also the default owner of a template built in memory.
            state = getattr(eval_template, "_state", None)
            unsaved = getattr(state, "adding", False) is True
            if not (calls_serving and unsaved):
                return selected_code, selected_language, CODE_PROVENANCE_SYSTEM
        elif owner != OwnerChoices.USER.value:
            return selected_code, selected_language, CODE_PROVENANCE_UNKNOWN
        elif not calls_serving and (
            template_config.get("function_eval") is True
            or bool(template_config.get("original_eval_type_id"))
        ):
            return selected_code, selected_language, CODE_PROVENANCE_SYSTEM

    if normalized in _system_yaml_code_sources():
        return selected_code, selected_language, CODE_PROVENANCE_SYSTEM

    db_match = _matches_db_system_code(eval_template, normalized)
    if db_match is True:
        return selected_code, selected_language, CODE_PROVENANCE_SYSTEM
    if db_match is None:
        return selected_code, selected_language, CODE_PROVENANCE_UNKNOWN

    return selected_code, selected_language, CODE_PROVENANCE_USER


def _default_workspace_id(organization_id):
    """The organization's active default workspace id, or None."""
    from accounts.models.workspace import Workspace

    workspace_id = (
        Workspace.objects.filter(
            organization_id=organization_id, is_default=True, is_active=True
        )
        .values_list("id", flat=True)
        .first()
    )
    return str(workspace_id) if workspace_id else None


def _collect_agent_kb_ids(config: Any) -> list[str]:
    """Return the final Agent evaluator KB ids in stable, de-duplicated order."""
    if not isinstance(config, dict):
        return []

    raw_values = config.get("knowledge_bases")
    values: list[Any]
    if isinstance(raw_values, str):
        values = [raw_values]
    elif isinstance(raw_values, dict):
        values = [key for key, enabled in raw_values.items() if enabled]
    elif isinstance(raw_values, (list, tuple, set)):
        values = list(raw_values)
    else:
        values = []
    singular = config.get("knowledge_base_id")
    if singular is not None:
        values.append(singular)

    ids: list[str] = []
    seen: set[str] = set()
    for value in values:
        if value is None:
            continue
        value = str(value).strip()
        if value and value not in seen:
            seen.add(value)
            ids.append(value)
    return ids


def _attach_agent_kb_binding(
    config: dict[str, Any],
    *,
    eval_class: Any,
    actor_user_id: Any,
    organization_id: Any,
    workspace_id: Any,
) -> None:
    """Attach a server-built KB binding to an Agent evaluator config.

    The caller's ``kb_binding`` is never trusted.  The binding is created only
    from the explicitly authorized actor and tenant ids supplied to the engine,
    then passed through AgentEvaluator's visibility and permission checks.
    """
    config.pop("kb_binding", None)
    kb_ids = _collect_agent_kb_ids(config)
    if not kb_ids:
        return

    if actor_user_id is None or organization_id is None:
        logger.warning(
            "agent_eval_kb_binding_not_built",
            reason="missing_authorized_actor_or_organization",
            kb_count=len(kb_ids),
        )
        return

    # Use the selected evaluator's helper when available.  The guarded import
    # keeps the OSS/CE engine usable when EE is not installed.
    build_kb_binding = getattr(eval_class, "build_kb_binding", None)
    if not callable(build_kb_binding):
        try:
            from ee.evals.llm.agent_evaluator.evaluator import AgentEvaluator
        except ImportError:
            logger.warning(
                "agent_eval_kb_binding_not_built",
                reason="agent_evaluator_unavailable",
                kb_count=len(kb_ids),
            )
            return
        build_kb_binding = getattr(AgentEvaluator, "build_kb_binding", None)
    if not callable(build_kb_binding):
        logger.warning(
            "agent_eval_kb_binding_not_built",
            reason="binding_builder_unavailable",
            kb_count=len(kb_ids),
        )
        return

    try:
        from accounts.models import User
        from accounts.models.organization import Organization
        from accounts.models.workspace import Workspace
        from ai_tools.base import ToolContext

        user = User.objects.filter(id=actor_user_id, is_active=True).first()
        organization = Organization.objects.filter(id=organization_id).first()
        workspace = None
        # When the caller authorized an organization but omitted a workspace,
        # use the already-resolved default workspace from the final config.
        resolved_workspace_id = (
            workspace_id if workspace_id is not None else config.get("workspace_id")
        )
        if resolved_workspace_id is not None and organization is not None:
            workspace = Workspace.no_workspace_objects.filter(
                id=resolved_workspace_id,
                organization=organization,
                is_active=True,
            ).first()
        if (
            user is None
            or organization is None
            or (resolved_workspace_id is not None and workspace is None)
        ):
            logger.warning(
                "agent_eval_kb_binding_not_built",
                reason="authorized_scope_not_found",
                kb_count=len(kb_ids),
            )
            return
        context = ToolContext(
            user=user,
            organization=organization,
            workspace=workspace,
        )
        binding = build_kb_binding(context, kb_ids)
    except Exception as exc:  # noqa: BLE001 - fail closed at evaluator boundary
        logger.warning(
            "agent_eval_kb_binding_not_built",
            reason="binding_build_failed",
            error_type=type(exc).__name__,
            kb_count=len(kb_ids),
        )
        return

    if isinstance(binding, dict):
        config["kb_binding"] = binding
    else:
        logger.warning(
            "agent_eval_kb_binding_not_built",
            reason="authorized_scope_cannot_use_requested_kb",
            kb_count=len(kb_ids),
        )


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


def _copy_template_model_params(
    config: dict[str, Any], template_config: dict[str, Any]
) -> None:
    """Copy template-level model_params / reasoning_effort into eval config."""
    raw_params = template_config.get("model_params")
    merged: dict[str, Any] = dict(raw_params) if isinstance(raw_params, dict) else {}
    if (
        template_config.get("reasoning_effort") is not None
        and "reasoning_effort" not in merged
    ):
        merged["reasoning_effort"] = template_config["reasoning_effort"]
    if not merged:
        return
    existing = config.get("model_params")
    if isinstance(existing, dict):
        config["model_params"] = {**merged, **existing}
    elif "model_params" not in config or existing is None:
        config["model_params"] = merged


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

    eval_type_id = eval_template.config.get("eval_type_id", "")

    # Trace-derived deterministic evaluator needs no LLM configuration.
    if eval_type_id == "ToolCallErrorRecovery":
        criteria = criteria_override
        if criteria is None:
            criteria = config.pop("criteria", None)
        return {}, criteria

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
            # An unset output reads as Pass/Fail, as the generic path does.
            config["output_type"] = raw_output or "Pass/Fail"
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
        _copy_template_model_params(config, eval_template.config)
        # Tools run in the scope of the run that was authorized, not of the
        # template owner: system templates have no organization or workspace.
        # The template's own scope is only a fallback when the caller passes
        # none, and its workspace is only reused inside the same organization.
        run_org_id, run_ws_id = _resolve_eval_tenant_ids(
            eval_template, organization_id, workspace_id
        )
        if run_org_id and run_ws_id is None:
            # As the trace and session runners do, a run without a workspace
            # works in the organization's default one. If there is none the
            # tools stay off: no workspace must never mean the whole org.
            run_ws_id = _default_workspace_id(run_org_id)
            if run_ws_id is None:
                run_org_id = None
        config["organization_id"] = run_org_id
        config["workspace_id"] = run_ws_id
        if eval_template.config.get("few_shot_examples"):
            from model_hub.utils.few_shot_examples import (
                expand_static_few_shot_examples,
            )

            config["few_shot_examples"] = expand_static_few_shot_examples(
                eval_template.config.get("few_shot_examples"),
                organization=organization_id
                or getattr(eval_template, "organization", None),
                workspace_id=(
                    workspace_id
                    if organization_id is not None or workspace_id is not None
                    else getattr(eval_template, "workspace_id", None)
                ),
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
        _copy_template_model_params(config, eval_template.config)

    # FutureAGI evals (DeterministicEvaluator, RankingEvaluator)
    if is_futureagi:
        config, extracted_criteria = _prepare_futureagi_config(
            config, eval_template, model=model, kb_id=kb_id
        )
        if extracted_criteria:
            criteria_override = extracted_criteria

    return config, criteria_override


@functools.lru_cache(maxsize=1)
def _custom_base_url_key_error_class() -> type[Exception]:
    from agentic_eval.core_evals.run_prompt.litellm_models import (
        MissingProviderKeyError,
    )

    class _CustomBaseUrlProviderKeyError(MissingProviderKeyError):
        pass

    return _CustomBaseUrlProviderKeyError


def _custom_base_url_provider_key_error(provider: str) -> Exception:
    """Subclass of MissingProviderKeyError for custom-base-URL TypeSafe keys.

    Callers catching MissingProviderKeyError continue to catch it, while
    managed-route fallback sees that a BYOK key WAS configured and fails closed.
    """
    return _custom_base_url_key_error_class()(provider)


def _get_typesafe_api_key(organization_id, workspace_id=None):
    """The org's TypeSafe key from Settings -> AI Providers. Jev uses BYOK
    first and falls back to Future AGI credits only when no key is saved."""
    from agentic_eval.core_evals.run_prompt.litellm_models import LiteLLMModelManager
    from model_hub.models.choices import LiteLlmModelProvider

    provider = LiteLlmModelProvider.TYPESAFE.value
    credential = LiteLLMModelManager("jev").get_provider_api_key(
        organization_id, provider, workspace_id
    )
    if not isinstance(credential, str):
        # A key for a custom base URL: Jev only calls TypeSafe's own address.
        raise _custom_base_url_provider_key_error(provider)
    return credential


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
        credential = LiteLLMModelManager(model).get_provider_api_key(
            organization_id, provider, workspace_id
        )
        if not isinstance(credential, str):
            # A key for a custom base URL: decision calls only reach the
            # provider's own address.
            raise MissingProviderKeyError(provider)
        return credential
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
    # A version saved before choice scores were recorded holds None: the
    # template's scores apply.
    version_scores = getattr(resolved_version, "choice_scores", None)
    effective["choice_scores"] = (
        version_scores if version_scores is not None else eval_template.choice_scores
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
    use_working_copy=False,
    resolved_version=_UNSET_VERSION,
    actor_user_id=None,
):
    """
    Create an evaluator instance ready to call .run().

    This is the single entry point for evaluator instantiation. It:
    1. Resolves the template version and applies the rollout switch
    2. Prepares the eval config based on eval_type_id
    3. Applies binding runtime overrides
    4. Handles function eval params normalization
    5. Instantiates the evaluator class

    ``resolved_version`` passed with the template row itself (not a version
    copy) is a version the caller already chose (a binding's live pin). It
    skips the lookup by ``version_number`` and runs whatever the rollout
    switch says: the template is built as that version saw it and the
    version's prompt overrides apply. Its model runs ahead of the caller's
    model; a run-config model the evaluator accepts still overrides it.

    Returns: (eval_instance, criteria) where criteria may be set by a pinned
    version or by config.
    """
    from evaluations.engine.version_switch import build_from_version_enabled
    from model_hub.services.eval_template_as_of import (
        is_template_version_copy,
        template_as_of_version,
    )
    from model_hub.utils.function_eval_params import (
        has_function_params_schema,
        normalize_eval_runtime_config,
    )

    if use_working_copy and version_number is not None:
        raise ValueError("Cannot specify version_number when use_working_copy=True.")

    if config is None:
        config = {}
    elif isinstance(config, dict):
        # A caller can never select the actor or approved KB set by sending a
        # pre-built binding.  The trusted binding is rebuilt below after all
        # template and runtime config has been resolved.
        config.pop("kb_binding", None)

    org = None
    if organization_id:
        from accounts.models.organization import Organization

        org = Organization.objects.filter(id=organization_id).first()
    elif eval_template.organization:
        org = eval_template.organization

    # A binding's live pin comes with the row itself; the rollout switch's
    # callers pass a resolved version only with a version copy.
    pinned_run = (
        resolved_version is not _UNSET_VERSION
        and resolved_version is not None
        and not use_working_copy
        and not is_template_version_copy(eval_template)
    )
    if pinned_run:
        effective_template = with_version_config(eval_template, resolved_version)
    else:
        if use_working_copy or not build_from_version_enabled():
            resolved_version = None
        elif resolved_version is _UNSET_VERSION:
            if is_template_version_copy(eval_template):
                resolved_version = None
            else:
                resolved_version = resolve_version(eval_template, version_number, org)

        if build_from_version_enabled() and not use_working_copy:
            effective_template = (
                eval_template
                if is_template_version_copy(eval_template)
                else template_as_of_version(eval_template, resolved_version)
            )
        else:
            effective_template = eval_template

    # Trace-derived deterministic evaluator does not use model dispatch.
    if (eval_template.config or {}).get("eval_type_id") == "ToolCallErrorRecovery":
        config, criteria = prepare_eval_config(
            eval_template=eval_template,
            config=config,
        )
        config, criteria = apply_version_overrides(config, resolved_version, criteria)
        return eval_class(), criteria

    from tfc.ee_gates import is_jev_model

    template_model = (effective_template.config or {}).get("model")
    version_model = getattr(resolved_version, "model", None) if pinned_run else None
    binding = runtime_config or {}
    binding_model = (binding.get("run_config") or {}).get("model") or binding.get(
        "model"
    )
    supplied_model = None if model is _DEFAULT_MODEL else model
    effective_model = binding_model or supplied_model or template_model
    if pinned_run:
        # A pinned version's model runs ahead of the caller's.
        effective_model = binding_model or version_model or effective_model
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
                None,
                runtime_config,
            )
        except ValueError as exc:
            from ee.jev.mapping import JevMappingError

            if isinstance(exc, JevMappingError) and not is_jev_model(effective_model):
                from ee.decisions.errors import mapping_error

                raise mapping_error(exc) from None
            raise
        if is_jev_model(effective_model):
            from ee.jev.routing import resolve_jev_route

            route = resolve_jev_route(str(effective_model), org_id, ws_id)
            if route.is_managed:
                return evaluator_class(
                    **jev_config, managed_route=route.managed_route
                ), None
            return evaluator_class(**jev_config, api_key=route.api_key), None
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
    elif pinned_run and version_model:
        # Chosen before the config is built, so its credentials match. A
        # system-owned FutureAGI eval reads only this model, not the template's.
        # A run-config model the evaluator accepts still overrides it below.
        model = version_model
    elif binding_model and not has_decision_prefix(supplied_model):
        model = binding_model
    elif model is _DEFAULT_MODEL:
        model = "turing_large"

    # Prepare config based on eval type
    caller_config_snapshot = dict(config) if isinstance(config, dict) else {}
    config, criteria = prepare_eval_config(
        eval_template=effective_template,
        config=config,
        model=model,
        organization_id=organization_id,
        workspace_id=workspace_id,
        kb_id=kb_id,
        is_futureagi=is_futureagi,
    )
    has_authorized_org = isinstance(config, dict) and "organization_id" in config
    has_authorized_ws = isinstance(config, dict) and "workspace_id" in config
    authorized_org_id = config.get("organization_id") if has_authorized_org else None
    authorized_ws_id = config.get("workspace_id") if has_authorized_ws else None

    if pinned_run:
        # A pinned version's prompt overrides; its model was chosen above.
        config, criteria = apply_version_overrides(
            config, resolved_version, criteria, override_model=False
        )
    if jev_selection:
        config["model"] = effective_model

    from agentic_eval.core_evals.fi_evals.eval_type import is_function_eval

    _template_config = effective_template.config or {}
    if not _template_config.get("function_eval") and not is_function_eval(
        _template_config.get("eval_type_id", "")
    ):
        config["pass_threshold"] = resolve_pass_threshold(
            effective_template, runtime_config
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
    eval_type_id_for_overrides = _template_config.get("eval_type_id", "")
    _allowed = _RUNTIME_ALLOWED_KEYS.get(eval_type_id_for_overrides)
    if _allowed and runtime_config:
        _overrides = (runtime_config or {}).get("run_config") or {}
        for key, value in _overrides.items():
            if key in _allowed and value is not None:
                if (
                    key == "model_params"
                    and isinstance(value, dict)
                    and isinstance(config.get("model_params"), dict)
                ):
                    config["model_params"] = {**config["model_params"], **value}
                else:
                    config[key] = value
        if (
            "reasoning_effort" in _overrides
            and "reasoning_effort" in _allowed
            and _overrides["reasoning_effort"] is None
        ):
            config["reasoning_effort"] = None
            if isinstance(config.get("model_params"), dict):
                updated_model_params = dict(config["model_params"])
                updated_model_params.pop("reasoning_effort", None)
                config["model_params"] = updated_model_params

    # Handle function eval params normalization — but NOT CustomCodeEval
    # which already got its config ({"code": ...}) from prepare_eval_config.
    # Overwriting it with function_params_schema defaults would lose the code
    # and pass unexpected kwargs to the constructor.
    eval_type_id_check = _template_config.get("eval_type_id", "")
    if (
        has_function_params_schema(_template_config)
        and eval_type_id_check != "CustomCodeEval"
    ):
        normalized = normalize_eval_runtime_config(_template_config, runtime_config)
        config = normalized.get("params", {})
    if (
        _template_config.get("function_eval")
        and not has_function_params_schema(_template_config)
        and eval_type_id_check != "CustomCodeEval"
    ):
        raw_func_config = _template_config.get("config")
        config = (
            dict(raw_func_config)
            if isinstance(raw_func_config, dict)
            else raw_func_config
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
    elif config and eval_type_id in ("AgentEvaluator", "CustomPromptEvaluator"):
        # A user id in a stored or request-supplied configuration never names
        # the member an evaluator acts as, and a template's function_eval config
        # must not replace the run's authorized organization or workspace.
        config.pop("user_id", None)
        if has_authorized_org:
            config["organization_id"] = authorized_org_id
        else:
            config.pop("organization_id", None)
        if has_authorized_ws:
            config["workspace_id"] = authorized_ws_id
        else:
            config.pop("workspace_id", None)
        if eval_type_id == "AgentEvaluator" and actor_user_id is not None:
            config["user_id"] = str(actor_user_id)

    # Pass template_format only to evaluators that support it (via **kwargs)
    if config and eval_type_id in ("AgentEvaluator", "CustomPromptEvaluator"):
        if "template_format" not in config:
            config["template_format"] = _template_config.get(
                "template_format", "mustache"
            )
    elif config:
        config.pop("template_format", None)

    if eval_type_id == "CustomPromptEvaluator":
        from agentic_eval.core_evals.fi_utils.exceptions import EvalConfigError
        from model_hub.services.eval_criteria_prompt import llm_context_error

        if error := llm_context_error(
            {
                **config,
                "eval_type_id": eval_type_id,
                "required_keys": _template_config.get("required_keys"),
                "optional_keys": _template_config.get("optional_keys"),
            }
        ):
            raise EvalConfigError(error)

    if eval_type_id == "AgentEvaluator" and isinstance(config, dict):
        _attach_agent_kb_binding(
            config,
            eval_class=eval_class,
            actor_user_id=actor_user_id,
            organization_id=organization_id,
            workspace_id=workspace_id,
        )
    elif isinstance(config, dict):
        # No other evaluator is allowed to receive this security-sensitive
        # field, even if an upstream caller accidentally supplied it.
        config.pop("kb_binding", None)

    # CustomCodeEval takes only its code (plus optional explicit language,
    # selected-code provenance and, for Pass/Fail, the pass threshold). A model
    # or prompt stored on the template version (or a knowledge base) is for LLM
    # evaluators and would fail the constructor before the user's code runs.
    if eval_type_id == "CustomCodeEval":
        from agentic_eval.core_evals.fi_evals.function.wrapper import CustomCodeEval

        code, code_language, code_provenance = resolve_custom_code_spec(
            effective_template, caller_config_snapshot
        )
        if isinstance(eval_class, type) and issubclass(eval_class, CustomCodeEval):
            return (
                eval_class(
                    code=code,
                    language=code_language,
                    code_provenance=code_provenance,
                    multi_choice=bool(
                        getattr(effective_template, "multi_choice", False)
                    ),
                    choices=(
                        list(
                            effective_template.choice_scores
                            or effective_template.choices
                            or _template_config.get("choices")
                            or []
                        )
                        if _template_config.get("output") == "choices"
                        else None
                    ),
                    # A score evaluation reports its number, not a verdict.
                    pass_threshold=(
                        resolve_pass_threshold(effective_template, runtime_config)
                        if _template_config.get("output") == "Pass/Fail"
                        else None
                    ),
                ),
                criteria,
            )
        config = {"code": code}

    if isinstance(config, dict):
        refuse_decision_model(config.get("model"))
        refuse_decision_model(config.get("model_type"))

    # Instantiate
    if not config and not is_futureagi:
        return eval_class(), criteria

    return eval_class(**config), criteria
