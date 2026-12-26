from types import SimpleNamespace
from unittest.mock import patch

from agentic_eval.core_evals.fi_evals.tool_call_error_recovery import (
    ToolCallErrorRecovery,
)
from evaluations.engine.instance import create_eval_instance


def test_tool_call_error_recovery_uses_no_llm_constructor_config():
    template = SimpleNamespace(
        config={
            "eval_type_id": "ToolCallErrorRecovery",
            "model": "jev-deliberately-unsupported",
            "criteria": "Evaluate linked tool-call recovery.",
        },
        organization=None,
        workspace=None,
    )

    with (
        patch("evaluations.engine.instance.resolve_version", return_value=None),
        patch("evaluations.engine.instance.reject_unknown_jev_model") as reject_jev,
        patch("tfc.ee_gates.is_jev_model", return_value=False),
        patch("evaluations.decision_models.is_decision_model", return_value=False),
        patch(
            "evaluations.engine.instance.resolve_pass_threshold",
            side_effect=AssertionError("Must not resolve an LLM pass threshold"),
        ),
    ):
        instance, criteria = create_eval_instance(
            ToolCallErrorRecovery,
            template,
            config={"criteria": "Evaluate linked tool-call recovery."},
        )

    reject_jev.assert_not_called()
    assert isinstance(instance, ToolCallErrorRecovery)
    assert criteria == "Evaluate linked tool-call recovery."
