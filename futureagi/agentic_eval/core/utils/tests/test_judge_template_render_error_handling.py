"""Tests for JudgeTemplateRenderError retry policies, fallback warning
rate-limiting, and exact unresolved JSON Schema $ref reporting.
"""

from unittest.mock import MagicMock

import pytest

from agentic_eval.core_evals.fi_evals.llm.custom_prompt_evaluator import evaluator
from agentic_eval.core_evals.fi_utils.json import validate_json
from simulate.temporal.retry_policies import (
    DB_RETRY_POLICY,
    EVAL_RETRY_POLICY,
    FINALIZE_DB_RETRY_POLICY,
    PROVIDER_RETRY_POLICY,
)
from tfc.temporal.agent_playground import workflows as agent_playground_workflows
from tfc.temporal.experiments import workflows as experiments_workflows
from tfc.temporal.simulate import workflows as simulate_workflows


@pytest.mark.unit
def test_temporal_eval_retry_policies_list_judge_template_render_error():
    policies = [
        DB_RETRY_POLICY,
        FINALIZE_DB_RETRY_POLICY,
        PROVIDER_RETRY_POLICY,
        EVAL_RETRY_POLICY,
        simulate_workflows.LLM_RETRY_POLICY,
        agent_playground_workflows.NODE_EXECUTION_RETRY_POLICY,
        experiments_workflows.ROW_PROCESSING_RETRY_POLICY,
    ]
    for policy in policies:
        assert "JudgeTemplateRenderError" in (policy.non_retryable_error_types or [])


@pytest.mark.unit
def test_judge_template_fallback_warning_rate_limited_per_template(monkeypatch):
    evaluator._reset_template_fallback_log_state()
    mock_logger = MagicMock()
    monkeypatch.setattr(evaluator, "logger", mock_logger)
    now = [100.0]
    monkeypatch.setattr(evaluator.time, "monotonic", lambda: now[0])

    for _ in range(10):
        evaluator._log_template_fallback("bad {{ template", "rule prompt", "syntax")

    assert mock_logger.warning.call_count == 1

    # Different template still logs immediately.
    evaluator._log_template_fallback("other {{ template", "rule prompt", "syntax")
    assert mock_logger.warning.call_count == 2

    # Same template logs again once the rate-limit interval elapses.
    now[0] += evaluator._TEMPLATE_FALLBACK_LOG_INTERVAL_SECONDS + 1.0
    evaluator._log_template_fallback("bad {{ template", "rule prompt", "syntax")
    assert mock_logger.warning.call_count == 3


@pytest.mark.unit
def test_unresolved_json_schema_ref_quotes_exact_reference_with_hash():
    passed, reason = validate_json({"a": 1}, {"$ref": "#/$defs/missing"})
    assert passed is False
    assert "#/$defs/missing" in reason
