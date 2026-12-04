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
def test_the_producer_counts_the_examples_it_made(
    manager, prompt, feedback_comment, feedback_value
):
    metadata = {
        **valid_metadata(),
        "prompt": prompt,
        "feedback_comment": feedback_comment,
        "feedback_value": feedback_value,
    }

    content = format_examples(manager, [[dict(metadata)] for _ in range(3)])

    assert content.example_count == 3
