from django.db import migrations, models
from django.db.models.expressions import RawSQL

UPDATE_SAFETY = {
    "schema_version": 1,
    "risk_classes": ["data_migration"],
    "tables": ["postgres:mcp_server_mcptoolgroupconfig"],
    "mitigation": (
        "Appends 'observability_eval_writes' to enabled_groups only on tool group "
        "configs that already enable 'observability', in id-ordered batches of 500 "
        "with atomic=False, so each batch commits with short row locks on a "
        "one-row-per-connection table. The append runs in SQL on the current "
        "value, so a concurrent edit survives, and rows that already have the "
        "group are skipped, so a re-run is a no-op. Soft-deleted rows are included "
        "so a restored connection keeps its selection. The reverse is a noop, so a "
        "rollback never removes a group a user chose since."
    ),
    "reviewer": "nik13",
    "review": "https://github.com/future-agi/future-agi/pull/14545#discussion_r5011131682",
    "large_volume_rehearsal": True,
}


def enable_observability_eval_writes_group(apps, schema_editor):
    config = apps.get_model("mcp_server", "MCPToolGroupConfig")
    configs = config._base_manager.using(schema_editor.connection.alias)
    # The online-eval write tools used to sit in 'observability'. A connection
    # that had it on keeps them; OAuth tokens are still bound by their scopes.
    pending = configs.filter(enabled_groups__contains=["observability"]).exclude(
        enabled_groups__contains=["observability_eval_writes"]
    )
    while ids := list(pending.order_by("pk").values_list("pk", flat=True)[:500]):
        # Append to the current DB value so concurrent edits are preserved.
        # Include soft-deleted rows: a restored connection keeps its selection.
        configs.filter(pk__in=ids).exclude(
            enabled_groups__contains=["observability_eval_writes"]
        ).update(
            enabled_groups=RawSQL(
                "enabled_groups || %s::jsonb",
                ('["observability_eval_writes"]',),
                output_field=models.JSONField(),
            )
        )


class Migration(migrations.Migration):
    atomic = False
    dependencies = [("mcp_server", "0008_oauth_access_revocation")]
    operations = [
        # Rollback must not take away a group a user may have chosen since.
        migrations.RunPython(
            enable_observability_eval_writes_group, migrations.RunPython.noop
        ),
    ]
