"""Allowed ranges for the numeric settings of a prompt optimiser run.

The create and update endpoints and the Temporal activities share these limits, so
a stored run follows the same rules as a new request.
"""

from collections.abc import Mapping
from typing import Any

MIN_SETTING = 1

# Highest accepted value of each numeric setting.
MAX_SETTINGS: dict[str, int] = {
    "num_variations": 100,
    "num_rounds": 100,
    "n_trials": 200,
    "min_examples": 100,
    "max_examples": 100,
    "beam_size": 20,
    "num_gradients": 20,
    "errors_per_gradient": 100,
    "prompts_per_gradient": 20,
    "mutate_rounds": 50,
    "refine_iterations": 50,
    # GEPA's budget of scored rows, which grows with the size of the dataset.
    "max_metric_calls": 10_000,
}

# Most prompt candidates one run may score. ProTeGi and PromptWizard multiply their
# settings, so each one can be in range while the total is not. GEPA counts scored
# rows, not candidates, and has only its own limit.
MAX_TOTAL_TRIALS = 2_000


class OptimiserSettingsError(ValueError):
    """An optimiser setting, or the run it adds up to, is outside the limits."""


def _check_settings(config: Any) -> None:
    if not isinstance(config, Mapping):
        raise OptimiserSettingsError("Optimizer settings must be a JSON object.")
    for key, maximum in MAX_SETTINGS.items():
        if key not in config:
            continue
        value = config[key]
        # bool is a subclass of int, so it is refused by name.
        if (
            isinstance(value, bool)
            or not isinstance(value, int)
            or not MIN_SETTING <= value <= maximum
        ):
            raise OptimiserSettingsError(
                f"{key} must be a whole number from {MIN_SETTING} to {maximum}."
            )


def _setting(config: Mapping[str, Any], key: str, default: int) -> int:
    value: int = config.get(key, default)
    return value


def _protegi_trials(config: Mapping[str, Any]) -> int:
    """Each round scores the beam and the prompts expanded from it."""
    beam_size = _setting(config, "beam_size", 3)
    prompts_per_gradient = _setting(config, "prompts_per_gradient", 1)
    expansion = _setting(config, "num_gradients", 4) * prompts_per_gradient

    total = 0
    current_beam = 1  # The first round starts from the initial prompt.
    for _ in range(_setting(config, "num_rounds", 3)):
        candidate_pool = current_beam + current_beam * expansion
        total += candidate_pool
        current_beam = min(beam_size, candidate_pool)
    return total


def _promptwizard_trials(config: Mapping[str, Any]) -> int:
    """Each iteration scores the current prompt with its mutations, then the best
    prompt with its refinements."""
    iterations = _setting(config, "refine_iterations", 2)
    # A mutation round asks for one variation per thinking style, and PromptWizard
    # samples ``refine_iterations`` styles for each round.
    mutated = _setting(config, "mutate_rounds", 3) * iterations
    refined = _setting(config, "beam_size", 1)
    return iterations * ((1 + mutated) + (1 + refined))


def count_optimiser_trials(optimiser_type: str, config: Any) -> int:
    """Return how many trials a run needs; 0 for an unknown optimiser type.

    Settings left out of ``config`` use the optimiser's default. Every setting is
    checked before anything is counted.

    Raises:
        OptimiserSettingsError: a setting or the total is outside the limits.
    """
    _check_settings(config)
    optimiser_type = optimiser_type.lower()

    if optimiser_type == "gepa":
        return _setting(config, "max_metric_calls", 150)

    if optimiser_type == "random_search":
        total = _setting(config, "num_variations", 3)
    elif optimiser_type == "metaprompt":
        total = _setting(config, "num_rounds", 5)
    elif optimiser_type == "bayesian":
        total = _setting(config, "n_trials", 10)
    elif optimiser_type == "protegi":
        total = _protegi_trials(config)
    elif optimiser_type == "promptwizard":
        total = _promptwizard_trials(config)
    else:
        total = 0

    if total > MAX_TOTAL_TRIALS:
        raise OptimiserSettingsError(
            f"These settings add up to {total} prompt candidates; a run can score "
            f"at most {MAX_TOTAL_TRIALS}. Lower one or more of them."
        )
    return total
