from django.db import migrations, models
import django.db.models.deletion


def remove_queue_less_rules(apps, schema_editor):
    """Rollback cannot represent project-only rules in the queue-only schema.

    Delete those rules and their receipts, not the destination data. Queue-attached
    rules remain representable and retain their legacy binding (rules whose
    behaviour the legacy schema cannot represent were disabled earlier in the
    rollback). Plain SQL covers soft-deleted/workspace-hidden rules too, and does
    not route historical rows through the application's deletion collector, which
    resolves them to the live models (whose new columns are already dropped).

    Receipts are the only rows referencing a rule. On PostgreSQL their FK is
    DEFERRABLE INITIALLY DEFERRED, so deleting rules queues trigger events that
    would block the NOT NULL ALTER of the same table in this transaction; fire
    them now, then restore deferral.
    """
    rule = apps.get_model("model_hub", "AutomationRule")
    receipt = apps.get_model("model_hub", "AutomationRuleReceipt")
    quote = schema_editor.quote_name
    rules = quote(rule._meta.db_table)
    queue = quote(rule._meta.get_field("queue").column)
    schema_editor.execute(
        f"DELETE FROM {quote(receipt._meta.db_table)} "
        f"WHERE {quote(receipt._meta.get_field('rule').column)} IN "
        f"(SELECT {quote(rule._meta.pk.column)} FROM {rules} WHERE {queue} IS NULL)"
    )
    schema_editor.execute(f"DELETE FROM {rules} WHERE {queue} IS NULL")
    if schema_editor.connection.vendor == "postgresql":
        schema_editor.execute("SET CONSTRAINTS ALL IMMEDIATE")
        schema_editor.execute("SET CONSTRAINTS ALL DEFERRED")


def disable_unrepresentable_rules(apps, schema_editor):
    """Before rollback drops destination/sampling, disable queue-attached rules
    the legacy schema would misread: dataset rules would resume as queue rules
    and sampled rules would resume at 100%."""
    rule = apps.get_model("model_hub", "AutomationRule")
    rule._base_manager.using(schema_editor.connection.alias).filter(
        queue_id__isnull=False
    ).filter(models.Q(destination="dataset") | models.Q(sampling_rate__lt=100)).update(
        enabled=False
    )


class Migration(migrations.Migration):
    dependencies = [
        ("model_hub", "0168_automation_rule_destinations"),
        ("tracer", "0001_initial"),
    ]
    operations = [
        migrations.AlterField(
            model_name="automationrule",
            name="queue",
            field=models.ForeignKey(
                blank=True,
                null=True,
                on_delete=django.db.models.deletion.CASCADE,
                related_name="automation_rules",
                to="model_hub.annotationqueue",
            ),
        ),
        # Reverse order matters: cleanup runs immediately before queue becomes
        # NOT NULL, after the new fields/constraints have been removed.
        migrations.RunPython(migrations.RunPython.noop, remove_queue_less_rules),
        migrations.AddField(
            model_name="automationrule",
            name="destination",
            field=models.CharField(
                choices=[("queue", "Annotation queue"), ("dataset", "Dataset")],
                default="queue",
                max_length=20,
            ),
        ),
        migrations.AddField(
            model_name="automationrule",
            name="sampling_rate",
            field=models.FloatField(default=100),
        ),
        migrations.AddField(
            model_name="automationrule",
            name="project",
            field=models.ForeignKey(
                blank=True,
                null=True,
                on_delete=django.db.models.deletion.CASCADE,
                related_name="automation_rules",
                to="tracer.project",
            ),
        ),
        migrations.AddField(
            model_name="automationrule",
            name="dataset",
            field=models.ForeignKey(
                blank=True,
                null=True,
                on_delete=django.db.models.deletion.CASCADE,
                related_name="destination_automation_rules",
                to="model_hub.dataset",
            ),
        ),
        migrations.AddField(
            model_name="automationrule",
            name="column_span_mapping",
            field=models.JSONField(blank=True, default=list),
        ),
        migrations.AddConstraint(
            model_name="automationrule",
            constraint=models.CheckConstraint(
                condition=models.Q(sampling_rate__gte=0, sampling_rate__lte=100),
                name="automation_sampling_rate_range",
            ),
        ),
        migrations.AddConstraint(
            model_name="automationrule",
            constraint=models.CheckConstraint(
                condition=models.Q(destination="queue", queue__isnull=False)
                | models.Q(destination="dataset", dataset__isnull=False),
                name="automation_destination_present",
            ),
        ),
        # Last, so on rollback it runs first, while the new fields still exist.
        migrations.RunPython(migrations.RunPython.noop, disable_unrepresentable_rules),
    ]
