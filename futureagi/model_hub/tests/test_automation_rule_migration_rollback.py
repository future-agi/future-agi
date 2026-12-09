"""Rolling model_hub back past 0169 on real PostgreSQL.

The rollback steps model_hub back to 0168, reads the historical rows, then
returns to the leaf in ``finally`` so the shared test database is left migrated.
"""

import pytest
from django.db import connections
from django.db.migrations.executor import MigrationExecutor

from model_hub.models.annotation_queues import AutomationRuleReceipt
from model_hub.tests.test_automation_rule_destinations import make_rule, world  # noqa: F401
from tfc.middleware.workspace_context import clear_workspace_context

pytestmark = pytest.mark.django_db(transaction=True)

PREVIOUS = ("model_hub", "0168_automation_rule_destinations")


def rollback(check):
    """Migrate model_hub back to 0168, run ``check(apps)``, then return to the leaf."""
    clear_workspace_context()
    connection = connections["default"]
    try:
        executor = MigrationExecutor(connection)
        executor.migrate([PREVIOUS])
        check(MigrationExecutor(connection).loader.project_state(PREVIOUS).apps)
    finally:
        executor = MigrationExecutor(connection)
        executor.migrate(executor.loader.graph.leaf_nodes("model_hub"))
        clear_workspace_context()


def test_rollback_with_queue_less_rule_and_receipt_succeeds_on_postgres(world):
    rule = make_rule(world)
    assert rule.queue_id is None
    AutomationRuleReceipt.objects.create(
        rule=rule, source_type="observation_span", source_id="s1"
    )
    seen = []

    def check(apps):
        Rule = apps.get_model("model_hub", "AutomationRule")
        Receipt = apps.get_model("model_hub", "AutomationRuleReceipt")
        assert not Rule._base_manager.filter(pk=rule.pk).exists()
        assert not Receipt._base_manager.filter(rule_id=rule.pk).exists()
        seen.append(True)

    rollback(check)
    assert seen == [True]


def test_rollback_disables_rules_the_queue_schema_cannot_represent(world):
    attached = make_rule(world, queue=world.queue, enabled=True)
    common = dict(
        destination="queue",
        queue=world.queue,
        dataset=None,
        column_span_mapping=[],
        enabled=True,
    )
    sampled = make_rule(world, name="Sampled queue rule", sampling_rate=50, **common)
    plain = make_rule(world, name="Plain queue rule", sampling_rate=100, **common)
    seen = []

    def check(apps):
        Rule = apps.get_model("model_hub", "AutomationRule")
        enabled = dict(
            Rule._base_manager.filter(
                pk__in=[attached.pk, sampled.pk, plain.pk]
            ).values_list("pk", "enabled")
        )
        assert enabled == {attached.pk: False, sampled.pk: False, plain.pk: True}
        seen.append(True)

    rollback(check)
    assert seen == [True]
