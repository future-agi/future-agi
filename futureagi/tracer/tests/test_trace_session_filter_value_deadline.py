"""The session filter's value picker: one wall for its reads, and its labels.

The reads run on the TrajectDB of the settings.
"""

import time
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from uuid import UUID, uuid4

import pytest

from tracer.models.trace_session import TraceSessionOverlay
from tracer.services.read_deadlines import ReadDeadline, ReadDeadlineExceeded
from tracer.services.trajectdb import trace_session_dict_reader as sessions
from tracer.services.trajectdb.client import TrajectDbClient, get_trajectdb_client
from tracer.services.trajectdb.query_service import TrajectDbQueryService
from tracer.services.trajectdb.span_reader import SESSION_REMAP
from tracer.tests._tdb_seed import seed_spans, seed_trace_sessions
from tracer.views import trace_session as trace_session_view

URL = "/tracer/trace-session/get_session_filter_values/"
START = datetime.now(UTC).replace(microsecond=0) - timedelta(days=1)
SPENT = ReadDeadline(total_ms=1, started=time.monotonic() - 60)

pytestmark = pytest.mark.django_db


def _store(project_id, *named):
    """A session of one trace for each ``(id, name)``."""
    seed_trace_sessions(
        SimpleNamespace(project_id=project_id, id=one, name=name, created_at=START)
        for one, name in named
    )
    seed_spans(
        {
            "project_id": str(project_id),
            "trace_id": f"{project_id}-{one}",
            "id": f"{project_id}-{one}",
            "trace_session_id": str(one),
            "observation_type": "agent",
            "name": "turn",
            "status": "OK",
            "input": f"hello from {name}",
            "start_time": START,
            "end_time": START + timedelta(seconds=1),
        }
        for one, name in named
    )


@pytest.fixture
def three(observe_project):
    named = [(uuid4(), name) for name in ("alpha", "beta", "gamma")]
    _store(observe_project.id, *named)
    return observe_project, dict(named)


def _values(client, project, column="session_id", **query):
    asked = {"project_id": str(project.id), "column": column, **query}
    response = client.get(URL, asked)
    assert response.status_code == 200, response.content
    result = response.json()["result"]
    return result["values"], result["next"]


def test_the_picker_pages_by_the_name_and_says_whether_more_follow(auth_client, three):
    project, named = three
    first, more = _values(auth_client, project, page_size=2)
    rest, end = _values(auth_client, project, page_size=2, page=1)
    assert (len(first), more, len(rest), end) == (2, True, 1, False)
    assert {one["value"]: one["label"] for one in first + rest} == {
        str(one): name for one, name in named.items()
    }
    [found], _ = _values(auth_client, project, search="bet")
    assert found["label"] == "beta"
    messages, _ = _values(auth_client, project, column="first_message", search="gam")
    assert messages == ["hello from gamma"]


def test_a_renamed_session_is_offered_under_its_new_name(auth_client, three):
    project, named = three
    renamed = next(iter(named))
    TraceSessionOverlay.objects.create(
        trace_session_id=renamed, project_id=project.id, display_name="renamed"
    )
    values, _ = _values(auth_client, project)
    labels = {one["value"]: one["label"] for one in values}
    assert labels[str(renamed)] == "renamed"


def test_every_read_of_the_picker_is_given_the_same_wall(
    auth_client, three, monkeypatch
):
    project, _ = three
    given, real = [], TrajectDbQueryService.execute

    def execute(self, sql, params=None, *, deadline=None, timeout_ms=None, **options):
        given.append(deadline or timeout_ms)
        return real(
            self, sql, params, deadline=deadline, timeout_ms=timeout_ms, **options
        )

    labels = []
    resolve = sessions.resolve_session_fields

    def resolve_fields(ids, *, deadline=None, **scope):
        labels.append(deadline)
        return resolve(ids, deadline=deadline, **scope)

    monkeypatch.setattr(TrajectDbQueryService, "execute", execute)
    monkeypatch.setattr(sessions, "resolve_session_fields", resolve_fields)
    _values(auth_client, project)
    [picker] = labels
    assert isinstance(picker, ReadDeadline)
    # Each has the wall itself, or what was left of it when it was sent.
    assert given
    for one in given:
        assert one is picker or 0 < one <= picker.total_ms


@pytest.mark.parametrize("column", ["session_id", "user_id", "last_message"])
def test_a_spent_wall_is_a_typed_503_and_sends_nothing(
    auth_client, three, monkeypatch, column
):
    project, _ = three
    # The scope check in Postgres is of the same wall, and is let through.
    monkeypatch.setattr(
        trace_session_view,
        "_read_session_filter_project_in_scope",
        lambda **_kwargs: True,
    )
    monkeypatch.setattr(ReadDeadline, "start", staticmethod(lambda _total_ms: SPENT))
    monkeypatch.setattr(
        TrajectDbClient, "query", lambda *_a, **_k: pytest.fail("a read was sent")
    )
    response = auth_client.get(URL, {"project_id": str(project.id), "column": column})
    assert response.status_code == 503
    assert response.json()["code"] == "read_budget_exceeded"
    assert "read deadline exceeded" not in response.content.decode()


# -- the labels ------------------------------------------------------------------


def test_the_labels_are_of_the_given_projects_only(observe_project, monkeypatch):
    own, foreign = observe_project.id, uuid4()
    mine, theirs = uuid4(), uuid4()
    _store(own, (mine, "mine"))
    _store(foreign, (theirs, "theirs"))
    TraceSessionOverlay.objects.create(
        trace_session_id=mine, project_id=own, bookmarked=True
    )

    def names(**scope):
        found = sessions.resolve_session_fields([mine, theirs, uuid4()], **scope)
        return {one["external_session_id"] for one in found.values()}

    assert names(project_id=str(own)) == {"mine"}
    assert names(project_ids=[own, uuid4()]) == {"mine"}
    assert names(project_ids=[own, foreign]) == {"mine", "theirs"}
    # A scope too long to bind is applied to the rows.
    monkeypatch.setattr(sessions, "_PROJECT_BATCH", 1)
    assert names(project_ids=[own, uuid4()]) == {"mine"}

    fields = sessions.resolve_session_fields([mine], project_id=str(own))[str(mine)]
    assert fields["bookmarked"] is True and fields["project_id"] == str(own)
    assert fields["first_seen"] == START
    assert sessions.session_exists(own, mine) and not sessions.session_exists(
        own, theirs
    )


def test_a_merged_session_has_one_name_under_each_of_its_ids(observe_project):
    kept, other = sorted((uuid4(), uuid4()), key=str)
    _store(observe_project.id, (kept, "merged"))
    get_trajectdb_client().insert_rows(
        SESSION_REMAP,
        [
            {
                "old_id": str(one),
                "new_id": str(UUID(int=kept.int ^ 1)),
                "project_id": str(observe_project.id),
                "version": 1,
            }
            for one in (kept, other)
        ],
    )
    found = sessions.resolve_session_fields(
        [other], project_id=str(observe_project.id), include_canonical_id=True
    )
    assert found[str(other)]["external_session_id"] == "merged"
    assert found[str(other)]["canonical_session_id"] == str(kept)


def test_the_labels_stop_at_the_callers_wall(observe_project):
    with pytest.raises(ReadDeadlineExceeded):
        sessions.resolve_session_fields(
            [uuid4()], project_id=str(observe_project.id), deadline=SPENT
        )
