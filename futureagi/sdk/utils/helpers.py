import json
import re
from collections.abc import Mapping, Sequence
from typing import Any

import structlog

from model_hub.models.choices import ModelChoices
from tfc.constants.api_calls import APICallTypeChoices

logger = structlog.get_logger(__name__)

model_to_api_call_type = {
    ModelChoices.TURING_LARGE: APICallTypeChoices.TURING_LARGE_EVALUATOR.value,
    ModelChoices.TURING_SMALL: APICallTypeChoices.TURING_SMALL_EVALUATOR.value,
    ModelChoices.TURING_FLASH: APICallTypeChoices.TURING_FLASH_EVALUATOR.value,
    ModelChoices.PROTECT_FLASH: APICallTypeChoices.PROTECT_FLASH_EVALUATOR.value,
    ModelChoices.PROTECT: APICallTypeChoices.PROTECT_EVALUATOR.value,
}

_ROUTABLE_TURING_MODELS: frozenset[str] = frozenset(
    {ModelChoices.TURING_FLASH.value, ModelChoices.TURING_SMALL.value}
)
_ROUTED_TURING_LARGE_MODELS: frozenset[str] = frozenset(
    {ModelChoices.TURING_LARGE.value, "turing_large_xl"}
)
_ROUTED_TURING_LARGE_MARKERS: frozenset[str] = frozenset(
    {
        *_ROUTED_TURING_LARGE_MODELS,
        APICallTypeChoices.TURING_LARGE_EVALUATOR.value,
    }
)
_TURING_MODEL_TO_API_CALL_TYPE: dict[str, str] = {
    ModelChoices.TURING_FLASH.value: APICallTypeChoices.TURING_FLASH_EVALUATOR.value,
    ModelChoices.TURING_SMALL.value: APICallTypeChoices.TURING_SMALL_EVALUATOR.value,
    ModelChoices.TURING_LARGE.value: APICallTypeChoices.TURING_LARGE_EVALUATOR.value,
    "turing_large_xl": APICallTypeChoices.TURING_LARGE_EVALUATOR.value,
}
_AUDIO_URL_EXT_RE = re.compile(
    r"\.(?:wav|mp3|m4a|ogg|oga|flac|aac|opus)(?:[?#]|$)",
    re.IGNORECASE,
)
_PDF_URL_EXT_RE = re.compile(r"\.pdf(?:[?#]|$)", re.IGNORECASE)
_SKIPPED_MAPPING_KEYS: frozenset[str] = frozenset(
    {"few_shots", "criteria", "eval_name"}
)


def _template_required_keys(
    template: Any = None, runtime_config: Any = None
) -> list[str] | None:
    """Return required_keys declared by a template or runtime config, if any."""
    if template is not None:
        cfg = getattr(template, "config", None)
        if isinstance(cfg, Mapping):
            keys = cfg.get("required_keys")
            if isinstance(keys, list | tuple) and keys:
                resolved = [str(k) for k in keys if isinstance(k, str) and k]
                if resolved:
                    return resolved
    if isinstance(runtime_config, Mapping):
        keys = runtime_config.get("required_keys")
        if isinstance(keys, list | tuple) and keys:
            resolved = [str(k) for k in keys if isinstance(k, str) and k]
            if resolved:
                return resolved
    return None


def _detect_routable_modality_in_str(value: str) -> str | None:
    """Detect audio/PDF modality matching detect_and_build_media_blocks."""
    trimmed = value.strip()
    if not trimmed:
        return None
    if len(trimmed) >= 2 and trimmed.startswith('"') and trimmed.endswith('"'):
        trimmed = trimmed[1:-1].strip()
        if not trimmed:
            return None
    lower = trimmed.lower()
    if lower.startswith("data:audio/"):
        return "audio"
    if lower.startswith("data:application/pdf"):
        return "pdf"
    if lower.startswith(("http://", "https://")):
        if _AUDIO_URL_EXT_RE.search(trimmed):
            return "audio"
        if _PDF_URL_EXT_RE.search(trimmed):
            return "pdf"
        return None
    if (
        trimmed.startswith("{")
        and trimmed.endswith("}")
        and "RIFF" in trimmed
        and "WAVE" in trimmed
        and "bytes" in trimmed
    ):
        return "audio"
    return None


def _detect_routable_modality_in_value(value: Any) -> str | None:
    """Match detect_and_build_media_blocks: strings and homogeneous lists only."""
    if not value:
        return None
    if isinstance(value, str) and value.strip().startswith("["):
        try:
            parsed = json.loads(value)
            if isinstance(parsed, list):
                value = parsed
        except (json.JSONDecodeError, ValueError):
            pass
    if isinstance(value, list):
        if not value:
            return None
        kinds = {
            _detect_routable_modality_in_str(item) if isinstance(item, str) else None
            for item in value
        }
        if len(kinds) == 1:
            only = next(iter(kinds))
            if only in ("audio", "pdf"):
                return only
        return None
    if not isinstance(value, str) or not value.strip():
        return None
    return _detect_routable_modality_in_str(value)


def _detect_routable_modalities(
    mappings: Any = None,
    *,
    runtime_config: Any = None,
    inputs_as_text: bool = False,
    required_keys: Sequence[str] | None = None,
    template: Any = None,
) -> dict[str, str]:
    """Detect audio/PDF inputs without network I/O using evaluator skip rules."""
    if inputs_as_text:
        return {}
    if isinstance(runtime_config, Mapping) and runtime_config.get("inputs_as_text"):
        return {}
    effective_required = (
        [str(k) for k in required_keys if isinstance(k, str) and k]
        if required_keys
        else _template_required_keys(template, runtime_config)
    )
    raw_input_types = (
        runtime_config.get("input_data_types")
        if isinstance(runtime_config, Mapping)
        else None
    )
    input_types: Mapping[str, Any] = (
        raw_input_types if isinstance(raw_input_types, Mapping) else {}
    )
    detected: dict[str, str] = {}
    if isinstance(mappings, Mapping):
        keys = (
            effective_required
            if effective_required
            else [str(key) for key in mappings if str(key) not in _SKIPPED_MAPPING_KEYS]
        )
        for key in keys:
            value = mappings.get(key)
            if not value:
                continue
            explicit = str(input_types.get(key) or "").strip().lower()
            if explicit in ("audio", "pdf"):
                detected[key] = explicit
                continue
            if explicit in ("image", "images"):
                continue
            kind = _detect_routable_modality_in_value(value)
            if kind is not None:
                detected[key] = kind
    elif input_types:
        allowed = set(effective_required) if effective_required else None
        for key, media_type in input_types.items():
            key_str = str(key)
            if allowed is not None and key_str not in allowed:
                continue
            normalized = str(media_type or "").strip().lower()
            if normalized in ("audio", "pdf"):
                detected[key_str] = normalized
    return detected


def _resolve_billing_model(
    model: str | None,
    *,
    mappings: Any = None,
    runtime_config: Any = None,
    detected_media_types: Mapping[str, str] | None = None,
    inputs_as_text: bool = False,
    required_keys: Sequence[str] | None = None,
    template: Any = None,
) -> str | None:
    """Resolve the billed Turing model when audio/PDF inputs route to Turing Large."""
    if not model or model not in _ROUTABLE_TURING_MODELS:
        return model
    if inputs_as_text or (
        isinstance(runtime_config, Mapping) and runtime_config.get("inputs_as_text")
    ):
        return model
    from agentic_eval.core.utils.model_config import ModelConfigs

    media = (
        detected_media_types
        if detected_media_types is not None
        else _detect_routable_modalities(
            mappings,
            runtime_config=runtime_config,
            inputs_as_text=inputs_as_text,
            required_keys=required_keys,
            template=template,
        )
    )
    return str(ModelConfigs.resolve_turing_model_for_modalities(model, media))


def _promote_routed_turing_api_call_type(
    api_call_type: str,
    *models: Any,
    evaluator: Any = None,
) -> str:
    """Promote flash/small evaluator billing labels when execution routed to Large."""
    if api_call_type not in (
        APICallTypeChoices.TURING_FLASH_EVALUATOR.value,
        APICallTypeChoices.TURING_SMALL_EVALUATOR.value,
    ):
        return api_call_type
    candidates: list[str] = [m for m in models if isinstance(m, str) and m]
    if evaluator is not None:
        eff = getattr(evaluator, "_effective_model", None)
        if isinstance(eff, str) and eff:
            candidates.append(eff)
    if any(m in _ROUTED_TURING_LARGE_MARKERS for m in candidates):
        return APICallTypeChoices.TURING_LARGE_EVALUATOR.value
    return api_call_type


def _reconcile_turing_api_call_type(
    api_call_type: str,
    configured_model: str | None,
    *,
    evaluator: Any = None,
    model_used: str | None = None,
    api_call_log_row: Any = None,
) -> str:
    """Reconcile a routable Turing run's api_call_type and APICallLog to what ran."""
    if configured_model not in _ROUTABLE_TURING_MODELS:
        return api_call_type
    if api_call_type not in (
        APICallTypeChoices.TURING_FLASH_EVALUATOR.value,
        APICallTypeChoices.TURING_SMALL_EVALUATOR.value,
        APICallTypeChoices.TURING_LARGE_EVALUATOR.value,
    ):
        return api_call_type

    actual_model: str | None = None
    eff = (
        getattr(evaluator, "_effective_model", None) if evaluator is not None else None
    )
    if isinstance(eff, str) and eff in _TURING_MODEL_TO_API_CALL_TYPE:
        actual_model = eff
    elif isinstance(model_used, str) and model_used in _TURING_MODEL_TO_API_CALL_TYPE:
        actual_model = model_used

    if actual_model is None:
        return api_call_type

    resolved_type = _TURING_MODEL_TO_API_CALL_TYPE[actual_model]
    if api_call_log_row is not None:
        logged_name = getattr(
            getattr(api_call_log_row, "api_call_type", None), "name", None
        )
        if logged_name and logged_name != resolved_type:
            try:
                from ee.usage.models.usage import APICallType

                new_type = APICallType.objects.get(name=resolved_type)
                api_call_log_row.api_call_type = new_type
                update_fields = ["api_call_type"]
                try:
                    from ee.usage.utils.usage_entries import get_eval_api_call_price

                    new_price = get_eval_api_call_price(
                        new_type,
                        organization=getattr(api_call_log_row, "organization", None),
                    )
                    if new_price is not None:
                        api_call_log_row.cost = float(new_price)
                        update_fields.append("cost")
                except Exception:
                    logger.warning(
                        "turing_api_call_log_cost_reconcile_failed",
                        expected_type=resolved_type,
                        logged_type=logged_name,
                        exc_info=True,
                    )
                if hasattr(api_call_log_row, "save"):
                    api_call_log_row.save(update_fields=update_fields)
            except Exception:
                logger.warning(
                    "turing_api_call_log_reconcile_failed",
                    expected_type=resolved_type,
                    logged_type=logged_name,
                    exc_info=True,
                )
    return resolved_type


def _get_api_call_type(
    model: str,
    template=None,
    runtime_config=None,
    *,
    mappings: Any = None,
    detected_media_types: Mapping[str, str] | None = None,
    inputs_as_text: bool = False,
    required_keys: Sequence[str] | None = None,
):
    """The legacy APICallType a run is logged and rate-limited under.

    Pass the eval template (and the run's config) when the caller's model may
    be empty, so a saved Jev template is still logged as a Jev run.
    """
    from evaluations.decision_models import uses_jev_billing

    try:
        if template is not None:
            from model_hub.utils.jev_templates import binding_model

            # With a template in hand, the model the run is configured with
            # decides; the caller's model already counts inside it, below any
            # run setting.
            if uses_jev_billing(
                binding_model(template, model=model, runtime_config=runtime_config)
            ):
                return APICallTypeChoices.JEV_EVALUATOR.value
        elif uses_jev_billing(model):
            return APICallTypeChoices.JEV_EVALUATOR.value
        effective_model = _resolve_billing_model(
            model,
            mappings=mappings,
            runtime_config=runtime_config,
            detected_media_types=detected_media_types,
            inputs_as_text=inputs_as_text,
            required_keys=required_keys,
            template=template,
        )
        return _ordinary_api_call_type(effective_model)
    except Exception as e:
        logger.exception("api_call_type_lookup_failed", error=str(e))
        return APICallTypeChoices.TURING_LARGE_EVALUATOR.value


def _ordinary_api_call_type(model: str | None) -> str:
    """The label of a run that is not Jev, from the caller's model."""
    try:
        if not model:
            return APICallTypeChoices.TURING_LARGE_EVALUATOR.value

        model_key: ModelChoices | str = model
        if isinstance(model, str):
            try:
                model_key = ModelChoices(model)
            except ValueError:
                # Non-Turing/Protect models (e.g. "gpt-5", "gemini-...") are
                # legitimate user input but not part of ModelChoices. This is
                # expected, not an error: fall back to the default api call type.
                logger.warning("unknown_model_for_api_call_type", model=model)
                return APICallTypeChoices.TURING_LARGE_EVALUATOR.value

        return model_to_api_call_type.get(
            model_key, APICallTypeChoices.TURING_LARGE_EVALUATOR.value
        )
    except Exception as e:
        logger.exception(f"Error getting api call type: {e}")
        return APICallTypeChoices.TURING_LARGE_EVALUATOR.value


# The evaluators that run a Protect model when their inputs carry a Protect
# ``call_type``. To any other evaluator that key is an ordinary input.
_PROTECT_EVALUATOR_TYPES: frozenset[str] = frozenset(
    {"AgentEvaluator", "DeterministicEvaluator"}
)


def _configured_api_call_type(
    template: Any, call_type: Any, *, model: str | None, runtime_config: Any = None
) -> str | None:
    """The label of a run where the caller's ``model`` does not tell whether a
    Protect model runs; None where ``model`` gives the label as before.

    ``call_type`` is the one the engine is handed. It covers a Protect model
    named by a metric alias, by a run setting or by the template. The other way
    round, a run setting can replace a caller's Protect model with a judge.
    """
    protect_models = (ModelChoices.PROTECT.value, ModelChoices.PROTECT_FLASH.value)
    config = getattr(template, "config", None) or {}
    if config.get("eval_type_id") not in _PROTECT_EVALUATOR_TYPES or (
        call_type not in protect_models and model not in protect_models
    ):
        return None
    from evaluations.decision_models import is_decision_model
    from model_hub.utils.jev_templates import binding_model

    # A run setting that is not an object names no model. The engine refuses it as
    # a bad request, so it must not fail here first.
    if isinstance(runtime_config, Mapping) and not isinstance(
        runtime_config.get("run_config"), Mapping
    ):
        runtime_config = {**runtime_config, "run_config": None}
    ran = binding_model(template, model=model, runtime_config=runtime_config)
    # A decision model runs its own evaluator, whatever the inputs say.
    if call_type in protect_models and not is_decision_model(ran):
        return _ordinary_api_call_type(call_type)
    return str(_get_api_call_type(ran))


def _without_unconfigured_jev_label(api_call_type, model, template, runtime_config):
    """``api_call_type``, unless it is the Jev label and the model the run is
    configured with (the template and the run's settings counted) is not
    Jev-billed: then the ordinary label from ``model``.

    It only ever removes the Jev label, never adds it, so a caller can apply it
    to the label it already has.
    """
    if api_call_type != APICallTypeChoices.JEV_EVALUATOR.value or template is None:
        return api_call_type
    from evaluations.decision_models import uses_jev_billing

    try:
        from model_hub.utils.jev_templates import binding_model

        if uses_jev_billing(
            binding_model(template, model=model, runtime_config=runtime_config)
        ):
            return api_call_type
    except Exception as e:
        logger.exception("configured_model_check_failed", error=str(e))
        return api_call_type
    return _ordinary_api_call_type(model)


_DETERMINISTIC_CODE_EVAL_IDS: frozenset[str] = frozenset(
    {
        "functionevaluator",
        "customcodeeval",
        "word_error_rate",
        "worderrorrate",
        "contains",
        "containsall",
        "containsany",
        "containsnone",
        "containsjson",
        "containsemail",
        "containslink",
        "containsvalidlink",
        "isjson",
        "isemail",
        "noinvalidlinks",
        "equals",
        "startswith",
        "endswith",
        "lengthlessthan",
        "lengthgreaterthan",
        "lengthbetween",
        "oneline",
        "regex",
        "jsonschema",
        "jsonvalidation",
        "apicall",
        "bleuscore",
        "bleu",
        "rougescore",
        "rouge",
        "fidscore",
        "clipscore",
        "recallscore",
        "recallatk",
        "precisionatk",
        "ndcgatk",
        "mrr",
        "hitrate",
        "levenshteinsimilarity",
        "numericsimilarity",
        "embeddingsimilarity",
        "semanticlistcontains",
        "answersimilarity",
        "exact_match",
        "exactmatch",
    }
)


def template_runs_code(eval_template) -> bool:
    """Whether what ``eval_template`` runs is code that asks no model.

    One rule for every place that bills a run. The evaluator that the template names
    decides, then its type, never its own name: anyone may call a judge
    ``exact_match``. ``function_eval`` is also set on a copy of a judge, and the type
    can be left from an earlier version, so a known judge goes before both.
    """
    from agentic_eval.core_evals.fi_evals.eval_type import (
        is_function_eval,
        is_future_agi_eval,
        is_llm_eval,
    )

    config = getattr(eval_template, "config", None)
    if not isinstance(config, Mapping):
        config = {}
    evaluator = str(config.get("eval_type_id") or "").strip()
    if (
        evaluator == "AgentEvaluator"
        or is_llm_eval(evaluator)
        or is_future_agi_eval(evaluator)
    ):
        return False
    return (
        getattr(eval_template, "eval_type", None) == "code"
        or evaluator.lower() in _DETERMINISTIC_CODE_EVAL_IDS
        or is_function_eval(evaluator)
        or bool(config.get("function_eval"))
    )


def _is_deterministic_code_eval(
    eval_template=None,
    evaluator=None,
    model: str | None = None,
    model_used: str | None = None,
) -> bool:
    """Return True when the completed check is a deterministic/code evaluator
    rather than an LLM judge."""
    if eval_template is not None and template_runs_code(eval_template):
        return True
    if evaluator is not None:
        cls_name = type(evaluator).__name__.lower()
        if cls_name in _DETERMINISTIC_CODE_EVAL_IDS:
            return True
        if (
            getattr(evaluator, "is_deterministic", False)
            and not model
            and not model_used
        ):
            return True
    return False


def _get_billing_event_type(
    api_call_type: str, *models, evaluator=None, eval_template=None
) -> str:
    """Event type for the billing UsageEvent of an eval run.

    Deterministic/code checks bill as ``code_evaluator`` (OME-1814).
    Jev runs bill as ``jev_evaluator``. A caller that logged the run before it
    knew the model ran Jev passes the legacy type it used; the models and the
    evaluator that actually ran decide.
    """
    from evaluations.decision_models import uses_jev_billing

    if _is_deterministic_code_eval(
        eval_template=eval_template,
        evaluator=evaluator,
        model=models[0] if models else None,
        model_used=models[1] if len(models) > 1 else None,
    ):
        from ee.usage.schemas.event_types import BillingEventType

        return BillingEventType.CODE_EVALUATOR.value

    is_jev = any(uses_jev_billing(model) for model in models)
    if not is_jev and evaluator is not None:
        is_jev = _is_jev_evaluator(evaluator)
    if not is_jev:
        return _promote_routed_turing_api_call_type(
            api_call_type, *models, evaluator=evaluator
        )
    from ee.usage.schemas.event_types import BillingEventType

    return BillingEventType.JEV_EVALUATOR.value


def _is_jev_evaluator(evaluator) -> bool:
    """Whether a built evaluator runs Jev: what billing should go by, rather
    than a second copy of the engine's model rule."""
    try:
        from ee.evals.llm.jev_evaluator.evaluator import JevEvaluator
    except ImportError:
        return False
    from evaluations.decision_models import uses_jev_billing

    if isinstance(evaluator, JevEvaluator):
        return True
    try:
        from ee.decisions.evaluator import DecisionEvaluator
    except ImportError:
        return False
    return isinstance(evaluator, DecisionEvaluator) and uses_jev_billing(
        evaluator._model
    )


def _emit_jev_usage(
    evaluator, *, org_id: str, run_id: str, workspace_id: object = None
) -> bool:
    """Bill a completed Jev run the one way every eval path bills Jev: the
    ee.jev.metering events at the flat per-run eval fee, with ids stable per
    run attempt. Emits nothing and returns False for any other evaluator, which
    the caller bills as before."""
    return (
        _emit_jev_usage_billed(
            evaluator,
            org_id=org_id,
            run_id=run_id,
            extra_properties=(
                {"workspace_id": str(workspace_id)} if workspace_id else None
            ),
        )
        is not None
    )


def _emit_jev_usage_billed(
    evaluator, *, org_id: str, run_id: str, extra_properties=None
):
    """``_emit_jev_usage``, returning the credits it billed, or None for an evaluator
    that is not Jev's."""
    if not _is_jev_evaluator(evaluator):
        return None
    try:
        from ee.jev.metering import emit_usage_events
    except ImportError:
        return None
    if extra_properties:
        return emit_usage_events(
            evaluator,
            org_id=org_id,
            cell_or_run_id=run_id,
            extra_properties=extra_properties,
        )
    return emit_usage_events(evaluator, org_id=org_id, cell_or_run_id=run_id)
