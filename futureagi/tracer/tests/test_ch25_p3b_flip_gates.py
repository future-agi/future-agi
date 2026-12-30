"""P3b step2 (THE FLIP) acceptance gates — PG-write correctness.

Exercises the REAL ingest stamp logic with the ClickHouse client FAKED, so these
assert pure-PG column state / failure-injection (no ch_rehearsal dependency):

  • Gate G (PG parts): a freshly-ingested net-new user+session carries the
    DETERMINISTIC end_user_id / trace_session_id stamped into the PG FK COLUMNS.
  • STAMP: those populated columns make `filter(session_id__in=[ts_id])` /
    `filter(end_user_id__in=[eu_id])` return the net-new rows (the §FK-COLUMN-reads
    protection the migration relies on).
  • §11.1a sentinel: user_id_type=None → the `or ''` sentinel id (the same id the
    committed read-side remap/end_users expects).
  • E (dual-write best-effort): a failing CH client on the curated mirror does NOT
    break ingestion (PG span still created, no raise) — forced through on_commit.
  • Bulk path: the riskiest setattr/bulk_update stamp (`session_id` attname →
    `session` field name) does not raise and persists the id.

The CH-span `trace_session_id == ts_id` sub-assertion of Gate G is NOT here — it
exists only via the `t.session_id` materialization join and is proven on
ch_rehearsal (Stage 2), not with CH mocked.

Plain pytest functions (NOT django.test.TestCase) so pytest-django fixtures
(`db`, `monkeypatch`, `observe_project`, `django_capture_on_commit_callbacks`)
compose cleanly; the on-commit capture fixture is what keeps the E gate
non-vacuous (the curated mirror runs in transaction.on_commit).
"""

from __future__ import annotations

import uuid

import pytest

from tracer.models.trace import Trace
from tracer.services.trajectdb.deterministic_id import (
    deterministic_end_user_id,
    deterministic_trace_session_id,
)


def _otel_span(
    *,
    project_name: str,
    trace_id: str,
    span_id: str,
    user_id: str | None = None,
    user_id_type: str | None = None,
    session_name: str | None = None,
    parent_id: str | None = None,
) -> dict:
    """Minimal OTel-span dict accepted by convert_otel_span_to_observation_span."""
    attributes: dict = {
        "fi.span.kind": "LLM",
        "input.value": "hello",
        "output.value": "world",
    }
    if user_id is not None:
        attributes["user.id"] = user_id
    if user_id_type is not None:
        attributes["user.id.type"] = user_id_type
    if session_name is not None:
        attributes["session.id"] = session_name
    return {
        "trace_id": trace_id,
        "span_id": span_id,
        "parent_id": parent_id,
        "name": "root-span",
        "start_time": 1_700_000_000_000_000_000,
        "end_time": 1_700_000_001_000_000_000,
        "attributes": attributes,
        "events": [],
        "status": "OK",
        "project_name": project_name,
        "project_type": "observe",
    }


class _FakeCHClient:
    """Records inserts; optionally raises on insert (E gate)."""

    def __init__(self, *, fail: bool = False):
        self.fail = fail
        self.inserts: list[tuple] = []

    def insert(self, table, rows, column_names=None):
        if self.fail:
            raise RuntimeError("forced CH outage")
        self.inserts.append((table, rows, column_names))

    def close(self):
        pass


def _ingest(project, org_id, workspace_id, capture, **kw):
    from tracer.utils.create_otel_span import create_single_otel_span

    data = _otel_span(project_name=project.name, **kw)
    with capture(execute=True):
        return create_single_otel_span(data, org_id, None, workspace_id=workspace_id)


# ── Gate G (PG) + STAMP ─────────────────────────────────────────────────────


# ── §11.1a sentinel ─────────────────────────────────────────────────────────


# ── E (dual-write best-effort) ──────────────────────────────────────────────


# ── Bulk path (the riskiest setattr/bulk_update edit) ───────────────────────
@pytest.mark.django_db
def test_bulk_resolve_ids_pure_and_deterministic(observe_project, organization):
    from tracer.utils.trace_ingestion import (
        _resolve_end_user_ids,
        _resolve_session_ids,
    )

    project = observe_project
    org_id = str(organization.id)
    session_name = f"bulk-sess-{uuid.uuid4().hex[:8]}"
    user_id = "bulk-user@futureagi.com"
    parsed = [
        {
            "session_name": session_name,
            "project": project,
            "end_user": {
                "user_id": user_id,
                "user_id_type": "email",
                "user_id_hash": "h",
                "metadata": {},
                "project": project,
            },
        }
    ]
    eu_map, eu_curated = _resolve_end_user_ids(parsed, org_id)
    ts_map, ts_curated = _resolve_session_ids(parsed)

    eu_id = deterministic_end_user_id(project.id, org_id, user_id, "email")
    ts_id = deterministic_trace_session_id(project.id, session_name)
    key = (user_id, org_id, str(project.id), "email")
    assert str(eu_map[key]) == str(eu_id)
    assert str(ts_map[(session_name, project.id)]) == str(ts_id)
    assert str(eu_curated[0].end_user_id) == str(eu_id)
    assert str(ts_curated[0].trace_session_id) == str(ts_id)
    assert eu_curated[0].user_id_type == "email"


@pytest.mark.django_db
def test_bulk_update_traces_stamps_session_id_without_error(observe_project):
    from tracer.utils.trace_ingestion import _bulk_update_traces

    project = observe_project
    trace = Trace.objects.create(project=project, name="bulk-trace")
    ts_id = deterministic_trace_session_id(project.id, "bulk-x")

    # The exact shape _prepare_trace_update_data builds: attname key, bare UUID.
    traces_to_update = {str(trace.id): {"session_id": ts_id}}
    all_traces = {trace.id: trace}

    # Must NOT raise (bare-UUID-to-.session ValueError / bulk_update field err).
    _bulk_update_traces(traces_to_update, all_traces, project.id)

    trace.refresh_from_db()
    assert str(trace.session_id) == str(ts_id), (trace.session_id, ts_id)


# ── Gate G (LANGFUSE path) — the third ingest path flips too ────────────────


def _sync_span_cost(project_name, model, prompt_tokens, org_id, workspace_id, capture):
    """The stored cost of a qualified span, and its fi.cost.kind."""
    from tracer.utils.create_otel_span import create_single_otel_span

    data = _otel_span(
        project_name=project_name,
        trace_id=uuid.uuid4().hex,
        span_id=uuid.uuid4().hex,
    )
    data["attributes"].update(
        {
            "fi.normalization.profile": "synthetic",
            "llm.model_name": model,
            "llm.token_count.prompt": prompt_tokens,
        }
    )
    with capture(execute=True):
        span = create_single_otel_span(
            data, org_id, user_id=None, workspace_id=workspace_id
        )
    span.refresh_from_db()
    return span.cost, span.span_attributes.get("fi.cost.kind")


