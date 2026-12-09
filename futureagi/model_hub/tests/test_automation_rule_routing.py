"""Durable per-rule queue routing, using the repository's tenant fixtures."""

from unittest.mock import patch

import pytest

from model_hub.models.annotation_queues import (
    AnnotationQueue,
    AutomationRule,
    AutomationRuleReceipt,
    QueueItem,
)
from model_hub.models.develop_dataset import Dataset, Row
from model_hub.utils import annotation_queue_helpers as helpers

pytestmark = pytest.mark.django_db


@pytest.fixture
def routing(organization, workspace, user):
    dataset = Dataset.no_workspace_objects.create(
        name="Automation receipt source", organization=organization, workspace=workspace
    )
    queue = AnnotationQueue.no_workspace_objects.create(
        name="Automation receipt destination",
        organization=organization,
        workspace=workspace,
        created_by=user,
        dataset=dataset,
        auto_assign=False,
    )
    rows = [Row.no_workspace_objects.create(dataset=dataset, order=i) for i in range(2)]
    rule = AutomationRule.no_workspace_objects.create(
        name="Durable routing",
        queue=queue,
        organization=organization,
        created_by=user,
        source_type="dataset_row",
        conditions={"filter": [], "scope": {"dataset_id": str(dataset.pk)}},
    )
    # No Temporal/network calls; entitlement is independent of routing correctness.
    with patch.object(helpers, "automation_rule_entitlement_check", return_value=None):
        yield rule, rows, user


@pytest.mark.parametrize("legacy", [False, True])
def test_receipt_survives_queue_item_deletion_and_counts_items_not_runs(
    routing, legacy
):
    rule, rows, user = routing
    if legacy:
        rule.conditions = {"rules": []}
        rule.save(update_fields=["conditions"])
    first = helpers.evaluate_rule(rule, user=user)
    assert first["added"] == 2
    rule.refresh_from_db()
    assert rule.routed_count == 2
    assert rule.trigger_count == 1  # retain the existing execution counter
    QueueItem.no_workspace_objects.filter(queue=rule.queue).delete()
    second = helpers.evaluate_rule(rule, user=user)
    assert second["added"] == 0
    assert (
        QueueItem.no_workspace_objects.filter(queue=rule.queue, deleted=False).count()
        == 0
    )
    rule.refresh_from_db()
    assert rule.routed_count == 2
    assert rule.trigger_count == 2


def test_new_items_route_after_previous_items_are_deleted(routing):
    rule, rows, user = routing
    assert helpers.evaluate_rule(rule, user=user)["added"] == 2
    QueueItem.no_workspace_objects.filter(queue=rule.queue).delete()
    new_row = Row.no_workspace_objects.create(dataset=rows[0].dataset, order=3)
    assert helpers.evaluate_rule(rule, user=user)["added"] == 1
    assert list(
        QueueItem.no_workspace_objects.filter(
            queue=rule.queue, deleted=False
        ).values_list("dataset_row_id", flat=True)
    ) == [new_row.pk]
    rule.refresh_from_db()
    assert rule.routed_count == 3


def test_failed_finalization_rolls_back_items_receipts_and_count(routing):
    rule, _, user = routing
    with patch.object(
        helpers, "_finalize_automation_items", side_effect=RuntimeError("rollback")
    ):
        with pytest.raises(RuntimeError, match="rollback"):
            helpers.evaluate_rule(rule, user=user)
    assert not QueueItem.no_workspace_objects.filter(queue=rule.queue).exists()
    rule.refresh_from_db()
    assert rule.routed_count == 0
    assert rule.trigger_count == 0
    assert helpers.evaluate_rule(rule, user=user)["added"] == 2
    rule.refresh_from_db()
    assert rule.routed_count == 2


def test_preview_creates_no_receipts_or_counts(routing):
    rule, _, user = routing
    assert helpers.evaluate_rule(rule, user=user, dry_run=True)["matched"] == 2
    rule.refresh_from_db()
    assert rule.routed_count == 0
    assert rule.trigger_count == 0
    assert helpers.evaluate_rule(rule, user=user)["added"] == 2


def test_preexisting_queue_item_is_not_counted_as_new_routing(routing):
    rule, rows, user = routing
    QueueItem.no_workspace_objects.create(
        queue=rule.queue,
        source_type="dataset_row",
        dataset_row=rows[0],
        organization=rule.organization,
        workspace=rule.queue.workspace,
        order=1,
    )
    assert helpers.evaluate_rule(rule, user=user)["added"] == 1
    rule.refresh_from_db()
    assert rule.routed_count == 1


def test_receipts_are_per_rule_not_global(routing):
    rule, rows, user = routing
    assert helpers.evaluate_rule(rule, user=user)["added"] == 2
    other_queue = AnnotationQueue.no_workspace_objects.create(
        name="Another destination",
        organization=rule.organization,
        workspace=rule.queue.workspace,
        created_by=user,
        dataset=rows[0].dataset,
        auto_assign=False,
    )
    other = AutomationRule.no_workspace_objects.create(
        name="Independent rule",
        queue=other_queue,
        organization=rule.organization,
        created_by=user,
        source_type=rule.source_type,
        conditions=rule.conditions,
    )
    assert helpers.evaluate_rule(other, user=user)["added"] == 2
    other.refresh_from_db()
    assert other.routed_count == 2


def test_disabled_rule_never_routes_on_direct_run(routing):
    rule, _, user = routing
    AutomationRule.no_workspace_objects.filter(pk=rule.pk).update(enabled=False)
    # The stale in-memory object still says enabled=True; the gate must read
    # the reloaded, locked row.
    result = helpers.evaluate_rule(rule, user=user)
    assert result["added"] == 0
    assert result["error"] == helpers.AUTOMATION_RULE_DISABLED_ERROR
    assert not QueueItem.no_workspace_objects.filter(queue=rule.queue).exists()
    assert not AutomationRuleReceipt.objects.filter(rule=rule).exists()
    rule.refresh_from_db()
    assert rule.routed_count == 0
    assert rule.trigger_count == 0
    assert rule.last_triggered_at is None
    # A preview of a disabled rule is still allowed and writes nothing.
    assert helpers.evaluate_rule(rule, user=user, dry_run=True)["matched"] == 2
    assert not QueueItem.no_workspace_objects.filter(queue=rule.queue).exists()
