"""Feedback text values retain their existing string representation."""

import pytest

from agentic_eval.core.embeddings import embedding_manager


@pytest.fixture
def manager():
    # Formatting has no database dependency; retrieval supplies these types.
    instance = embedding_manager.EmbeddingManager.__new__(
        embedding_manager.EmbeddingManager
    )
    instance.input_types = ["text", "text"]
    return instance


def format_examples(manager, examples, **kwargs):
    return manager.process_examples(
        examples,
        inputs=["prompt", "response"],
        feedback_col_name="feedback_comment",
        corrected_label_col_name="feedback_value",
        **kwargs,
    )


def valid_metadata():
    return {
        "prompt": "valid question",
        "response": "valid response",
        "feedback_comment": "use the valid correction",
        "feedback_value": "Failed",
    }


@pytest.mark.parametrize("value", [False, 0, {"answer": ["synthetic", 2]}])
def test_text_values_keep_str_representation(manager, value):
    metadata = valid_metadata()
    metadata["response"] = value
    assert {"type": "text", "text": str(value)} in format_examples(
        manager, [[metadata]]
    )


@pytest.mark.parametrize(
    ("prompt", "feedback_comment", "feedback_value"),
    [
        pytest.param(
            "Feedback: an input that reads like a label",
            "c",
            "Failed",
            id="inputs-starting-like-a-label",
        ),
        pytest.param("a plain question", "", "", id="examples-with-no-label"),
    ],
)
def test_the_runner_counts_the_examples_it_retrieved(
    manager, monkeypatch, prompt, feedback_comment, feedback_value
):
    from types import SimpleNamespace
    from unittest.mock import Mock

    from model_hub.views.eval_runner import EvaluationRunner

    metadata = {
        **valid_metadata(),
        "prompt": prompt,
        "feedback_comment": feedback_comment,
        "feedback_value": feedback_value,
    }
    manager.retrieve_avg_rag_based_examples = Mock(
        return_value=[[dict(metadata)] for _ in range(3)]
    )
    manager.close = Mock()
    monkeypatch.setattr("model_hub.views.eval_runner.EmbeddingManager", lambda: manager)
    runner = EvaluationRunner(
        user_eval_metric_id=None,
        format_output=True,
        organization_id="owning-organization",
        workspace_id="owning-workspace",
    )
    runner.eval_template = SimpleNamespace(id="eval-template")

    few_shots = runner.get_few_shot_examples(
        ["a question", "an answer"], ["prompt", "response"]
    )

    assert few_shots.example_count == 3
