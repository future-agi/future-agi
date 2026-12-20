# Repairs a database that applied an early omega_hub 0001_initial.
#
# 0001_initial was squashed by hand before release: the shipped file also creates what five later
# development migrations added (0002_version_strict_semver up to 0006_checker_presence), under the
# same name and with no `replaces`. A database that applied the early 0001 but not those five sees
# the shipped 0001 as applied and would run without:
#
#   - the tables omega_hub_checker_presence, omega_hub_email_verification, omega_hub_email_outbox;
#   - the columns publisher.erased_at, audit_event.actor_label, report.reporter_label,
#     check_job.claimed_at, check_job.queued_at and version.bundle_locked_until;
#   - the index omega_hub_job_queued_idx and the constraint omega_hub_version_strict_semver;
#   - report.reporter_id being nullable, and the erased-publisher case of
#     omega_hub_publisher_one_owner.
#
# This migration compares the database with the 0001 model state and adds only what is missing,
# so it changes nothing on a fresh database or on one that applied the five development
# migrations. It never drops a table, a column or a row. Its name differs from every development
# migration name, so a database that recorded those still runs it. Django state is unchanged.

from django.db import migrations
from django.db.models import F

from tfc.migration_database import executor_alias_scope

UPDATE_SAFETY = {
    "schema_version": 1,
    "risk_classes": ["data_migration"],
    "tables": [
        "postgres:omega_hub_audit_event",
        "postgres:omega_hub_check_job",
        "postgres:omega_hub_checker_presence",
        "postgres:omega_hub_email_outbox",
        "postgres:omega_hub_email_verification",
        "postgres:omega_hub_publisher",
        "postgres:omega_hub_report",
        "postgres:omega_hub_version",
    ],
    "mitigation": (
        "repair_pre_squash_schema reads the omega_hub catalog (tables, columns, "
        "nullability, indexes, constraints) and compares it with the 0001_initial model "
        "state. On a fresh database, or one that applied the development migrations "
        "0002-0006, every object is present and it runs no DDL and writes no row. Only a "
        "database that applied the early 0001 alone gets work: it creates the three "
        "missing tables, adds six nullable or defaulted columns, drops NOT NULL from "
        "omega_hub_report.reporter_id, adds omega_hub_job_queued_idx without CONCURRENTLY, "
        "adds omega_hub_version_strict_semver NOT VALID on PostgreSQL so existing rows "
        "are not scanned, and replaces omega_hub_publisher_one_owner with the definition "
        "that also allows an erased publisher (strictly looser, so every existing row "
        "passes). When it adds queued_at it sets it to created_at with one UPDATE; when "
        "it adds actor_label or reporter_label it fills empty labels with the stored "
        "account pseudonym, one UPDATE per account. A table or column it does not "
        "expect to be missing stops the migration with operator guidance. Everything "
        "runs in the migration's transaction, so a failed run rolls back whole and a "
        "retry starts clean. The reverse is a no-op. None of these tables is a "
        "registered high-volume table: one row per Hub publisher, version, check job, "
        "report and audit event."
    ),
    "reviewer": "nik13",
    "review": "https://github.com/future-agi/future-agi/pull/13453#discussion_r4991940261",
    "large_volume_rehearsal": True,
}

# What the development migrations 0002-0006 added. Anything else missing is not this repair's case.
LATER_TABLES = {
    "omega_hub_checker_presence",
    "omega_hub_email_verification",
    "omega_hub_email_outbox",
}
LATER_COLUMNS = {
    ("omega_hub_publisher", "erased_at"),
    ("omega_hub_audit_event", "actor_label"),
    ("omega_hub_report", "reporter_label"),
    ("omega_hub_check_job", "claimed_at"),
    ("omega_hub_check_job", "queued_at"),
    ("omega_hub_version", "bundle_locked_until"),
}
RELAXED_COLUMNS = {("omega_hub_report", "reporter_id")}
SEMVER = "omega_hub_version_strict_semver"
ONE_OWNER = "omega_hub_publisher_one_owner"

GUIDANCE = (
    "omega_hub 0002: the database does not match any omega_hub schema this migration knows how to "
    "repair ({problem}). Nothing was changed. Compare `python manage.py sqlmigrate omega_hub "
    "0001_initial` with the omega_hub tables, add the missing objects by hand or restore the "
    "omega_hub tables from a backup, then run migrate again."
)


def _catalog(connection, table):
    with connection.cursor() as cursor:
        columns = {
            column.name: column
            for column in connection.introspection.get_table_description(cursor, table)
        }
        constraints = connection.introspection.get_constraints(cursor, table)
    return columns, constraints


def _check_definition(connection, table, name):
    """The stored definition of one CHECK constraint on PostgreSQL, or None."""
    with connection.cursor() as cursor:
        cursor.execute(
            "SELECT pg_get_constraintdef(c.oid) FROM pg_constraint c "
            "JOIN pg_class t ON t.oid = c.conrelid "
            "WHERE t.relname = %s AND c.conname = %s AND c.contype = 'c' "
            "AND t.relnamespace = to_regnamespace(current_schema())",
            [table, name],
        )
        row = cursor.fetchone()
    return row[0] if row else None


def _add_check_not_valid(schema_editor, model, constraint):
    """Add a CHECK constraint that holds new rows at once and leaves existing rows unscanned."""
    if schema_editor.connection.vendor != "postgresql":
        schema_editor.add_constraint(model, constraint)
        return
    statement = constraint.create_sql(model, schema_editor)
    schema_editor.execute(f"{statement} NOT VALID")


def _backfill(apps, alias, added):
    from omega_hub.pseudonym import label_for_id

    if ("omega_hub_check_job", "queued_at") in added:
        CheckJob = apps.get_model("omega_hub", "CheckJob")
        CheckJob._base_manager.using(alias).update(queued_at=F("created_at"))
    for model_name, field, table in (
        ("AuditEvent", "actor", "omega_hub_audit_event"),
        ("Report", "reporter", "omega_hub_report"),
    ):
        if (table, f"{field}_label") not in added:
            continue
        model = apps.get_model("omega_hub", model_name)
        rows = model._base_manager.using(alias).filter(
            **{f"{field}_id__isnull": False, f"{field}_label": ""}
        )
        for account_id in rows.values_list(f"{field}_id", flat=True).distinct():
            rows.filter(**{f"{field}_id": account_id}).update(
                **{f"{field}_label": label_for_id(account_id)}
            )


def repair_pre_squash_schema(apps, schema_editor):
    with executor_alias_scope(schema_editor):
        connection = schema_editor.connection
        alias = connection.alias
        models = list(apps.get_app_config("omega_hub").get_models())
        with connection.cursor() as cursor:
            tables = set(connection.introspection.table_names(cursor))

        # Check everything first, so an unknown shape stops the run before any change.
        for model in models:
            table = model._meta.db_table
            if table not in tables:
                if table not in LATER_TABLES:
                    raise RuntimeError(
                        GUIDANCE.format(problem=f"table {table} is missing")
                    )
                continue
            columns, _ = _catalog(connection, table)
            for field in model._meta.local_fields:
                if (
                    field.column not in columns
                    and (table, field.column) not in LATER_COLUMNS
                ):
                    raise RuntimeError(
                        GUIDANCE.format(
                            problem=f"column {table}.{field.column} is missing"
                        )
                    )

        added = set()
        for model in models:
            table = model._meta.db_table
            if table not in tables:
                schema_editor.create_model(model)
                continue
            columns, _ = _catalog(connection, table)
            for field in model._meta.local_fields:
                if field.column not in columns:
                    schema_editor.add_field(model, field)
                    added.add((table, field.column))
                elif (
                    (table, field.column) in RELAXED_COLUMNS
                    and field.null
                    and not columns[field.column].null_ok
                ):
                    quote = schema_editor.quote_name
                    changes = schema_editor.sql_alter_column_null % {
                        "column": quote(field.column)
                    }
                    schema_editor.execute(
                        schema_editor.sql_alter_column
                        % {"table": quote(table), "changes": changes}
                    )
            _, constraints = _catalog(connection, table)
            for index in model._meta.indexes:
                if index.name not in constraints:
                    schema_editor.add_index(model, index)
            for constraint in model._meta.constraints:
                if constraint.name == SEMVER:
                    if constraint.name not in constraints:
                        _add_check_not_valid(schema_editor, model, constraint)
                elif constraint.name == ONE_OWNER and connection.vendor == "postgresql":
                    definition = _check_definition(connection, table, ONE_OWNER)
                    if definition is not None and "erased_at" not in definition:
                        schema_editor.remove_constraint(model, constraint)
                        definition = None
                    if definition is None:
                        schema_editor.add_constraint(model, constraint)
                elif constraint.name not in constraints:
                    schema_editor.add_constraint(model, constraint)

        if added:
            _backfill(apps, alias, added)


class Migration(migrations.Migration):
    dependencies = [
        ("omega_hub", "0001_initial"),
    ]

    operations = [
        migrations.RunPython(repair_pre_squash_schema, migrations.RunPython.noop),
    ]
