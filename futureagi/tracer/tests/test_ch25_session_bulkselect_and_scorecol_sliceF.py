"""Compare session selection and annotation columns on owned PG and CH rows."""

from __future__ import annotations

import uuid

import pytest

# Initialize the task module before importing services with circular dependencies.
import model_hub.tasks  # noqa: F401
from tracer.tests.owned_session_db import owned_session_db  # noqa: F401
from tracer.tests.owned_session_history import (
    BASELINE_REMAP,
    BASELINE_SPANS,
    BASELINE_TRACE_SESSIONS,
    HIST_FIRST_SEEN,
    HIST_OLD_ID,
    HIST_ORG_ID,
    HIST_PROJECT_ID,
    HIST_USER_ID,
    owned_history,  # noqa: F401
)
from tracer.tests.owned_session_rows import (
    _count,
    _delete_sync,
    _insert_remap,
    _insert_session,
    _insert_span,
)


def _assert_history_counts(client):
    for table, expected in (
        ("trace_sessions", BASELINE_TRACE_SESSIONS),
        ("trace_session_id_remap", BASELINE_REMAP),
        ("spans", BASELINE_SPANS),
    ):
        assert _count(client, f"SELECT count() FROM {table} FINAL") == expected


def _historical_bulkselect_ids():
    """PG selection requires both a session row and a span on a trace in that session."""
    from tracer.models.observation_span import ObservationSpan
    from tracer.models.trace_session import TraceSession

    sessions = TraceSession.objects.filter(project_id=HIST_PROJECT_ID).values("id")
    return {
        str(sid)
        for sid in ObservationSpan.objects.filter(trace__session_id__in=sessions)
        .values_list("trace__session_id", flat=True)
        .distinct()
    }


def _resolve(org, *, cap=10_000, exclude_ids=None, workspace=None):
    from model_hub.services.bulk_selection import resolve_filtered_session_ids

    return resolve_filtered_session_ids(
        project_id=HIST_PROJECT_ID,
        filters=[],
        organization=org,
        cap=cap,
        exclude_ids=exclude_ids,
        workspace=workspace,
    )


def _historical_scorecol_rows(label):
    """PG reference scope: the annotator's session must exist in this project."""
    from model_hub.models.score import Score
    from tracer.models.trace_session import TraceSession

    rows = (
        Score.objects.filter(
            label_id=label.id,
            trace_session_id__isnull=False,
            deleted=False,
            trace_session_id__in=TraceSession.objects.filter(
                project_id=HIST_PROJECT_ID
            ).values("id"),
        )
        .values_list("label_id", "annotator_id")
        .distinct()
    )
    return {(str(lid), str(aid)) for lid, aid in rows}


def _scorecol_rows(label):
    from tracer.views.trace_session import TraceSessionView

    (config,) = TraceSessionView._build_score_column_config(
        [label], project_id=HIST_PROJECT_ID
    )
    return {(config["id"], aid) for aid in config["annotators"] or {}}


@pytest.mark.integration
class TestSessionBulkSelectAndScoreCol:
    @pytest.fixture
    def ch_sessions(self, owned_history):  # noqa: F811
        from accounts.models.organization import Organization

        client = owned_history
        org = Organization.objects.get(pk=HIST_ORG_ID)
        other_project = str(uuid.uuid4())
        old, alias, new, foreign = (str(uuid.uuid4()) for _ in range(4))
        rows = [
            (HIST_PROJECT_ID, old, "shared-external"),
            (HIST_PROJECT_ID, alias, "shared-external"),
            (HIST_PROJECT_ID, new, "new-session"),
            (other_project, foreign, "foreign-session"),
        ]
        _assert_history_counts(client)
        try:
            _insert_remap(client, old, alias, HIST_FIRST_SEEN)
            for project, sid, external in rows:
                _insert_session(client, project, sid, external, HIST_FIRST_SEEN)
                # Only the alias has a span; selecting old requires resolving the remap.
                if sid != old:
                    _insert_span(client, project, sid, start_time=HIST_FIRST_SEEN)
            yield {
                "org": org,
                "strad_old": old,
                "strad_new": alias,
                "netnew_id": new,
                "netnew_other": foreign,
            }
        finally:
            ids = {"ids": tuple(sid for _, sid, _ in rows)}
            _delete_sync(client, "trace_sessions", "trace_session_id IN %(ids)s", ids)
            _delete_sync(
                client, "trace_session_id_remap", "old_id = %(sid)s", {"sid": old}
            )
            _delete_sync(client, "spans", "trace_session_id IN %(ids)s", ids)
            _assert_history_counts(client)

    def test_bulkselect_includes_session_without_pg_row(self, ch_sessions):
        sid = ch_sessions["netnew_id"]
        assert sid not in _historical_bulkselect_ids()
        assert sid in _resolve(ch_sessions["org"]).ids

    def test_bulkselect_straddler_counted_once(self, ch_sessions):
        ids = _resolve(ch_sessions["org"]).ids
        assert ids.count(ch_sessions["strad_old"]) == 1
        assert ch_sessions["strad_new"] not in ids

    def test_bulkselect_wrong_project_excluded(self, ch_sessions):
        assert ch_sessions["netnew_other"] not in _resolve(ch_sessions["org"]).ids

    def test_bulkselect_historical_parity(self, ch_sessions):
        historical = _historical_bulkselect_ids()
        current = _resolve(ch_sessions["org"]).ids
        assert HIST_OLD_ID in historical
        assert HIST_OLD_ID in current
        assert historical.issubset(current)

    def test_bulkselect_exclude_ids_drops_netnew(self, ch_sessions):
        ids = _resolve(ch_sessions["org"], exclude_ids={ch_sessions["netnew_id"]}).ids
        assert ch_sessions["netnew_id"] not in ids
        assert ch_sessions["strad_old"] in ids

    def test_bulkselect_cap_truncates(self, ch_sessions):
        result = _resolve(ch_sessions["org"], cap=1)
        assert result.truncated is True
        assert len(result.ids) == 1
        assert result.total_matching == 2  # cap + 1 sentinel

    def test_bulkselect_wrong_org_raises_does_not_exist(self, ch_sessions):
        from accounts.models.organization import Organization
        from tracer.models.project import Project

        (other_org,) = Organization._base_manager.bulk_create(
            [Organization(name="Other owner")]
        )
        with pytest.raises(Project.DoesNotExist):
            _resolve(other_org)

    def test_bulkselect_workspace_mismatch_returns_empty(self, ch_sessions):
        result = _resolve(ch_sessions["org"], workspace=uuid.uuid4())
        assert result.ids == []
        assert result.total_matching == 0
        assert result.truncated is False

    @pytest.fixture
    def pg_netnew_score(self, owned_history):  # noqa: F811
        """Distinct annotators score one PG-backed session and one soft session ID."""
        from django.db import transaction

        from accounts.models.user import User
        from model_hub.models.develop_annotations import AnnotationsLabels
        from model_hub.models.score import Score

        new_session = uuid.uuid4()
        with transaction.atomic():
            (annotator,) = User._base_manager.bulk_create(
                [
                    User(
                        email="annotator@example.invalid",
                        name="Annotator",
                        organization_id=HIST_ORG_ID,
                    )
                ]
            )
            (label,) = AnnotationsLabels._base_manager.bulk_create(
                [
                    AnnotationsLabels(
                        name="Rating",
                        type="thumbs_up_down",
                        project_id=HIST_PROJECT_ID,
                        organization_id=HIST_ORG_ID,
                    )
                ]
            )
            # Bulk insert without score publication hooks. Score.project is a DevelopAI
            # FK; tracer-side scores deliberately leave it NULL.
            _, new_score = Score._base_manager.bulk_create(
                [
                    Score(
                        source_type="trace_session",
                        label=label,
                        organization_id=HIST_ORG_ID,
                        trace_session_id=session,
                        annotator_id=user,
                        value={"value": value},
                    )
                    for session, user, value in (
                        (HIST_OLD_ID, HIST_USER_ID, "up"),
                        (new_session, annotator.id, "down"),
                    )
                ]
            )
            try:
                yield label, str(annotator.id), new_score.id
            finally:
                transaction.set_rollback(True)
        assert Score._base_manager.filter(trace_session_id=new_session).count() == 0

    def test_scorecol_includes_annotator_without_pg_session(self, pg_netnew_score):
        label, annotator, _ = pg_netnew_score
        row = (str(label.id), annotator)
        assert row not in _historical_scorecol_rows(label)
        assert row in _scorecol_rows(label)

    def test_scorecol_historical_parity_and_no_overbroadening(self, pg_netnew_score):
        label, annotator, _ = pg_netnew_score
        historical_row = (str(label.id), HIST_USER_ID)
        new_row = (str(label.id), annotator)
        historical = _historical_scorecol_rows(label)
        current = _scorecol_rows(label)
        assert historical_row in historical
        assert historical_row in current
        assert current - {new_row} == historical
        assert current - historical == {new_row}

    def test_scorecol_project_id_scope_would_drop_nullproject_score(
        self, pg_netnew_score
    ):
        from model_hub.models.score import Score

        label, _, score_id = pg_netnew_score
        label_scores = Score.objects.filter(
            id=score_id,
            label_id=label.id,
            trace_session_id__isnull=False,
            deleted=False,
        )
        assert label_scores.exists()
        assert not label_scores.filter(project_id=HIST_PROJECT_ID).exists()
