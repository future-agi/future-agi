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


def _get_api_call_type(model: str, template=None, runtime_config=None):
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
        return _ordinary_api_call_type(model)
    except Exception as e:
        logger.exception("api_call_type_lookup_failed", error=str(e))
        return APICallTypeChoices.TURING_LARGE_EVALUATOR.value


def _protect_api_call_type(model: str) -> str | None:
    """The Protect label of a single-metric Protect model (protect_privacy,
    ...), which ModelChoices does not list; None for any other model."""
    from agentic_eval.core.utils.model_config import LiteLlmProvider, ModelConfigs

    config = ModelConfigs.get_config(model)
    provider = getattr(config, "provider", None)
    if provider == LiteLlmProvider.PROTECT_FLASH.value:
        return APICallTypeChoices.PROTECT_FLASH_EVALUATOR.value
    if provider == LiteLlmProvider.PROTECT.value:
        return APICallTypeChoices.PROTECT_EVALUATOR.value
    return None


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
                protect_type = _protect_api_call_type(model)
                if protect_type is not None:
                    return protect_type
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
        return api_call_type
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
