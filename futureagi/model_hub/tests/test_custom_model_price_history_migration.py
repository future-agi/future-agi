"""Migration 0173 seeds one price row per existing custom model and is
cost-neutral: a model created before it prices identically after it."""

import importlib
from datetime import timedelta

import pytest
from django.db import connection
from django.db.migrations.executor import MigrationExecutor

from model_hub.models.custom_models import CustomAIModel
from tracer.utils.otel import calculate_cost, calculate_cost_from_tokens

BEFORE = ("model_hub", "0172_dataset_audit_search_path")
MIGRATION = ("model_hub", "0173_custom_model_price_history")
PROMPT, COMPLETION = 3400, 400
ATTRS = {
    "gen_ai.usage.cache_read_tokens": 2000,
    "gen_ai.usage.cache_write_tokens": 400,
    "gen_ai.usage.reasoning_tokens": 100,
}


def test_migration_module_exists():
    module = importlib.import_module(f"model_hub.migrations.{MIGRATION[1]}")
    assert module.Migration.dependencies == [BEFORE]


@pytest.mark.django_db(transaction=True)
def test_migration_seeds_history_and_is_cost_neutral(organization, workspace):
    executor = MigrationExecutor(connection)
    try:
        executor.migrate([BEFORE])
        old_apps = executor.loader.project_state([BEFORE]).apps
        Old = old_apps.get_model("model_hub", "CustomAIModel")
        live = Old.objects.create(
            user_model_id="pre-migration-model",
            provider="openai",
            input_token_cost=1.25,
            output_token_cost=3.5,
            organization_id=organization.id,
            workspace_id=workspace.id,
            deleted=False,
        )
        gone = Old.objects.create(
            user_model_id="pre-migration-deleted",
            provider="openai",
            input_token_cost=2.0,
            output_token_cost=4.0,
            organization_id=organization.id,
            workspace_id=workspace.id,
            deleted=True,
        )
        # Legacy pricing: every prompt token at the input rate and every
        # completion token at the output rate.
        legacy = PROMPT * (1.25 / 1_000_000) + COMPLETION * (3.5 / 1_000_000)

        MigrationExecutor(connection).migrate([MIGRATION])

        for row in (live, gone):
            model = (
                CustomAIModel.all_objects.get(pk=row.pk)
                if hasattr(CustomAIModel, "all_objects")
                else CustomAIModel._base_manager.get(pk=row.pk)
            )
            (price,) = model.price_history.all()
            assert price.effective_from == model.created_at
            assert (price.input_token_cost, price.output_token_cost) == (
                row.input_token_cost,
                row.output_token_cost,
            )
            assert price.cache_read_token_cost is None
            assert price.cache_write_token_cost is None
            assert price.reasoning_token_cost is None

        org = str(organization.id)
        for span_time in (
            live.created_at - timedelta(days=30),
            live.created_at + timedelta(days=1),
        ):
            assert calculate_cost_from_tokens(
                PROMPT, COMPLETION, "pre-migration-model", org, span_time=span_time
            ) == pytest.approx(legacy, abs=1e-12)
            assert calculate_cost(
                dict(ATTRS),
                PROMPT,
                COMPLETION,
                "pre-migration-model",
                org,
                span_time=span_time,
            ) == pytest.approx(legacy, abs=1e-12)
    finally:
        final = MigrationExecutor(connection)
        final.migrate(final.loader.graph.leaf_nodes())
