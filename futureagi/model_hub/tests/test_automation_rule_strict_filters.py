"""Tests for fail-loud strict filter translation in automation rule dispatch."""

from __future__ import annotations

import uuid
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from model_hub.models.ai_model import AIModel
from model_hub.models.annotation_queues import (
    AnnotationQueue,
    AutomationRule,
    QueueItem,
)
from model_hub.models.choices import QueueItemSourceType
from model_hub.services.bulk_selection import (
    resolve_filtered_span_ids,
    resolve_filtered_trace_ids,
)
from model_hub.utils.annotation_queue_helpers import evaluate_rule
from tracer.models.project import Project
from tracer.services.clickhouse.query_builders.filters import (
    ClickHouseFilterBuilder,
    FilterTranslationError,
)
from tracer.services.clickhouse.v2.query_builders.filters import (
    ClickHouseFilterBuilderV2,
)

UNSUPPORTED_FILTER = {
    "column_id": "nonexistent_custom_column",
    "filter_config": {
        "col_type": "ANNOTATION",
        "filter_type": "annotator",
        "filter_op": "equals",
        "filter_value": "not-a-valid-uuid",
    },
}

NO_EVAL_FILTER = {
    "column_id": "has_eval",
    "filter_config": {
        "filter_type": "boolean",
        "filter_op": "equals",
        "filter_value": False,
    },
}


class TestStrictFilterTranslation:
    @pytest.mark.parametrize(
        "builder_cls", [ClickHouseFilterBuilder, ClickHouseFilterBuilderV2]
    )
    def test_untranslatable_clause_raises_in_strict_mode_and_preserves_nonstrict_sql(
        self, builder_cls
    ):
        fb = builder_cls(table="spans")

        # Default non-strict mode preserves legacy fail-closed SQL binding
        # rather than silently dropping the annotator filter clause.
        where, params = fb.translate([UNSUPPORTED_FILTER])
        assert "toUUID(" in where
        assert "not-a-valid-uuid" in params.values()

        with pytest.raises(FilterTranslationError) as exc_info:
            fb.translate([UNSUPPORTED_FILTER], strict=True)

        assert exc_info.value.column_id == "nonexistent_custom_column"
        assert "nonexistent_custom_column" in str(exc_info.value)

    @pytest.mark.parametrize(
        "builder_cls", [ClickHouseFilterBuilder, ClickHouseFilterBuilderV2]
    )
    def test_mixed_valid_and_invalid_uuid_list_raises_in_strict_mode(self, builder_cls):
        fb = builder_cls(table="spans")
        valid_uid = str(uuid.uuid4())
        mixed_filter = {
            "column_id": "nonexistent_custom_column",
            "filter_config": {
                "col_type": "ANNOTATION",
                "filter_type": "annotator",
                "filter_op": "in",
                "filter_value": [valid_uid, "junk"],
            },
        }

        # Non-strict mode keeps both values in toUUID(...) so ClickHouse
        # rejects the query rather than silently narrowing the list.
        where, params = fb.translate([mixed_filter])
        assert "toUUID(" in where
        assert valid_uid in params.values()
        assert "junk" in params.values()

        with pytest.raises(FilterTranslationError) as exc_info:
            fb.translate([mixed_filter], strict=True)

        assert exc_info.value.column_id == "nonexistent_custom_column"

    def test_missing_filter_config_raises_in_strict_mode(self):
        fb = ClickHouseFilterBuilder(table="spans")
        broken = {"column_id": "status", "filter_config": {}}

        with pytest.raises(FilterTranslationError) as exc_info:
            fb.translate([broken], strict=True)

        assert "status" in str(exc_info.value)

    def test_valid_filter_with_datetime_clause_passes_strict_mode(self):
        fb = ClickHouseFilterBuilderV2(table="spans")
        filters = [
            {
                "column_id": "created_at",
                "filter_config": {
                    "col_type": "SYSTEM_METRIC",
                    "filter_type": "datetime",
                    "filter_op": "gte",
                    "filter_value": "2026-01-01T00:00:00Z",
                },
            },
            {
                "column_id": "status",
                "filter_config": {
                    "col_type": "SYSTEM_METRIC",
                    "filter_type": "text",
                    "filter_op": "equals",
                    "filter_value": "OK",
                },
            },
        ]

        where, params = fb.translate(filters, strict=True)
        assert where
        assert params


@pytest.mark.django_db
class TestAutomationRuleStrictDispatch:
    def _project(self, organization, workspace):
        return Project.objects.create(
            name="Strict Filter Project",
            organization=organization,
            workspace=workspace,
            model_type=AIModel.ModelTypes.GENERATIVE_LLM,
            trace_type="observe",
        )

    def test_resolve_filtered_trace_ids_refuses_untranslatable_filter_before_ch(
        self, organization, workspace
    ):
        project = self._project(organization, workspace)
        with (
            patch(
                "model_hub.services.bulk_selection._read_bounded_bulk_page"
            ) as ch_read,
            pytest.raises(FilterTranslationError, match="nonexistent_custom_column"),
        ):
            resolve_filtered_trace_ids(
                project_id=project.id,
                filters=[UNSUPPORTED_FILTER],
                organization=organization,
                workspace=workspace,
                strict_filters=True,
            )

        ch_read.assert_not_called()

    def test_resolve_filtered_span_ids_refuses_untranslatable_filter_before_ch(
        self, organization, workspace
    ):
        project = self._project(organization, workspace)
        with (
            patch(
                "model_hub.services.bulk_selection._read_bounded_bulk_page"
            ) as ch_read,
            pytest.raises(FilterTranslationError, match="nonexistent_custom_column"),
        ):
            resolve_filtered_span_ids(
                project_id=project.id,
                filters=[UNSUPPORTED_FILTER],
                organization=organization,
                workspace=workspace,
                strict_filters=True,
            )

        ch_read.assert_not_called()

    @pytest.mark.parametrize(
        "resolver",
        [resolve_filtered_trace_ids, resolve_filtered_span_ids],
        ids=["trace", "span"],
    )
    def test_no_eval_filter_passes_strict_mode_and_is_read(
        self, organization, workspace, resolver
    ):
        project = self._project(organization, workspace)
        with patch(
            "model_hub.services.bulk_selection._read_bounded_bulk_page",
            return_value=SimpleNamespace(rows=[], has_more=False),
        ) as ch_read:
            result = resolver(
                project_id=project.id,
                filters=[NO_EVAL_FILTER],
                organization=organization,
                workspace=workspace,
                strict_filters=True,
            )

        ch_read.assert_called_once()
        assert NO_EVAL_FILTER in ch_read.call_args.kwargs["filters"]
        assert result.total_matching == 0

    @pytest.mark.parametrize(
        "source_type",
        [
            QueueItemSourceType.TRACE.value,
            QueueItemSourceType.OBSERVATION_SPAN.value,
            QueueItemSourceType.TRACE_SESSION.value,
        ],
    )
    def test_evaluate_rule_dispatches_nothing_and_returns_clause_error(
        self, organization, workspace, user, source_type
    ):
        project = self._project(organization, workspace)
        queue = AnnotationQueue.objects.create(
            name="Strict Filter Queue",
            organization=organization,
            workspace=workspace,
            project=project,
            created_by=user,
        )
        rule = AutomationRule.objects.create(
            name="Strict Filter Rule",
            queue=queue,
            organization=organization,
            enabled=True,
            source_type=source_type,
            conditions={
                "mode": "filter",
                "project_id": str(project.id),
                "filters": [UNSUPPORTED_FILTER],
            },
            created_by=user,
        )

        with (
            patch(
                "model_hub.services.bulk_selection._read_bounded_bulk_page"
            ) as ch_read,
            patch(
                "model_hub.utils.annotation_queue_helpers._add_source_ids_to_queue"
            ) as add_spy,
        ):
            result = evaluate_rule(rule, user=user)

        ch_read.assert_not_called()
        add_spy.assert_not_called()
        assert result["matched"] == 0
        assert result["added"] == 0
        assert result["duplicates"] == 0
        assert (
            result["error"]
            == "One or more filter conditions are unsupported or invalid."
        )
        assert "col_type" not in result["error"]
        assert QueueItem.objects.filter(queue=queue).count() == 0

    def test_evaluate_rule_voice_call_trace_dispatches_nothing_and_returns_clause_error(
        self, organization, workspace, user
    ):
        project = self._project(organization, workspace)
        queue = AnnotationQueue.objects.create(
            name="Voice Strict Filter Queue",
            organization=organization,
            workspace=workspace,
            project=project,
            created_by=user,
        )
        rule = AutomationRule.objects.create(
            name="Voice Strict Filter Rule",
            queue=queue,
            organization=organization,
            enabled=True,
            source_type=QueueItemSourceType.TRACE.value,
            conditions={
                "mode": "filter",
                "project_id": str(project.id),
                "is_voice_call": True,
                "filters": [UNSUPPORTED_FILTER],
            },
            created_by=user,
        )

        with (
            patch(
                "model_hub.services.bulk_selection._read_bounded_bulk_page"
            ) as ch_read,
            patch(
                "model_hub.utils.annotation_queue_helpers._add_source_ids_to_queue"
            ) as add_spy,
        ):
            result = evaluate_rule(rule, user=user)

        ch_read.assert_not_called()
        add_spy.assert_not_called()
        assert result["matched"] == 0
        assert result["added"] == 0
        assert result["duplicates"] == 0
        assert (
            result["error"]
            == "One or more filter conditions are unsupported or invalid."
        )
        assert QueueItem.objects.filter(queue=queue).count() == 0
