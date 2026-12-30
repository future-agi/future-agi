from unittest.mock import patch

import pytest
from django.db.models.query import QuerySet
from temporalio.common import WorkflowIDConflictPolicy
from temporalio.exceptions import WorkflowAlreadyStartedError

from tracer.models.external_eval_config import ExternalEvalConfig, StatusChoices
from tracer.tasks.external_eval import process_external_evals

pytestmark = pytest.mark.django_db


@pytest.fixture
def config_factory(user, workspace, eval_template):
    def create(**overrides):
        values = {
            "organization": user.organization,
            "workspace": workspace,
            "eval_template": eval_template,
            "name": "external-eval",
            "config": {},
            "mapping": {"input": "hello"},
            "model": None,
            "platform": "langfuse",
            "credentials": {
                "langfuse_secret_key": "sk-lf-test",
                "langfuse_public_key": "pk-lf-test",
                "langfuse_host": "http://langfuse.test",
            },
            "status": StatusChoices.PENDING,
        }
        values.update(overrides)
        return ExternalEvalConfig.objects.create(**values)

    return create


def _run_dispatcher():
    return process_external_evals._original_func()


def test_dispatch_failure_isolated_per_config(config_factory):
    configs = [config_factory() for _ in range(3)]
    ordered_ids = list(
        ExternalEvalConfig.objects.filter(status=StatusChoices.PENDING)
        .order_by("id")
        .values_list("id", flat=True)
    )
    failed_id = ordered_ids[1]

    def dispatch(*, args, **options):
        assert options["task_id"] == f"external-eval-{args[0]}"
        assert options["id_conflict_policy"] == WorkflowIDConflictPolicy.FAIL
        if args[0] == failed_id:
            raise RuntimeError("dispatch unavailable")

    with patch(
        "tracer.utils.external_eval.run_external_eval_config.apply_async",
        side_effect=dispatch,
    ) as apply_async:
        _run_dispatcher()

    dispatched_ids = [call.kwargs["args"][0] for call in apply_async.call_args_list]
    assert dispatched_ids == ordered_ids
    statuses = dict(
        ExternalEvalConfig.objects.filter(
            id__in=[config.id for config in configs]
        ).values_list("id", "status")
    )
    assert statuses[ordered_ids[0]] == StatusChoices.PROCESSING
    assert statuses[failed_id] == StatusChoices.PENDING
    assert statuses[ordered_ids[2]] == StatusChoices.PROCESSING


def test_already_started_keeps_processing_and_continues(config_factory):
    configs = [config_factory() for _ in range(2)]

    def dispatch(*, args, **_options):
        if args[0] == configs[0].id:
            raise WorkflowAlreadyStartedError(
                f"task-external-eval-{args[0]}", "TaskRunnerWorkflow"
            )

    with patch(
        "tracer.utils.external_eval.run_external_eval_config.apply_async",
        side_effect=dispatch,
    ) as apply_async:
        _run_dispatcher()

    assert apply_async.call_count == 2
    configs[0].refresh_from_db()
    configs[1].refresh_from_db()
    assert configs[0].status == StatusChoices.PROCESSING
    assert configs[1].status == StatusChoices.PROCESSING


def test_concurrent_claim_is_not_double_dispatched(config_factory):
    config = config_factory()
    pending_ids_fetched = False
    real_values_list = QuerySet.values_list

    def values_list_with_concurrent_claim(queryset, *fields, **kwargs):
        nonlocal pending_ids_fetched
        values = real_values_list(queryset, *fields, **kwargs)
        if (
            not pending_ids_fetched
            and queryset.model is ExternalEvalConfig
            and fields == ("id",)
            and kwargs.get("flat")
        ):
            pending_ids = list(values)
            ExternalEvalConfig.objects.filter(id=config.id).update(
                status=StatusChoices.PROCESSING
            )
            pending_ids_fetched = True
            return pending_ids
        return values

    with (
        patch.object(QuerySet, "values_list", new=values_list_with_concurrent_claim),
        patch(
            "tracer.utils.external_eval.run_external_eval_config.apply_async"
        ) as apply_async,
    ):
        _run_dispatcher()

    assert pending_ids_fetched
    apply_async.assert_not_called()
    config.refresh_from_db()
    assert config.status == StatusChoices.PROCESSING


@pytest.mark.parametrize(
    "terminal_status", [StatusChoices.COMPLETED, StatusChoices.FAILED]
)
def test_dispatch_error_does_not_reset_terminal_status(config_factory, terminal_status):
    config = config_factory()

    def dispatch(*, args, **_options):
        ExternalEvalConfig.objects.filter(id=args[0]).update(status=terminal_status)
        raise RuntimeError("dispatch unavailable")

    with patch(
        "tracer.utils.external_eval.run_external_eval_config.apply_async",
        side_effect=dispatch,
    ):
        _run_dispatcher()

    config.refresh_from_db()
    assert config.status == terminal_status
