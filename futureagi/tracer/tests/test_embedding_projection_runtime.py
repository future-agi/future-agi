"""Embedding projector in a real deployment: the worker runs the job, a failed
build cools off instead of re-queueing, the read is bounded, windows are
rounded on the server, builds per project are capped, and a stale projection
is served while one rebuild runs."""

import uuid
from datetime import UTC, datetime, timedelta
from unittest.mock import MagicMock, patch

import numpy as np
import pytest
from django.core.cache import cache
from django.test import override_settings

LOCMEM = {
    "default": {
        "BACKEND": "django.core.cache.backends.locmem.LocMemCache",
        "LOCATION": "embedding-projection-runtime-tests",
    }
}
URL = "/tracer/embedding-projection/"


@pytest.fixture(autouse=True)
def _locmem_cache():
    with override_settings(CACHES=LOCMEM):
        cache.clear()
        yield
        cache.clear()


def _window():
    end = datetime(2026, 11, 10, 12, 0, tzinfo=UTC)
    return end - timedelta(days=7), end


def _rows(n, dim=8, seed=0):
    rng = np.random.default_rng(seed)
    return [
        (str(uuid.UUID(int=i + 1)), rng.normal(size=dim).tolist(), bool(i % 2))
        for i in range(n)
    ]


def test_the_worker_imports_the_projection_activity_on_the_large_queue():
    from tfc.temporal.common.registry import TEMPORAL_ACTIVITY_MODULES
    from tfc.temporal.drop_in.decorator import _ACTIVITY_REGISTRY

    assert "tracer.tasks.embedding_projection" in TEMPORAL_ACTIVITY_MODULES
    __import__("tracer.tasks.embedding_projection")
    assert _ACTIVITY_REGISTRY["compute_embedding_projection"]["queue"] == "tasks_l"


class TestBoundedRead:
    def _read(self, rows):
        from tracer.services import embedding_projection as ep

        db = MagicMock()
        db.execute_read.return_value = list(rows)
        start, end = _window()
        with (
            patch.object(ep, "ClickHouseVectorDB", return_value=db),
            patch.object(ep, "ensure_trace_inputs_table"),
        ):
            out = ep.fetch_embedding_sample("p-1", start, end)
        return db.execute_read.call_args[0][0], out

    def test_ids_are_picked_first_and_only_their_vectors_are_read(self):
        sql, _ = self._read([])
        outer, _, inner = sql.partition("trace_id IN (")
        assert inner, "the vectors are not read for a picked id list"
        # The pick orders and limits ids only; it never reads the vectors.
        assert "cityHash64" in inner and "LIMIT" in inner
        picked_columns = inner.split("FROM")[0]
        assert "trace_id" in picked_columns and "embedding" not in picked_columns
        assert "embedding" in outer.split("FROM")[0]

    def test_vectors_come_back_as_float32(self):
        _, out = self._read([("t1", [0.1, 0.2], False)])
        assert out[0][1].dtype == np.float32


class TestProjectionMemory:
    def test_projection_runs_in_float32_on_wide_vectors(self):
        from tracer.services.embedding_projection import project_2d

        rng = np.random.default_rng(3)
        wide = rng.normal(size=(30, 1536)).astype(np.float32)
        coords = project_2d(wide)
        assert coords.shape == (30, 2) and coords.dtype == np.float32
        assert np.all(np.isfinite(coords))

    def test_mixed_dimensions_keep_the_most_common_one(self, db):
        from tracer.services import embedding_projection as ep

        rows = _rows(6, dim=8) + _rows(2, dim=4, seed=9)
        rows[-1] = (str(uuid.UUID(int=99)), rows[-1][1], False)
        rows[-2] = (str(uuid.UUID(int=98)), rows[-2][1], False)
        start, end = _window()
        with patch.object(ep, "fetch_embedding_sample", return_value=rows):
            result = ep.compute_projection(str(uuid.uuid4()), start, end)
        assert result["sample_size"] == 6
        assert {p["trace_id"] for p in result["points"]} == {r[0] for r in rows[:6]}


@pytest.mark.django_db
class TestFailureCoolOff:
    def test_a_failed_build_reports_failed_and_does_not_requeue(self, project):
        from tracer.services import embedding_projection as ep

        pid = str(project.id)
        start, end = _window()
        with patch.object(ep, "_enqueue") as enqueue:
            assert ep.request_projection(pid, start, end)["status"] == "pending"
        enqueue.assert_called_once()
        with (
            patch.object(ep, "fetch_embedding_sample", side_effect=TimeoutError),
            pytest.raises(TimeoutError),
        ):
            ep.build_projection(pid, start.isoformat(), end.isoformat())
        with patch.object(ep, "_enqueue") as enqueue:
            for _ in range(3):
                assert ep.request_projection(pid, start, end)["status"] == "failed"
        enqueue.assert_not_called()
        assert ep.FAILED_TTL_SECONDS == 600

    def test_the_failed_status_is_part_of_the_response_contract(self):
        from tracer.serializers.embedding_projection import (
            EmbeddingProjectionSerializer,
        )

        assert "failed" in EmbeddingProjectionSerializer().fields["status"].choices
        assert "stale" in EmbeddingProjectionSerializer().fields


@pytest.mark.django_db
class TestQueueBounds:
    def test_the_server_rounds_the_window_to_the_hour(self, auth_client, project):
        start, end = _window()
        with patch(
            "tracer.tasks.embedding_projection.compute_embedding_projection.delay"
        ) as delay:
            for second in (1, 2, 3):
                auth_client.get(
                    URL,
                    {
                        "project_id": str(project.id),
                        "start_date": (start + timedelta(seconds=second)).isoformat(),
                        "end_date": (end - timedelta(seconds=second)).isoformat(),
                    },
                )
        delay.assert_called_once()
        _, queued_start, queued_end = delay.call_args[0]
        assert queued_start == start.isoformat() and queued_end == end.isoformat()

    def test_builds_in_flight_per_project_are_capped(self, project):
        from tracer.services import embedding_projection as ep

        start, end = _window()
        with patch.object(ep, "_enqueue") as enqueue:
            for hours in range(5):
                ep.request_projection(
                    str(project.id), start - timedelta(hours=hours), end
                )
        assert enqueue.call_count == ep.MAX_IN_FLIGHT_PER_PROJECT

    def test_a_request_over_the_cap_reports_busy_not_pending(self, project):
        from tracer.services import embedding_projection as ep

        start, end = _window()
        with patch.object(ep, "_enqueue") as enqueue:
            statuses = [
                ep.request_projection(
                    str(project.id), start - timedelta(hours=hours), end
                )["status"]
                for hours in range(ep.MAX_IN_FLIGHT_PER_PROJECT + 1)
            ]
        assert statuses[:-1] == ["pending"] * ep.MAX_IN_FLIGHT_PER_PROJECT
        assert statuses[-1] == "busy"
        assert enqueue.call_count == ep.MAX_IN_FLIGHT_PER_PROJECT

    def test_the_busy_status_is_part_of_the_response_contract(self):
        from tracer.serializers.embedding_projection import (
            EmbeddingProjectionSerializer,
        )

        assert "busy" in EmbeddingProjectionSerializer().fields["status"].choices

    def test_an_in_flight_counter_that_expires_mid_request_still_queues(self, project):
        from tracer.services import embedding_projection as ep

        start, end = _window()
        with (
            patch.object(ep, "_enqueue") as enqueue,
            patch.object(cache, "incr", side_effect=ValueError("expired")),
        ):
            result = ep.request_projection(str(project.id), start, end)
        assert result["status"] == "pending"
        enqueue.assert_called_once()


@pytest.mark.django_db
class TestStaleWhileRevalidate:
    def test_new_embeddings_serve_the_last_projection_while_one_rebuild_runs(
        self, project
    ):
        from tracer.services import embedding_projection as ep

        pid = str(project.id)
        start, end = _window()
        with patch.object(ep, "fetch_embedding_sample", return_value=_rows(5)):
            ep.build_projection(pid, start.isoformat(), end.isoformat())
        ep.invalidate_projection(pid)
        with patch.object(ep, "_enqueue") as enqueue:
            first = ep.request_projection(pid, start, end)
            second = ep.request_projection(pid, start, end)
        assert first["status"] == "ready" and first["stale"] is True
        assert len(first["points"]) == 5 and second["stale"] is True
        enqueue.assert_called_once()

    def test_a_cool_off_serves_the_last_projection_without_claiming_a_rebuild(
        self, project
    ):
        from tracer.services import embedding_projection as ep

        pid = str(project.id)
        start, end = _window()
        with patch.object(ep, "fetch_embedding_sample", return_value=_rows(4)):
            ep.build_projection(pid, start.isoformat(), end.isoformat())
        ep.invalidate_projection(pid)
        with (
            patch.object(ep, "fetch_embedding_sample", side_effect=TimeoutError),
            pytest.raises(TimeoutError),
        ):
            ep.build_projection(pid, start.isoformat(), end.isoformat())
        with patch.object(ep, "_enqueue") as enqueue:
            result = ep.request_projection(pid, start, end)
        enqueue.assert_not_called()
        assert result["status"] == "ready" and len(result["points"]) == 4
        assert result["stale"] is False

    def test_a_capped_project_serves_the_last_projection_without_claiming_a_rebuild(
        self, project
    ):
        from tracer.services import embedding_projection as ep

        pid = str(project.id)
        start, end = _window()
        with patch.object(ep, "fetch_embedding_sample", return_value=_rows(4)):
            ep.build_projection(pid, start.isoformat(), end.isoformat())
        ep.invalidate_projection(pid)
        cache.set(ep._inflight_key(pid), ep.MAX_IN_FLIGHT_PER_PROJECT, 600)
        with patch.object(ep, "_enqueue") as enqueue:
            result = ep.request_projection(pid, start, end)
        enqueue.assert_not_called()
        assert result["status"] == "ready" and result["stale"] is False

    def test_a_fresh_projection_is_not_stale(self, project):
        from tracer.services import embedding_projection as ep

        pid = str(project.id)
        start, end = _window()
        with patch.object(ep, "fetch_embedding_sample", return_value=_rows(3)):
            ep.build_projection(pid, start.isoformat(), end.isoformat())
        assert ep.request_projection(pid, start, end)["stale"] is False

    def test_a_cache_error_in_the_invalidation_hook_does_not_fail_the_insert(
        self, project
    ):
        from tracer.queries import scan_clustering
        from tracer.services import embedding_projection as ep
        from tracer.types.scan_types import TraceInputData

        inp = MagicMock(spec=TraceInputData)
        inp.trace_id, inp.project_id, inp.has_issues = (
            str(uuid.uuid4()),
            str(project.id),
            False,
        )
        with (
            patch.object(scan_clustering, "ClickHouseVectorDB"),
            patch.object(scan_clustering, "ensure_trace_inputs_table"),
            patch.object(ep, "invalidate_projection", side_effect=ConnectionError),
        ):
            assert scan_clustering.store_trace_input_embeddings([inp], [[0.1]]) == 1
