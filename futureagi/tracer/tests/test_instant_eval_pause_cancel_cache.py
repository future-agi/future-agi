"""Cache freshness tests for paused/cancelled Instant eval Users runs."""

import uuid
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest
from django.core.cache import cache
from django.utils import timezone

from tracer.models.eval_task import EvalTaskStatus
from tracer.services import instant_eval_run as run_service
from tracer.services import instant_eval_summary as summary_service


class _FakeEvalManager:
    def all(self):
        return []


def _fake_task(status):
    return SimpleNamespace(
        id=uuid.uuid4(),
        project_id=uuid.uuid4(),
        status=status,
        row_type="sessions",
        filters={},
        evals=_FakeEvalManager(),
    )


def _fake_run(*, cancelled=False):
    return SimpleNamespace(
        unit="users",
        date_from=None,
        date_to=None,
        cancelled_at=timezone.now() if cancelled else None,
        rows_requested=50,
        answers_version=3,
        created_at=timezone.now(),
    )


@pytest.mark.parametrize(
    ("status", "cancelled"),
    [
        (EvalTaskStatus.PAUSED, False),
        (EvalTaskStatus.RUNNING, True),
    ],
)
def test_view_stays_live_while_paused_or_cancelled_run_has_in_flight_answers(
    monkeypatch, status, cancelled
):
    task = _fake_task(status)
    run = _fake_run(cancelled=cancelled)

    monkeypatch.setattr(run_service, "_has_in_flight", lambda _task: True)
    view_in_flight, _ = run_service._view(task, run, {})
    assert view_in_flight.live is True

    monkeypatch.setattr(run_service, "_has_in_flight", lambda _task: False)
    view_settled, _ = run_service._view(task, run, {})
    assert view_settled.live is False


def test_user_page_keys_uses_short_ttl_while_live_and_refreshes_when_settled(
    monkeypatch,
):
    cache.clear()
    task_id = str(uuid.uuid4())
    cfg_id = str(uuid.uuid4())
    u1 = str(uuid.uuid4())
    u2 = str(uuid.uuid4())
    live_keys = [(0, 1, u1)]
    settled_keys = [(0, 1, u1), (0, 2, u2)]
    current = {"keys": live_keys}
    recorded_ttls = []

    orig_set = cache.set

    def spy_set(key, value, timeout=None, *args, **kwargs):
        if key.startswith("ie-user-keys:v1:"):
            recorded_ttls.append(timeout)
        return orig_set(key, value, timeout, *args, **kwargs)

    monkeypatch.setattr(cache, "set", spy_set)
    monkeypatch.setattr(
        summary_service, "_rows", lambda _sql, _params: list(current["keys"])
    )

    live_view = summary_service.RunView(
        task_id=task_id,
        row_type="sessions",
        unit="users",
        config_ids=[cfg_id],
        tz=ZoneInfo("UTC"),
        rows_version=3,
        live=True,
    )
    keys_before, total_before = summary_service._user_page_keys(
        live_view, "true", {"task": task_id}, "time", {}, 10
    )
    assert total_before == 1
    assert keys_before == live_keys
    assert recorded_ttls[-1] == 30

    # Once in-flight answers land and live flips to False, the selector cache
    # immediately misses the live=True entry and returns the updated total.
    current["keys"] = settled_keys
    settled_view = summary_service.RunView(
        task_id=task_id,
        row_type="sessions",
        unit="users",
        config_ids=[cfg_id],
        tz=ZoneInfo("UTC"),
        rows_version=3,
        live=False,
    )
    keys_after, total_after = summary_service._user_page_keys(
        settled_view, "true", {"task": task_id}, "time", {}, 10
    )
    assert total_after == 2
    assert keys_after == settled_keys
    assert recorded_ttls[-1] == summary_service._USER_KEY_TTL


def test_kept_users_by_answer_separates_live_and_settled_cache_keys(monkeypatch):
    cache.clear()
    task_id = str(uuid.uuid4())
    cfg_id = str(uuid.uuid4())
    responses = iter(
        [
            {cfg_id: {"Yes": [{"key": "u1"}]}},
            {cfg_id: {"Yes": [{"key": "u1"}, {"key": "u2"}]}},
        ]
    )
    monkeypatch.setattr(
        summary_service, "users_by_answer", lambda _view: next(responses)
    )

    live_view = summary_service.RunView(
        task_id=task_id,
        row_type="sessions",
        unit="users",
        config_ids=[cfg_id],
        tz=ZoneInfo("UTC"),
        rows_version=3,
        live=True,
    )
    settled_view = summary_service.RunView(
        task_id=task_id,
        row_type="sessions",
        unit="users",
        config_ids=[cfg_id],
        tz=ZoneInfo("UTC"),
        rows_version=3,
        live=False,
    )

    first = summary_service.kept_users_by_answer(live_view)
    second = summary_service.kept_users_by_answer(settled_view)
    assert len(first[cfg_id]["Yes"]) == 1
    assert len(second[cfg_id]["Yes"]) == 2
