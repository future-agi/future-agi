"""The transactional teardown plugin: what it deletes, what it keeps, and when
it hands the teardown to Django's full flush."""

import os
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import pytest
from django.contrib.auth.models import Group, Permission
from django.contrib.contenttypes.models import ContentType
from django.core.management import call_command
from django.db import DEFAULT_DB_ALIAS, OperationalError, connection
from django.db.models.signals import post_migrate
from django.test import TransactionTestCase

from accounts.models.organization import Organization
from tfc.tests import fast_flush
from tfc.tests.fast_flush import Baseline, take_baseline

BACKEND = Path(__file__).resolve().parents[2]


class _Case(TransactionTestCase):
    __test__ = False  # a stand-in for the test case pytest-django builds

    def runTest(self):
        pass


def _django_flush(case):
    """What Django's own teardown runs under the root conftest's forced CASCADE."""
    call_command(
        "flush",
        verbosity=0,
        interactive=False,
        reset_sequences=False,
        allow_cascade=True,
    )


def _tables_with_rows(baseline):
    counts = " UNION ALL ".join(
        f"SELECT {index} FROM {table} HAVING count(*) > 0"
        for index, table in enumerate(baseline.tables)
    )
    with connection.cursor() as cursor:
        cursor.execute(counts)
        return {baseline.tables[index] for (index,) in cursor.fetchall()}


@pytest.fixture
def baseline(transactional_db) -> Baseline:
    """The plugin's baseline, with the database brought to it."""
    held = fast_flush._baselines.get(DEFAULT_DB_ALIAS)
    if held is None or fast_flush.fast_flush(connection, held) is not None:
        _django_flush(None)
        held = fast_flush._baselines[DEFAULT_DB_ALIAS] = take_baseline(connection)
    assert held is not None, "this test database cannot take the fast path"
    return held


@pytest.fixture
def post_migrate_sent():
    sent = []

    def record(**kwargs):
        sent.append(kwargs["app_config"].label)

    post_migrate.connect(record)
    yield sent
    post_migrate.disconnect(record)


def test_the_plugin_owns_the_teardown(request):
    assert request.config.pluginmanager.get_plugin("tfc.tests.fast_flush") is fast_flush
    assert TransactionTestCase._fixture_teardown.__module__ == fast_flush.__name__


def test_no_conftest_replaces_the_teardown():
    """A conftest that assigns ``_fixture_teardown`` would displace the plugin
    for the rest of the process."""
    found = []
    for folder, folders, files in os.walk(BACKEND):
        folders[:] = [
            d for d in folders if not d.startswith(".") and d != "node_modules"
        ]
        path = Path(folder, "conftest.py")
        if "conftest.py" in files and "_fixture_teardown" in path.read_text():
            found.append(str(path.relative_to(BACKEND)))
    assert found == []


def test_the_baseline_covers_what_the_flush_reaches_and_holds_only_seed_rows(baseline):
    flushed = connection.introspection.django_table_names(only_existing=True)
    assert set(flushed) <= {table.strip('"') for table in baseline.tables}
    assert "django_migrations" not in baseline.tables
    assert {"django_content_type", "auth_permission"} <= baseline.seed.keys()
    assert len(baseline.seed["auth_permission"]) == Permission.objects.count()
    assert _tables_with_rows(baseline) == baseline.seed.keys()


def test_fast_flush_deletes_what_a_test_wrote_and_keeps_the_seed_rows(
    baseline, user, post_migrate_sent
):
    # `user` leaves an organization, a user, a workspace and their memberships.
    group = Group.objects.create(name="reviewers")
    group.permissions.add(Permission.objects.order_by("pk").first())
    permission_ids = set(Permission.objects.values_list("pk", flat=True))

    assert fast_flush.fast_flush(connection, baseline) is None

    assert _tables_with_rows(baseline) == baseline.seed.keys()
    assert take_baseline(connection) == baseline
    assert set(Permission.objects.values_list("pk", flat=True)) == permission_ids
    assert post_migrate_sent == []


def test_fast_flush_deletes_rows_a_test_added_to_seed_tables(baseline):
    extra = ContentType.objects.create(app_label="fast_flush", model="extra")
    Permission.objects.create(codename="extra", name="Extra", content_type=extra)
    assert ContentType.objects.get_for_id(extra.pk) == extra  # now cached

    assert fast_flush.fast_flush(connection, baseline) is None

    assert take_baseline(connection) == baseline
    with pytest.raises(ContentType.DoesNotExist):
        ContentType.objects.get_for_id(extra.pk)


@pytest.mark.parametrize("change", ["deleted", "renamed"])
def test_a_changed_seed_row_leaves_the_teardown_to_the_full_flush(baseline, change):
    organization = Organization.objects.create(name="kept")
    permission = Permission.objects.order_by("pk").first()
    if change == "deleted":
        Permission.objects.filter(pk=permission.pk).delete()
    else:
        Permission.objects.filter(pk=permission.pk).update(name="renamed")

    reason = fast_flush.fast_flush(connection, baseline)

    assert reason == "a seed row was changed or deleted"
    # Rolled back as a whole: the full flush starts from what the test left.
    assert Organization.objects.filter(pk=organization.pk).exists()
    assert Permission.objects.count() == len(baseline.seed["auth_permission"]) - (
        change == "deleted"
    )


def test_tables_above_the_size_limit_are_left_to_the_full_flush(baseline, monkeypatch):
    organization = Organization.objects.create(name="kept")
    monkeypatch.setattr(fast_flush, "MAX_DELETE_BYTES", 0)

    reason = fast_flush.fast_flush(connection, baseline)

    assert reason == "the tables are too large to delete from"
    assert Organization.objects.filter(pk=organization.pk).exists()


def test_a_table_outside_django_that_references_a_flushed_table_is_emptied(baseline):
    """TRUNCATE ... CASCADE reached such a table, so the fast path must too."""
    with connection.cursor() as cursor:
        cursor.execute("DROP TABLE IF EXISTS fast_flush_referrer")  # --reuse-db
        cursor.execute(
            "CREATE TABLE fast_flush_referrer (group_id integer REFERENCES auth_group (id))"
        )
    try:
        with_referrer = take_baseline(connection)
        assert "fast_flush_referrer" in with_referrer.tables
        group = Group.objects.create(name="referenced")
        with connection.cursor() as cursor:
            cursor.execute(
                "INSERT INTO fast_flush_referrer VALUES (%s), (NULL)", [group.pk]
            )

        assert fast_flush.fast_flush(connection, with_referrer) is None

        assert _tables_with_rows(with_referrer) == baseline.seed.keys()
    finally:
        with connection.cursor() as cursor:
            cursor.execute("DROP TABLE fast_flush_referrer")


def test_a_plain_teardown_takes_the_fast_path(baseline, user, post_migrate_sent):
    full_flush = mock.Mock()

    fast_flush._teardown(_Case(), full_flush)

    full_flush.assert_not_called()
    assert post_migrate_sent == []
    assert _tables_with_rows(baseline) == baseline.seed.keys()
    assert fast_flush._baselines[DEFAULT_DB_ALIAS] is baseline


@pytest.mark.parametrize("why", ["no baseline", "reset_sequences"])
def test_a_teardown_that_needs_the_full_flush_records_the_new_baseline(
    baseline, user, post_migrate_sent, why
):
    case = _Case()
    if why == "no baseline":
        del fast_flush._baselines[DEFAULT_DB_ALIAS]  # the first teardown in a process
    else:
        case.reset_sequences = True
    full_flush = mock.Mock(side_effect=_django_flush)

    fast_flush._teardown(case, full_flush)

    full_flush.assert_called_once_with(case)
    assert "contenttypes" in post_migrate_sent
    recorded = fast_flush._baselines[DEFAULT_DB_ALIAS]
    # post_migrate wrote the seed rows again, under new ids.
    assert recorded != baseline
    assert recorded == take_baseline(connection)
    assert _tables_with_rows(recorded) == recorded.seed.keys()


def test_a_database_error_on_the_fast_path_runs_the_full_flush(baseline, monkeypatch):
    failing = mock.Mock(side_effect=OperationalError("deadlock detected\nDETAIL: ..."))
    monkeypatch.setattr(fast_flush, "fast_flush", failing)
    case = _Case()
    full_flush = mock.Mock(side_effect=_django_flush)
    before = len(fast_flush._seconds["OperationalError: deadlock detected"])

    fast_flush._teardown(case, full_flush)

    full_flush.assert_called_once_with(case)
    assert len(fast_flush._seconds["OperationalError: deadlock detected"]) == before + 1
    assert fast_flush._baselines[DEFAULT_DB_ALIAS] == take_baseline(connection)


@pytest.mark.parametrize("attribute", ["serialized_rollback", "available_apps"])
def test_a_flush_without_post_migrate_drops_the_baseline(baseline, attribute):
    """Such a flush leaves another state, so the next teardown must not reuse
    a baseline: it runs the full flush and records a new one."""
    case = _Case()
    setattr(case, attribute, True if attribute == "serialized_rollback" else ["auth"])
    full_flush = mock.Mock()

    fast_flush._teardown(case, full_flush)

    full_flush.assert_called_once_with(case)
    assert fast_flush._baselines[DEFAULT_DB_ALIAS] is None


def test_a_database_that_is_not_postgresql_keeps_the_full_flush():
    assert take_baseline(SimpleNamespace(vendor="sqlite")) is None


def test_a_role_that_is_not_a_superuser_keeps_the_full_flush():
    database = mock.MagicMock(vendor="postgresql")
    cursor = database.cursor.return_value.__enter__.return_value
    cursor.fetchone.return_value = ("off",)

    assert take_baseline(database) is None
    cursor.execute.assert_called_once_with("SHOW is_superuser")
