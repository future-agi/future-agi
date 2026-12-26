"""Spans for the consumer-guard tests: an ``items_v1`` span hydrated through
the real ``hydrate_chspans`` with its item present (full content) or gone
(the stored preview is kept and the side is marked missing), and an inline
span. No ClickHouse: the items query is a stand-in callable."""

from __future__ import annotations

from datetime import UTC, datetime

from tracer.services.clickhouse.v2.span_reader import CHSpan
from tracer.services.clickhouse.v2.trajectory_hydration import (
    ENCODING_ITEMS_V1,
    hydrate_chspans,
    payload_checksum,
)
from tracer.tests.trajectory_envelope_fixtures import single_message_envelope

PROJECT_ID = "5a000000-0000-4000-8000-000000000001"
TRACE_ID = "5a7a0000-0000-4000-8000-000000000001"
SCOPE_ID = "5a5e0000-0000-4000-8000-000000000001"
MESSAGE = '{"role":"user","content":"the full question, never in the preview"}'
FULL_INPUT = "[" + MESSAGE + "]"
FULL_MARK = "the full question"
ITEM_HASH = payload_checksum(MESSAGE)
PREVIEW = "stored preview text"
INLINE_INPUT = "inline question"
OUTPUT = "inline answer"
# Old enough that a missing item is lost content, not replica lag.
OLD = datetime(2026, 11, 1, tzinfo=UTC)


def span(**over) -> CHSpan:
    """An inline span with every required column."""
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
        "input": INLINE_INPUT,
        "output": OUTPUT,
        "tags": "[]",
        "span_events": "[]",
        "metadata": "{}",
        "resource_attrs": "{}",
        "attributes_extra": "{}",
        "created_at": OLD,
    }
    fields.update(over)
    return CHSpan(**fields)


def items_v1_span(*, full: bool, **over) -> CHSpan:
    """An ``items_v1`` span after hydration: with its item present the input
    is the full rebuilt text; without it the preview stays and the input
    side's ``content_state`` is ``missing``. The output stays inline."""
    raw = span(
        **{
            "input": PREVIEW,
            "payload_encoding": ENCODING_ITEMS_V1,
            "payload_envelope": single_message_envelope(MESSAGE),
            "input_item_hashes": (ITEM_HASH,),
            "item_scope_id": SCOPE_ID,
            **over,
        }
    )
    items = [(SCOPE_ID, ITEM_HASH, MESSAGE)] if full else []
    (out,) = hydrate_chspans([raw], lambda _sql, _params: items)
    return out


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
