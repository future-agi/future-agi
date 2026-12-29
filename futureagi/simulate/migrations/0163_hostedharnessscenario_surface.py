# Generated manually for additive CUA surface columns on HostedHarnessScenario.

from django.db import migrations, models

UPDATE_SAFETY = {
    "schema_version": 1,
    "risk_classes": ["not_null"],
    "tables": ["postgres:simulate_hosted_harness_scenario"],
    "mitigation": (
        "Adds surface_kind as NOT NULL with a constant empty-string default, which "
        "PostgreSQL 11+ stores in the catalog without rewriting rows, plus its "
        "index; building the index blocks writes to this table until it finishes. "
        "Django drops the column default, so an insert from v1.67.0 code fails "
        "until 0174, later in the same release, sets a permanent database default. "
        "After 0174, older code can insert again, including after a rollback."
    ),
    "reviewer": "KarthikAvinashFI",
    "review": "https://github.com/future-agi/future-agi/pull/11451#discussion_r4937500768",
    "large_volume_rehearsal": True,
}


class Migration(migrations.Migration):
    dependencies = [
        ("simulate", "0162_alter_harnessagentversionruntime_source_kind"),
    ]

    operations = [
        migrations.AddField(
            model_name="hostedharnessscenario",
            name="surface_kind",
            field=models.CharField(
                blank=True, db_index=True, default="", max_length=16
            ),
        ),
        migrations.AddField(
            model_name="hostedharnessscenario",
            name="surface_task",
            field=models.JSONField(blank=True, null=True),
        ),
    ]
