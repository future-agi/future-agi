"""Pre-cutover session represented in both pytest's PG database and the owned CH database."""

from datetime import UTC, datetime, timedelta

import pytest

from tracer.services.clickhouse.v2.deterministic_id import (
    deterministic_trace_session_id,
)

HIST_ORG_ID = "00000000-0000-4000-8000-000000000001"
HIST_USER_ID = "00000000-0000-4000-8000-000000000002"
HIST_WORKSPACE_ID = "00000000-0000-4000-8000-000000000003"
HIST_PROJECT_ID = "00000000-0000-4000-8000-000000000004"
HIST_OLD_ID = "00000000-0000-4000-8000-000000000005"
HIST_EXTERNAL = "owned-history-session"
HIST_NEW_ID = str(deterministic_trace_session_id(HIST_PROJECT_ID, HIST_EXTERNAL))
HIST_FIRST_SEEN = datetime(2025, 1, 1, tzinfo=UTC)
HIST_TRACE_INPUT_SUBSTR = "first-owned-request"

# Insert the *later* root first; insertion order and ascending trace ID both
# disagree with the root start time used by the session context resolver.
_ROOTS = (
    (
        "00000000-0000-4000-8000-000000000006",
        "00000000-0000-4000-8000-000000000008",
        HIST_FIRST_SEEN + timedelta(seconds=5),
        "second-owned-request",
    ),
    (
        "00000000-0000-4000-8000-000000000007",
        "00000000-0000-4000-8000-000000000009",
        HIST_FIRST_SEEN,
        HIST_TRACE_INPUT_SUBSTR,
    ),
)
HIST_TRACE_IDS = frozenset(trace_id for trace_id, *_ in _ROOTS)
HIST_TRACE_COUNT = len(_ROOTS)
# Replace the old 3 curated sessions / 3 remaps / 691 spans teardown guard
# with the exact rows this seed inserts: 1 survivor, 1 remap, 1 span per root.
BASELINE_TRACE_SESSIONS = 1
BASELINE_REMAP = 1
BASELINE_SPANS = len(_ROOTS)


@pytest.fixture
def owned_history(owned_session_db, db):
    """Seed one historical survivor (no PG overlay); the parent fixtures own cleanup."""
    from accounts.models import Organization, User, Workspace
    from tracer.models.observation_span import ObservationSpan
    from tracer.models.project import Project
    from tracer.models.trace import Trace
    from tracer.models.trace_session import TraceSession

    # Bulk insert through Django's plain base manager to bypass application save
    # methods, signal receivers, and publication-aware managers. This is history,
    # not live ingestion.
    def insert_pg(model, **fields):
        model._base_manager.bulk_create([model(**fields)])

    insert_pg(
        Organization, id=HIST_ORG_ID, name="owned-history", display_name="Owned history"
    )
    insert_pg(
        User,
        id=HIST_USER_ID,
        email="owned-history-owner@example.invalid",
        name="Owner",
        organization_id=HIST_ORG_ID,
    )
    insert_pg(
        Workspace,
        id=HIST_WORKSPACE_ID,
        name="owned-history",
        display_name="Owned history",
        organization_id=HIST_ORG_ID,
        created_by_id=HIST_USER_ID,
    )
    insert_pg(
        Project,
        id=HIST_PROJECT_ID,
        organization_id=HIST_ORG_ID,
        workspace_id=HIST_WORKSPACE_ID,
        name="owned-history",
        trace_type="observe",
        model_type="GenerativeLLM",
    )
    insert_pg(
        TraceSession, id=HIST_OLD_ID, project_id=HIST_PROJECT_ID, name=HIST_EXTERNAL
    )
    for trace_id, span_id, start, payload in _ROOTS:
        insert_pg(
            Trace,
            id=trace_id,
            project_id=HIST_PROJECT_ID,
            session_id=HIST_OLD_ID,
            input=payload,
        )
        insert_pg(
            ObservationSpan,
            id=span_id,
            project_id=HIST_PROJECT_ID,
            org_id=HIST_ORG_ID,
            trace_id=trace_id,
            start_time=start,
            observation_type="agent",
            name="owned-root",
            input=payload,
        )

    client = owned_session_db
    client.insert(
        "trace_sessions",
        [
            (
                HIST_PROJECT_ID,
                HIST_OLD_ID,
                HIST_EXTERNAL,
                HIST_FIRST_SEEN,
                HIST_FIRST_SEEN,
            )
        ],
        column_names=[
            "project_id",
            "trace_session_id",
            "external_session_id",
            "first_seen",
            "version",
        ],
    )
    client.insert(
        "trace_session_id_remap",
        [(HIST_OLD_ID, HIST_NEW_ID, HIST_FIRST_SEEN)],
        column_names=["old_id", "new_id", "version"],
    )
    client.insert(
        "spans",
        [
            (
                HIST_PROJECT_ID,
                "agent",
                start,
                trace_id,
                span_id,
                "owned-root",
                HIST_OLD_ID,
                payload,
            )
            for trace_id, span_id, start, payload in _ROOTS
        ],
        column_names=[
            "project_id",
            "observation_type",
            "start_time",
            "trace_id",
            "id",
            "name",
            "trace_session_id",
            "input",
        ],
    )
    return client
