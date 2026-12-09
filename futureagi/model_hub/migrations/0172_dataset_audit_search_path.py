"""Pin the dataset audit trigger functions' search_path.

0162_dataset_audit_retention's three plpgsql trigger functions name their
tables without a schema, so they resolved them through the search_path of the
role that wrote the row. Each function's path is now pg_catalog and the schema
the function lives in, so no object in a schema earlier on a role's path can
stand in for those tables (fi-security S7). Reverse resets the setting.
"""

from django.db import migrations

UPDATE_SAFETY = {
    "schema_version": 1,
    "risk_classes": ["data_migration"],
    "tables": [
        "postgres:model_hub_rowactivity",
        "postgres:model_hub_experimentrun",
    ],
    "mitigation": (
        "Function metadata only: ALTER FUNCTION ... SET search_path on the three "
        "audit trigger functions of 0162. No table is read, written or rewritten; "
        "the catalog lock lasts until commit. Reverse resets the setting."
    ),
    "reviewer": "<actual-github-login>",
    "review": "<actual-PR-review-discussion-permalink>",
    "large_volume_rehearsal": True,
}

_FUNCTIONS = (
    "mh_audit_row_retained",
    "mh_audit_run_inserted",
    "mh_audit_run_started",
)

# current_schema() is the schema 0162 created the functions in; %I quotes it.
_FORWARD = "\n".join(
    f"""
    DO $$ BEGIN
        EXECUTE format(
            'ALTER FUNCTION {name}() SET search_path = pg_catalog, %I',
            current_schema()
        );
    END $$;
    """
    for name in _FUNCTIONS
)
_REVERSE = "\n".join(
    f"ALTER FUNCTION {name}() RESET search_path;" for name in _FUNCTIONS
)


class Migration(migrations.Migration):
    dependencies = [("model_hub", "0171_custom_model_match_pattern")]

    operations = [migrations.RunSQL(_FORWARD, reverse_sql=_REVERSE)]
