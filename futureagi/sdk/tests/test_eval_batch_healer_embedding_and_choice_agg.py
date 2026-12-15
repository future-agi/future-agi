"""Regression tests for batched CI/CD eval workflow throttling, stranded eval
healer command, vector DB embedding_config guards, and CHOICE dashboard aggregations."""

from __future__ import annotations

from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import patch
from uuid import uuid4

import pytest
from django.utils import timezone

from accounts.models.organization import Organization
from accounts.models.user import User
from accounts.models.workspace import Workspace
from model_hub.management.commands.heal_stranded_evaluations import (
    STRANDED_EVALUATION_ERROR,
    heal_stranded_evaluations,
)
from model_hub.models.evaluation import Evaluation, StatusChoices
from model_hub.views.develop_dataset import AddVectorDBColumnView
from sdk.utils.async_evaluations import (
    EVAL_BATCH_MAX_CONCURRENT,
    _handle_batched_async_eval,
)
from sdk.utils.evaluation_workflow_state import ABSENT, RUNNING
from tracer.services.clickhouse.query_builders.dashboard import (
    DashboardQueryBuilder,
)


class TestBatchedAsyncEvalUsesBatchWorkflow:
    @pytest.mark.django_db
    def test_batched_eval_dispatches_one_batch_workflow_with_bounded_concurrency(
        self, django_capture_on_commit_callbacks
    ):
        org = Organization.objects.create(name=f"BatchOrg-{uuid4().hex[:8]}")
        ws = Workspace.objects.create(
            name=f"BatchWS-{uuid4().hex[:8]}", organization=org
        )
        user = User.objects.create_user(
            email=f"batch-{uuid4().hex[:8]}@example.test",
            password="SyntheticPassword123!",
            organization=org,
            is_active=True,
        )
        fake_template = SimpleNamespace(
            id=uuid4(), name="eval_a", config={"output": "score"}
        )
        created_ids: list[str] = []

        def fake_create(**kwargs):
            ev = SimpleNamespace(id=uuid4(), **kwargs)
            created_ids.append(str(ev.id))
            return ev

        num_rows = EVAL_BATCH_MAX_CONCURRENT + 3
        inputs = {"text": [f"row-{i}" for i in range(num_rows)]}

        with (
            patch(
                "sdk.utils.async_evaluations.Evaluation.objects.create",
                side_effect=fake_create,
            ),
            patch(
                "tfc.temporal.evaluations.start_evaluation_batch_workflow",
                return_value="batch-wf-1",
            ) as mock_batch_start,
            patch(
                "tfc.temporal.evaluations.start_evaluation_workflow",
            ) as mock_single_start,
            django_capture_on_commit_callbacks(execute=True),
        ):
            results = _handle_batched_async_eval(
                fake_template,
                inputs,
                "gpt-4o-mini",
                user,
                ws,
                None,
                None,
                False,
                {},
            )

        assert len(results) == num_rows
        mock_single_start.assert_not_called()
        mock_batch_start.assert_called_once()
        started = mock_batch_start.call_args.kwargs
        assert started["evaluation_ids"] == created_ids
        assert started["max_concurrent"] == EVAL_BATCH_MAX_CONCURRENT
        # A known id, so a start that raises can be looked up before rows fail.
        assert started["workflow_id"].startswith("evaluation-batch-sdk-")


class TestHealStrandedEvaluations:
    @pytest.mark.django_db
    def test_healer_marks_only_stranded_rows_and_preserves_live_workflows(self):
        from model_hub.models.evals_metric import EvalTemplate

        # An evaluation always names its template (eval_template is NOT NULL).
        eval_template = EvalTemplate.objects.create(
            name=f"heal-template-{uuid4().hex[:8]}",
            eval_id=999002,
            config={"required_keys": [], "optional_keys": []},
            owner="system",
            organization=None,
        )
        org = Organization.objects.create(name=f"HealOrg-{uuid4().hex[:8]}")
        ws = Workspace.objects.create(
            name=f"HealWS-{uuid4().hex[:8]}", organization=org
        )
        user = User.objects.create_user(
            email=f"heal-{uuid4().hex[:8]}@example.test",
            password="SyntheticPassword123!",
            organization=org,
            is_active=True,
        )
        old_ts = timezone.now() - timedelta(hours=3)
        stranded = Evaluation.no_workspace_objects.create(
            user=user,
            organization=org,
            workspace=ws,
            eval_template=eval_template,
            status=StatusChoices.PENDING.value,
            input_data={},
            eval_config={},
        )
        live = Evaluation.no_workspace_objects.create(
            user=user,
            organization=org,
            workspace=ws,
            eval_template=eval_template,
            status=StatusChoices.PENDING.value,
            input_data={},
            eval_config={},
        )
        Evaluation.no_workspace_objects.filter(id__in=[stranded.id, live.id]).update(
            created_at=old_ts
        )

        def fake_lookup(eval_id: str) -> str:
            return ABSENT if eval_id == str(stranded.id) else RUNNING

        dry_summary = heal_stranded_evaluations(
            older_than_seconds=3600,
            batch_size=10,
            apply=False,
            state_lookup=fake_lookup,
        )
        assert dry_summary["stranded"] == 1
        assert dry_summary["healed"] == 0
        assert dry_summary["skipped_live"] == 1
        stranded.refresh_from_db()
        assert stranded.status == StatusChoices.PENDING.value

        apply_summary = heal_stranded_evaluations(
            older_than_seconds=3600,
            batch_size=10,
            apply=True,
            state_lookup=fake_lookup,
        )
        assert apply_summary["stranded"] == 1
        assert apply_summary["healed"] == 1
        assert apply_summary["skipped_live"] == 1
        stranded.refresh_from_db()
        live.refresh_from_db()
        assert stranded.status == StatusChoices.FAILED.value
        assert stranded.error_message == STRANDED_EVALUATION_ERROR
        assert live.status == StatusChoices.PENDING.value


class TestVectorDbEmbeddingConfigGuard:
    def test_query_vector_db_rejects_non_hub_model_and_non_object_config(self):
        view = AddVectorDBColumnView()
        for bad_cfg in (
            {"embedding_config": {"type": "huggingface", "model": "/srv/model"}},
            {"embedding_config": "not-a-dict"},
        ):
            # The row's cell gets the refusal; no embedding model is loaded.
            with patch(
                "model_hub.views.develop_dataset.model_manager.get_embeddings"
            ) as embed:
                answer = view._query_vector_db("hello", bad_cfg, str(uuid4()))
            assert answer == "Invalid embedding_config"
            embed.assert_not_called()


class TestChoiceEvalDashboardAggregations:
    def test_choice_output_type_uses_distinct_count_and_runs_before_eval_aggregations(
        self,
    ):
        builder = DashboardQueryBuilder(
            {"organization_id": str(uuid4()), "workspace_id": str(uuid4())}
        )
        metric = {"name": "choice_eval", "output_type": "CHOICES"}

        def query(aggregation):
            sql, _ = builder._build_eval_metric_query(
                metric, aggregation, "toStartOfDay", [], {}
            )
            return sql

        with patch.object(
            builder, "_resolve_eval_template_identity", return_value=str(uuid4())
        ):
            sql_distinct = query("count_distinct")
            sql_pass_rate = query("pass_rate")

        assert "uniqExactIf(e.eval_output_str, e.eval_output_str != '')" in sql_distinct
        # A choice output has no pass/fail verdict: every other aggregation counts.
        assert "count() AS value" in sql_pass_rate
