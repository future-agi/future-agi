"""Row isolation when a span batch insert fails for a non-duplicate reason.

The batch is written with one all-or-nothing COPY. Besides the primary-key
fallback, any other database failure (for example an over-length value) must
drop only the unwritable rows, keep the healthy ones, and log each dropped row
by its id and error codes, never its values. Non-database exceptions must
propagate with their traceback.
"""

import uuid
from datetime import timedelta
from unittest.mock import patch

import psycopg
import pytest
from django.db import DatabaseError
from django.utils import timezone

from tracer.models.observation_span import ObservationSpan
from tracer.utils import trace_ingestion
from tracer.utils.trace_ingestion import _bulk_insert_observation_spans

# `name` is varchar(2000); this overflows it and is rejected by COPY with a
# data error that serialization scrubbing does not cover.
_OVERLONG_NAME = "x" * 3000


def _make_span(project, trace, *, name="span"):
    return ObservationSpan(
        id=f"span_{uuid.uuid4().hex[:16]}",
        project=project,
        trace=trace,
        name=name,
        observation_type="llm",
        start_time=timezone.now() - timedelta(seconds=5),
        end_time=timezone.now(),
        input={"content": "hello"},
        status="OK",
    )


def _persisted(spans):
    return set(
        ObservationSpan.objects.filter(id__in=[s.id for s in spans]).values_list(
            "id", flat=True
        )
    )


@pytest.mark.integration
class TestSpanBatchPoisonIsolation:
    def test_bad_row_keeps_good_rows_and_logs_it_without_its_values(
        self, db, project, trace
    ):
        good_a = _make_span(project, trace, name="good_a")
        poison = _make_span(project, trace, name=_OVERLONG_NAME)
        good_b = _make_span(project, trace, name="good_b")

        with patch.object(trace_ingestion, "logger") as mock_logger:
            _bulk_insert_observation_spans([good_a, poison, good_b])

        persisted = _persisted([good_a, poison, good_b])
        assert persisted == {good_a.id, good_b.id}

        row_calls = [
            c
            for c in mock_logger.error.call_args_list
            if c.args and c.args[0] == "observation_span_dropped_unwritable_row"
        ]
        assert len(row_calls) == 1
        fields = row_calls[0].kwargs
        assert fields["span_id"] == str(poison.id)
        assert fields["sqlstate"]
        # The server's error text quotes the failing value, so neither the
        # text nor the exception is logged.
        assert "exc_info" not in fields
        assert all("x" * 20 not in str(value) for value in fields.values())

    def test_large_batch_isolates_single_bad_row(self, db, project, trace):
        good = [_make_span(project, trace, name=f"good_{i}") for i in range(20)]
        poison = _make_span(project, trace, name=_OVERLONG_NAME)

        _bulk_insert_observation_spans(good[:10] + [poison] + good[10:])

        assert _persisted(good) == {s.id for s in good}
        assert poison.id not in _persisted([poison])

    def test_all_rows_failing_raises(self, db, project, trace):
        spans = [_make_span(project, trace, name=_OVERLONG_NAME) for _ in range(2)]

        with pytest.raises((DatabaseError, psycopg.Error)):
            _bulk_insert_observation_spans(spans)

    def test_non_database_error_keeps_traceback(self, db, project, trace):
        span = _make_span(project, trace)

        def _boom(model, objects):
            raise ValueError("not a database problem")

        with patch.object(trace_ingestion, "_bulk_create_with_copy", _boom):
            with pytest.raises(ValueError) as excinfo:
                _bulk_insert_observation_spans([span])

        assert "_boom" in [entry.name for entry in excinfo.traceback]
        assert not _persisted([span])

    def test_clean_batch_unchanged(self, db, project, trace):
        spans = [_make_span(project, trace, name=f"clean_{i}") for i in range(3)]

        _bulk_insert_observation_spans(spans)

        assert _persisted(spans) == {s.id for s in spans}
