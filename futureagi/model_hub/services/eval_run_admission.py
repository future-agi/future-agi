"""Whether an evaluation may start, asked before anything is written or queued."""

import structlog

from tfc.ee_gates import ee_model_gate_for_template
from tfc.utils.general_methods import GeneralMethods

logger = structlog.get_logger(__name__)

AGENTS_DENIED = (
    "Agent evaluations are not available on your plan. "
    "Use LLM-as-a-Judge or Code evaluations instead."
)


def _agents_allowed(organization_id) -> bool:
    """The rule a dataset run applies to an agent evaluator."""
    try:
        from tfc.capabilities import service as capability_service

        if capability_service.is_configured():
            return bool(
                capability_service.check(
                    "agentic_eval", org_id=str(organization_id)
                ).allowed
            )
        from tfc.ee_loader import has_ee

        return bool(has_ee("ee.evals"))
    except Exception:
        # A permission check that cannot answer denies.
        logger.exception("agentic_eval_capability_check_failed")
        return False


def run_refusal(organization_id, model, template, config):
    """The answer that refuses this run for its plan, model or credits, or None."""
    single = template.template_type == "single"
    is_agent = single and template.eval_type == "agent"
    if is_agent and not _agents_allowed(organization_id):
        return GeneralMethods().forbidden_response(AGENTS_DENIED)
    # A code evaluator calls no model; a composite's evaluators name their own.
    if single and template.eval_type != "code":
        gate = ee_model_gate_for_template(
            model, template_id=template.id, eval_type=template.eval_type
        )
        if gate is not None:
            return gate
    try:
        from ee.usage.services.metering import check_usage
    except ImportError:
        return None
    from sdk.utils.helpers import _get_api_call_type, _without_unconfigured_jev_label

    usage = check_usage(
        str(organization_id),
        _without_unconfigured_jev_label(
            _get_api_call_type(model), model, template, config
        ),
    )
    return None if usage.allowed else GeneralMethods().usage_limit_response(usage)
