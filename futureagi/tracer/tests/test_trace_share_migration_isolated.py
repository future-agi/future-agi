"""Real SQLite schema/data migration tests, independent of application startup.

Each test runs Django in a fresh subprocess with a minimal historical SharedLink
schema and no project settings. Only the model module's token-default import is
stubbed; all operations in migration 0144 run through Django's apply/unapply.
This does not exercise the full migration graph, PostgreSQL, or ClickHouse.
"""

import subprocess
import sys
import unittest
from pathlib import Path


class TraceShareMigrationTests(unittest.TestCase):
    def run_migration_case(self, case):
        result = subprocess.run(
            [sys.executable, "-I", str(Path(__file__).resolve()), case],
            capture_output=True,
            text=True,
            timeout=60,
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_forward_hashes_all_trace_rows_and_preserves_nontrace(self):
        self.run_migration_case("forward")

    def test_reverse_revokes_all_traces_before_restoring_legacy_schema(self):
        self.run_migration_case("roundtrip")

    def test_reverse_retries_token_collisions_with_other_rows(self):
        self.run_migration_case("collisions")


def migration_case(case):
    import hashlib
    import importlib.util
    import secrets
    import types
    from datetime import datetime, timezone
    from unittest.mock import patch

    import django
    from django.conf import settings

    settings.configure(
        INSTALLED_APPS=[],
        DATABASES={
            "default": {"ENGINE": "django.db.backends.sqlite3", "NAME": ":memory:"},
            "migration_test": {
                "ENGINE": "django.db.backends.sqlite3",
                "NAME": ":memory:",
            },
        },
        USE_TZ=True,
    )
    django.setup()
    from django.db import IntegrityError, connections, models, transaction
    from django.db.migrations.state import ModelState, ProjectState

    token_module = types.ModuleType("tracer.models.shared_link")
    # Keep the schema default independent of the rollback collision injector.
    generate_default_token = secrets.token_urlsafe
    token_module.generate_share_token = lambda: generate_default_token(32)
    models_module = types.ModuleType("tracer.models")
    models_module.shared_link = token_module
    tracer_module = types.ModuleType("tracer")
    tracer_module.models = models_module
    path = Path(__file__).resolve().parents[1] / "migrations/0144_trace_share_token_hash.py"
    spec = importlib.util.spec_from_file_location("trace_share_migration", path)
    module = importlib.util.module_from_spec(spec)
    with patch.dict(
        sys.modules,
        {
            "tracer": tracer_module,
            "tracer.models": models_module,
            "tracer.models.shared_link": token_module,
        },
    ):
        spec.loader.exec_module(module)

    state = ProjectState()
    state.add_model(
        ModelState(
            "tracer",
            "SharedLink",
            [
                ("id", models.AutoField(primary_key=True)),
                ("resource_type", models.CharField(max_length=20)),
                ("resource_id", models.CharField(max_length=255)),
                ("organization_id", models.IntegerField()),
                ("workspace_id", models.IntegerField(null=True)),
                ("access_type", models.CharField(max_length=16)),
                ("deleted", models.BooleanField(default=False)),
                ("is_active", models.BooleanField(default=True)),
                ("updated_at", models.DateTimeField()),
                (
                    "token",
                    models.CharField(
                        max_length=64,
                        unique=True,
                        db_index=True,
                        default=token_module.generate_share_token,
                    ),
                ),
            ],
        )
    )
    connection = connections["migration_test"]
    old_model = state.apps.get_model("tracer", "SharedLink")
    with connection.schema_editor() as editor:
        editor.create_model(old_model)
    old_rows = old_model._base_manager.using(connection.alias)
    now = datetime(2026, 1, 1, tzinfo=timezone.utc)
    for pk, resource_type, active, deleted in [
        (1, "trace", True, False),
        (2, "trace", False, False),
        (3, "trace", True, True),
        (4, "project", True, False),
        (5, "dashboard", False, True),
    ]:
        old_rows.create(
            id=pk,
            resource_type=resource_type,
            resource_id=f"resource-{pk}",
            organization_id=pk,
            workspace_id=None if pk == 3 else pk,
            access_type="restricted" if pk % 2 else "public",
            is_active=active,
            deleted=deleted,
            updated_at=now,
            token=f"original-{pk}",
        )
    before = list(old_rows.order_by("pk").values())
    migration = module.Migration("0144_trace_share_token_hash", "tracer")
    with connection.schema_editor() as editor:
        forward_state = migration.apply(state.clone(), editor)
    new_model = forward_state.apps.get_model("tracer", "SharedLink")
    new_rows = new_model._base_manager.using(connection.alias)
    for row in new_rows.order_by("pk").values():
        original = before[row["id"] - 1]
        if row["resource_type"] == "trace":
            assert row["token"] is None
            assert row["token_hash"] == hashlib.sha256(original["token"].encode()).hexdigest()
            assert row["revoked_at"] == (None if original["is_active"] else now)
        else:
            assert row["token_hash"] is None
            assert row["revoked_at"] is None
        assert {k: v for k, v in row.items() if k in original and k != "token"} == {
            k: v for k, v in original.items() if k != "token"
        }
        if row["resource_type"] != "trace":
            assert row["token"] == original["token"]
    try:
        with transaction.atomic(using=connection.alias):
            new_rows.filter(pk=1).update(token="raw-bearer")
    except IntegrityError:
        pass
    else:
        raise AssertionError("Forward migration must enforce hash-only trace storage")
    if case == "forward":
        return

    # Deliberately collide first with a non-trace token, then with a token already
    # assigned to a different trace. Rollback must not rely on chance for uniqueness.
    generated = ["original-4", "replacement-a", "replacement-a", "replacement-b", "replacement-c"]
    if case == "collisions":
        with patch("secrets.token_urlsafe", side_effect=generated) as generate:
            with connection.schema_editor() as editor:
                migration.unapply(state.clone(), editor)
            assert generate.call_count == 5
    else:
        with connection.schema_editor() as editor:
            migration.unapply(state.clone(), editor)

    after = list(old_rows.order_by("pk").values())
    tokens = {row["token"] for row in after}
    assert len(tokens) == len(after)
    for row, original in zip(after, before):
        if row["resource_type"] == "trace":
            assert not row["is_active"]
            assert row["token"] and len(row["token"]) <= 64
            assert row["token"] not in {item["token"] for item in before}
            assert row == dict(original, token=row["token"], is_active=False)
        else:
            assert row == original
    # The reverse AlterField really restored NOT NULL (not merely a model flag).
    try:
        with transaction.atomic(using=connection.alias):
            old_rows.filter(pk=1).update(token=None)
    except IntegrityError:
        pass
    else:
        raise AssertionError("Rollback must restore the legacy non-null token column")
    with connection.cursor() as cursor:
        columns = {column.name for column in connection.introspection.get_table_description(cursor, old_model._meta.db_table)}
    assert "token_hash" not in columns and "revoked_at" not in columns

    # Re-applying remains possible but cannot resurrect old URLs or trace access.
    with connection.schema_editor() as editor:
        migration.apply(state.clone(), editor)
    for row in new_rows.filter(resource_type="trace").values():
        assert row["token"] is None
        assert not row["is_active"]
        assert row["revoked_at"] is not None
        assert row["token_hash"] not in {
            hashlib.sha256(item["token"].encode()).hexdigest() for item in before
        }


if __name__ == "__main__":
    migration_case(sys.argv[1])
