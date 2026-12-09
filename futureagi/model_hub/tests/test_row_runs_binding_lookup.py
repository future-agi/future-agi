"""The row Runs read looks up the runs' native bindings once, not per run."""

from django.db import connection

from model_hub.tests.test_dataset_row_runs import (
    dataset_with_rows,
    metric,
    read,
    result,
    run_of,
    tried,
    version_of,
)


def test_native_bindings_are_looked_up_once_for_all_runs(
    auth_client, organization, workspace, user
):
    dataset, rows = dataset_with_rows(organization, workspace, user, 1)
    version, items = version_of(dataset, rows)
    binding = metric(dataset, user)
    for _ in range(10):
        tried(run_of(version, items, user, binding), items[rows[0].id], binding, 1)
    lookups = []

    def watch(execute, sql, params, many, context):
        if 'FROM "model_hub_nativerunbinding"' in sql and "LIMIT 1" in sql:
            lookups.append(sql)
        return execute(sql, params, many, context)

    with connection.execute_wrapper(watch):
        assert result(read(auth_client, dataset, rows[0]))["summary"]["runs"] == 10
    assert len(lookups) <= 1


def test_one_binding_read_answers_every_run(db, django_assert_num_queries):
    import uuid
    from types import SimpleNamespace

    from model_hub.services.eval_version_actions import BoundRuns, version_action

    runs = [
        SimpleNamespace(
            id=uuid.uuid4(), experiment_id=None, status="completed", task_kind="x"
        )
        for _ in range(3)
    ]
    live = SimpleNamespace(deleted=False)
    metric_row = SimpleNamespace(deleted=False, template=live)
    pin = {"metric_id": str(uuid.uuid4())}
    bound = BoundRuns(runs)
    with django_assert_num_queries(1):
        actions = [
            version_action(run, pin, metric_row, object(), bound=bound) for run in runs
        ]
    # None of these runs is bound: each falls through to its task kind.
    assert {a["reason"] for a in actions} == {
        "This run has no stored-output execution binding."
    }
    bound_run = runs[0]
    action = version_action(bound_run, pin, metric_row, object(), bound={bound_run.id})
    assert action["kind"] == "experiment"
