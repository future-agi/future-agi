"""Verify Celery autodiscovery registers the monthly scoped-credits refill task."""

import importlib

import pytest

TASK_NAME = "ee.usage.tasks.scoped_credits.refill_monthly_scoped_credits_task"


@pytest.mark.unit
def test_ee_usage_tasks_package_exports_and_registers_scoped_credits_task():
    from tfc.celery import celery_app

    tasks_pkg = importlib.import_module("ee.usage.tasks")

    assert hasattr(tasks_pkg, "refill_monthly_scoped_credits_task")
    assert TASK_NAME in celery_app.tasks


@pytest.mark.unit
def test_beat_schedule_entries_resolve_after_autodiscover():
    from tfc.celery import celery_app

    celery_app.autodiscover_tasks(lambda: ["ee.usage"], force=True)

    beat_entry = celery_app.conf.beat_schedule["refill_monthly_scoped_credits"]
    assert beat_entry["task"] == TASK_NAME
    assert beat_entry["task"] in celery_app.tasks


@pytest.mark.unit
def test_scoped_credits_celery_task_delegates_to_refill_runner(monkeypatch):
    import ee.usage.tasks.scoped_credits as scoped_credits_tasks

    expected = {"checked": 3, "refilled": 2, "skipped": 1, "errors": 0}
    monkeypatch.setattr(
        scoped_credits_tasks, "run_monthly_scoped_credit_refills", lambda: expected
    )

    task = scoped_credits_tasks.refill_monthly_scoped_credits_task
    result = task.run() if hasattr(task, "run") else task()

    assert result == expected
