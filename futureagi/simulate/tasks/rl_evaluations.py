"""Background work for blind test evaluations: moving them along, and playing one trial."""

from django.db import close_old_connections

from tfc.temporal.drop_in import temporal_activity

__all__ = [
    "advance_rl_test_evaluation",
    "advance_rl_test_evaluations",
    "play_rl_test_trial",
]


# No retry: the 30-second schedule moves every evaluation along again.
@temporal_activity(time_limit=120, max_retries=0, queue="default")
def advance_rl_test_evaluation(evaluation_id: str) -> None:
    from simulate.services.rl_evaluations import advance_one

    close_old_connections()
    try:
        advance_one(evaluation_id)
    finally:
        close_old_connections()


@temporal_activity(time_limit=120, max_retries=0, queue="default")
def advance_rl_test_evaluations() -> dict[str, int]:
    """Dispatch the next trials of running evaluations and finish those that are done."""
    from simulate.services.rl_evaluations import advance_all

    close_old_connections()
    try:
        return advance_all()
    finally:
        close_old_connections()


# One policy_only trial inside this time_limit (rl_test_trials.TRIAL_SECONDS, which stops new
# checkpoint turns and tool calls early enough; sandbox boot itself has no budget check). No
# retry: a lost trial is found by its claim's age and played again by ``advance``.
@temporal_activity(time_limit=2100, max_retries=0, queue="tasks_l")
def play_rl_test_trial(trial_id: str, claimed_at: str) -> None:
    from datetime import datetime

    from simulate.services.rl_test_trials import play_trial

    close_old_connections()
    try:
        play_trial(trial_id, datetime.fromisoformat(claimed_at))
    finally:
        close_old_connections()
