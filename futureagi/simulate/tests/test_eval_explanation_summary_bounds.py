"""Unit tests for bounded memory and prompt size in evaluation explanation summaries."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from simulate.utils import eval_explaination_summary as summary


def _eval_config(config_id: str = "cfg-1", name: str = "Quality") -> SimpleNamespace:
    template = SimpleNamespace(
        id=f"tpl-{config_id}",
        name=f"Template {config_id}",
        criteria="Check quality",
        config={},
        choices=None,
    )
    return SimpleNamespace(id=config_id, name=name, eval_template=template)


def test_filtered_call_executions_projects_only_id_and_eval_outputs() -> None:
    qs_filtered = MagicMock()
    qs_excluded = MagicMock()
    qs_projected = MagicMock()
    qs_ordered = MagicMock()

    qs_filtered.exclude.return_value = qs_excluded
    qs_excluded.only.return_value = qs_projected
    qs_projected.order_by.return_value = qs_ordered

    with patch.object(
        summary.CallExecution.objects, "filter", return_value=qs_filtered
    ):
        result = summary._get_filtered_call_executions("run-1", "exec-1")

    assert result is qs_ordered
    qs_excluded.only.assert_called_once_with("id", "eval_outputs")
    qs_projected.order_by.assert_called_once_with("id")


def test_collect_streams_single_pass_via_iterator_across_multiple_configs() -> None:
    calls = [
        SimpleNamespace(
            id=f"call-{i}",
            eval_outputs={
                "cfg-1": {"output": "Passed", "reason": f"ok-{i}"},
                "cfg-2": {"output": "Failed", "reason": f"bad-{i}"},
            },
        )
        for i in range(5)
    ]

    qs = MagicMock()
    qs.iterator.return_value = iter(calls)
    qs.__iter__.side_effect = AssertionError(
        "must stream via iterator(), not cache full queryset"
    )

    configs = [_eval_config("cfg-1", "Quality"), _eval_config("cfg-2", "Safety")]
    collected = summary._collect_eval_data_by_call_execution(configs, qs)

    qs.iterator.assert_called_once_with(chunk_size=summary._CALL_EXECUTION_CHUNK_SIZE)
    assert len(collected) == 5
    assert set(collected["call-0"]) == {"cfg-1", "cfg-2"}


def test_collect_and_generate_bound_explanations_and_total_reason_chars() -> None:
    # 500 calls each with a 2,000-char reason would exceed both per-config count and char budget.
    long_reason = "x" * 2_000
    calls = [
        SimpleNamespace(
            id=f"call-{i:04d}",
            eval_outputs={
                "cfg-1": {"output": "Failed", "reason": f"{i}:{long_reason}"}
            },
        )
        for i in range(500)
    ]

    collected = summary._collect_eval_data_by_call_execution([_eval_config()], calls)
    assert len(collected) <= summary._MAX_EXPLANATIONS_PER_CONFIG
    collected_chars = sum(
        len(entry["cfg-1"]["eval_reason"]) for entry in collected.values()
    )
    assert collected_chars <= summary._MAX_TOTAL_REASON_CHARS_PER_CONFIG
    assert all(
        len(entry["cfg-1"]["eval_reason"]) <= summary._MAX_REASON_CHARS
        for entry in collected.values()
    )

    seen_calls: list[dict] = []

    class _CapturingAgent:
        def evaluate(self, explanation, eval_name, eval_criteria, eval_values):
            seen_calls.append(
                {
                    "explanation": explanation,
                    "eval_values": eval_values,
                }
            )
            return [{"cluster_title": eval_name, "size": len(explanation)}]

    # Also verify _generate_cluster_dict_by_eval bounds direct callers with huge dicts.
    oversized_input = {
        f"direct-{i:04d}": {
            "cfg-1": {
                "eval_reason": f"{i}:{long_reason}",
                "eval_value": "Failed",
                "eval_template_id": "tpl-cfg-1",
                "eval_template_name": "Template cfg-1",
                "eval_template_criteria": "Check quality",
                "eval_config_id": "cfg-1",
                "config_name": "Quality",
            }
        }
        for i in range(500)
    }

    with patch.object(summary, "ExplanationAgent", _CapturingAgent):
        clusters = summary._generate_cluster_dict_by_eval(oversized_input)

    assert "Quality" in clusters
    assert len(seen_calls) == 1
    sent = seen_calls[0]["explanation"]
    assert 1 <= len(sent) <= summary._MAX_EXPLANATIONS_PER_CONFIG
    assert len(seen_calls[0]["eval_values"]) == len(sent)
    assert all(len(item["text"]) <= summary._MAX_REASON_CHARS for item in sent)
    assert (
        sum(len(item["text"]) for item in sent)
        <= summary._MAX_TOTAL_REASON_CHARS_PER_CONFIG
    )
