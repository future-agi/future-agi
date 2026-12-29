"""Which llm.prompt* keys the backfill adapter keeps typed, in lockstep with
fi-collector/pkg/adapter/adapter.go (TestSplit covers the same keys)."""

from __future__ import annotations

import json
import uuid
from datetime import UTC, datetime

import pytest

from tracer.services.clickhouse.v2.adapter import adapt, split_attributes

pytestmark = pytest.mark.unit

ATTRS = {
    "llm.prompt_template.version": "v2.4",
    "llm.prompt_template.template": "Answer {question}",
    "llm.prompt.0.role": "user",
}


def test_split_keeps_the_prompt_template_version_typed():
    strings, _, _, extra = split_attributes(dict(ATTRS))
    assert strings["llm.prompt_template.version"] == "v2.4"
    assert "llm.prompt_template.version" not in extra
    for key in ("llm.prompt_template.template", "llm.prompt.0.role"):
        assert extra[key] == ATTRS[key]
        assert key not in strings


def test_adapt_writes_the_prompt_template_version_to_attrs_string():
    row = adapt(
        {
            "project_id": str(uuid.uuid4()),
            "trace_id": str(uuid.uuid4()),
            "id": "span-1",
            "name": "llm",
            "observation_type": "llm",
            "start_time": datetime(2026, 12, 1, tzinfo=UTC),
            "span_attributes": dict(ATTRS),
        }
    )
    extra = json.loads(row.attributes_extra)
    assert row.attrs_string["llm.prompt_template.version"] == "v2.4"
    assert "llm.prompt_template.version" not in extra
    for key in ("llm.prompt_template.template", "llm.prompt.0.role"):
        assert extra[key] == ATTRS[key]
        assert key not in row.attrs_string
