"""Compare session behavior on isolated, synthetic ClickHouse and Postgres rows."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from unittest.mock import Mock

import pytest

import model_hub.tasks  # noqa: F401
from tracer.tests.owned_session_db import owned_session_db  # noqa: F401
from tracer.tests.owned_session_history import (
    BASELINE_REMAP,
    BASELINE_SPANS,
    BASELINE_TRACE_SESSIONS,
    HIST_EXTERNAL,
    HIST_FIRST_SEEN,
    HIST_OLD_ID,
    HIST_ORG_ID,
    HIST_PROJECT_ID,
    HIST_TRACE_COUNT,
    HIST_TRACE_IDS,
    HIST_TRACE_INPUT_SUBSTR,
    owned_history,  # noqa: F401
)
from tracer.tests.owned_session_rows import (
    _count,
    _delete_sync,
    _insert_remap,
    _insert_session,
    _insert_span,
)


def _pg_session_trace_ids(session_id):
    from tracer.models.trace import Trace

    return {
        str(t)
        for t in Trace.objects.filter(session_id=session_id, deleted=False).values_list(
            "id", flat=True
        )
    }


def _ch_session_trace_ids(reader, project_id, session_id):
    return set(reader.session_trace_ids(str(project_id), str(session_id)))


@pytest.fixture
def playground(owned_history, monkeypatch):  # noqa: F811
    """Dispatch a playground request without invoking an external evaluator."""
    from rest_framework.test import APIRequestFactory, force_authenticate

    from accounts.models import Organization, User
    from model_hub.models.evals_metric import EvalTemplate
    from model_hub.views import separate_evals

    org = Organization.objects.get(pk=HIST_ORG_ID)
    template = EvalTemplate(name="Session mapping")
    EvalTemplate._base_manager.bulk_create([template])
    run_eval = Mock(
        return_value={
            "output": "Passed",
            "reason": "fixture",
            "model": "",
            "metadata": {},
            "output_type": "Pass/Fail",
            "log_id": None,
        }
    )
    monkeypatch.setattr(separate_evals, "run_eval_func", run_eval)

    def post(session_id, organization=org, **payload):
        run_eval.reset_mock()
        request = APIRequestFactory().post(
            "/model-hub/eval-playground/",
            {
                "template_id": str(template.id),
                "model": "",
                "session_id": session_id,
                **payload,
            },
            format="json",
        )
        request.organization = organization
        request.workspace = None
        force_authenticate(request, user=User(organization=organization))
        return separate_evals.EvalPlayGroundAPIView.as_view()(request)

    return post, run_eval


@pytest.mark.integration
class TestSessionTraceIds:
    """Compare historical, aliased and new sessions."""

    @pytest.fixture()
    def manufactured(self, owned_history, settings):  # noqa: F811
        """Add alias and new-session cases to the owned historical dataset."""
        settings.EVAL_SPAN_READ_SOURCE = "postgres"
        client = owned_history

        assert (
            _count(client, "SELECT count() FROM trace_sessions FINAL")
            == BASELINE_TRACE_SESSIONS
        )
        assert (
            _count(client, "SELECT count() FROM trace_session_id_remap FINAL")
            == BASELINE_REMAP
        )
        assert _count(client, "SELECT count() FROM spans FINAL") == BASELINE_SPANS

        proj = HIST_PROJECT_ID  # the owned project
        other_proj = str(uuid.uuid4())  # foreign tenant (leak guard)
        version = datetime(2025, 1, 1, 0, 0, 0, tzinfo=UTC)
        first_seen = datetime(2025, 2, 2, 3, 4, 5, tzinfo=UTC)

        strad_old = str(uuid.uuid4())
        strad_new = str(uuid.uuid4())
        strad_old_traces = {str(uuid.uuid4()), str(uuid.uuid4())}
        strad_new_traces = {str(uuid.uuid4()), str(uuid.uuid4())}
        _insert_session(client, proj, strad_old, "straddler-session", first_seen)
        _insert_remap(client, strad_old, strad_new, version)
        _insert_session(client, proj, strad_new, "straddler-session", first_seen)
        for tr in strad_old_traces:
            _insert_span(client, proj, strad_old, tr)
        for tr in strad_new_traces:
            _insert_span(client, proj, strad_new, tr)

        netnew_id = str(uuid.uuid4())
        netnew_traces = {str(uuid.uuid4()), str(uuid.uuid4())}
        _insert_session(client, proj, netnew_id, "netnew-session", first_seen)
        for tr in netnew_traces:
            _insert_span(client, proj, netnew_id, tr)

        netnew_other = str(uuid.uuid4())
        netnew_other_trace = str(uuid.uuid4())
        _insert_session(client, other_proj, netnew_other, "foreign-session", first_seen)
        _insert_span(client, other_proj, netnew_other, netnew_other_trace)

        ids = {
            "proj": proj,
            "other_proj": other_proj,
            "hist_old": HIST_OLD_ID,
            "strad_old": strad_old,
            "strad_new": strad_new,
            "strad_old_traces": strad_old_traces,
            "strad_new_traces": strad_new_traces,
            "netnew_id": netnew_id,
            "netnew_traces": netnew_traces,
            "netnew_other": netnew_other,
            "netnew_other_trace": netnew_other_trace,
        }
        all_strad = strad_old_traces | strad_new_traces
        all_netnew = netnew_traces
        try:
            yield client, ids
        finally:
            _delete_sync(
                client,
                "trace_sessions",
                "trace_session_id IN (%(a)s, %(b)s, %(c)s, %(d)s)",
                {
                    "a": strad_old,
                    "b": strad_new,
                    "c": netnew_id,
                    "d": netnew_other,
                },
            )
            _delete_sync(
                client, "trace_session_id_remap", "old_id = %(o)s", {"o": strad_old}
            )
            _delete_sync(
                client,
                "spans",
                "trace_session_id IN (%(a)s, %(b)s, %(c)s, %(d)s)",
                {
                    "a": strad_old,
                    "b": strad_new,
                    "c": netnew_id,
                    "d": netnew_other,
                },
            )
            _all_traces = tuple(all_strad | all_netnew | {netnew_other_trace})
            _delete_sync(client, "spans", "trace_id IN %(t)s", {"t": _all_traces})
            assert (
                _count(client, "SELECT count() FROM trace_sessions FINAL")
                == BASELINE_TRACE_SESSIONS
            )
            assert (
                _count(client, "SELECT count() FROM trace_session_id_remap FINAL")
                == BASELINE_REMAP
            )
            assert _count(client, "SELECT count() FROM spans FINAL") == BASELINE_SPANS

    def test_netnew_traces_present_only_in_clickhouse(self, manufactured):
        from tracer.services.clickhouse.v2 import get_reader

        _, ids = manufactured
        proj, netnew = ids["proj"], ids["netnew_id"]

        assert _pg_session_trace_ids(netnew) == set()

        with get_reader() as reader:
            post = _ch_session_trace_ids(reader, proj, netnew)
        assert post == ids["netnew_traces"]
        assert len(post) == 2

    def test_straddler_union_old_plus_new_equals_total(self, manufactured):
        from tracer.services.clickhouse.v2 import get_reader

        _, ids = manufactured
        old_traces = ids["strad_old_traces"]
        new_traces = ids["strad_new_traces"]
        expected_union = old_traces | new_traces

        with get_reader() as reader:
            by_old = _ch_session_trace_ids(reader, ids["proj"], ids["strad_old"])
            by_new = _ch_session_trace_ids(reader, ids["proj"], ids["strad_new"])

        assert len(old_traces) == 2
        assert len(new_traces) == 2
        assert len(expected_union) == 4
        assert by_old == expected_union
        assert len(by_old) == len(old_traces) + len(new_traces) == 4
        assert by_new == expected_union
        assert by_new == by_old

    def test_session_trace_ids_is_project_scoped_no_leak(self, manufactured):
        from tracer.services.clickhouse.v2 import get_reader

        _, ids = manufactured

        with get_reader() as reader:
            leaked = _ch_session_trace_ids(reader, ids["proj"], ids["netnew_other"])
            own = _ch_session_trace_ids(reader, ids["other_proj"], ids["netnew_other"])
            cross = _ch_session_trace_ids(reader, ids["other_proj"], ids["netnew_id"])

        assert leaked == set()
        assert own == {ids["netnew_other_trace"]}
        assert cross == set()

    def test_historical_trace_set_matches_raw_span_aggregation(self, manufactured):
        from tracer.services.clickhouse.v2 import get_reader

        client, ids = manufactured
        proj, hist = ids["proj"], ids["hist_old"]

        raw = {
            str(r[0])
            for r in client.query(
                "SELECT DISTINCT toString(trace_id) FROM spans FINAL "
                "WHERE project_id = %(p)s AND trace_session_id = %(s)s "
                "  AND is_deleted = 0",
                parameters={"p": proj, "s": hist},
            ).result_rows
        }

        with get_reader() as reader:
            post = _ch_session_trace_ids(reader, proj, hist)

        assert post == raw == HIST_TRACE_IDS
        assert len(post) == HIST_TRACE_COUNT

    def test_unknown_session_id_returns_empty(self, manufactured):
        from tracer.services.clickhouse.v2 import get_reader

        _, ids = manufactured

        with get_reader() as reader:
            assert _ch_session_trace_ids(reader, ids["proj"], str(uuid.uuid4())) == (
                set()
            )
            assert reader.session_trace_ids(ids["proj"], "") == []
            assert reader.session_trace_ids("", ids["netnew_id"]) == []

    def test_resolve_session_fields_returns_project_id(self, manufactured):
        from tracer.services.clickhouse.v2.trace_session_dict_reader import (
            resolve_session_fields,
        )

        _, ids = manufactured

        netnew = resolve_session_fields([ids["netnew_id"]]).get(str(ids["netnew_id"]))
        assert netnew is not None
        assert netnew["project_id"] == ids["proj"]

        by_new = resolve_session_fields([ids["strad_new"]]).get(str(ids["strad_new"]))
        by_old = resolve_session_fields([ids["strad_old"]]).get(str(ids["strad_old"]))
        assert by_new is not None and by_old is not None
        assert by_new["project_id"] == ids["proj"]
        assert by_new["project_id"] == by_old["project_id"]

    def test_build_session_context_netnew_includes_traces(self, manufactured):
        from tracer.models.trace_session import TraceSession
        from tracer.utils.eval import build_session_context

        _, ids = manufactured

        vehicle = TraceSession(
            id=ids["netnew_id"],
            name="netnew-session",
            bookmarked=False,
            created_at=datetime(2025, 2, 2, 3, 4, 5, tzinfo=UTC),
            project_id=ids["proj"],
        )
        ctx = build_session_context(vehicle)
        assert ctx is not None
        from tracer.services.clickhouse.v2 import get_reader

        with get_reader() as reader:
            derived = set(reader.session_trace_ids(ids["proj"], ids["netnew_id"]))
        assert derived == ids["netnew_traces"]
        assert {t["id"] for t in ctx["traces"]} == ids["netnew_traces"]
        assert ctx["trace_count"] == len(ids["netnew_traces"])
        assert _pg_session_trace_ids(ids["netnew_id"]) == set()

    def test_build_session_context_historical_populates_traces_via_ch(
        self, manufactured
    ):
        from tracer.models.trace_session import TraceSession
        from tracer.utils.eval import build_session_context

        _, ids = manufactured

        vehicle = TraceSession(
            id=ids["hist_old"],
            name=HIST_EXTERNAL,
            bookmarked=False,
            created_at=HIST_FIRST_SEEN,
            project_id=ids["proj"],
        )
        ctx = build_session_context(vehicle)
        assert ctx is not None
        assert ctx["trace_count"] == HIST_TRACE_COUNT
        assert {t["id"] for t in ctx["traces"]} == HIST_TRACE_IDS
        assert _pg_session_trace_ids(ids["hist_old"]) == HIST_TRACE_IDS
        assert {t["id"] for t in ctx["traces"]} == _pg_session_trace_ids(
            ids["hist_old"]
        )

    def test_resolve_session_path_traces_branch_real_data(self, manufactured):
        from tracer.models.trace_session import TraceSession
        from tracer.utils.eval import _MISSING, _resolve_session_path

        _, ids = manufactured

        vehicle = TraceSession(
            id=ids["hist_old"],
            name=HIST_EXTERNAL,
            bookmarked=False,
            created_at=HIST_FIRST_SEEN,
            project_id=ids["proj"],
        )

        traces = _resolve_session_path(vehicle, "traces")
        assert isinstance(traces, list)
        assert {str(t.id) for t in traces} == HIST_TRACE_IDS
        assert len(traces) == HIST_TRACE_COUNT

        first_input = _resolve_session_path(vehicle, "traces.first.input")
        assert first_input is not _MISSING
        assert first_input is not None
        assert HIST_TRACE_INPUT_SUBSTR in str(first_input)

        first_input_idx = _resolve_session_path(vehicle, "traces.0.input")
        assert first_input_idx is not _MISSING
        assert HIST_TRACE_INPUT_SUBSTR in str(first_input_idx)
        assert _resolve_session_path(
            vehicle, "traces.0.input"
        ) == _resolve_session_path(vehicle, "traces.first.input")

    def test_resolve_session_path_traces_netnew_empty_not_crash(self, manufactured):
        from tracer.models.trace_session import TraceSession
        from tracer.utils.eval import _MISSING, _resolve_session_path

        _, ids = manufactured

        vehicle = TraceSession(
            id=ids["netnew_id"],
            name="netnew-session",
            bookmarked=False,
            created_at=datetime(2025, 2, 2, 3, 4, 5, tzinfo=UTC),
            project_id=ids["proj"],
        )
        traces = _resolve_session_path(vehicle, "traces")
        assert traces == []
        assert _resolve_session_path(vehicle, "traces.first.input") is _MISSING

    def test_playground_session_mapping_and_absent_session(
        self, manufactured, playground
    ):
        _, ids = manufactured
        post, run_eval = playground
        paths = {"input": "traces.first.input"}
        response = post(ids["hist_old"], mapping_paths=paths)
        assert response.status_code == 200, response.data
        run_eval.assert_called_once()
        assert run_eval.call_args.kwargs["session_context"]["project_id"] == ids["proj"]
        assert HIST_TRACE_INPUT_SUBSTR in run_eval.call_args.args[1]["input"]

        absent = str(uuid.uuid4())
        response = post(absent, mapping_paths=paths)
        assert response.status_code == 400, response.data
        assert f"Session {absent} not found" in str(response.data)
        run_eval.assert_not_called()

    def test_playground_session_context_is_org_scoped(self, manufactured, playground):
        from accounts.models import Organization

        _, ids = manufactured
        post, run_eval = playground
        other = Organization(
            name="Foreign organization", display_name="Foreign organization"
        )
        Organization._base_manager.bulk_create([other])
        response = post(ids["hist_old"], organization=other)
        assert response.status_code == 200, response.data
        assert run_eval.call_args.kwargs["session_context"] is None

        response = post(ids["hist_old"])
        assert response.status_code == 200, response.data
        ctx = run_eval.call_args.kwargs["session_context"]
        assert ctx is not None
        assert ctx["project_id"] == ids["proj"]
        assert ctx["name"] == HIST_EXTERNAL
        assert ctx["trace_count"] == HIST_TRACE_COUNT
        assert {trace["id"] for trace in ctx["traces"]} == HIST_TRACE_IDS

    def test_playground_resolves_session_without_postgres_traces(
        self, manufactured, playground
    ):
        from tracer.models.trace import Trace
        from tracer.models.trace_session import TraceSession
        from tracer.services.clickhouse.v2 import get_reader

        _, ids = manufactured
        sid = ids["netnew_id"]
        assert TraceSession.objects.filter(id=sid).first() is None
        with get_reader() as reader:
            trace_ids = set(reader.session_trace_ids(ids["proj"], sid))
        assert trace_ids == ids["netnew_traces"]
        assert Trace.objects.filter(id__in=trace_ids, deleted=False).count() == 0

        post, run_eval = playground
        response = post(sid)
        assert response.status_code == 200, response.data
        ctx = run_eval.call_args.kwargs["session_context"]
        assert ctx["name"] == "netnew-session"
        assert ctx["project_id"] == ids["proj"]
        assert ctx["trace_count"] == len(ids["netnew_traces"])
        assert {trace["id"] for trace in ctx["traces"]} == ids["netnew_traces"]
