"""A worker that lost its claim raises _Wait / _Stop after another attempt re-claimed the
trial and opened its own session. Neither usage nor the new attempt's session may be touched
by the stale worker."""

from datetime import timedelta
from typing import Any

import pytest
from django.utils import timezone

from simulate.models import RlEvaluationTrial, RlSession
from simulate.services import rl_sessions, rl_test_trials
from simulate.tests.test_rl_evaluation_policy_only import (  # noqa: F401
    _claim,
    _evaluation,
    _start,
    checkpoint,
    evaluations_on,
    kicked,
    no_sleep,
    openai_tools,
    provider,
)

pytestmark = pytest.mark.django_db(transaction=False)


def _replacement_session(lock, evaluation, task):
    session = RlSession.no_workspace_objects.create(
        organization=lock.environment.organization,
        workspace=lock.environment.workspace,
        locked_version=lock,
        sandbox_token="t2",
        last_seen_at=timezone.now(),
        expires_at=timezone.now() + timedelta(minutes=10),
        task=task,
        test_evaluation=evaluation,
    )
    rl_sessions.mark_customer_turn(session)
    session.refresh_from_db()
    return session


@pytest.mark.parametrize(
    "raised",
    [
        lambda: rl_test_trials._Wait(timedelta(0), busy=True),
        # Not in CANCEL_REASONS, so _begin_stop leaves live sessions to finish on their own.
        lambda: rl_test_trials._Stop("out_of_credits"),
    ],
    ids=["wait", "stop"],
)
@pytest.mark.usefixtures("provider", "checkpoint", "kicked")
def test_stale_worker_leaves_the_replacement_attempt_alone(
    raised,
    trainer,
    lock,
    monkeypatch,
    django_capture_on_commit_callbacks,
):
    emitted: list[Any] = []
    monkeypatch.setattr(rl_sessions, "is_oss", lambda: False, raising=False)
    monkeypatch.setattr("tfc.ee_gating.is_oss", lambda: False)
    monkeypatch.setattr("ee.usage.services.emitter.emit", emitted.append)

    evaluation = _evaluation(_start(trainer))
    trial = _claim(evaluation)[0]
    reclaimed = timezone.now() + timedelta(seconds=5)
    holder: dict[str, RlSession] = {}

    def outlived(trial_row, evaluation_row, last_start):
        # While this worker played, its claim was lost; a new attempt claimed the trial and opened S2.
        s2 = _replacement_session(lock, evaluation, trial_row.task)
        holder["s2"] = s2
        RlEvaluationTrial.no_workspace_objects.filter(id=trial_row.id).update(
            claimed_at=reclaimed, attempts=1, session=s2
        )
        raise raised()

    monkeypatch.setattr(rl_test_trials, "_play", outlived)

    with django_capture_on_commit_callbacks(execute=True):
        rl_test_trials.play_trial(str(trial.id), trial.claimed_at)

    s2 = holder["s2"]
    s2.refresh_from_db()
    trial.refresh_from_db()
    assert emitted == []
    assert (trial.state, trial.claimed_at, trial.session_id) == (
        "running",
        reclaimed,
        s2.id,
    )
    assert s2.state != RlSession.State.CLOSED, (
        "stale worker closed the replacement attempt's session"
    )
