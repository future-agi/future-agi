"""Project automation sampling and atomic dataset routing, with real tenant fixtures."""

from types import SimpleNamespace
from unittest.mock import MagicMock, patch
import uuid

import pytest
from rest_framework.test import APIRequestFactory, force_authenticate

from model_hub.models.annotation_queues import AnnotationQueue, AutomationRule, AutomationRuleReceipt
from model_hub.models.develop_dataset import Dataset, Column, Row, Cell
from model_hub.utils.annotation_queue_helpers import evaluate_rule
from tracer.models.project import Project

pytestmark = pytest.mark.django_db


@pytest.fixture
def world(organization, workspace, user):
    project = Project.no_workspace_objects.create(
        name="Automation source",
        organization=organization,
        workspace=workspace,
        model_type="GenerativeLLM",
        trace_type="observe",
        user=user,
    )
    dataset = Dataset.no_workspace_objects.create(
        name="Destination",
        organization=organization,
        workspace=workspace,
    )
    column = Column.no_workspace_objects.create(
        name="input",
        dataset=dataset,
        data_type="text",
        source="OTHERS",
    )
    payload = dict(
        name="Sampled dataset rule",
        destination="dataset",
        dataset=str(dataset.pk),
        sampling_rate=100,
        source_type="observation_span",
        column_span_mapping=[{"column_id": str(column.pk), "span_field": "input"}],
        conditions={"filter": [], "scope": {"project_id": str(project.pk)}},
    )
    queue = AnnotationQueue.no_workspace_objects.create(
        name="Project queue destination",
        project=project,
        organization=organization,
        workspace=workspace,
        created_by=user,
        auto_assign=False,
    )
    return SimpleNamespace(
        queue=queue,
        project=project,
        dataset=dataset,
        column=column,
        user=user,
        workspace=workspace,
        organization=organization,
        payload=payload,
    )


def request(world, method, data=None, pk=None):
    from model_hub.views.project_automation import ProjectAutomationRuleViewSet

    action = {"post": "create", "get": "list", "patch": "partial_update"}[method]
    req = getattr(APIRequestFactory(), method)("/", data or {}, format="json")
    force_authenticate(req, user=world.user)
    req.organization = world.organization
    req.workspace = world.workspace
    kwargs = {"project_id": str(world.project.pk)}
    if pk:
        kwargs["pk"] = str(pk)
    with patch(
        "model_hub.views.project_automation.automation_rule_entitlement_check",
        return_value=None,
    ):
        return ProjectAutomationRuleViewSet.as_view({method: action})(req, **kwargs)


def source_reader():
    reader = MagicMock()
    reader.__enter__.return_value = reader
    reader.list_by_ids.side_effect = lambda ids, **kwargs: [
        {"id": sid, "trace_id": "trace"} for sid in ids
    ]
    return reader


def make_rule(world, **overrides):
    values = {
        **world.payload,
        "dataset": world.dataset,
        "project": world.project,
        "organization": world.organization,
        "created_by": world.user,
        **overrides,
    }
    return AutomationRule.no_workspace_objects.create(**values)


def test_project_create_without_queue_defaults_to_scheduled(world):
    response = request(world, "post", world.payload)
    assert response.status_code == 201, response.data
    rule = AutomationRule.no_workspace_objects.get(name=world.payload["name"])
    assert rule.queue_id is None
    assert rule.project_id == world.project.pk
    assert rule.trigger_frequency == "hourly"
    assert rule.sampling_rate == 100
    assert AutomationRule._meta.get_field("trigger_frequency").default == "manual"


@pytest.mark.parametrize("rate", [-1, 101, "nan"])
def test_sampling_bounds(world, rate):
    response = request(world, "post", {**world.payload, "sampling_rate": rate})
    assert response.status_code == 400
    assert not AutomationRule.no_workspace_objects.exists()


def test_mapping_must_belong_to_destination(world):
    other = Dataset.no_workspace_objects.create(
        name="Other", organization=world.organization, workspace=world.workspace
    )
    response = request(world, "post", {**world.payload, "dataset": str(other.pk)})
    assert response.status_code == 400


def test_foreign_workspace_destination_is_rejected(world):
    from accounts.models.workspace import Workspace

    other = Workspace.no_workspace_objects.create(
        name="Other", organization=world.organization, created_by=world.user
    )
    world.dataset.workspace = other
    world.dataset.save(update_fields=["workspace"])
    assert request(world, "post", world.payload).status_code == 400


def test_project_path_cannot_be_overridden(world):
    payload = {
        **world.payload,
        "conditions": {"filter": [], "scope": {"project_id": str(uuid.uuid4())}},
    }
    assert request(world, "post", payload).status_code == 400


@pytest.mark.parametrize("destination", ["queue", "dataset"])
def test_queue_endpoint_cannot_rebind_project_rule(world, destination):
    from model_hub.serializers.annotation_queues import AutomationRuleSerializer

    rule = make_rule(
        world, destination=destination,
        queue=world.queue if destination == "queue" else None,
    )
    serializer = AutomationRuleSerializer(
        rule,
        data={
            "conditions": {
                "filter": [],
                "scope": {"project_id": str(uuid.uuid4())},
            },
        },
        partial=True,
        # Nested queue endpoints do not supply a project in serializer context.
        context={"request": SimpleNamespace(
            user=world.user,
            organization=world.organization,
            workspace=world.workspace,
        )},
    )
    assert not serializer.is_valid()
    assert "conditions" in serializer.errors
    rule.refresh_from_db()
    assert rule.conditions["scope"]["project_id"] == str(world.project.pk)


def test_project_rules_listed_in_same_workspace(world):
    rule = make_rule(world)
    response = request(world, "get")
    assert response.status_code == 200, getattr(response, "data", None)
    data = response.data
    rows = data.get("results", data) if isinstance(data, dict) else data
    if isinstance(rows, dict):
        rows = rows.get("results", rows.get("data", []))
    assert str(rule.pk) in [str(row["id"]) for row in rows]


def test_project_rules_hidden_in_other_workspace(world):
    from accounts.models.workspace import Workspace

    make_rule(world)
    world.workspace = Workspace.no_workspace_objects.create(
        name="Other", organization=world.organization, created_by=world.user
    )
    assert request(world, "get").status_code == 404


@pytest.mark.parametrize("rate,expected", [(0, 0), (100, 2)])
def test_atomic_dataset_write_and_durable_receipt(world, rate, expected):
    rule = make_rule(world, sampling_rate=rate)
    ids = [str(uuid.uuid4()), str(uuid.uuid4())]
    source = {sid: {"id": sid, "input": '{"message":"hello"}'} for sid in ids}
    with (
        patch(
            "model_hub.services.bulk_selection.resolve_filtered_span_ids",
            return_value=SimpleNamespace(ids=ids, total_matching=2),
        ),
        patch("tracer.tasks.dataset._export_span_rows", return_value=source),
        patch("tracer.services.clickhouse.v2.get_reader", return_value=source_reader()),
        patch(
            "model_hub.utils.annotation_queue_helpers.automation_rule_entitlement_check",
            return_value=None,
        ),
    ):
        result = evaluate_rule(rule, user=world.user)
        assert result["added"] == expected, result
        assert (
            Row.no_workspace_objects.filter(dataset=world.dataset).count() == expected
        )
        assert (
            Cell.no_workspace_objects.filter(dataset=world.dataset).count() == expected
        )
        assert AutomationRuleReceipt.objects.filter(rule=rule).count() == expected
        Row.no_workspace_objects.filter(dataset=world.dataset).delete()
        assert evaluate_rule(rule, user=world.user)["added"] == 0
        rule.refresh_from_db()
        assert rule.routed_count == expected


def test_dataset_failure_rolls_back_rows_receipts_stats(world):
    rule = make_rule(world)
    sid = str(uuid.uuid4())
    with (
        patch(
            "model_hub.services.bulk_selection.resolve_filtered_span_ids",
            return_value=SimpleNamespace(ids=[sid], total_matching=1),
        ),
        patch(
            "tracer.tasks.dataset._export_span_rows",
            return_value={sid: {"id": sid, "input": "x"}},
        ),
        patch("tracer.services.clickhouse.v2.get_reader", return_value=source_reader()),
        patch(
            "model_hub.utils.annotation_queue_helpers.automation_rule_entitlement_check",
            return_value=None,
        ),
        patch(
            "model_hub.services.automation_destinations.record_receipts",
            side_effect=RuntimeError("rollback"),
        ),
    ):
        with pytest.raises(RuntimeError, match="rollback"):
            evaluate_rule(rule, user=world.user)
    assert not Row.no_workspace_objects.filter(dataset=world.dataset).exists()
    assert not AutomationRuleReceipt.objects.filter(rule=rule).exists()
    rule.refresh_from_db()
    assert rule.routed_count == rule.trigger_count == 0


def test_revoked_actor_cannot_run_dataset_rule(world):
    rule = make_rule(world)
    world.user.is_active = False
    world.user.save(update_fields=["is_active"])
    with (
        patch(
            "model_hub.services.bulk_selection.resolve_filtered_span_ids"
        ) as selector,
        patch(
            "model_hub.utils.annotation_queue_helpers.automation_rule_entitlement_check",
            return_value=None,
        ),
    ):
        assert evaluate_rule(rule, user=world.user).get("error")
    selector.assert_not_called()


def test_sampling_delegates_to_eval_selector_with_stable_rule_salt(world):
    from model_hub.services.automation_destinations import sample_rule_ids

    rule = make_rule(world, sampling_rate=37.5)
    with patch(
        "tracer.selectors.eval_tasks.continuous_candidates.sample_public_ids",
        return_value=("b",),
    ) as sample:
        assert sample_rule_ids(rule, ["a", "b"]) == ["b"]
        assert sample.call_args.kwargs["salt"] == str(rule.pk)
        assert sample.call_args.kwargs["sampling_rate"] == 37.5


def test_receipts_checked_within_bounded_selection(world):
    rule = make_rule(world)
    sid = str(uuid.uuid4())
    AutomationRuleReceipt.objects.create(
        rule=rule,
        source_type=rule.source_type,
        source_scope=str(world.project.pk),
        source_id=sid,
    )
    with (
        patch(
            "model_hub.services.bulk_selection.resolve_filtered_span_ids",
            return_value=SimpleNamespace(ids=[sid], total_matching=1),
        ) as selector,
        patch(
            "model_hub.utils.annotation_queue_helpers.automation_rule_entitlement_check",
            return_value=None,
        ),
    ):
        assert evaluate_rule(rule, user=world.user)["added"] == 0
    assert selector.call_args.kwargs["exclude_ids"] == set()
    assert selector.call_args.kwargs["resumable"] is True
    assert AutomationRuleReceipt.objects.filter(rule=rule, source_id=sid).count() == 1
    assert not Row.no_workspace_objects.filter(dataset=world.dataset).exists()


def test_over_limit_is_explicit_failure_without_receipts(world):
    from datetime import datetime, timezone
    from model_hub.services.bulk_selection import ResolveResult
    from tracer.services.clickhouse.list_cursor import ListCursor

    rule = make_rule(world)
    ids = [str(uuid.uuid4()) for _ in range(10001)]
    now = datetime.now(timezone.utc)

    def page(**kwargs):
        cursor = kwargs.get("cursor")
        start = cursor.seen_rows if cursor else 0
        end = min(start + kwargs["cap"], len(ids))
        more = end < len(ids)
        return ResolveResult(
            ids=ids[start:end], total_matching=end + int(more), truncated=more,
            continuation=ListCursor(now, now, (now, str(end)), seen_rows=end) if more else None,
        )

    with (
        patch(
            "model_hub.services.bulk_selection.resolve_filtered_span_ids",
            side_effect=page,
        ),
        patch(
            "model_hub.utils.annotation_queue_helpers.automation_rule_entitlement_check",
            return_value=None,
        ),
    ):
        result = evaluate_rule(rule, user=world.user)
    assert result["error"] and result["truncated"]
    assert not AutomationRuleReceipt.objects.filter(rule=rule).exists()


def test_ambiguous_span_identity_never_writes_or_receipts(world):
    rule = make_rule(world)
    sid = str(uuid.uuid4())
    reader = source_reader()
    reader.list_by_ids.side_effect = None
    reader.list_by_ids.return_value = [
        {"id": sid, "trace_id": "first"},
        {"id": sid, "trace_id": "second"},
    ]
    with (
        patch(
            "model_hub.services.bulk_selection.resolve_filtered_span_ids",
            return_value=SimpleNamespace(ids=[sid], total_matching=1),
        ),
        patch("tracer.services.clickhouse.v2.get_reader", return_value=reader),
        patch(
            "model_hub.utils.annotation_queue_helpers.automation_rule_entitlement_check",
            return_value=None,
        ),
    ):
        result = evaluate_rule(rule, user=world.user)
    assert result["error"] == "Selected spans are unavailable or ambiguous in this project."
    assert result["added"] == 0
    assert not Row.no_workspace_objects.filter(dataset=world.dataset).exists()
    assert not AutomationRuleReceipt.objects.filter(rule=rule).exists()


def test_scheduler_includes_queue_independent_rules_and_reauthorizes_creator(world):
    from model_hub.tasks.annotation_automation import run_due_automation_rules

    rule = make_rule(world, trigger_frequency="hourly")
    with (
        patch(
            "model_hub.tasks.annotation_automation.automation_rule_entitlement_check",
            return_value=None,
        ),
        patch(
            "model_hub.tasks.annotation_automation.evaluate_rule",
            return_value={"added": 2},
        ) as evaluate,
    ):
        assert run_due_automation_rules()["added"] == 2
        assert evaluate.call_args.args[0].pk == rule.pk
        assert evaluate.call_args.kwargs["user"].pk == world.user.pk
        evaluate.reset_mock()
        world.user.is_active = False
        world.user.save(update_fields=["is_active"])
        assert run_due_automation_rules()["errors"] == 1
        evaluate.assert_not_called()


def test_project_run_refuses_disabled_queue_rule_without_writes(world):
    from model_hub.models.annotation_queues import QueueItem
    from model_hub.views.project_automation import ProjectAutomationRuleViewSet

    rule = make_rule(
        world,
        name="Disabled project queue rule",
        destination="queue",
        dataset=None,
        queue=world.queue,
        column_span_mapping=[],
        enabled=False,
    )
    req = APIRequestFactory().post("/", {}, format="json")
    force_authenticate(req, user=world.user)
    req.organization = world.organization
    req.workspace = world.workspace
    with patch(
        "model_hub.utils.annotation_queue_helpers.automation_rule_entitlement_check",
        return_value=None,
    ):
        response = ProjectAutomationRuleViewSet.as_view({"post": "evaluate"})(
            req, project_id=str(world.project.pk), pk=str(rule.pk)
        )
    assert response.status_code == 400, response.data
    assert response.data["error"] == "Rule is disabled. Enable it before running."
    assert response.data["added"] == 0
    assert not QueueItem.no_workspace_objects.filter(queue=world.queue).exists()
    assert not AutomationRuleReceipt.objects.filter(rule=rule).exists()
    rule.refresh_from_db()
    assert (rule.trigger_count, rule.routed_count, rule.last_triggered_at) == (0, 0, None)


FILTER_ERROR = (
    "Rule evaluation failed while applying filters. Check the selected fields "
    "and values, then try again."
)
RUN_FAILED_ERROR = "Rule run failed unexpectedly. Please retry; contact support if it persists."


def _read_failures():
    from model_hub.services.bulk_selection import (
        BulkSelectionAmbiguousIdentity,
        BulkSelectionReadIncomplete,
    )
    from tracer.services.clickhouse.read_budget import ReadDeadlineExceeded

    return [
        BulkSelectionReadIncomplete("automation_selection_incomplete XYZ"),
        BulkSelectionAmbiguousIdentity("ambiguous_span_identity XYZ"),
        ReadDeadlineExceeded("read deadline exceeded XYZ"),
    ]


@pytest.mark.parametrize("dry_run", [False, True])
@pytest.mark.parametrize("index", [0, 1, 2])
def test_dataset_rule_read_failures_return_stable_error(world, index, dry_run):
    rule = make_rule(world)
    exc = _read_failures()[index]
    with (
        patch(
            "model_hub.services.bulk_selection.resolve_filtered_span_ids",
            side_effect=exc,
        ),
        patch(
            "model_hub.utils.annotation_queue_helpers.automation_rule_entitlement_check",
            return_value=None,
        ),
    ):
        result = evaluate_rule(rule, user=world.user, dry_run=dry_run)
    assert result["error"] == FILTER_ERROR
    assert "XYZ" not in str(result)
    assert result["added"] == 0
    assert not Row.no_workspace_objects.filter(dataset=world.dataset).exists()
    assert not AutomationRuleReceipt.objects.filter(rule=rule).exists()
    rule.refresh_from_db()
    assert (rule.trigger_count, rule.routed_count) == (0, 0)


def test_project_evaluate_endpoint_returns_sanitized_400_on_read_failure(world):
    from model_hub.services.bulk_selection import BulkSelectionReadIncomplete
    from model_hub.views.project_automation import ProjectAutomationRuleViewSet

    rule = make_rule(world)
    req = APIRequestFactory().post("/", {}, format="json")
    force_authenticate(req, user=world.user)
    req.organization = world.organization
    req.workspace = world.workspace
    with (
        patch(
            "model_hub.services.bulk_selection.resolve_filtered_span_ids",
            side_effect=BulkSelectionReadIncomplete("clickhouse driver detail XYZ"),
        ),
        patch(
            "model_hub.utils.annotation_queue_helpers.automation_rule_entitlement_check",
            return_value=None,
        ),
        patch(
            "model_hub.views.project_automation.automation_rule_entitlement_check",
            return_value=None,
        ),
    ):
        response = ProjectAutomationRuleViewSet.as_view({"post": "evaluate"})(
            req, project_id=str(world.project.pk), pk=str(rule.pk)
        )
    assert response.status_code == 400, response.data
    assert response.data["error"] == FILTER_ERROR
    assert "XYZ" not in str(response.data)


def test_manual_async_failure_sends_stable_error_not_exception_text(world):
    from model_hub.tasks.annotation_automation import evaluate_rule_manual_async

    activity = getattr(evaluate_rule_manual_async, "_original_func", evaluate_rule_manual_async)
    rule = make_rule(world)
    secret = "conn=postgres://u:secret@h driver text"
    with (
        patch("model_hub.tasks.annotation_automation.rule_actor", return_value=world.user),
        patch(
            "model_hub.tasks.annotation_automation.evaluate_rule",
            side_effect=RuntimeError(secret),
        ),
        patch("model_hub.tasks.annotation_automation.logger") as log,
        patch(
            "model_hub.utils.annotation_queue_helpers.send_rule_completion_email"
        ) as send,
    ):
        activity(str(rule.pk), triggered_by_user_id=str(world.user.pk))
    assert send.call_args.kwargs["error_message"] == RUN_FAILED_ERROR
    assert "secret" not in str(log.mock_calls)


def test_scheduler_failure_logs_exception_type_not_text(world):
    from model_hub.tasks.annotation_automation import run_due_automation_rules

    make_rule(world, trigger_frequency="hourly")
    with (
        patch(
            "model_hub.tasks.annotation_automation.automation_rule_entitlement_check",
            return_value=None,
        ),
        patch(
            "model_hub.tasks.annotation_automation.evaluate_rule",
            side_effect=RuntimeError("conn=postgres://u:secret@h driver text"),
        ),
        patch("model_hub.tasks.annotation_automation.logger") as log,
    ):
        assert run_due_automation_rules()["errors"] == 1
    assert "secret" not in str(log.mock_calls)
    assert "RuntimeError" in str(log.exception.call_args)


def _concurrent_run(rule_pk, added):
    from model_hub.utils.annotation_queue_helpers import _update_rule_stats

    def run(_instance):
        # Fires after get_object() loaded the instance and before save():
        # a run commits its counter increments between the PATCH load and save.
        _update_rule_stats(AutomationRule.no_workspace_objects.get(pk=rule_pk), added=added)
        return None

    return run


def test_project_patch_preserves_concurrent_run_counters(world):
    from model_hub.views.project_automation import ProjectAutomationRuleViewSet

    rule = make_rule(
        world, destination="queue", queue=world.queue, dataset=None,
        column_span_mapping=[],
    )
    req = APIRequestFactory().patch("/", {"name": "Renamed"}, format="json")
    force_authenticate(req, user=world.user)
    req.organization = world.organization
    req.workspace = world.workspace
    with patch(
        "model_hub.views.project_automation.automation_rule_entitlement_check",
        side_effect=_concurrent_run(rule.pk, 3),
    ):
        response = ProjectAutomationRuleViewSet.as_view({"patch": "partial_update"})(
            req, project_id=str(world.project.pk), pk=str(rule.pk)
        )
    assert response.status_code == 200, response.data
    rule.refresh_from_db()
    assert rule.name == "Renamed"
    assert (rule.trigger_count, rule.routed_count) == (1, 3)
    assert rule.last_triggered_at is not None


def test_queue_patch_preserves_concurrent_run_counters(world):
    from model_hub.views.annotation_queues import AutomationRuleViewSet

    rule = make_rule(
        world, destination="queue", queue=world.queue, dataset=None,
        column_span_mapping=[],
    )
    req = APIRequestFactory().patch("/", {"name": "Renamed"}, format="json")
    force_authenticate(req, user=world.user)
    req.organization = world.organization
    req.workspace = world.workspace
    with patch(
        "model_hub.views.annotation_queues.automation_rule_entitlement_check",
        side_effect=_concurrent_run(rule.pk, 2),
    ):
        response = AutomationRuleViewSet.as_view({"patch": "partial_update"})(
            req, queue_id=str(world.queue.pk), pk=str(rule.pk)
        )
    assert response.status_code == 200, response.data
    rule.refresh_from_db()
    assert rule.name == "Renamed"
    assert (rule.trigger_count, rule.routed_count) == (1, 2)
    assert rule.last_triggered_at is not None


def test_dataset_rule_serializer_patch_preserves_stale_instance_counters(world):
    from model_hub.serializers.annotation_queues import AutomationRuleSerializer
    from model_hub.utils.annotation_queue_helpers import _update_rule_stats

    stale = make_rule(world)
    _update_rule_stats(AutomationRule.no_workspace_objects.get(pk=stale.pk), added=4)
    serializer = AutomationRuleSerializer(
        stale,
        data={"name": "Renamed"},
        partial=True,
        context={"request": SimpleNamespace(
            user=world.user,
            organization=world.organization,
            workspace=world.workspace,
        )},
    )
    assert serializer.is_valid(), serializer.errors
    serializer.save()
    rule = AutomationRule.no_workspace_objects.get(pk=stale.pk)
    assert rule.name == "Renamed"
    assert (rule.trigger_count, rule.routed_count) == (1, 4)
    assert rule.last_triggered_at is not None


@pytest.mark.parametrize("attached", [False, True])
def test_rule_run_locks_only_the_rule_row(world, attached):
    """The same-rule lock must not also lock the source project or queue row."""
    from django.db import connection
    from django.test.utils import CaptureQueriesContext

    rule = make_rule(
        world,
        sampling_rate=0,
        **({"destination": "queue", "queue": world.queue} if attached else {}),
    )
    with (
        patch(
            "model_hub.utils.annotation_queue_helpers.automation_rule_entitlement_check",
            return_value=None,
        ),
        CaptureQueriesContext(connection) as queries,
    ):
        evaluate_rule(rule, user=world.user)
    locks = [
        q["sql"]
        for q in queries.captured_queries
        if "FOR UPDATE" in q["sql"] and '"model_hub_automationrule"' in q["sql"].split("FOR UPDATE")[0]
        and "FROM \"model_hub_automationrule\"" in q["sql"]
    ]
    assert locks, "the rule run must take the same-rule lock"
    for sql in locks:
        assert sql.rstrip().endswith('FOR UPDATE OF "model_hub_automationrule"'), sql
