import pytest

from agentic_eval.core_evals.fi_evals.function.functions import (
    calculate_f_beta_score,
    calculate_precision_score,
)


@pytest.mark.parametrize(
    ("score", "default_score", "override_score"),
    [(calculate_precision_score, 1 / 3, 1.0), (calculate_f_beta_score, 1 / 2, 2 / 3)],
    ids=["precision", "f-beta"],
)
@pytest.mark.parametrize(
    ("first", "last"), [(0, 1), (False, True), ("no", "yes"), ("ant", "zebra")]
)
def test_positive_label_defaults_to_last_sorted_class(
    score, default_score, override_score, first, last
):
    predictions = [first] * 2 + [last] * 3
    labels = [first] * 4 + [last]

    assert score(predictions, labels)["result"] == pytest.approx(default_score)
    override = score(predictions, labels, positive_label=first)
    assert override["result"] == pytest.approx(override_score)


@pytest.mark.parametrize(
    ("score", "default_score"),
    [(calculate_precision_score, 1 / 3), (calculate_f_beta_score, 1 / 2)],
    ids=["precision", "f-beta"],
)
@pytest.mark.parametrize(
    ("first", "last"), [(0, 1), (False, True), ("no", "yes"), ("ant", "zebra")]
)
def test_default_is_the_last_sorted_class_not_the_last_listed_label(
    score, default_score, first, last
):
    # The same pairs as above, reordered so the labels list ends with the
    # smaller class: a "last element" default would score that class instead.
    predictions = [last, first, first, last, last]
    labels = [last, first, first, first, first]

    assert score(predictions, labels)["result"] == pytest.approx(default_score)
