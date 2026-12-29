"""Regression tests verifying Prompt > Evaluation preserves judge metadata.cost."""

from __future__ import annotations

import json
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock

from model_hub.views.prompt_template import PromptTemplateViewSet


def test_prompt_eval_preserves_judge_metadata_cost_from_json_string():
    view = PromptTemplateViewSet()
    captured: dict[str, Any] = {}

    def fake_run_evaluation(*_args, **_kwargs):
        return (
            "Pass",
            {
                "output": "boolean",
                "runtime": 412,
                "reason": "Grounded response",
                "metadata": json.dumps(
                    {
                        "usage": {
                            "prompt_tokens": 80,
                            "completion_tokens": 20,
                            "total_tokens": 100,
                        },
                        "cost": {
                            "prompt_cost": 0.0004,
                            "completion_cost": 0.0002,
                            "total_cost": 0.0006,
                        },
                    }
                ),
            },
        )

    def fake_atomic_update(exec_id, eval_config_id, result_data, result_index):
        captured["exec_id"] = exec_id
        captured["eval_config_id"] = eval_config_id
        captured["result_data"] = result_data
        captured["result_index"] = result_index

    view.run_evaluation = fake_run_evaluation  # type: ignore[method-assign]
    view._update_eval_result_atomically = fake_atomic_update  # type: ignore[method-assign]

    view.run_eval_id(
        prompt_eval_config_id="cfg-1",
        response="Paris",
        messages_with_replacement=[],
        variable_combination={},
        organization_id="org-1",
        template=MagicMock(),
        evaluation=MagicMock(),
        eval_results={},
        execution=SimpleNamespace(id="exec-1"),
        run_index=0,
        i=0,
    )

    meta = captured["result_data"]["meta"]
    assert meta["token_count"] == 100
    assert meta["response_time_ms"] == 412
    assert meta["cost"] == {
        "prompt_cost": 0.0004,
        "completion_cost": 0.0002,
        "total_cost": 0.0006,
    }


def test_prompt_eval_preserves_judge_metadata_cost_from_dict():
    view = PromptTemplateViewSet()
    captured: dict[str, Any] = {}

    view.run_evaluation = lambda *_a, **_kw: (  # type: ignore[method-assign]
        0.95,
        {
            "output": "score",
            "runtime": 250,
            "reason": "High quality",
            "metadata": {
                "token_count": 64,
                "cost": {"total_cost": 0.00125},
            },
        },
    )
    view._update_eval_result_atomically = (  # type: ignore[method-assign]
        lambda _eid, _cid, result_data, _idx: captured.setdefault(
            "result_data", result_data
        )
    )

    view.run_eval_id(
        prompt_eval_config_id="cfg-2",
        response="Answer",
        messages_with_replacement=[],
        variable_combination={},
        organization_id="org-1",
        template=MagicMock(),
        evaluation=MagicMock(),
        eval_results={},
        execution=SimpleNamespace(id="exec-2"),
        run_index=None,
        i=1,
    )

    meta = captured["result_data"]["meta"]
    assert meta["token_count"] == 64
    assert meta["cost"] == {"total_cost": 0.00125}
