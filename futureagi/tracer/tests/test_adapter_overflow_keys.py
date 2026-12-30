"""Which llm.prompt* keys the backfill adapter keeps typed, in lockstep with
fi-collector/pkg/adapter/adapter.go (TestSplit covers the same keys)."""

from __future__ import annotations


import pytest

from tracer.services.trajectdb.writers.adapter import split_attributes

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


