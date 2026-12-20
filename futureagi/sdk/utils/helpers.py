import re
from collections.abc import Mapping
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
_AUDIO_URL_EXT_RE = re.compile(
    r"\.(?:wav|mp3|m4a|ogg|oga|flac|aac|opus)(?:[?#]|$)",
    re.IGNORECASE,
)
_PDF_URL_EXT_RE = re.compile(r"\.pdf(?:[?#]|$)", re.IGNORECASE)
_SKIPPED_MAPPING_KEYS: frozenset[str] = frozenset(
    {"few_shots", "criteria", "eval_name"}
)


def _sniff_routable_bytes(raw: bytes | bytearray) -> str | None:
    data = bytes(raw[:32])
    if data.startswith(b"%PDF-"):
        return "pdf"
    if (
        (data.startswith(b"RIFF") and b"WAVE" in data[:12])
        or data.startswith((b"ID3", b"OggS", b"fLaC", b"\xff\xf1", b"\xff\xf9"))
        or b"ftypM4A" in data
        or b"ftypaac" in data
        or (len(data) >= 2 and data[0] == 0xFF and 0xE0 <= data[1] < 0xF0)
    ):
        return "audio"
    return None


def _detect_routable_modality_in_value(value: Any, *, depth: int = 0) -> str | None:
    if depth > 4 or value is None:
        return None
    if isinstance(value, bytes | bytearray):
        return _sniff_routable_bytes(value)
    if isinstance(value, str):
        trimmed = value.strip()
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
        if "RIFF" in trimmed and "WAVE" in trimmed and "bytes" in trimmed:
            return "audio"
        return None
    if isinstance(value, Mapping):
        raw_bytes = value.get("bytes")
        if isinstance(raw_bytes, bytes | bytearray):
            kind = _sniff_routable_bytes(raw_bytes)
            if kind is not None:
                return kind
        for sub_value in value.values():
            kind = _detect_routable_modality_in_value(sub_value, depth=depth + 1)
            if kind is not None:
                return kind
        return None
    if isinstance(value, list | tuple):
        for item in value:
            kind = _detect_routable_modality_in_value(item, depth=depth + 1)
            if kind is not None:
                return kind
    return None


def _detect_routable_modalities(
    mappings: Any = None,
    *,
    runtime_config: Any = None,
    inputs_as_text: bool = False,
) -> dict[str, str]:
    """Detect audio/PDF inputs without network I/O for Turing routing parity."""
    if inputs_as_text:
        return {}
    if isinstance(runtime_config, Mapping) and runtime_config.get("inputs_as_text"):
        return {}
    detected: dict[str, str] = {}
    if isinstance(runtime_config, Mapping):
        input_types = runtime_config.get("input_data_types")
        if isinstance(input_types, Mapping):
            for key, media_type in input_types.items():
                normalized = str(media_type or "").strip().lower()
                if normalized in ("audio", "pdf"):
                    detected[str(key)] = normalized
    if isinstance(mappings, Mapping):
        for key, value in mappings.items():
            if str(key) in _SKIPPED_MAPPING_KEYS:
                continue
            kind = _detect_routable_modality_in_value(value)
            if kind is not None:
                detected[str(key)] = kind
    return detected


def _resolve_billing_model(
    model: str | None,
    *,
    mappings: Any = None,
    runtime_config: Any = None,
    detected_media_types: Mapping[str, str] | None = None,
    inputs_as_text: bool = False,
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


def _get_api_call_type(
    model: str,
    template=None,
    runtime_config=None,
    *,
    mappings: Any = None,
    detected_media_types: Mapping[str, str] | None = None,
    inputs_as_text: bool = False,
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


def _is_deterministic_code_eval(
    eval_template=None,
    evaluator=None,
    model: str | None = None,
    model_used: str | None = None,
) -> bool:
    """Return True when the completed check is a deterministic/code evaluator
    rather than an LLM judge (OME-1814)."""
    if eval_template is not None:
        if getattr(eval_template, "eval_type", None) == "code":
            return True
        cfg = getattr(eval_template, "config", None)
        if isinstance(cfg, dict):
            if cfg.get("function_eval"):
                return True
            eval_type_id = str(cfg.get("eval_type_id") or "").strip().lower()
            if eval_type_id in _DETERMINISTIC_CODE_EVAL_IDS:
                return True
        tmpl_name = str(getattr(eval_template, "name", "") or "").strip().lower()
        if tmpl_name in _DETERMINISTIC_CODE_EVAL_IDS:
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


def _emit_jev_usage(evaluator, *, org_id: str, run_id: str) -> bool:
    """Bill a completed Jev run the one way every eval path bills Jev: the
    ee.jev.metering events at the flat per-run eval fee, with ids stable per
    run attempt. Emits nothing and returns False for any other evaluator, which
    the caller bills as before."""
    return _emit_jev_usage_billed(evaluator, org_id=org_id, run_id=run_id) is not None


def _emit_jev_usage_billed(evaluator, *, org_id: str, run_id: str):
    """``_emit_jev_usage``, returning the credits it billed, or None for an evaluator
    that is not Jev's."""
    if not _is_jev_evaluator(evaluator):
        return None
    try:
        from ee.jev.metering import emit_usage_events
    except ImportError:
        return None
    return emit_usage_events(evaluator, org_id=org_id, cell_or_run_id=run_id)
