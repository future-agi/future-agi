"""Duplicate live plan defaults are soft-deleted before usage 0043 runs.

0043 adds the partial unique index ``uq_entitlement_feature_plan_default_null_org``.
A database from an earlier release can hold two live plan defaults for one
``(feature, plan)``; the ``pre_migrate`` receiver keeps the newest and
soft-deletes the rest so the index can be built.
"""

from __future__ import annotations

from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from django.apps import apps
from django.db import IntegrityError, connection, transaction
from django.db.models.signals import pre_migrate
from django.utils import timezone

from accounts.models import Organization
from ee.usage import migration_preconditions as preconditions
from ee.usage.models.usage import PlanEntitlement

INDEX = "uq_entitlement_feature_plan_default_null_org"
FEATURE = "qa_dedupe_probe_limit"
OTHER_FEATURE = "qa_dedupe_probe_flag"
APPLY_0043 = [
    (
        SimpleNamespace(
            app_label="usage", name=preconditions.UNIQUE_DEFAULTS_MIGRATION[1]
        ),
        False,
    )
]


@pytest.fixture
def without_unique_defaults():
    """The schema before 0043: no partial unique on live plan defaults.

    DDL is transactional in PostgreSQL; the test's transaction restores it.
    """
    constraint = next(c for c in PlanEntitlement._meta.constraints if c.name == INDEX)
    with connection.schema_editor() as editor:
        editor.remove_constraint(PlanEntitlement, constraint)
    return constraint


def _entitlement(feature, plan, value, *, age_days, organization=None, deleted=False):
    row = PlanEntitlement._base_manager.create(
        feature=feature,
        plan=plan,
        organization=organization,
        value_int=value,
        deleted=deleted,
    )
    PlanEntitlement._base_manager.filter(pk=row.pk).update(
        created_at=timezone.now() - timedelta(days=age_days)
    )
    return row.pk


def _add_unique_defaults(constraint):
    # Fire the inserts' deferred foreign-key checks first: PostgreSQL refuses
    # building an index on a table with pending trigger events. (A real upgrade
    # runs 0043 in its own transaction, after the dedupe's UPDATE, which
    # queues none.)
    with connection.cursor() as cursor:
        cursor.execute("SET CONSTRAINTS ALL IMMEDIATE")
    with connection.schema_editor() as editor:
        editor.add_constraint(PlanEntitlement, constraint)


def _state(*pks):
    rows = PlanEntitlement._base_manager.filter(pk__in=pks)
    return {row.pk: (row.deleted, row.deleted_at is not None) for row in rows}


@pytest.mark.django_db
def test_keeps_the_newest_live_default_and_soft_deletes_the_rest(
    without_unique_defaults,
):
    org = Organization.objects.create(name="Entitlement Dedupe Org")
    oldest = _entitlement(FEATURE, "free", 10, age_days=30)
    newest = _entitlement(FEATURE, "free", 30, age_days=1)
    middle = _entitlement(FEATURE, "free", 20, age_days=10)
    already_deleted = _entitlement(FEATURE, "free", 40, age_days=0, deleted=True)
    org_override = _entitlement(FEATURE, "free", 50, age_days=0, organization=org)
    other_plan = _entitlement(FEATURE, "payg", 60, age_days=40)
    flag_a = _entitlement(OTHER_FEATURE, "free", None, age_days=5)
    flag_b = _entitlement(
        OTHER_FEATURE, "free", None, age_days=5
    )  # same age: higher id wins

    assert preconditions.dedupe_default_entitlements(connection) == 3

    assert _state(
        oldest,
        newest,
        middle,
        already_deleted,
        org_override,
        other_plan,
        flag_a,
        flag_b,
    ) == {
        oldest: (True, True),
        newest: (False, False),
        middle: (True, True),
        already_deleted: (True, False),
        org_override: (False, False),
        other_plan: (False, False),
        flag_a: (True, True),
        flag_b: (False, False),
    }
    # Idempotent: a rerun finds nothing.
    assert preconditions.dedupe_default_entitlements(connection) == 0
    # And 0043's index can now be built.
    _add_unique_defaults(without_unique_defaults)


@pytest.mark.django_db
def test_without_the_dedupe_the_unique_index_cannot_be_built(without_unique_defaults):
    _entitlement(FEATURE, "free", 10, age_days=2)
    _entitlement(FEATURE, "free", 20, age_days=1)

    with pytest.raises(IntegrityError):
        with transaction.atomic():
            _add_unique_defaults(without_unique_defaults)


@pytest.mark.django_db
@pytest.mark.parametrize(
    "plan",
    [
        [],
        None,
        [
            (
                SimpleNamespace(
                    app_label="usage",
                    name="0042_custom_billing_contract_status_default",
                ),
                False,
            )
        ],
        [(APPLY_0043[0][0], True)],  # unapplying 0043
    ],
)
def test_the_receiver_acts_only_when_0043_is_applied_forwards(
    without_unique_defaults, plan
):
    older = _entitlement(FEATURE, "free", 10, age_days=2)
    newer = _entitlement(FEATURE, "free", 20, age_days=1)

    preconditions.dedupe_before_unique_defaults(sender=None, using="default", plan=plan)

    assert _state(older, newer) == {older: (False, False), newer: (False, False)}


@pytest.mark.django_db
def test_the_receiver_dedupes_before_0043(without_unique_defaults):
    older = _entitlement(FEATURE, "free", 10, age_days=2)
    newer = _entitlement(FEATURE, "free", 20, age_days=1)

    preconditions.dedupe_before_unique_defaults(
        sender=None, using="default", plan=APPLY_0043
    )

    assert _state(older, newer) == {older: (True, True), newer: (False, False)}


@pytest.mark.django_db
def test_the_receiver_skips_a_database_without_the_table(without_unique_defaults):
    older = _entitlement(FEATURE, "free", 10, age_days=2)
    newer = _entitlement(FEATURE, "free", 20, age_days=1)

    with patch.object(connection.introspection, "table_names", return_value=[]):
        preconditions.dedupe_before_unique_defaults(
            sender=None, using="default", plan=APPLY_0043
        )

    assert _state(older, newer) == {older: (False, False), newer: (False, False)}


def test_the_receiver_is_connected_to_the_usage_app():
    sender = apps.get_app_config("usage")
    keys = [key for key, *_ in pre_migrate.receivers]
    assert ("usage_dedupe_before_unique_defaults", id(sender)) in keys
