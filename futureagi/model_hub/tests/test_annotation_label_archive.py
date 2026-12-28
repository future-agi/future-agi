"""Tests for annotation_label_archive service and restore_label_cascade_scores."""

from __future__ import annotations

import io
import uuid

import pytest
from django.core.management import call_command
from django.db import connection, models
from django.test import override_settings
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from accounts.models.workspace import Workspace
from model_hub.models.annotation_queues import (
    AnnotationQueue,
    QueueItem,
    QueueItemSourceType,
)
from model_hub.models.choices import AnnotationTypeChoices
from model_hub.models.develop_annotations import AnnotationsLabels
from model_hub.models.score import Score
from model_hub.services.annotation_label_archive import archive_label
from tfc.middleware.workspace_context import workspace_context


@pytest.mark.django_db
class TestArchiveLabelService:
    def test_archives_label_under_different_workspace_context(
        self, organization, workspace, user
    ):
        other_ws = Workspace.objects.create(
            name=f"Other WS {uuid.uuid4().hex[:8]}",
            organization=organization,
            is_active=True,
            created_by=user,
        )
        label = AnnotationsLabels.objects.create(
            name=f"Cross WS Label {uuid.uuid4().hex[:8]}",
            type=AnnotationTypeChoices.TEXT.value,
            organization=organization,
            workspace=workspace,
        )

        with workspace_context(other_ws, organization=organization, user=user):
            archive_label(label)

        refreshed = models.QuerySet(model=AnnotationsLabels).get(pk=label.pk)
        assert refreshed.deleted is True
        assert refreshed.deleted_at is not None

    def test_acquires_pg_response_writer_before_label_row_lock(
        self, organization, workspace
    ):
        label = AnnotationsLabels.objects.create(
            name=f"Lock Order Label {uuid.uuid4().hex[:8]}",
            type=AnnotationTypeChoices.TEXT.value,
            organization=organization,
            workspace=workspace,
        )

        with (
            override_settings(FI_SESSIONS_PG_REVISIONS_ENABLED=True),
            CaptureQueriesContext(connection) as ctx,
        ):
            archive_label(label)

        sqls = [q["sql"] for q in ctx.captured_queries]
        advisory_idx = next(
            (i for i, sql in enumerate(sqls) if "pg_advisory_xact_lock" in sql),
            None,
        )
        label_table = AnnotationsLabels._meta.db_table
        lock_idx = next(
            (
                i
                for i, sql in enumerate(sqls)
                if "FOR NO KEY UPDATE" in sql and label_table in sql.lower()
            ),
            None,
        )
        assert advisory_idx is not None
        assert lock_idx is not None
        assert advisory_idx < lock_idx

    def test_stale_caller_instance_preserves_concurrent_rename(
        self, organization, workspace
    ):
        label = AnnotationsLabels.objects.create(
            name=f"Original Name {uuid.uuid4().hex[:8]}",
            type=AnnotationTypeChoices.TEXT.value,
            organization=organization,
            workspace=workspace,
        )
        stale = AnnotationsLabels.all_objects.get(pk=label.pk)

        renamed_name = f"Renamed Name {uuid.uuid4().hex[:8]}"
        fresh = AnnotationsLabels.all_objects.get(pk=label.pk)
        fresh.name = renamed_name
        fresh.save()

        archive_label(stale)

        refreshed = models.QuerySet(model=AnnotationsLabels).get(pk=label.pk)
        assert refreshed.deleted is True
        assert refreshed.name == renamed_name


@pytest.mark.django_db
class TestRestoreLabelCascadeScoresCommand:
    def _make_label(self, organization, workspace, prefix, *, deleted=True):
        label = AnnotationsLabels.objects.create(
            name=f"{prefix} {uuid.uuid4().hex[:8]}",
            type=AnnotationTypeChoices.THUMBS_UP_DOWN.value,
            organization=organization,
            workspace=workspace,
        )
        if deleted:
            label.delete()
        return label

    def _make_score(
        self,
        *,
        organization,
        workspace,
        user,
        label,
        span_id,
        deleted=True,
        deleted_at=None,
        queue_item=None,
    ):
        score = Score.all_objects.create(
            source_type=QueueItemSourceType.OBSERVATION_SPAN.value,
            observation_span_id=span_id,
            label=label,
            value={"value": "up"},
            annotator=user,
            organization=organization,
            workspace=workspace,
            queue_item=queue_item,
            deleted=deleted,
            deleted_at=deleted_at,
        )
        return score

    def test_report_default_and_selective_apply_with_conflict_fallback(
        self, organization, workspace, user
    ):
        archived_target = self._make_label(
            organization, workspace, "Archived Target", deleted=True
        )
        archived_other = self._make_label(
            organization, workspace, "Archived Other", deleted=True
        )
        archived_reused = self._make_label(
            organization, workspace, "Archived Reused", deleted=True
        )
        live_label = self._make_label(
            organization, workspace, "Live Label", deleted=False
        )

        queue = AnnotationQueue.objects.create(
            name=f"Q {uuid.uuid4().hex[:8]}",
            organization=organization,
            workspace=workspace,
        )
        deleted_qi = QueueItem.objects.create(
            queue=queue,
            source_type=QueueItemSourceType.OBSERVATION_SPAN.value,
            observation_span_id=uuid.uuid4(),
            organization=organization,
            workspace=workspace,
            deleted=True,
            deleted_at=timezone.now(),
        )

        span_a = uuid.uuid4()
        span_dup = uuid.uuid4()
        # Restorable candidate on archived_target
        s_restore = self._make_score(
            organization=organization,
            workspace=workspace,
            user=user,
            label=archived_target,
            span_id=span_a,
            deleted=True,
            deleted_at=None,
        )
        # Explicit delete (deleted_at set) -> must stay deleted
        s_explicit = self._make_score(
            organization=organization,
            workspace=workspace,
            user=user,
            label=archived_target,
            span_id=uuid.uuid4(),
            deleted=True,
            deleted_at=timezone.now(),
        )
        # Cascade score whose queue item was deleted -> must stay deleted
        s_deleted_qi = self._make_score(
            organization=organization,
            workspace=workspace,
            user=user,
            label=archived_target,
            span_id=uuid.uuid4(),
            deleted=True,
            deleted_at=None,
            queue_item=deleted_qi,
        )
        active_qi = QueueItem.objects.create(
            queue=queue,
            source_type=QueueItemSourceType.OBSERVATION_SPAN.value,
            observation_span_id=span_dup,
            organization=organization,
            workspace=workspace,
            deleted=False,
        )
        # Two cascade rows sharing (source, label, annotator, active queue_item) ->
        # forces IntegrityError fallback: one restored, one left deleted.
        s_dup_1 = self._make_score(
            organization=organization,
            workspace=workspace,
            user=user,
            label=archived_target,
            span_id=span_dup,
            deleted=True,
            deleted_at=None,
            queue_item=active_qi,
        )
        s_dup_2 = self._make_score(
            organization=organization,
            workspace=workspace,
            user=user,
            label=archived_target,
            span_id=span_dup,
            deleted=True,
            deleted_at=None,
            queue_item=active_qi,
        )
        # Unmentioned archived label -> must stay untouched
        s_other = self._make_score(
            organization=organization,
            workspace=workspace,
            user=user,
            label=archived_other,
            span_id=uuid.uuid4(),
            deleted=True,
            deleted_at=None,
        )
        # Re-used archived label (has a live score + cascade score) -> refused
        self._make_score(
            organization=organization,
            workspace=workspace,
            user=user,
            label=archived_reused,
            span_id=uuid.uuid4(),
            deleted=False,
            deleted_at=None,
        )
        s_reused_cascade = self._make_score(
            organization=organization,
            workspace=workspace,
            user=user,
            label=archived_reused,
            span_id=uuid.uuid4(),
            deleted=True,
            deleted_at=None,
        )
        # Live label with old cascade score -> report-only & refused
        s_live_cascade = self._make_score(
            organization=organization,
            workspace=workspace,
            user=user,
            label=live_label,
            span_id=uuid.uuid4(),
            deleted=True,
            deleted_at=None,
        )

        # 1) Default run: report-only, writes nothing
        out = io.StringIO()
        call_command("restore_label_cascade_scores", stdout=out)
        report = out.getvalue()
        assert str(archived_target.pk) in report
        assert "excluded_queue_item=1" in report
        assert "reused=True" in report
        assert str(live_label.pk) in report
        s_restore.refresh_from_db()
        assert s_restore.deleted is True

        # 2) Selective --apply on target, reused, and live labels
        apply_out = io.StringIO()
        apply_err = io.StringIO()
        call_command(
            "restore_label_cascade_scores",
            "--apply",
            "--label",
            str(archived_target.pk),
            "--label",
            str(archived_reused.pk),
            "--label",
            str(live_label.pk),
            stdout=apply_out,
            stderr=apply_err,
        )
        out_text = apply_out.getvalue()
        err_text = apply_err.getvalue()
        assert f"label={archived_target.pk} restored=2" in out_text
        assert "left_deleted=1" in out_text
        assert str(archived_reused.pk) in err_text
        assert str(live_label.pk) in err_text

        s_restore.refresh_from_db()
        s_explicit.refresh_from_db()
        s_deleted_qi.refresh_from_db()
        s_dup_1.refresh_from_db()
        s_dup_2.refresh_from_db()
        s_other.refresh_from_db()
        s_reused_cascade.refresh_from_db()
        s_live_cascade.refresh_from_db()

        assert s_restore.deleted is False
        assert s_explicit.deleted is True
        assert s_deleted_qi.deleted is True
        assert sorted([s_dup_1.deleted, s_dup_2.deleted]) == [False, True]
        assert s_other.deleted is True
        assert s_reused_cascade.deleted is True
        assert s_live_cascade.deleted is True
