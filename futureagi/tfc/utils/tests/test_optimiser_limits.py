"""Limits on the numeric settings of a prompt optimiser run."""

import pytest

from tfc.utils.optimiser_limits import (
    MAX_SETTINGS,
    MAX_TOTAL_TRIALS,
    OptimiserSettingsError,
    count_optimiser_trials,
)

HUGE = 10**15

# What the two optimiser forms fill in, and the trials each one adds up to.
FORM_DEFAULTS = [
    ("random_search", {"num_variations": 3}, 3),
    (
        "protegi",
        {
            "beam_size": 4,
            "num_gradients": 4,
            "errors_per_gradient": 4,
            "prompts_per_gradient": 1,
            "num_rounds": 3,
        },
        45,
    ),
    ("bayesian", {"min_examples": 2, "max_examples": 4, "n_trials": 5}, 5),
    ("metaprompt", {"task_description": "", "num_rounds": 4}, 4),
    (
        "promptwizard",
        {"mutate_rounds": 3, "refine_iterations": 2, "beam_size": 2},
        20,
    ),
    ("gepa", {"max_metric_calls": 40}, 40),
]


@pytest.mark.unit
@pytest.mark.parametrize(("optimiser_type", "config", "expected"), FORM_DEFAULTS)
def test_form_defaults_are_accepted(optimiser_type, config, expected):
    assert count_optimiser_trials(optimiser_type, config) == expected


@pytest.mark.unit
@pytest.mark.parametrize(
    ("optimiser_type", "expected"),
    [
        ("random_search", 3),
        ("metaprompt", 5),
        ("bayesian", 10),
        ("protegi", 35),
        ("promptwizard", 18),
        ("gepa", 150),
        ("unknown", 0),
    ],
)
def test_missing_settings_use_the_optimiser_default(optimiser_type, expected):
    assert count_optimiser_trials(optimiser_type, {}) == expected


@pytest.mark.unit
@pytest.mark.parametrize("key", sorted(MAX_SETTINGS))
def test_each_setting_accepts_its_whole_range(key):
    for value in (1, MAX_SETTINGS[key]):
        assert count_optimiser_trials("random_search", {key: value}) >= 1


@pytest.mark.unit
@pytest.mark.parametrize("key", sorted(MAX_SETTINGS))
@pytest.mark.parametrize("value", [HUGE, 0, -1, -HUGE, "3", "", True, 2.5, 3.0, None])
def test_each_setting_refuses_other_values(key, value):
    message = f"{key} must be a whole number from 1 to {MAX_SETTINGS[key]}."
    with pytest.raises(OptimiserSettingsError) as caught:
        count_optimiser_trials("random_search", {key: value})
    assert str(caught.value) == message


@pytest.mark.unit
@pytest.mark.parametrize("key", sorted(MAX_SETTINGS))
def test_each_setting_refuses_one_above_its_maximum(key):
    with pytest.raises(OptimiserSettingsError, match=key):
        count_optimiser_trials("random_search", {key: MAX_SETTINGS[key] + 1})


@pytest.mark.unit
def test_long_protegi_run_with_form_defaults_fits_in_the_total():
    config = {"beam_size": 4, "num_gradients": 4, "num_rounds": 100}
    # The first round scores 5 candidates and each of the other 99 scores 20.
    assert count_optimiser_trials("protegi", config) == 1985


@pytest.mark.unit
@pytest.mark.parametrize(
    ("mutate_rounds", "refine_iterations", "beam_size", "expected"),
    [
        (3, 1, 1, 6),  # 1 * ((1 + 3 * 1) + (1 + 1))
        (3, 2, 2, 20),  # 2 * ((1 + 3 * 2) + (1 + 2))
        (3, 5, 2, 95),  # 5 * ((1 + 3 * 5) + (1 + 2))
        (4, 8, 3, 296),  # 8 * ((1 + 4 * 8) + (1 + 3))
    ],
)
def test_promptwizard_mutates_once_per_refine_iteration_in_each_round(
    mutate_rounds, refine_iterations, beam_size, expected
):
    config = {
        "mutate_rounds": mutate_rounds,
        "refine_iterations": refine_iterations,
        "beam_size": beam_size,
    }
    assert count_optimiser_trials("promptwizard", config) == expected


@pytest.mark.unit
def test_promptwizard_total_grows_with_the_styles_of_each_round():
    config = {"mutate_rounds": 50, "refine_iterations": 6, "beam_size": 1}
    # Each of the 6 iterations scores 1 + 50 * 6 mutations and 1 + 1 refinements.
    assert count_optimiser_trials("promptwizard", config) == 1818

    # Two variations per round would add up to only 721 here.
    config["refine_iterations"] = 7
    with pytest.raises(OptimiserSettingsError, match="add up to 2471 prompt"):
        count_optimiser_trials("promptwizard", config)


@pytest.mark.unit
@pytest.mark.parametrize("optimiser_type", ["protegi", "promptwizard"])
def test_settings_in_range_can_still_add_up_to_too_much(optimiser_type):
    with pytest.raises(OptimiserSettingsError, match=str(MAX_TOTAL_TRIALS)):
        count_optimiser_trials(optimiser_type, dict(MAX_SETTINGS))


@pytest.mark.unit
def test_other_configuration_keys_are_left_alone():
    config = {
        "num_variations": 2,
        "model_name": "gpt-4o-mini",
        "task_description": "Shorter answers",
        "use_temporal_evaluation": False,
    }
    assert count_optimiser_trials("random_search", config) == 2


@pytest.mark.unit
@pytest.mark.parametrize("config", [["num_rounds"], "num_rounds", 3])
def test_configuration_must_be_an_object(config):
    with pytest.raises(OptimiserSettingsError, match="JSON object"):
        count_optimiser_trials("metaprompt", config)
