"""Eval configs that share a name must stay separate in the explanation summary."""

from types import SimpleNamespace
from unittest.mock import patch

from simulate.utils import eval_explaination_summary as summary

CONFIG_A = "11111111-aaaa-aaaa-aaaa-aaaaaaaaaaaa"
CONFIG_B = "22222222-bbbb-bbbb-bbbb-bbbbbbbbbbbb"
CONFIG_C = "33333333-cccc-cccc-cccc-cccccccccccc"


def _config(config_id, name, template_id):
    template = SimpleNamespace(
        id=f"template-{template_id}",
        name=f"Template {template_id}",
        criteria=f"criteria {template_id}",
        config={},
        choices=None,
    )
    return SimpleNamespace(id=config_id, name=name, eval_template=template)


def _call(call_id, outputs):
    return SimpleNamespace(id=call_id, eval_outputs=outputs)


class _EchoAgent:
    def evaluate(self, explanation, eval_name, eval_criteria, eval_values):
        return [{"cluster_title": eval_name, "size": len(explanation)}]


def _collect():
    configs = [
        _config(CONFIG_A, "Eval-X", "a"),
        _config(CONFIG_B, "Eval-X", "b"),
        _config(CONFIG_C, "Eval-Y", "c"),
    ]
    calls = [
        _call(
            "call-1",
            {
                CONFIG_A: {"reason": "reason a", "output": "Failed"},
                CONFIG_B: {"reason": "reason b", "output": "Passed"},
                CONFIG_C: {"reason": "reason c", "output": "Passed"},
            },
        )
    ]
    return summary._collect_eval_data_by_call_execution(configs, calls)


def test_collector_keeps_both_configs_that_share_a_name():
    data = _collect()["call-1"]

    assert {d["eval_config_id"] for d in data.values()} == {
        CONFIG_A,
        CONFIG_B,
        CONFIG_C,
    }
    by_id = {d["eval_config_id"]: d for d in data.values()}
    assert by_id[CONFIG_A]["eval_reason"] == "reason a"
    assert by_id[CONFIG_B]["eval_reason"] == "reason b"
    assert by_id[CONFIG_A]["eval_template_id"] == "template-a"
    assert by_id[CONFIG_B]["eval_template_id"] == "template-b"


def test_clusters_carry_their_own_config_and_template_ids():
    with patch.object(summary, "ExplanationAgent", _EchoAgent):
        result = summary._generate_cluster_dict_by_eval(_collect())

    ids = {
        (c["eval_config_id"], c["eval_template_id"])
        for clusters in result.values()
        for c in clusters
    }
    assert ids == {
        (CONFIG_A, "template-a"),
        (CONFIG_B, "template-b"),
        (CONFIG_C, "template-c"),
    }
    assert len(result) == 3


def test_only_colliding_names_get_a_suffix():
    with patch.object(summary, "ExplanationAgent", _EchoAgent):
        result = summary._generate_cluster_dict_by_eval(_collect())

    assert "Eval-Y" in result
    assert "Eval-X" not in result
    assert "Eval-X (11111111)" in result
    assert "Eval-X (22222222)" in result
    assert result["Eval-X (11111111)"][0]["eval_config_id"] == CONFIG_A
    assert result["Eval-X (22222222)"][0]["eval_config_id"] == CONFIG_B
