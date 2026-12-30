import json

import structlog

from agentic_eval.core.llm.llm import LLM
from agentic_eval.core.utils.functions import (
    eval_instruction_process_data_format,
    get_qualitative_eval_parameter_prompt_v2,
)
from model_hub.models.ai_model import CriteriaCache

logger = structlog.get_logger(__name__)


def create_criteria_text_prompt(
    text_prompt, llm=None, *, organization=None, workspace=None
):
    # Check if the criteria_breakdown is already cached
    try:
        cached_criteria = CriteriaCache.objects.filter(text_prompt=text_prompt).first()
        return cached_criteria.criteria_breakdown
    except Exception as e:
        logger.error(f"{e} *****e*****")

    # A caller that already holds its run's client passes it as ``llm``, and
    # the call runs on that client's route. Without one, the criteria helper's
    # own platform model, as before.
    if llm is None:
        from agentic_eval.core.llm.platform_model import PlatformFeature
        from model_hub.services.model_route import platform_llm

        llm = platform_llm(
            PlatformFeature.CRITERIA_HELPER,
            organization=organization,
            workspace=workspace,
            llm_class=LLM,
        )
    try:
        output_eval_prompt = get_qualitative_eval_parameter_prompt_v2(llm, text_prompt)
        output_eval_prompt = json.loads(output_eval_prompt)
        criteria_breakdown = [v for k, v in output_eval_prompt.items()]

        criteria_breakdown = eval_instruction_process_data_format(criteria_breakdown)

        # Cache the result
        CriteriaCache.objects.get_or_create(
            text_prompt=text_prompt, criteria_breakdown=criteria_breakdown
        )

        return criteria_breakdown
    except Exception as e:
        logger.error(f"{e} Criteria breakdown*****e*****")
        raise Exception("Criteria breakdown not making sense.")  # noqa: B904
