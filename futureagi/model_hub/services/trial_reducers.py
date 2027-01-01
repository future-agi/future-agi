"""How the trials of a row become the row's one value in an experiment run.

Chosen when the experiment is created, stored in its run policy and on each of
its runs, and read by the results table and the leaderboard. A run that stores
none reads each row by the mean of its trials.
"""

REDUCER_KINDS = (
    "mean",
    "median",
    "mode",
    "max",
    "pass_at_k",
    "pass_hat_k",
    "at_least",
)
MAX_TRIALS = 10


def stored_reducer(value):
    """``value`` as a run stores it, ``{kind}`` or ``{kind: at_least, n}``; or None."""
    if not isinstance(value, dict) or value.get("kind") not in REDUCER_KINDS:
        return None
    if value["kind"] != "at_least":
        return {"kind": value["kind"]}
    n = value.get("n")
    return {"kind": "at_least", "n": n} if type(n) is int and n > 0 else None


def reducer_refusal(value, trials):
    """Why runs of ``trials`` trials per row can't be read by ``value``, or None."""
    reducer = stored_reducer(value)
    if reducer is None or reducer != value:
        return "Choose how a row is scored from its trials: " + ", ".join(REDUCER_KINDS)
    if trials < 2:
        return "Each row runs once. Set trials to 2 or more to combine them."
    if reducer.get("n", 1) > trials:
        return (
            f"At least {reducer['n']} passing trials can't be asked of a row "
            f"that runs {trials} times."
        )
    return None


def reducer_key(value):
    """The key of a run's per-trial aggregates a reducer reads; None for the mean."""
    reducer = stored_reducer(value)
    if reducer is None or reducer["kind"] == "mean":
        return None
    if reducer["kind"] == "at_least":
        return f"at_least:{reducer['n']}"
    return reducer["kind"]
