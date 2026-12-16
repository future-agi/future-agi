"""Embedding projector (row 65): 2-D projection of the trace input embeddings
the Insights/scanner clustering pipeline already stores in ClickHouse."""

import uuid
from datetime import timedelta
from unittest.mock import MagicMock, patch

import numpy as np
import pytest
from django.core.cache import cache
from django.test import override_settings
from django.utils import timezone

from accounts.models import Organization, Workspace
from tracer.models.project import Project

LOCMEM = {
    "default": {
        "BACKEND": "django.core.cache.backends.locmem.LocMemCache",
        "LOCATION": "embedding-projection-tests",
    }
}
POINT_KEYS = {"trace_id", "x", "y", "cluster_id", "has_issues", "eval_score"}


@pytest.fixture(autouse=True)
def _locmem_cache():
    with override_settings(CACHES=LOCMEM):
        cache.clear()
        yield
        cache.clear()


def _window():
    end = timezone.now().replace(microsecond=0)
    return end - timedelta(days=7), end


def _rows(n, dim=8, seed=0):
    rng = np.random.default_rng(seed)
    return [
        (str(uuid.UUID(int=i + 1)), rng.normal(size=dim).tolist(), bool(i % 2))
        for i in range(n)
    ]


# --------------------------------------------------------------------------
# Projection maths
# --------------------------------------------------------------------------


class TestProject2D:
    def test_shape_is_n_by_two(self):
        from tracer.services.embedding_projection import project_2d

        vectors = [r[1] for r in _rows(40, dim=16)]
        coords = project_2d(vectors)
        assert coords.shape == (40, 2)
        assert np.all(np.isfinite(coords))

    def test_is_deterministic(self):
        from tracer.services.embedding_projection import project_2d

        vectors = [r[1] for r in _rows(60, dim=12, seed=7)]
        first = project_2d(vectors)
        second = project_2d([list(v) for v in vectors])
        np.testing.assert_array_equal(first, second)

    def test_degenerate_inputs(self):
        from tracer.services.embedding_projection import project_2d

        assert project_2d([]).shape == (0, 2)
        assert project_2d([[1.0, 2.0, 3.0]]).shape == (1, 2)
        # one-dimensional embeddings still give two columns
        assert project_2d([[1.0], [2.0], [3.0]]).shape == (3, 2)

    def test_separates_two_clusters_on_first_axis(self):
        from tracer.services.embedding_projection import project_2d

        rng = np.random.default_rng(1)
        a = rng.normal(loc=5.0, scale=0.1, size=(20, 10))
        b = rng.normal(loc=-5.0, scale=0.1, size=(20, 10))
        coords = project_2d(np.vstack([a, b]).tolist())
        xs_a, xs_b = coords[:20, 0], coords[20:, 0]
        assert xs_a.min() > xs_b.max() or xs_b.min() > xs_a.max()


# --------------------------------------------------------------------------
# Sampling and scoping in the ClickHouse read
# --------------------------------------------------------------------------


class TestFetchSample:
    def _fake_db(self, rows=()):
        db = MagicMock()
        db.execute_read.return_value = list(rows)
        return db

    def test_query_is_project_scoped_bounded_and_seeded(self):
        from tracer.services import embedding_projection as ep

        db = self._fake_db([("t1", [0.1, 0.2], False)])
        start, end = _window()
        with (
            patch.object(ep, "ClickHouseVectorDB", return_value=db),
            patch.object(ep, "ensure_trace_inputs_table"),
        ):
            rows = ep.fetch_embedding_sample("p-1", start, end, limit=50_000)
        sql, params = db.execute_read.call_args[0][:2]
        assert "project_id = %(project_id)s" in sql
        assert params["project_id"] == "p-1"
        assert params["start"] == start and params["end"] == end
        assert f"LIMIT {ep.MAX_SAMPLE}" in sql
        assert ep.MAX_SAMPLE <= 5000
        # A hash order keeps the sample stable between runs.
        assert "cityHash64" in sql
        assert db.execute_read.call_args.kwargs["max_result_rows"] <= ep.MAX_SAMPLE
        [(trace_id, vector, has_issues)] = rows
        assert (trace_id, has_issues) == ("t1", False)
        np.testing.assert_allclose(vector, [0.1, 0.2], rtol=1e-6)
        db.close.assert_called_once()


# --------------------------------------------------------------------------
# compute / cache / invalidate
# --------------------------------------------------------------------------


@pytest.mark.django_db
class TestComputeProjection:
    def test_points_never_carry_raw_embeddings_and_are_bounded(self, project):
        from tracer.services import embedding_projection as ep

        start, end = _window()
        with patch.object(ep, "fetch_embedding_sample", return_value=_rows(6000)):
            result = ep.compute_projection(str(project.id), start, end)
        assert result["sample_size"] == ep.MAX_SAMPLE
        assert len(result["points"]) == ep.MAX_SAMPLE
        assert result["method"] == "pca"
        for point in result["points"][:50]:
            assert set(point) == POINT_KEYS
        assert "embedding" not in str(result["points"][0])

    def test_same_input_same_coordinates(self, project):
        from tracer.services import embedding_projection as ep

        start, end = _window()
        with patch.object(ep, "fetch_embedding_sample", return_value=_rows(30)):
            a = ep.compute_projection(str(project.id), start, end)
            b = ep.compute_projection(str(project.id), start, end)
        assert a["points"] == b["points"]

    def test_cluster_colouring_is_project_scoped(self, project, observe_project):
        from tracer.models.trace_error_analysis import (
            ErrorClusterTraces,
            TraceErrorGroup,
        )
        from tracer.services import embedding_projection as ep

        rows = _rows(3)
        mine = TraceErrorGroup.objects.create(
            project=project,
            cluster_id="S-MINE",
            source="scanner",
            error_type="x",
            issue_group="x",
            title="mine",
            total_events=1,
            unique_traces=1,
        )
        other = TraceErrorGroup.objects.create(
            project=observe_project,
            cluster_id="S-OTHER",
            source="scanner",
            error_type="x",
            issue_group="x",
            title="other",
            total_events=1,
            unique_traces=1,
        )
        ErrorClusterTraces.objects.create(cluster=mine, trace_id=rows[0][0])
        ErrorClusterTraces.objects.create(cluster=other, trace_id=rows[1][0])

        start, end = _window()
        with patch.object(ep, "fetch_embedding_sample", return_value=rows):
            result = ep.compute_projection(str(project.id), start, end)
        by_id = {p["trace_id"]: p for p in result["points"]}
        assert by_id[rows[0][0]]["cluster_id"] == "S-MINE"
        assert by_id[rows[1][0]]["cluster_id"] is None
        assert by_id[rows[2][0]]["cluster_id"] is None

    def test_eval_score_colouring(self, project, trace, custom_eval_config):
        from tracer.models.observation_span import EvalLogger, ObservationSpan
        from tracer.services import embedding_projection as ep

        span = ObservationSpan.objects.create(
            id=f"span_{uuid.uuid4().hex[:16]}",
            project=project,
            trace=trace,
            name="root",
            observation_type="llm",
        )
        for score in (0.2, 0.6):
            EvalLogger.objects.create(
                trace=trace,
                observation_span=span,
                custom_eval_config=custom_eval_config,
                output_float=score,
            )
        rows = [
            (str(trace.id), [1.0, 0.0], False),
            (str(uuid.uuid4()), [0.0, 1.0], True),
        ]
        start, end = _window()
        with patch.object(ep, "fetch_embedding_sample", return_value=rows):
            result = ep.compute_projection(str(project.id), start, end)
        by_id = {p["trace_id"]: p for p in result["points"]}
        assert by_id[str(trace.id)]["eval_score"] == pytest.approx(0.4)
        assert by_id[rows[1][0]]["eval_score"] is None

    def test_late_span_eval_is_left_out_of_eval_score(
        self, project, project_version, custom_eval_config
    ):
        from tracer.models.observation_span import EvalLogger, ObservationSpan
        from tracer.models.trace import Trace
        from tracer.services import embedding_projection as ep
        from tracer.utils.late_span import LATE_SPAN_KEY, SKIP_REASON

        mixed, only_late = (
            Trace.objects.create(
                project=project, project_version=project_version, name=name
            )
            for name in ("mixed", "only-late")
        )

        def span(trace, late):
            return ObservationSpan.objects.create(
                id=f"span_{uuid.uuid4().hex[:16]}",
                project=project,
                trace=trace,
                name="root",
                observation_type="llm",
                span_attributes={LATE_SPAN_KEY: True} if late else {},
            )

        fine = span(mixed, late=False)
        late = span(mixed, late=True)
        late_alone = span(only_late, late=True)
        for target, score, extra in (
            (fine, 0.8, {}),
            # A late span's eval is not assessed, so its zero is not a score.
            (late, 0.0, {}),
            # A persisted late-input skip on a span that is not late.
            (fine, 0.0, {"status": "skipped", "skipped_reason": SKIP_REASON}),
            (late_alone, 0.1, {}),
        ):
            EvalLogger.objects.create(
                trace=target.trace,
                observation_span=target,
                custom_eval_config=custom_eval_config,
                output_float=score,
                **extra,
            )
        rows = [
            (str(mixed.id), [1.0, 0.0], False),
            (str(only_late.id), [0.0, 1.0], False),
        ]
        start, end = _window()
        with patch.object(ep, "fetch_embedding_sample", return_value=rows):
            result = ep.compute_projection(str(project.id), start, end)
        by_id = {p["trace_id"]: p for p in result["points"]}
        assert by_id[str(mixed.id)]["eval_score"] == pytest.approx(0.8)
        assert by_id[str(only_late.id)]["eval_score"] is None


@pytest.mark.django_db
class TestCacheLifecycle:
    def test_request_enqueues_once_then_serves_cache(self, project):
        from tracer.services import embedding_projection as ep

        pid = str(project.id)
        start, end = _window()
        with patch.object(ep, "_enqueue") as enqueue:
            assert ep.request_projection(pid, start, end)["status"] == "pending"
            assert ep.request_projection(pid, start, end)["status"] == "pending"
        enqueue.assert_called_once()

        with patch.object(ep, "fetch_embedding_sample", return_value=_rows(10)):
            ep.build_projection(pid, start.isoformat(), end.isoformat())
        with patch.object(ep, "_enqueue") as enqueue:
            ready = ep.request_projection(pid, start, end)
        enqueue.assert_not_called()
        assert ready["status"] == "ready"
        assert len(ready["points"]) == 10

    def test_invalidate_drops_cached_projection(self, project, observe_project):
        from tracer.services import embedding_projection as ep

        start, end = _window()
        for p in (project, observe_project):
            with patch.object(ep, "fetch_embedding_sample", return_value=_rows(5)):
                ep.build_projection(str(p.id), start.isoformat(), end.isoformat())
        ep.invalidate_projection(str(project.id))
        assert ep.get_cached_projection(str(project.id), start, end) is None
        # other projects keep their cache
        assert ep.get_cached_projection(str(observe_project.id), start, end) is not None

    def test_storing_new_embeddings_invalidates(self, project):
        from tracer.queries import scan_clustering
        from tracer.services import embedding_projection as ep
        from tracer.types.scan_types import TraceInputData

        start, end = _window()
        with patch.object(ep, "fetch_embedding_sample", return_value=_rows(5)):
            ep.build_projection(str(project.id), start.isoformat(), end.isoformat())
        assert ep.get_cached_projection(str(project.id), start, end) is not None

        inp = MagicMock(spec=TraceInputData)
        inp.trace_id, inp.project_id, inp.has_issues = (
            str(uuid.uuid4()),
            str(project.id),
            False,
        )
        with (
            patch.object(scan_clustering, "ClickHouseVectorDB"),
            patch.object(scan_clustering, "ensure_trace_inputs_table"),
        ):
            scan_clustering.store_trace_input_embeddings([inp], [[0.1, 0.2]])
        assert ep.get_cached_projection(str(project.id), start, end) is None


# --------------------------------------------------------------------------
# API
# --------------------------------------------------------------------------

URL = "/tracer/embedding-projection/"


@pytest.mark.django_db
class TestProjectionApi:
    def _params(self, project):
        start, end = _window()
        return {
            "project_id": str(project.id),
            "start_date": start.isoformat(),
            "end_date": end.isoformat(),
        }

    def test_pending_then_ready(self, auth_client, project):
        from tracer.services import embedding_projection as ep

        with patch(
            "tracer.tasks.embedding_projection.compute_embedding_projection.delay"
        ) as delay:
            response = auth_client.get(URL, self._params(project))
        assert response.status_code == 200
        body = response.json()["result"]
        assert body["status"] == "pending"
        delay.assert_called_once()
        assert delay.call_args[0][0] == str(project.id)

        params = self._params(project)
        # The worker builds the window the view queued (rounded to the hour).
        with patch.object(ep, "fetch_embedding_sample", return_value=_rows(4)):
            ep.build_projection(*delay.call_args[0])
        response = auth_client.get(URL, params)
        body = response.json()["result"]
        assert body["status"] == "ready"
        assert len(body["points"]) == 4
        assert set(body["points"][0]) == POINT_KEYS

    def test_foreign_project_is_not_found(self, auth_client, user):
        org = Organization.objects.create(name="Elsewhere")
        ws = Workspace.objects.create(
            name="ws", organization=org, is_default=True, created_by=user
        )
        foreign = Project.objects.create(
            name="Foreign",
            organization=org,
            workspace=ws,
            trace_type="observe",
            model_type="GenerativeLLM",
        )
        with patch(
            "tracer.tasks.embedding_projection.compute_embedding_projection.delay"
        ) as delay:
            response = auth_client.get(URL, self._params(foreign))
        assert response.status_code == 404
        delay.assert_not_called()

    def test_rejects_inverted_window(self, auth_client, project):
        params = self._params(project)
        params["start_date"], params["end_date"] = (
            params["end_date"],
            params["start_date"],
        )
        response = auth_client.get(URL, params)
        assert response.status_code == 400

    def test_requires_authentication(self, api_client, project):
        response = api_client.get(URL, self._params(project))
        assert response.status_code in (401, 403)
