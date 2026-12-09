"""Effective-dated custom model prices.

Adds the append-only model_hub_customaimodelprice table and seeds one row per
existing custom model (soft-deleted ones too), effective from the model's
creation with its current input/output prices and NULL cache/reasoning rates,
so every span is priced exactly as before. Stored span costs are never
re-priced. Reverse leaves the seeded rows for the table drop to remove.
"""

import uuid

import django.db.models.deletion
from django.conf import settings
from django.db import migrations, models

UPDATE_SAFETY = {
    "schema_version": 1,
    "risk_classes": ["data_migration"],
    "tables": [
        "postgres:model_hub_customaimodel",
        "postgres:model_hub_customaimodelprice",
    ],
    "mitigation": (
        "New table only; the data step reads model_hub_customaimodel in id "
        "batches of 1000 and inserts one price row per model into the new "
        "table. No existing row is updated or rewritten. Reverse is a noop "
        "before the table drop."
    ),
    "reviewer": "<actual-github-login>",
    "review": "<actual-PR-review-discussion-permalink>",
    "large_volume_rehearsal": True,
}

BATCH = 1000


def seed_price_history(apps, schema_editor):
    CustomAIModel = apps.get_model("model_hub", "CustomAIModel")
    CustomAIModelPrice = apps.get_model("model_hub", "CustomAIModelPrice")
    models_qs = CustomAIModel._base_manager.order_by("id").values_list(
        "id", "created_at", "input_token_cost", "output_token_cost", "user_id"
    )
    last = None
    while True:
        page = models_qs if last is None else models_qs.filter(id__gt=last)
        rows = list(page[:BATCH])
        if not rows:
            return
        CustomAIModelPrice.objects.bulk_create(
            [
                CustomAIModelPrice(
                    id=uuid.uuid4(),
                    custom_model_id=model_id,
                    effective_from=created_at,
                    input_token_cost=input_cost,
                    output_token_cost=output_cost,
                    created_by_id=user_id,
                )
                for model_id, created_at, input_cost, output_cost, user_id in rows
            ],
            ignore_conflicts=True,
        )
        last = rows[-1][0]


class Migration(migrations.Migration):
    dependencies = [("model_hub", "0172_dataset_audit_search_path")]

    operations = [
        migrations.CreateModel(
            name="CustomAIModelPrice",
            fields=[
                (
                    "id",
                    models.UUIDField(
                        default=uuid.uuid4,
                        editable=False,
                        primary_key=True,
                        serialize=False,
                    ),
                ),
                ("effective_from", models.DateTimeField()),
                ("input_token_cost", models.FloatField()),
                ("output_token_cost", models.FloatField()),
                ("cache_read_token_cost", models.FloatField(blank=True, null=True)),
                ("cache_write_token_cost", models.FloatField(blank=True, null=True)),
                ("reasoning_token_cost", models.FloatField(blank=True, null=True)),
                ("created_at", models.DateTimeField(auto_now_add=True)),
                (
                    "created_by",
                    models.ForeignKey(
                        blank=True,
                        null=True,
                        on_delete=django.db.models.deletion.SET_NULL,
                        related_name="+",
                        to=settings.AUTH_USER_MODEL,
                    ),
                ),
                (
                    "custom_model",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.CASCADE,
                        related_name="price_history",
                        to="model_hub.customaimodel",
                    ),
                ),
            ],
            options={
                "db_table": "model_hub_customaimodelprice",
                "ordering": ["effective_from"],
                "unique_together": {("custom_model", "effective_from")},
            },
        ),
        migrations.RunPython(seed_price_history, migrations.RunPython.noop),
    ]
