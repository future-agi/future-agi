"""A skill.load carrying gen_ai.agent.name still lands as a skill.load row.

The otel_genai adapter's detect() matches any gen_ai.* key, so a skill.load that
names its agent routes through that adapter. The load must keep its name, every
fi.skill.* attribute and its OTel type, and gain no span kind (observation_type
stays unknown).
"""

from types import SimpleNamespace
from unittest.mock import patch

import pytest

from tracer.services.clickhouse.v2.adapter import adapt
from tracer.utils.adapters import normalize_span_attributes
from tracer.utils.adapters.base import _detect_adapter
from tracer.utils.adapters.otel_genai import OtelGenAIAdapter
from tracer.utils.otel import _convert_single_span

PROJECT_ID = "44444444-4444-4444-8444-444444444444"
SKILL_ID = "33333333-3333-4333-8333-333333333333"
VERSION_ID = "11111111-1111-4111-8111-111111111111"
DIGEST = "sha256:" + "a" * 64

SUCCESS_STRINGS = {
    "fi.skill.id": SKILL_ID,
    "fi.skill.version_id": VERSION_ID,
    "fi.skill.digest": DIGEST,
    "fi.skill.name": "refund-policy",
    "fi.skill.requested_label": "production",
    "fi.skill.load.via": "host.claude-code",
    "fi.skill.load.evidence": "agent_read",
    "gen_ai.agent.name": "claude-code",
}
SUCCESS_NUMBERS = {
    "fi.skill.version": 3,
    "fi.skill.files": 2,
    "fi.skill.bytes": 2048,
}
SUCCESS_BOOLS = {
    "fi.skill.load.cached": True,
    "fi.skill.load.root_file": True,
}
FAILURE_STRINGS = {
    "fi.skill.name": "refund-policy",
    "fi.skill.requested_label": "production",
    "fi.skill.load.via": "host.codex",
    "error.type": "local_modification",
    "gen_ai.agent.name": "codex",
}

CASES = [
    pytest.param(
        SUCCESS_STRINGS, SUCCESS_NUMBERS, SUCCESS_BOOLS, "UNSET", id="success"
    ),
    pytest.param(FAILURE_STRINGS, {}, {}, "ERROR", id="failure"),
]


def _span(attributes, status):
    return {
        "span_id": "01" * 8,
        "trace_id": "02" * 16,
        "name": "skill.load",
        "scope": {"name": "futureagi.skills"},
        "project_name": "test",
        "project_type": "observe",
        "start_time": 1792024600000000000,
        "end_time": 1792024600000000000,
        "status": status,
        "attributes": dict(attributes),
    }


@pytest.mark.parametrize("strings,numbers,bools,status", CASES)
def test_otel_genai_adapter_matches_skill_load_with_agent_name(
    strings, numbers, bools, status
):
    attributes = {**strings, **numbers, **bools}
    assert isinstance(_detect_adapter(dict(attributes)), OtelGenAIAdapter)
    span = _span(attributes, status)
    normalize_span_attributes([span])
    assert span["name"] == "skill.load"
    # The adapter ran (source marker) and added nothing else: no span kind, no
    # llm.* aliases, no input/output.
    assert span["attributes"] == {**attributes, "gen_ai.trace.source": "traceai"}


@pytest.mark.parametrize("strings,numbers,bools,status", CASES)
def test_skill_load_with_agent_name_lands_as_unknown_skill_load_row(
    strings, numbers, bools, status
):
    attributes = {**strings, **numbers, **bools}
    span = _span(attributes, status)
    normalize_span_attributes([span])
    project = SimpleNamespace(id="project", trace_type="observe")
    with patch("tracer.utils.otel.calculate_cost_from_tokens", return_value=0):
        row = _convert_single_span(
            span, {("test", "org", "observe"): project}, {}, "org"
        )["observation_span"]
    assert row["name"] == "skill.load"
    assert row["observation_type"] == "unknown"
    assert row["status"] == status
    for key, value in attributes.items():
        assert row["span_attributes"][key] == value
    for key in ("fi.span.kind", "gen_ai.span.kind"):
        assert key not in row["span_attributes"]

    ch = adapt(
        {
            "project_id": PROJECT_ID,
            "trace_id": row["trace_id"],
            "id": row["id"],
            "name": row["name"],
            "observation_type": row["observation_type"],
            "start_time": row["start_time"],
            "status": row["status"],
            "span_attributes": row["span_attributes"],
        }
    )
    assert ch.name == "skill.load"
    assert ch.observation_type == "unknown"
    assert ch.status == status
    # Each fi.skill.* value keeps its OTel type, so it lands in its typed column.
    for key, value in strings.items():
        assert ch.attrs_string[key] == value
    for key, value in numbers.items():
        assert ch.attrs_number[key] == float(value)
        assert key not in ch.attrs_string
    for key, value in bools.items():
        assert ch.attrs_bool[key] == int(value)
        assert key not in ch.attrs_number
    for key in ("fi.span.kind", "gen_ai.span.kind"):
        assert key not in ch.attrs_string
