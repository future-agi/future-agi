"""A stored span and a stand-in span reader for tests of code that reads spans."""

from __future__ import annotations

from datetime import UTC, datetime

from tracer.services.trajectdb.span_reader import TrajectDbSpan

PROJECT_ID = "5a000000-0000-4000-8000-000000000001"
TRACE_ID = "5a7a0000-0000-4000-8000-000000000001"
OLD = datetime(2026, 11, 1, tzinfo=UTC)


def span(**over) -> TrajectDbSpan:
    """A span with every required field."""
    fields = {
        "id": "span-1",
        "project_id": PROJECT_ID,
        "trace_id": TRACE_ID,
        "parent_span_id": "",
        "name": "root",
        "observation_type": "llm",
        "operation_name": "",
        "start_time": OLD,
        "end_time": OLD,
        "latency_ms": 10,
        "model": "",
        "provider": "",
        "prompt_tokens": 0,
        "completion_tokens": 0,
        "total_tokens": 0,
        "cost": None,
        "status": "OK",
        "status_message": "",
        "org_id": None,
        "project_version_id": None,
        "end_user_id": None,
        "trace_session_id": None,
        "prompt_version_id": None,
        "prompt_label_id": None,
        "custom_eval_config_id": None,
        "input": "inline question",
        "output": "inline answer",
        "tags": "[]",
        "span_events": "[]",
        "metadata": "{}",
        "resource_attrs": "{}",
        "attributes_extra": "{}",
        "created_at": OLD,
    }
    fields.update(over)
    return TrajectDbSpan(**fields)


class FakeReader:
    """A context-manager reader whose span reads return ``spans``."""

    def __init__(self, spans=(), **returns):
        self.spans = list(spans)
        self.returns = returns
        self.calls: list[tuple[str, tuple, dict]] = []

    def __enter__(self):
        return self

    def __exit__(self, *_exc):
        return False

    def close(self):
        return None

    def __getattr__(self, name):
        def _call(*args, **kwargs):
            self.calls.append((name, args, kwargs))
            if name in self.returns:
                return self.returns[name]
            if name == "get":
                return self.spans[0] if self.spans else None
            return list(self.spans)

        return _call
