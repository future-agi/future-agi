"""Seed the effective-dated price history of existing custom models.

The model_hub_customaimodelprice table exists since 0135 and is empty. This
adds one row per existing custom model (soft-deleted ones too), effective from
the model's creation with its current input/output prices and NULL
cache/reasoning rates, so every model prices exactly as before. New models
and price changes write their own rows from here on. Reverse is a no-op.
"""

import uuid

from django.db import migrations

UPDATE_SAFETY = {
    "schema_version": 1,
    "risk_classes": ["data_migration"],
    "tables": [
        "postgres:model_hub_customaimodel",
        "postgres:model_hub_customaimodelprice",
    ],
    "mitigation": (
        "Insert-only: reads model_hub_customaimodel in id-ordered keyset "
        "batches of 1000 and inserts one price row per model into "
        "model_hub_customaimodelprice (empty since 0135). No existing row is "
        "updated or rewritten and no table lock is taken; ignore_conflicts on "
        "the (custom_model, effective_from) unique constraint makes a rerun a "
        "no-op. Reverse is a no-op."
    ),
    "reviewer": "nik13",
    "review": "https://github.com/future-agi/future-agi/pull/12513#discussion_r4968767876",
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
    dependencies = [("model_hub", "0137_merge_20261217_0524")]

    operations = [
        migrations.RunPython(seed_price_history, migrations.RunPython.noop),
    ]
