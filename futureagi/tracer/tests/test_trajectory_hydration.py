"""Which typed map, or the overflow, the writer puts each span attribute in."""

from __future__ import annotations

import pytest

from tracer.services.trajectdb.writers import adapter


@pytest.mark.unit
def test_adapter_split_attributes_keeps_scalars_in_their_typed_maps():
    # Error Feed, scalar filters (gen_ai.completion.0.finish_reason) and numeric
    # raw.* dashboards read these from the typed maps.
    s, n, b, extra = adapter.split_attributes(
        {
            "llm.input_messages.0.message.content": "hello",
            "llm.tools.0.tool.json_schema": "{}",
            "gen_ai.completion.0.finish_reason": "length",
            "raw.latency_ms": 12.5,
            "custom.large": "b" * 20_000,
            "input.value": '{"messages":[]}',
            "output.value": '{"choices":[]}',
        }
    )
    for k in (
        "llm.input_messages.0.message.content",
        "llm.tools.0.tool.json_schema",
        "gen_ai.completion.0.finish_reason",
        "custom.large",
    ):
        assert k in s and k not in extra
    assert n == {"raw.latency_ms": 12.5}
    assert b == {}
    assert "input.value" in extra and "output.value" in extra
