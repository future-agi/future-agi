"""The eval explanation summary only reads sealed verdicts."""

from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from simulate.utils import eval_explaination_summary as summary

TIMED_OUT_REASON = "Scoring timed out: no progress for 10 minutes."
SKIPPED_REASON = "Not scored: the run was cancelled."


def _eval_config() -> SimpleNamespace:
    template = SimpleNamespace(
        id="template-1",
        name="Template",
        criteria="criteria",
        config={},
        choices=None,
    )
    return SimpleNamespace(id="config-1", name="Config", eval_template=template)


def _call(call_id: str, row: dict) -> SimpleNamespace:
    return SimpleNamespace(id=call_id, eval_outputs={"config-1": row})


def test_collect_ignores_timed_out_and_skipped_rows() -> None:
    calls = [
        _call(
            f"call-{i}",
            {"output": None, "reason": TIMED_OUT_REASON, "status": "timed_out"},
        )
        for i in range(6)
    ]
    calls.append(
        _call(
            "call-skipped",
            {"output": None, "reason": SKIPPED_REASON, "status": "skipped"},
        )
    )

    result = summary._collect_eval_data_by_call_execution([_eval_config()], calls)

    assert result == {}


def test_collect_keeps_real_verdicts() -> None:
    calls = [
        _call("call-timed-out", {"reason": TIMED_OUT_REASON, "status": "timed_out"}),
        _call("call-real", {"output": "Passed", "reason": "Looks good."}),
    ]

    result = summary._collect_eval_data_by_call_execution([_eval_config()], calls)

    assert list(result) == ["call-real"]
    assert result["call-real"]["config-1"]["eval_reason"] == "Looks good."


def test_explanation_agent_never_sees_unsealed_reasons() -> None:
    calls = [
        _call(
            f"call-{i}",
            {"output": None, "reason": TIMED_OUT_REASON, "status": "timed_out"},
        )
        for i in range(6)
    ]
    calls.append(
        _call(
            "call-skipped",
            {"output": None, "reason": SKIPPED_REASON, "status": "skipped"},
        )
    )
    agent = MagicMock()

    with patch.object(summary, "ExplanationAgent", return_value=agent):
        eval_data = summary._collect_eval_data_by_call_execution(
            [_eval_config()], calls
        )
        clusters = summary._generate_cluster_dict_by_eval(eval_data)

    assert clusters == {}
    agent.evaluate.assert_not_called()
