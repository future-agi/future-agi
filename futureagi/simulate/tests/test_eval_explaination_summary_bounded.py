"""Tests for bounded single-pass streaming in eval explanation summaries."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from simulate.utils import eval_explaination_summary as summary


def _config(config_id: str, name: str, template_id: str) -> SimpleNamespace:
    template = SimpleNamespace(
        id=f"template-{template_id}",
        name=f"Template {template_id}",
        criteria=f"criteria {template_id}",
        config={},
        choices=None,
    )
    return SimpleNamespace(id=config_id, name=name, eval_template=template)


def _call(call_id: str, outputs: dict) -> SimpleNamespace:
    return SimpleNamespace(id=call_id, eval_outputs=outputs)


def test_get_filtered_call_executions_projects_only_needed_columns_and_streams() -> (
    None
):
    """Query projects only id and eval_outputs and streams via .iterator(chunk_size=500)."""
    chain = MagicMock()
    chain.exclude.return_value = chain
    chain.only.return_value = chain
    chain.order_by.return_value = chain
    sentinel = iter([])
    chain.iterator.return_value = sentinel

    with patch.object(summary.CallExecution.objects, "filter", return_value=chain):
        result = summary._get_filtered_call_executions("run-test-1", "exec-1")

    assert result is sentinel
    chain.exclude.assert_called_once_with(eval_outputs={})
    chain.only.assert_called_once_with("id", "eval_outputs")
    chain.order_by.assert_called_once_with("id")
    chain.iterator.assert_called_once_with(
        chunk_size=summary.CALL_EXECUTION_ITERATOR_CHUNK_SIZE
    )


def test_collect_consumes_call_executions_in_single_pass_for_multiple_configs() -> None:
    """A one-shot iterator is consumed in a single pass across all eval configs."""
    configs = [
        _config("cfg-a", "Eval-A", "a"),
        _config("cfg-b", "Eval-B", "b"),
    ]
    calls = (
        _call(
            f"call-{i}",
            {
                "cfg-a": {"output": "Passed", "reason": f"reason-a-{i}"},
                "cfg-b": {"output": "Failed", "reason": f"reason-b-{i}"},
            },
        )
        for i in range(3)
    )

    result = summary._collect_eval_data_by_call_execution(configs, calls)

    assert len(result) == 3
    for i in range(3):
        assert result[f"call-{i}"]["cfg-a"]["eval_reason"] == f"reason-a-{i}"
        assert result[f"call-{i}"]["cfg-b"]["eval_reason"] == f"reason-b-{i}"


def test_huge_reason_lists_are_bounded_by_count_and_chars_before_evaluate() -> None:
    """Large runs with 1,000 1KB reasons are bounded before reaching ExplanationAgent."""
    cfg = _config("cfg-large", "LargeEval", "large")
    one_kb_reason = "x" * 1_000
    calls = (
        _call(
            f"call-{i}",
            {"cfg-large": {"output": "Failed", "reason": one_kb_reason}},
        )
        for i in range(1_000)
    )

    captured: list[dict] = []

    class _CapturingAgent:
        def evaluate(self, explanation, eval_name, eval_criteria, eval_values):
            captured.append(
                {
                    "explanation": explanation,
                    "eval_values": eval_values,
                }
            )
            return [{"cluster_title": "Bounded", "size": len(explanation)}]

    with patch.object(summary, "ExplanationAgent", _CapturingAgent):
        eval_data = summary._collect_eval_data_by_call_execution([cfg], calls)
        clusters = summary._generate_cluster_dict_by_eval(eval_data)

    assert "LargeEval" in clusters
    assert len(captured) == 1
    sent = captured[0]["explanation"]
    assert 0 < len(sent) <= summary.MAX_REASONS_PER_EVAL_CONFIG
    assert (
        sum(len(item["text"]) for item in sent)
        <= summary.MAX_REASON_CHARS_PER_EVAL_CONFIG
    )
    assert len(captured[0]["eval_values"]) == len(sent)


def test_small_run_preserves_exact_existing_behavior() -> None:
    """Small runs below count/char caps preserve every explanation and value verbatim."""
    configs = [_config("cfg-1", "Accuracy", "1")]
    calls = [
        _call("call-1", {"cfg-1": {"output": 1.0, "reason": "Exact match."}}),
        _call("call-2", {"cfg-1": {"output": 0.0, "reason": "Missed entity."}}),
    ]
    captured: list[list[dict]] = []

    class _EchoAgent:
        def evaluate(self, explanation, eval_name, eval_criteria, eval_values):
            captured.append(explanation)
            return [{"cluster_title": eval_name, "size": len(explanation)}]

    with patch.object(summary, "ExplanationAgent", _EchoAgent):
        eval_data = summary._collect_eval_data_by_call_execution(configs, calls)
        clusters = summary._generate_cluster_dict_by_eval(eval_data)

    assert len(captured) == 1
    assert [e["text"] for e in captured[0]] == ["Exact match.", "Missed entity."]
    assert [e["value"] for e in captured[0]] == [1.0, 0.0]
    assert clusters["Accuracy"][0]["size"] == 2
