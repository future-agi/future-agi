from contextlib import nullcontext
from types import SimpleNamespace
from unittest.mock import MagicMock

from tracer.views import trace_session as ts


def _chain_qs(result=None):
    qs = MagicMock()
    for name in (
        "select_for_update",
        "filter",
        "order_by",
        "values_list",
        "only",
        "update",
    ):
        getattr(qs, name).return_value = qs
    qs.__iter__.return_value = iter(result or [])
    return qs


def test_soft_delete_schedules_attachment_sweep_on_commit_per_project(monkeypatch):
    sessions = [
        SimpleNamespace(pk="sess-1", project_id="proj-a"),
        SimpleNamespace(pk="sess-2", project_id="proj-b"),
    ]
    callbacks = []
    swept = []

    class _FakeTransaction:
        @staticmethod
        def atomic():
            return nullcontext()

        @staticmethod
        def on_commit(fn):
            callbacks.append(fn)

    projects = _chain_qs()
    projects.values_list.return_value = [("proj-a", "org-a"), ("proj-b", "org-b")]
    fake_project = SimpleNamespace(_base_manager=projects)
    fake_session = SimpleNamespace(no_workspace_objects=_chain_qs(sessions))
    fake_trace = SimpleNamespace(
        no_workspace_objects=_chain_qs([]),
        _base_manager=_chain_qs([]),
    )
    fake_span = SimpleNamespace(
        no_workspace_objects=_chain_qs([]),
        _base_manager=_chain_qs([]),
    )
    fake_eval_logger = SimpleNamespace(no_workspace_objects=_chain_qs([]))

    monkeypatch.setattr(ts, "transaction", _FakeTransaction)
    monkeypatch.setattr(ts, "Project", fake_project)
    monkeypatch.setattr(ts, "TraceSession", fake_session)
    monkeypatch.setattr(ts, "Trace", fake_trace)
    monkeypatch.setattr(ts, "ObservationSpan", fake_span)
    monkeypatch.setattr(ts, "EvalLogger", fake_eval_logger)
    monkeypatch.setattr(ts, "soft_delete_eval_results", lambda *_a, **_kw: None)
    scores_retired = []

    def retire_scores(project_id, organization_id, session_ids, *, trace_ids):
        scores_retired.append((project_id, organization_id, session_ids))

    monkeypatch.setattr(ts, "_retire_session_scores", retire_scores)
    monkeypatch.setattr(
        "tracer.services.analysis_retention.retire_analysis_sources",
        lambda **_kw: None,
    )
    monkeypatch.setattr(
        "tracer.services.attachments.retention.tombstone_deleted_traces",
        lambda *_a, **_kw: None,
    )
    monkeypatch.setattr(
        "tracer.services.attachments.retention.run_deletion_hook",
        lambda fn, **kw: fn(**kw),
    )
    monkeypatch.setattr(
        "tracer.services.attachments.session_deletion.sweep_deleted_sessions",
        lambda *, project_id: swept.append(project_id),
    )
    monkeypatch.setattr(
        "tracer.services.clickhouse.v2.span_writer.retire_trace_spans_on_commit",
        lambda *_a, **_kw: None,
    )
    session_retired = []

    def retire_sessions(project_id, session_ids):
        session_retired.append((project_id, list(session_ids)))

    monkeypatch.setattr(
        "tracer.services.clickhouse.v2.span_writer.retire_session_spans_on_commit",
        retire_sessions,
    )

    ts._soft_delete_trace_session_tree(sessions)

    # Sweep must not run before the transaction commits.
    assert swept == []
    assert len(callbacks) == 2
    # The PG session path keeps only the flag-gated per-trace tombstones; the
    # session tombstone task belongs to the CH-only session delete.
    assert session_retired == []
    # Each project's scores by its own organization.
    assert scores_retired == [
        ("proj-a", "org-a", ["sess-1"]),
        ("proj-b", "org-b", ["sess-2"]),
    ]

    for cb in callbacks:
        cb()
    assert swept == ["proj-a", "proj-b"]
