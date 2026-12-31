"""Focused metadata contract for finite filter-value picker reads."""

from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4, uuid5

import pytest

from tracer.services.read_deadlines import ReadDeadlineExceeded
from tracer.services.trajectdb.client import get_trajectdb_client
from tracer.services.trajectdb.filter_value_reads import (
    FILTER_VALUE_CURSOR_INITIAL_SEGMENT,
    FILTER_VALUE_CURSOR_MIN_SEGMENT,
    FILTER_VALUE_READ_TIMEOUT_MS,
    SYSTEM_FILTER_VALUE_METRICS,
    FilterValueRead,
    _value_digest,
    read_end_user_filter_value_cursor_page,
    read_session_filter_value_cursor_page,
    read_span_system_filter_value_cursor_page,
    read_span_system_filter_values,
)
from tracer.services.trajectdb.query_builders.why_events import from_ns
from tracer.services.trajectdb.query_service import TrajectDbQueryService
from tracer.services.trajectdb.span_reader import SESSION_REMAP
from tracer.services.trajectdb.writers.dimensions import (
    CuratedEndUser,
    CuratedSession,
    end_user_row,
    session_row,
    write_dimensions,
)
from tracer.tests._tdb_doubles import AnsweringClient, RecordingClient
from tracer.tests._tdb_seed import seed_spans

NOW = datetime(2026, 8, 1, 12, 0, tzinfo=UTC)
PROJECT_ID = "00000000-0000-4000-8000-000000000001"


def _values(*values):
    """An answer with these values, in the reader's one column."""
    return [{"val": value} for value in values]


def _answering(answer):
    client = AnsweringClient(answer)
    return client, TrajectDbQueryService(client)


def _span(project_id, **overrides):
    return {
        "id": uuid4().hex[:16],
        "project_id": project_id,
        "trace_id": str(uuid4()),
        "name": "root-name",
        "observation_type": "llm",
        "start_time": NOW - timedelta(seconds=1),
        "end_time": NOW,
        **overrides,
    }


@pytest.mark.integration
@pytest.mark.parametrize("cursor", [False, True])
@pytest.mark.parametrize("metric_name", ["name", "trace_name", "span_name"])
def test_trace_name_registry_alias_preserves_root_only_suggestions(cursor, metric_name):
    project = str(uuid4())
    seed_spans(
        [_span(project), _span(project, parent_span_id="root", name="child-name")]
    )
    assert metric_name in SYSTEM_FILTER_VALUE_METRICS
    if cursor:
        page = read_span_system_filter_value_cursor_page(
            None,
            project_ids=[project],
            metric_name=metric_name,
            page_size=10,
            window_start=NOW - timedelta(days=1),
            window_end=NOW,
        )
    else:
        page = read_span_system_filter_values(
            None, project_ids=[project], metric_name=metric_name, now=NOW
        )
    assert page.values == (
        ("child-name", "root-name") if metric_name == "span_name" else ("root-name",)
    )


def test_system_filter_values_use_the_reviewed_thirty_second_wall():
    assert FILTER_VALUE_READ_TIMEOUT_MS == 30_000


def _read(
    values: tuple[str, ...],
    *,
    complete: bool,
    error_code: str | None,
) -> FilterValueRead:
    return FilterValueRead(
        values,
        complete,
        error_code,
        NOW - timedelta(days=7),
        NOW,
    )


def test_filter_value_metadata_labels_only_usable_finite_caps_as_sampled():
    complete = _read(("one",), complete=True, error_code=None)
    sampled = _read(("one",), complete=False, error_code="sample_limit")
    empty_cap = _read((), complete=False, error_code="sample_limit")
    resource_failure = _read(
        ("one",),
        complete=False,
        error_code="read_budget_exceeded",
    )

    assert complete.metadata()["query_status"] == "complete"
    assert sampled.metadata()["query_status"] == "sampled"
    assert empty_cap.metadata()["query_status"] == "degraded"
    assert resource_failure.metadata()["query_status"] == "degraded"


@pytest.mark.integration
def test_system_filter_value_cap_produces_a_labelled_sample():
    project = str(uuid4())
    seed_spans([_span(project, model=model) for model in ("two", "one")])

    read = read_span_system_filter_values(
        None,
        project_ids=[project],
        metric_name="model",
        limit=1,
        now=NOW,
    )

    assert read.values == ("one",)
    assert read.has_more is True
    assert read.query_complete is False
    assert read.query_error_code == "sample_limit"
    assert read.metadata()["query_status"] == "sampled"


def test_non_cursor_system_values_consume_the_request_owned_property_deadline():
    class Deadline:
        calls = []

        def remaining_ms(self, per_query_cap_ms):
            self.calls.append(per_query_cap_ms)
            return 3_650

    deadline = Deadline()
    client, analytics = _answering(lambda _sql, _params: [])
    read_span_system_filter_values(
        analytics,
        project_ids=[PROJECT_ID],
        metric_name="ended_reason",
        deadline=deadline,
        now=NOW,
    )

    assert deadline.calls == [FILTER_VALUE_READ_TIMEOUT_MS]
    assert [options["timeout_seconds"] for options in client.options] == [3.65]


# One call of each kind, as its provider reports it: the picker offers the words
# the call list shows, not the provider's own.
_VOICE_CALLS = (
    {
        "provider": "retell",
        "span_attributes": {
            "raw_log": {
                "call_id": "provider-call-123",
                "call_status": "done",
                "direction": "inbound",
                "disconnection_reason": "user_hangup",
                "call_cost": {"combined_cost": 12.2},
            }
        },
    },
    {
        "provider": "vapi",
        "span_attributes": {
            "raw_log": {
                "id": "vapi-1",
                "status": "queued",
                "type": "outboundPhoneCall",
                "endedReason": "customer-ended-call",
                "cost": 0.5,
            }
        },
    },
    # No payload: what the span itself says.
    {
        "span_attributes": {
            "call.status": "no-answer",
            "call_type": "web",
            "ended_reason": "silence",
            "cost_breakdown.total": 0.25,
        }
    },
)


@pytest.mark.integration
@pytest.mark.parametrize(
    ("metric_name", "expected"),
    [
        ("call_status", ("completed", "in-progress", "not-connected")),
        ("cost_cents", ("12.2", "25", "50")),
        ("call_id", ("provider-call-123", "vapi-1")),
        ("call_type", ("inbound", "outbound", "web")),
        ("ended_reason", ("customer-ended-call", "silence", "user_hangup")),
    ],
)
def test_voice_system_suggestions_use_normalized_list_expressions(
    metric_name, expected
):
    project = str(uuid4())
    other = {
        "call.status": "failed",
        "call_type": "other",
        "ended_reason": "other",
        "combined_cost": 99,
        "raw_log": {"id": "other", "status": "ended"},
    }
    seed_spans(
        [
            *(
                _span(project, observation_type="conversation", **call)
                for call in _VOICE_CALLS
            ),
            # Neither a call nor its root.
            _span(project, span_attributes=other),
            _span(
                project,
                observation_type="conversation",
                parent_span_id="root",
                span_attributes=other,
            ),
        ]
    )

    read = read_span_system_filter_values(
        None, project_ids=[project], metric_name=metric_name, now=NOW
    )

    assert read.values == expected


def _user(project_id, name, **fields):
    return CuratedEndUser(
        project_id=project_id,
        end_user_id=uuid4(),
        organization_id=UUID(int=9),
        user_id=name,
        user_id_type=name,
        user_id_hash=name,
        **fields,
    )


@pytest.mark.integration
@pytest.mark.parametrize("column", ["user_id", "user_id_type", "user_id_hash"])
def test_end_user_values_use_exact_latest_state_keyset_pages(column):
    project = uuid4()
    renamed, deleted = _user(project, "aaron"), _user(project, "bea")
    write_dimensions(
        [
            *(_user(project, name) for name in ("carol", "alice", "bob", "bob")),
            renamed,
            deleted,
            _user(uuid4(), "another-project"),
        ]
    )
    later = 2**62
    get_trajectdb_client().insert_rows(
        "curated_end_users",
        [
            {
                **end_user_row(renamed, version_ns=later),
                "user_id": "dave",
                "user_id_type": "dave",
                "user_id_hash": "dave",
            },
            {**end_user_row(deleted, version_ns=later), "is_deleted": 1},
        ],
    )

    def page(after=None):
        return read_end_user_filter_value_cursor_page(
            None,
            project_ids=[project],
            source_column=column,
            page_size=2,
            value_after=after,
        )

    first = page()
    second = page(first.next_value_after)

    assert first.values == ("alice", "bob")
    assert first.has_more is True
    assert first.next_value_after == "bob"
    assert second.values == ("carol", "dave")
    assert second.has_more is False


@pytest.mark.integration
def test_end_user_hash_search_and_cursor_values_are_bound_parameters():
    project = uuid4()
    hostile = "' OR 1=1 --"
    write_dimensions([_user(project, name) for name in ("0", f"x{hostile}", "z")])
    client = RecordingClient()

    page = read_end_user_filter_value_cursor_page(
        TrajectDbQueryService(client),
        project_ids=[project],
        source_column="user_id_hash",
        page_size=1,
        search=hostile,
        value_after="'",
    )

    assert page.values == (f"x{hostile}",)
    assert page.has_more is False
    ((sql, params),) = client.calls
    assert hostile not in sql
    assert params["needle"] == f"%{hostile}%"
    assert params["after"] == "'"
    assert params["projects"] == [str(project)]


@pytest.mark.parametrize("column", ["metadata", "user_id_hash) FROM spans --"])
def test_end_user_value_reader_rejects_unapproved_columns_before_query(column):
    client, analytics = _answering(lambda _sql, _params: [])

    with pytest.raises(ValueError, match="unsupported end-user filter-value column"):
        read_end_user_filter_value_cursor_page(
            analytics, project_ids=[PROJECT_ID], source_column=column, page_size=1
        )
    assert client.calls == []


def test_end_user_cursor_consumes_the_request_owned_property_deadline():
    class Deadline:
        calls = []

        def remaining_ms(self, per_query_cap_ms):
            self.calls.append(per_query_cap_ms)
            return 3_750

    deadline = Deadline()
    client, analytics = _answering(lambda _sql, _params: [])
    read_end_user_filter_value_cursor_page(
        analytics,
        project_ids=[PROJECT_ID],
        source_column="user_id",
        page_size=2,
        deadline=deadline,
    )

    assert deadline.calls == [FILTER_VALUE_READ_TIMEOUT_MS]
    assert [options["timeout_seconds"] for options in client.options] == [3.75]


@pytest.mark.integration
def test_session_values_search_curated_labels_before_keyset_pagination():
    project = uuid4()
    prefix = uuid4().hex[:24]
    first_id, named, third, old, other_name, deleted = (
        UUID(f"{prefix}{number:08x}") for number in range(1, 7)
    )

    def session(session_id, name, project_id=project):
        return CuratedSession(project_id, session_id, name)

    write_dimensions(
        sessions=[
            session(first_id, "Customer-Session one"),
            # Found by the name it has in Postgres.
            session(named, "renamed-there"),
            session(third, "customer-session three"),
            # Migrated: the same session as the first one, which survives.
            session(old, "customer-session one"),
            session(other_name, "something else"),
            session(uuid4(), "customer-session", project_id=uuid4()),
        ]
    )
    client = get_trajectdb_client()
    client.insert_rows(
        "curated_trace_sessions",
        [
            session_row(
                session(deleted, "customer-session gone"), version_ns=1, deleted=True
            )
        ],
    )
    client.insert_rows(
        SESSION_REMAP,
        [
            {
                "old_id": str(member),
                "new_id": str(uuid5(first_id, "merged")),
                "project_id": str(project),
                "version": 1,
            }
            for member in (first_id, old)
        ],
    )

    def page(after=None):
        return read_session_filter_value_cursor_page(
            None,
            project_ids=[project],
            page_size=2,
            search="customer-session",
            value_after=after,
            overlay_session_ids=[named],
        )

    first = page()
    second = page(first.next_value_after)

    assert first.values == (str(first_id), str(named))
    assert first.has_more is True
    assert first.next_value_after == str(named)
    assert second.values == (str(third),)
    assert second.has_more is False


def test_system_values_cursor_exhausts_dense_slice_without_duplicates():
    def answer(_sql, params):
        rows = ["completed", "failed", "queued"]
        after = params.get("after")
        return _values(*(row for row in rows if after is None or row > after))

    _, analytics = _answering(answer)
    first = read_span_system_filter_value_cursor_page(
        analytics,
        project_ids=[PROJECT_ID],
        metric_name="status",
        page_size=2,
        window_start=NOW - FILTER_VALUE_CURSOR_INITIAL_SEGMENT,
        window_end=NOW,
    )
    second = read_span_system_filter_value_cursor_page(
        analytics,
        project_ids=[PROJECT_ID],
        metric_name="status",
        page_size=2,
        window_start=NOW - FILTER_VALUE_CURSOR_INITIAL_SEGMENT,
        window_end=NOW,
        segment_end=first.next_segment_end,
        segment_start=first.next_segment_start,
        value_after=first.next_value_after,
        seen_value_digests=first.seen_value_digests,
    )

    assert first.values == ("completed", "failed")
    assert first.has_more is True
    assert first.next_value_after == "failed"
    assert second.values == ("queued",)
    assert second.has_more is False
    assert second.browse_status == "exhausted"


def test_system_values_cursor_uses_exact_count_only_state_past_4096():
    _, analytics = _answering(lambda _sql, _params: _values("completed", "new-status"))
    completed_digest = _value_digest("completed")
    read = read_span_system_filter_value_cursor_page(
        analytics,
        project_ids=[PROJECT_ID],
        metric_name="status",
        page_size=10,
        window_start=NOW - FILTER_VALUE_CURSOR_INITIAL_SEGMENT,
        window_end=NOW,
        seen_value_digests=(),
        seen_value_contains=lambda digest: digest == completed_digest,
        seen_value_count=4_097,
    )

    assert read.values == ("new-status",)
    assert read.appended_value_digests == (_value_digest("new-status"),)
    assert read.seen_value_digests == read.appended_value_digests
    assert read.seen_value_count == 4_098
    assert read.has_more is False
    assert read.browse_status == "exhausted"


def test_system_value_budget_backoff_changes_cursor_then_fails_at_floor():
    def answer(_sql, _params):
        raise ReadDeadlineExceeded("dense system value slice")

    _, analytics = _answering(answer)
    first = read_span_system_filter_value_cursor_page(
        analytics,
        project_ids=[PROJECT_ID],
        metric_name="status",
        page_size=10,
        window_start=NOW - timedelta(hours=1),
        window_end=NOW,
        # Exercise a rolling cursor created before the production-qualified
        # default moved to the five-second floor.
        segment_start=NOW - timedelta(minutes=5),
    )

    assert first.values == ()
    assert first.has_more is True
    assert first.next_segment_end == NOW
    assert first.next_segment_start == NOW - FILTER_VALUE_CURSOR_MIN_SEGMENT

    with pytest.raises(ReadDeadlineExceeded, match="dense system value slice"):
        read_span_system_filter_value_cursor_page(
            analytics,
            project_ids=[PROJECT_ID],
            metric_name="status",
            page_size=10,
            window_start=NOW - timedelta(hours=1),
            window_end=NOW,
            segment_end=first.next_segment_end,
            segment_start=first.next_segment_start,
            seen_value_digests=first.seen_value_digests,
        )


def test_system_value_cursor_starts_at_the_exact_floor():
    client, analytics = _answering(lambda _sql, _params: _values("completed"))

    read = read_span_system_filter_value_cursor_page(
        analytics,
        project_ids=[PROJECT_ID],
        metric_name="status",
        page_size=1,
        window_start=NOW - timedelta(days=365),
        window_end=NOW,
    )

    ((_sql, params),) = client.calls
    assert from_ns(params["to_ns"]) == NOW
    assert from_ns(params["from_ns"]) == NOW - FILTER_VALUE_CURSOR_MIN_SEGMENT
    assert read.values == ("completed",)
    assert read.has_more is True


def _then_too_slow(*values):
    """The first slice has these values; the older ones never finish."""
    answers = [_values(*values)]

    def answer(_sql, _params):
        if answers:
            return answers.pop()
        raise ReadDeadlineExceeded("dense older system value slice")

    return _answering(answer)[1]


def test_system_value_floor_failure_keeps_values_from_completed_slices():
    read = read_span_system_filter_value_cursor_page(
        _then_too_slow("agent_hangup", "user_hangup"),
        project_ids=[PROJECT_ID],
        metric_name="ended_reason",
        page_size=10,
        window_start=NOW - timedelta(seconds=10),
        window_end=NOW,
        segment_start=NOW - FILTER_VALUE_CURSOR_MIN_SEGMENT,
    )

    assert read.values == ("agent_hangup", "user_hangup")
    assert read.has_more is True
    assert read.browse_status == "continuation"
    assert read.next_segment_end == NOW - FILTER_VALUE_CURSOR_MIN_SEGMENT
    assert read.next_segment_start == NOW - timedelta(seconds=10)


def test_system_value_floor_failure_keeps_duplicate_only_slice_progress():
    duplicate_digest = _value_digest("agent_hangup")

    read = read_span_system_filter_value_cursor_page(
        _then_too_slow("agent_hangup"),
        project_ids=[PROJECT_ID],
        metric_name="ended_reason",
        page_size=10,
        window_start=NOW - timedelta(seconds=10),
        window_end=NOW,
        segment_start=NOW - FILTER_VALUE_CURSOR_MIN_SEGMENT,
        seen_value_digests=(duplicate_digest,),
    )

    assert read.values == ()
    assert read.has_more is True
    assert read.browse_status == "continuation"
    assert read.next_segment_end == NOW - FILTER_VALUE_CURSOR_MIN_SEGMENT
    assert read.next_segment_start == NOW - timedelta(seconds=10)


def test_system_value_cursor_shares_one_deadline_across_adjacent_slices(monkeypatch):
    class Deadline:
        calls = 0
        total_ms = 9_000

        @classmethod
        def start(cls, _total_ms):
            return cls()

        def elapsed_ms(self):
            return 0 if type(self).calls < 2 else self.total_ms

        def remaining_ms(self, _cap_ms=None):
            type(self).calls += 1
            if type(self).calls == 1:
                return 9_000
            raise ReadDeadlineExceeded("shared filter-value deadline")

    monkeypatch.setattr(
        "tracer.services.trajectdb.filter_value_reads.ReadDeadline",
        Deadline,
    )
    client, analytics = _answering(lambda _sql, _params: [])
    read = read_span_system_filter_value_cursor_page(
        analytics,
        project_ids=[PROJECT_ID],
        metric_name="status",
        page_size=10,
        window_start=NOW - timedelta(days=1),
        window_end=NOW,
    )

    assert [options["timeout_seconds"] for options in client.options] == [9.0]
    assert read.values == ()
    assert read.has_more is True
    assert read.next_segment_end == NOW - FILTER_VALUE_CURSOR_INITIAL_SEGMENT
