"""Scores labelled rows with another judge model."""

from tfc.temporal import temporal_activity


@temporal_activity(time_limit=3600, queue="tasks_l")
def score_judge_rows(metric_id: str, row_ids: list[str], actor_user_id: str) -> str:
    # Imported here: the evaluators import this package.
    from model_hub.services.eval_judge_scoring import run_judge_scoring

    return run_judge_scoring(metric_id, row_ids, actor_user_id)
