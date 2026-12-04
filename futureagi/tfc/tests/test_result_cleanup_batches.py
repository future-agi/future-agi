"""The scheduled task preserves completed batches when a worker is interrupted."""

from datetime import timedelta

import pytest
from celery import Celery
from django.db import connection
from django.utils import timezone
from django_celery_results.models import GroupResult, TaskResult

from tfc.settings import settings as base_settings


@pytest.mark.integration
@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize(
    "model,key", [(TaskResult, "task_id"), (GroupResult, "group_id")]
)
def test_cleanup_commits_at_most_one_thousand_rows_at_a_time(model, key):
    app = Celery(set_as_current=False, backend=base_settings.CELERY_RESULT_BACKEND)
    rows = [model(**{key: f"old-{i}"}) for i in range(1001)]
    model.objects.bulk_create(rows)
    model.objects.update(date_done=timezone.now() - timedelta(days=2))
    fresh = model.objects.create(**{key: "fresh"})
    deletes = 0

    def interrupt_second_batch(execute, sql, params, many, context):
        nonlocal deletes
        if sql.startswith(f'DELETE FROM "{model._meta.db_table}"'):
            deletes += 1
            if deletes == 2:
                raise RuntimeError("worker interrupted")
        return execute(sql, params, many, context)

    with (
        connection.execute_wrapper(interrupt_second_batch),
        pytest.raises(RuntimeError, match="worker interrupted"),
    ):
        app.backend.cleanup()
    assert model.objects.count() == 2  # 1 expired + the fresh result
    app.backend.cleanup()
    assert list(model.objects.values_list("pk", flat=True)) == [fresh.pk]


@pytest.mark.unit
def test_cleanup_hard_limit_is_below_redis_visibility_timeout():
    app = Celery(set_as_current=False)
    app.config_from_object(base_settings, namespace="CELERY")
    assert app.tasks["celery.backend_cleanup"].time_limit == 900
