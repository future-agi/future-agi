"""Error settlement for workbench and tracer evaluation calls."""

import json

import structlog

from evaluations.engine.formatting import MissingEvalResult
from tfc.constants.api_calls import APICallStatusChoices

logger = structlog.get_logger(__name__)


def without_a_knowledge_base(error):
    """Whether an evaluation ended without a verdict because its knowledge base could
    not be read."""
    return getattr(error, "code", None) == "knowledge_base_not_read"


def record_eval_call_error(row, error, reason=None):
    """Record an execution error; reverse a reservation if there was no result."""
    if row is None:
        return
    try:
        row.status = APICallStatusChoices.ERROR.value
        config = json.loads(row.config)
        config["output"] = {"output": None, "reason": reason or str(error)}
        row.config = json.dumps(config)
        row.save()
    except Exception:
        logger.exception("eval_call_error_save_failed")

    if isinstance(error, MissingEvalResult) or without_a_knowledge_base(error):
        try:
            from ee.usage.utils.usage_entries import refund_cost_for_api_call
        except ImportError:
            return
        refund_cost_for_api_call(row)
