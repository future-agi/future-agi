"""Sessions that live only in ClickHouse can be shared and read in pages.

Live sessions are curated ClickHouse rows with spans carrying the session id;
no Postgres ``TraceSession`` exists for them. The first group stubs the
ClickHouse seams of the share view so it runs without a server; the second
group seeds a real ClickHouse and is skipped when none is reachable.
"""

import json
import uuid
from datetime import UTC, datetime, timedelta
from unittest.mock import patch

import pytest

from tracer.models.shared_link import SharedLink

pytestmark = pytest.mark.django_db

URL = "/tracer/shared-links/"
PLAIN = "ch session plan content"
PII = "jane.roe.chsession@example.com"
VIEW = "tracer.views.shared_link"
BASE = datetime(2026, 1, 15, 9, 0, tzinfo=UTC)


def _create(client, session_id):
    return client.post(
        URL,
        {
            "resource_type": "session",
            "resource_id": str(session_id),
            "access_type": "public",
        },
        format="json",
    )


class _FakeCH:
    """A ClickHouse holding one session of ``count`` traces."""

    def __init__(self, project, session_id, count):
        self.project, self.session_id = project, str(session_id)
        self.ids = [str(uuid.uuid4()) for _ in range(count)]
        self.queries = []
        self.tombstoned, self.spans_only = set(), set()

    def fields(self, session_id, project_ids):
        if session_id != self.session_id or str(self.project.id) not in project_ids:
            return None
        return {
            "project_id": str(self.project.id),
            "external_session_id": "live-session",
        }

    def aliases(self, session_id):
        assert session_id == self.session_id
        return self.session_id, {self.session_id: self.session_id}

    @staticmethod
    def excludes_tombstones(query):
        """The member read drops traces whose latest traces version is deleted.

        FINAL hides tombstones, so the check reads every version of ``traces``
        and keeps the latest one's ``is_deleted``.
        """
        return (
            "argMax(is_deleted, _version) = 1" in query
            and "FROM traces " in query
            and "NOT IN" in query
        )

    def _members(self, query, params):
        """The member read: sorted and limited by ClickHouse, ids never bound."""
        assert params["p"] == str(self.project.id) and params["sid"] == self.session_id
        ids = list(self.ids)  # already in start order
        if self.excludes_tombstones(query):
            ids = [t for t in ids if t not in self.tombstoned]
        if params.get("tid"):
            ids = [t for t in ids if t == params["tid"]]
        return [
            {"tid": t, "st": BASE + timedelta(minutes=self.ids.index(t))}
            for t in ids[: params["limit"]]
        ]

    def rows(self, query, params, settings=None):
        self.queries.append((query, params, settings))
        if "ORDER BY" in query and "trace_session_id" in query:
            return self._members(query, params)
        if "FROM traces FINAL" in query:
            return [
                {
                    "id": t,
                    "name": f"trace {self.ids.index(t)}",
                    "created_at": BASE + timedelta(minutes=self.ids.index(t)),
                    "input": json.dumps({"q": PLAIN, "email": PII}),
                    "output": json.dumps(PLAIN),
                }
                for t in params["ids"]
                if t not in self.tombstoned and t not in self.spans_only
            ]
        if "FROM traces" in query:  # any version, tombstones included
            return [{"id": t} for t in params["ids"] if t in self.tombstoned]
        if "FROM spans FINAL" in query:
            return [
                {
                    "id": t,
                    "name": f"root {self.ids.index(t)}",
                    "created_at": BASE + timedelta(minutes=self.ids.index(t)),
                    "input": json.dumps({"q": PLAIN}),
                    "output": json.dumps(PLAIN),
                }
                for t in params["ids"]
            ]
        return []

    def patches(self):
        return (
            patch(f"{VIEW}._ch_session_fields", side_effect=self.fields),
            patch(f"{VIEW}._ch_session_aliases", side_effect=self.aliases),
            patch(f"{VIEW}._ch_rows", side_effect=self.rows),
        )


@pytest.fixture
def live(observe_project):
    """A session with no Postgres row, five traces in ClickHouse."""
    ch = _FakeCH(observe_project, uuid.uuid4(), 5)
    patches = ch.patches()
    for p in patches:
        p.start()
    yield ch
    for p in patches:
        p.stop()


def test_session_that_exists_only_in_clickhouse_can_be_shared(
    auth_client, api_client, live
):
    created = _create(auth_client, live.session_id)
    assert created.status_code == 201, created.content
    link = SharedLink._base_manager.get(pk=created.json()["result"]["id"])
    assert str(link.trace_project_id) == str(live.project.id)

    body = api_client.get(f"/tracer/shared/{created.json()['result']['token']}/")
    assert body.status_code == 200, body.content
    data = body.json()["data"]
    assert data["session_id"] == live.session_id and data["name"] == "live-session"
    assert [t["trace_id"] for t in data["traces"]] == live.ids[:5]
    assert [t["name"] for t in data["traces"]][:2] == ["trace 0", "trace 1"]


def test_session_of_another_project_is_not_found(auth_client, live, project):
    live.project = project  # the curated row belongs to a project out of scope
    with patch(f"{VIEW}._ch_session_fields", return_value=None):
        assert _create(auth_client, live.session_id).status_code == 404


def test_public_read_is_capped_and_paged(auth_client, api_client, live):
    token = _create(auth_client, live.session_id).json()["result"]["token"]
    with patch(f"{VIEW}.SESSION_PAGE_SIZE", 2):
        first = api_client.get(f"/tracer/shared/{token}/").json()["data"]
        second = api_client.get(f"/tracer/shared/{token}/?offset=2").json()["data"]
        last = api_client.get(f"/tracer/shared/{token}/?offset=4").json()["data"]
        beyond = api_client.get(f"/tracer/shared/{token}/?offset=999").json()["data"]
    assert [t["trace_id"] for t in first["traces"]] == live.ids[0:2]
    assert first["traces_page"] == {
        "offset": 0,
        "limit": 2,
        "total": 5,
        "has_more": True,
        "truncated": False,
    }
    assert [t["trace_id"] for t in second["traces"]] == live.ids[2:4]
    assert [t["trace_id"] for t in last["traces"]] == live.ids[4:5]
    assert last["traces_page"]["has_more"] is False
    assert beyond["traces"] == [] and beyond["traces_page"]["has_more"] is False


def test_page_read_fetches_only_the_page_and_needed_columns(
    auth_client, api_client, live
):
    token = _create(auth_client, live.session_id).json()["result"]["token"]
    with patch(f"{VIEW}.SESSION_PAGE_SIZE", 2):
        api_client.get(f"/tracer/shared/{token}/")
    ((query, params, _),) = [q for q in live.queries if "FROM traces FINAL" in q[0]]
    assert "SELECT *" not in query
    assert "project_id = %(pid)s" in query and "LIMIT" in query
    assert params["pid"] == str(live.project.id)
    assert list(params["ids"]) == live.ids[0:2]


def test_trace_must_belong_to_the_session(auth_client, api_client, live):
    token = _create(auth_client, live.session_id).json()["result"]["token"]
    stranger = uuid.uuid4()
    response = api_client.get(f"/tracer/shared/{token}/traces/{stranger}/")
    assert response.status_code == 404


@pytest.fixture
def real_ch():
    try:
        from tracer.tests._ch_seed import _get_ch_client

        client = _get_ch_client()
        client.query("SELECT 1")
        client.close()
    except Exception:
        pytest.skip("ClickHouse is not reachable")


def test_clickhouse_seeded_session_is_shared_and_paged(
    real_ch, auth_client, api_client, observe_project
):
    from types import SimpleNamespace

    from tracer.tests._ch_seed import (
        seed_ch_spans,
        seed_ch_trace_sessions,
        seed_ch_traces,
    )

    session_id = uuid.uuid4()
    seed_ch_trace_sessions(
        [
            SimpleNamespace(
                project_id=observe_project.id,
                id=session_id,
                name="seeded-session",
                created_at=BASE,
            )
        ]
    )
    trace_ids = [uuid.uuid4() for _ in range(3)]
    seed_ch_traces(
        [
            {
                "id": str(t),
                "project_id": str(observe_project.id),
                "project_version_id": None,
                "name": f"seeded {n}",
                "session_id": str(session_id),
                "external_id": None,
                "tags": "[]",
                "metadata": "{}",
                "input": '"in"',
                "output": '"out"',
                "error": "",
                "error_analysis_status": "PENDING",
                "created_at": BASE + timedelta(minutes=n),
                "updated_at": BASE,
                "is_deleted": 0,
            }
            for n, t in enumerate(trace_ids)
        ]
    )
    seed_ch_spans(
        [
            {
                "id": f"span-{n}",
                "trace_id": str(t),
                "project_id": str(observe_project.id),
                "name": f"root {n}",
                "observation_type": "chain",
                "parent_span_id": "",
                "start_time": BASE + timedelta(minutes=n),
                "end_time": BASE + timedelta(minutes=n, seconds=1),
                "trace_session_id": str(session_id),
                "org_id": str(observe_project.organization_id),
                "input": '"in"',
                "output": '"out"',
            }
            for n, t in enumerate(trace_ids)
        ]
    )
    created = _create(auth_client, session_id)
    assert created.status_code == 201, created.content
    token = created.json()["result"]["token"]
    data = api_client.get(f"/tracer/shared/{token}/").json()["data"]
    assert [t["trace_id"] for t in data["traces"]] == [str(t) for t in trace_ids]
    assert data["name"] == "seeded-session"


def _token(client, ch):
    return _create(client, ch.session_id).json()["result"]["token"]


def _bound_lists(params):
    return [v for v in params.values() if isinstance(v, (list, tuple))]


def test_large_session_sorts_and_limits_inside_clickhouse(
    auth_client, api_client, observe_project
):
    from tracer.services.clickhouse.v2.span_reader import _REMAP_ID_BATCH

    ch = _FakeCH(observe_project, uuid.uuid4(), 7000)
    patches = ch.patches()
    for p in patches:
        p.start()
    try:
        token = _token(auth_client, ch)
        ch.queries.clear()
        data = api_client.get(f"/tracer/shared/{token}/").json()["data"]
        trace = ch.ids[1500]
        with patch(f"{VIEW}._resolve_shared_trace", return_value={"ok": True}):
            opened = api_client.get(f"/tracer/shared/{token}/traces/{trace}/")
    finally:
        for p in patches:
            p.stop()

    assert data["traces_page"]["total"] == 2000
    assert data["traces_page"]["truncated"] is True
    assert [t["trace_id"] for t in data["traces"]] == ch.ids[:50]
    assert ch.queries, "the share read ran no query"
    for query, params, _ in ch.queries:
        for bound in _bound_lists(params):
            assert len(bound) <= _REMAP_ID_BATCH, query
    [(members, params, settings)] = [
        q for q in ch.queries if "ORDER BY" in q[0] and "trace_session_id" in q[0]
    ][:1]
    assert "LIMIT %(limit)s" in members and params["limit"] == 2001
    assert settings == {"use_skip_indexes_if_final": 1}
    # The drawer checks one trace's membership with a subquery, not the list.
    checks = [q for q in ch.queries if q[1].get("tid") == trace]
    assert checks and checks[0][1]["limit"] == 1
    assert opened.status_code == 200, opened.content


def test_tombstoned_trace_with_live_spans_serves_no_content(
    auth_client, api_client, live
):
    gone, rootonly = live.ids[0], live.ids[1]
    live.tombstoned.add(gone)
    live.spans_only.add(rootonly)
    token = _token(auth_client, live)
    live.queries.clear()
    data = api_client.get(f"/tracer/shared/{token}/").json()["data"]
    by_id = {t["trace_id"]: t for t in data["traces"]}
    # A tombstoned trace is not a member, so the list serves nothing of it.
    assert gone not in by_id
    assert gone not in json.dumps(data)
    # A trace that has no traces row at all still reads its root span.
    assert PLAIN in json.dumps(by_id[rootonly]["input"])
    [(_, params, settings)] = [
        q
        for q in live.queries
        if "FROM spans FINAL" in q[0] and "trace_session_id" not in q[0]
    ]
    assert list(params["ids"]) == [rootonly]
    assert settings == {"use_skip_indexes_if_final": 1}


def test_tombstoned_trace_with_live_spans_is_not_a_member(
    auth_client, api_client, live
):
    gone = live.ids[0]
    live.tombstoned.add(gone)
    token = _token(auth_client, live)
    data = api_client.get(f"/tracer/shared/{token}/").json()["data"]
    assert [t["trace_id"] for t in data["traces"]] == live.ids[1:]
    live.queries.clear()
    opened = api_client.get(f"/tracer/shared/{token}/traces/{gone}/")
    assert opened.status_code == 404, opened.content
    assert PLAIN not in opened.content.decode()
    # The drawer decided from the member check, and read no span content.
    checks = [q for q in live.queries if q[1].get("tid") == gone]
    assert checks and _FakeCH.excludes_tombstones(checks[0][0])
    assert not [
        q
        for q in live.queries
        if "FROM spans" in q[0] and "trace_session_id" not in q[0]
    ]


def test_live_trace_of_the_same_session_still_opens_in_the_drawer(
    auth_client, api_client, live
):
    live.tombstoned.add(live.ids[0])
    token = _token(auth_client, live)
    with patch(f"{VIEW}._resolve_shared_trace", return_value={"ok": True}):
        opened = api_client.get(f"/tracer/shared/{token}/traces/{live.ids[1]}/")
    assert opened.status_code == 200, opened.content


def test_clickhouse_tombstoned_trace_is_not_a_member(
    real_ch, auth_client, api_client, observe_project
):
    from types import SimpleNamespace

    from tracer.tests._ch_seed import (
        seed_ch_spans,
        seed_ch_trace_sessions,
        seed_ch_traces,
    )

    session_id = uuid.uuid4()
    seed_ch_trace_sessions(
        [
            SimpleNamespace(
                project_id=observe_project.id,
                id=session_id,
                name="tombstone-session",
                created_at=BASE,
            )
        ]
    )
    kept, gone = uuid.uuid4(), uuid.uuid4()

    def _trace(trace_id, n, deleted):
        return {
            "id": str(trace_id),
            "project_id": str(observe_project.id),
            "project_version_id": None,
            "name": f"seeded {n}",
            "session_id": str(session_id),
            "external_id": None,
            "tags": "[]",
            "metadata": "{}",
            "input": '"in"',
            "output": '"out"',
            "error": "",
            "error_analysis_status": "PENDING",
            "created_at": BASE + timedelta(minutes=n),
            "updated_at": BASE,
            "is_deleted": deleted,
        }

    seed_ch_traces([_trace(kept, 0, 0), _trace(gone, 1, 0)])
    # A later version tombstones the traces row; the spans stay live.
    seed_ch_traces([_trace(gone, 1, 1)])
    seed_ch_spans(
        [
            {
                "id": f"span-{n}-{t}",
                "trace_id": str(t),
                "project_id": str(observe_project.id),
                "name": f"root {n}",
                "observation_type": "chain",
                "parent_span_id": "",
                "start_time": BASE + timedelta(minutes=n),
                "end_time": BASE + timedelta(minutes=n, seconds=1),
                "trace_session_id": str(session_id),
                "org_id": str(observe_project.organization_id),
                "input": '"in"',
                "output": '"out"',
            }
            for n, t in enumerate([kept, gone])
        ]
    )
    created = _create(auth_client, session_id)
    assert created.status_code == 201, created.content
    token = created.json()["result"]["token"]
    data = api_client.get(f"/tracer/shared/{token}/").json()["data"]
    assert [t["trace_id"] for t in data["traces"]] == [str(kept)]
    opened = api_client.get(f"/tracer/shared/{token}/traces/{gone}/")
    assert opened.status_code == 404, opened.content


def _privacy(project, mode):
    project.metadata = {"pii_redaction_enabled": True, "pii_redaction_mode": mode}
    project.save(update_fields=["metadata"])


def test_clickhouse_session_read_applies_hide_io(auth_client, api_client, live):
    token = _token(auth_client, live)
    _privacy(live.project, "hide_io")
    response = api_client.get(f"/tracer/shared/{token}/")
    assert response.status_code == 200, response.content
    body = response.content.decode()
    assert PLAIN not in body and PII not in body
    data = response.json()["data"]
    assert [t["trace_id"] for t in data["traces"]] == live.ids
    assert data["traces"][0]["name"] == "trace 0"


def test_clickhouse_session_read_masks_pii(auth_client, api_client, live):
    token = _token(auth_client, live)
    _privacy(live.project, "mask_pii")
    response = api_client.get(f"/tracer/shared/{token}/")
    assert response.status_code == 200, response.content
    body = response.content.decode()
    assert PII not in body
    try:
        import presidio_analyzer  # noqa: F401
    except ImportError:
        # No masking engine: the read fails closed to hide_io.
        assert PLAIN not in body and "[hidden]" in body
    else:
        assert PLAIN in body and "<EMAIL_ADDRESS>" in body


def _tombstone_subquery(query):
    """The tombstone check: the traces read that carries the member subquery."""
    start = query.index("SELECT toString(id) FROM traces ")
    return query[start:]


def test_tombstone_check_compares_the_traces_key_unwrapped(
    auth_client, api_client, live
):
    token = _token(auth_client, live)
    live.queries.clear()
    api_client.get(f"/tracer/shared/{token}/")
    members = [q[0] for q in live.queries if live.excludes_tombstones(q[0])]
    assert members
    for query in members:
        check = _tombstone_subquery(query)
        # The key column is compared as it is stored, so ClickHouse can use
        # the (project_id, id) primary key instead of reading every trace row.
        assert "toString(id) IN" not in check
        assert "AND id IN (SELECT toUUIDOrNull(trace_id) FROM (" in check
        assert "GROUP BY id HAVING argMax(is_deleted, _version) = 1" in check


def test_tombstone_check_on_the_drawer_compares_the_traces_key_unwrapped(
    auth_client, api_client, live
):
    token = _token(auth_client, live)
    live.queries.clear()
    api_client.get(f"/tracer/shared/{token}/traces/{live.ids[0]}/")
    members = [q[0] for q in live.queries if live.excludes_tombstones(q[0])]
    assert members
    for query in members:
        assert "toString(id) IN" not in _tombstone_subquery(query)
