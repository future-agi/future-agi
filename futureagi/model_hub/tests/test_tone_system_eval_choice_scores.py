"""Tests for the explicit choice_scores mapping on the tone system eval."""

import pytest

from model_hub.management.commands.seed_system_evals import (
    load_yaml_evals,
    seed_evals,
)
from model_hub.models.evals_metric import EvalTemplate
from model_hub.utils.scoring import normalize_score, validate_choice_scores

EXPECTED_TONE_CHOICE_SCORES = {
    "neutral": 1.0,
    "joy": 0.75,
    "love": 0.5,
    "surprise": 0.5,
    "sadness": 0.5,
    "confusion": 0.5,
    "fear": 0.25,
    "annoyance": 0.0,
    "anger": 0.0,
}


def test_tone_system_eval_yaml_defines_valid_choice_scores():
    eval_defs = load_yaml_evals()
    tone = next(item for item in eval_defs if item["name"] == "tone")

    assert tone["multi_choice"] is True
    assert tone["output_type_normalized"] == "deterministic"
    assert tone["choice_scores"] == EXPECTED_TONE_CHOICE_SCORES
    assert set(tone["choice_scores"]) == set(tone["choices"])
    assert validate_choice_scores(tone["choice_scores"], tone["choices"]) == []


@pytest.mark.django_db
def test_seeded_tone_system_eval_persists_choice_scores_and_scores_outputs():
    seed_evals()
    template = EvalTemplate.no_workspace_objects.get(
        name="tone", owner="system", deleted=False
    )

    assert template.choice_scores == EXPECTED_TONE_CHOICE_SCORES
    assert normalize_score("neutral", "deterministic", template.choice_scores) == 1.0
    assert normalize_score("joy", "deterministic", template.choice_scores) == 0.75
    assert normalize_score("fear", "deterministic", template.choice_scores) == 0.25
    assert normalize_score("anger", "deterministic", template.choice_scores) == 0.0
    assert normalize_score(
        ["joy", "fear"], "deterministic", template.choice_scores
    ) == pytest.approx(0.5)
    assert normalize_score(
        ["annoyance", "anger"], "deterministic", template.choice_scores
    ) == pytest.approx(0.0)
