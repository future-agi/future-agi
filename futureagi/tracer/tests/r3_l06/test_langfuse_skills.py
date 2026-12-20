import json
from uuid import uuid4

import pytest

from tracer.utils.adapters import normalize_span_attributes
from tracer.utils.adapters.langfuse_skills import (
    external_trace_link,
    hub_runtime_metadata,
    normalize_langfuse_skills,
)


def test_availability_is_retained_never_synthesized_as_load():
    source = {
        "langfuse.project.id": "project-a",
        "langfuse.trace.id": "trace-a",
        "langfuse.observation.id": "observation-a",
        "langfuse.observation.metadata": json.dumps(
            {
                "available_skills": [{"name": "refund", "version": 4}],
                "private": "not retained",
            }
        ),
    }
    result = normalize_langfuse_skills(source)
    assert result["fi.external.langfuse.skills"]["available_skills"] == [
        {"name": "refund", "version": 4}
    ]
    assert "loaded_skills" not in json.dumps(result)
    assert "skill.load" not in json.dumps(result)
    assert "private" not in json.dumps(result)
    assert source["langfuse.trace.id"] == "trace-a"


def test_changed_hub_content_never_claims_old_external_version():
    resource, version = uuid4(), uuid4()
    result = hub_runtime_metadata(
        kind="agent_context",
        resource_id=resource,
        version_id=version,
        version=7,
        digest="sha256:" + "a" * 64,
        hub_origin="https://hub.example.test",
    )
    assert result["fi.context.version_id"] == str(version)
    assert result["fi.context.url"].endswith(f"/contexts/{resource}?version=7")
    assert not any("langfuse" in key for key in result)


def test_external_navigation_is_encoded_not_fetched():
    result = external_trace_link(
        origin="https://traces.example.test",
        project_id="private/project",
        trace_id="trace?query",
        observation_id="span#1",
    )
    assert (
        result
        == "https://traces.example.test/project/private%2Fproject/traces/trace%3Fquery?observation=span%231"
    )
    with pytest.raises(ValueError):
        external_trace_link(
            origin="https://name:secret@example.test",
            project_id="p",
            trace_id="t",
            observation_id="s",
        )


def test_metadata_bounds_and_flattened_fields():
    assert normalize_langfuse_skills({"langfuse.skills.available": "x" * 65537}) == {
        "fi.external.langfuse.skills_status": "too_large"
    }
    result = normalize_langfuse_skills(
        {
            "langfuse.observation.metadata.fi.context.version_id": "synthetic-id",
            "langfuse.observation.metadata.available_skills": [],
        }
    )
    assert result["fi.external.langfuse.skills"]["available_skills"] == []
    assert (
        result["fi.external.langfuse.skills"]["fi.context.version_id"] == "synthetic-id"
    )


@pytest.mark.parametrize("flattened", [False, True])
def test_langfuse_skill_metadata_never_becomes_a_skill_load(flattened):
    # Adapter level only: usage loads and verdict cohorts are ClickHouse reads.
    # They need a skill.load name and a top-level fi.skill.version_id, and this
    # path produces neither.
    metadata = {
        "available_skills": [{"name": "refund-policy", "version": 4}],
        "loaded_skills": [{"name": "refund-policy", "version": 4}],
        "skills": ["refund-policy"],
        "fi.skill.version_id": "11111111-1111-4111-8111-111111111111",
        "fi.skill.load.via": "host.claude-code",
    }
    attributes = {
        "langfuse.observation.type": "span",
        "langfuse.project.id": "project-a",
        "langfuse.trace.id": "trace-a",
        "langfuse.observation.id": "observation-a",
        "langfuse.skills.available": ["refund-policy"],
    }
    if flattened:
        # Flattened metadata carries non-string values as JSON strings.
        sent = {
            key: value if isinstance(value, str) else json.dumps(value)
            for key, value in metadata.items()
        }
        for key, value in sent.items():
            attributes[f"langfuse.observation.metadata.{key}"] = value
    else:
        sent = metadata
        attributes["langfuse.observation.metadata"] = json.dumps(metadata)
    span = {"name": "agent-turn", "attributes": attributes}

    normalize_span_attributes([span])

    attrs = span["attributes"]
    assert span["name"] == "agent-turn"
    assert [
        key
        for key in attrs
        if key.startswith(("fi.skill.", "fi.skills.", "fi.context.", "langfuse."))
    ] == []
    assert attrs["fi.external.langfuse.skills_status"] == "retained"
    retained = attrs["fi.external.langfuse.skills"]
    for key, value in sent.items():
        assert retained[key] == value
    assert retained["langfuse.skills.available"] == ["refund-policy"]
    assert retained["langfuse.trace.id"] == "trace-a"


NATIVE_AVAILABLE = json.dumps(
    [
        {"name": "refund-policy", "version": 4},
        {"name": "billing", "version": 1},
    ]
)


def test_native_skills_available_is_retained_as_sent():
    result = normalize_langfuse_skills(
        {
            "langfuse.observation.skills_available": NATIVE_AVAILABLE,
            "langfuse.observation.input": json.dumps({"private": "not retained"}),
        }
    )
    assert result == {
        "fi.external.langfuse.skills": {
            "langfuse.observation.skills_available": NATIVE_AVAILABLE
        },
        "fi.external.langfuse.skills_status": "retained",
    }


def test_native_skills_available_survives_the_adapter_on_any_observation():
    span = {
        "name": "agent-turn",
        "attributes": {
            "langfuse.observation.type": "span",
            "langfuse.observation.skills_available": NATIVE_AVAILABLE,
        },
    }

    normalize_span_attributes([span])

    attrs = span["attributes"]
    assert attrs["fi.external.langfuse.skills"] == {
        "langfuse.observation.skills_available": NATIVE_AVAILABLE
    }
    assert not [key for key in attrs if key.startswith("fi.external.skill_read.")]
    assert not [key for key in attrs if key.startswith("langfuse.")]


def test_read_with_native_availability_is_marked_unverified_never_a_skill_load():
    # Availability and a metadata version id on a successful Read tool
    # observation are retained, the read is marked unverified, and no top-level
    # fi.skill.*, fi.skills.* or fi.context.* key appears.
    span = {
        "name": "Read",
        "status": "OK",
        "attributes": {
            "langfuse.observation.type": "tool",
            "langfuse.observation.skills_available": NATIVE_AVAILABLE,
            "langfuse.observation.metadata": json.dumps(
                {
                    "loaded_skills": [{"name": "refund-policy", "version": 4}],
                    "fi.skill.version_id": "11111111-1111-4111-8111-111111111111",
                }
            ),
            "langfuse.observation.input": json.dumps(
                {"file_path": "/home/u/.claude/skills/refund-policy/SKILL.md"}
            ),
            "langfuse.observation.output": json.dumps("# Refund policy"),
        },
    }

    normalize_span_attributes([span])

    attrs = span["attributes"]
    assert span["name"] == "Read"
    assert [
        key
        for key in attrs
        if key.startswith(("fi.skill.", "fi.skills.", "fi.context.", "langfuse."))
    ] == []
    retained = attrs["fi.external.langfuse.skills"]
    assert retained["langfuse.observation.skills_available"] == NATIVE_AVAILABLE
    assert retained["fi.skill.version_id"] == "11111111-1111-4111-8111-111111111111"
    marker = {
        key: value
        for key, value in attrs.items()
        if key.startswith("fi.external.skill_read.")
    }
    assert marker == {
        "fi.external.skill_read.evidence": "agent_read_unverified",
        "fi.external.skill_read.name": "refund-policy",
        "fi.external.skill_read.tool": "Read",
    }


@pytest.mark.parametrize("bad", [float("nan"), float("inf"), float("-inf")])
def test_nonfinite_double_in_skill_keys_is_stored_as_null(bad):
    metadata = '{"available_skills": [{"score": 1e400}]}'
    result = normalize_langfuse_skills(
        {
            "langfuse.trace.id": "trace-a",
            "langfuse.project.id": bad,
            "langfuse.skill.score": bad,
            "langfuse.skills.scores": {"a": bad, "b": 1.5},
            "langfuse.skill.label": "NaN",
            "langfuse.observation.metadata": metadata,
            "langfuse.observation.skills_available": bad,
        }
    )

    assert result["fi.external.langfuse.skills_status"] == "retained"
    retained = result["fi.external.langfuse.skills"]
    assert retained == {
        "langfuse.trace.id": "trace-a",
        "langfuse.project.id": None,
        "langfuse.skill.score": None,
        "langfuse.skills.scores": {"a": None, "b": 1.5},
        "langfuse.skill.label": "NaN",
        "available_skills": [{"score": None}],
        "langfuse.observation.skills_available": None,
    }


def _nested_list_json(depth):
    return "[" * depth + "]" * depth


def test_deeply_nested_metadata_string_never_raises():
    source = {
        "langfuse.trace.id": "trace-a",
        "langfuse.observation.metadata": '{"skills": ' + _nested_list_json(600) + "}",
    }

    result = normalize_langfuse_skills(source)

    assert result["fi.external.langfuse.skills_status"] in {"retained", "invalid"}


def _nested_list(depth):
    value: list = []
    for _ in range(depth):
        value = [value]
    return value


def test_nesting_past_the_recursion_limit_is_invalid_not_raised():
    result = normalize_langfuse_skills(
        {"langfuse.trace.id": "trace-a", "langfuse.skill.tree": _nested_list(5000)}
    )

    assert result == {"fi.external.langfuse.skills_status": "invalid"}


def test_native_availability_past_the_recursion_limit_is_dropped_as_invalid():
    result = normalize_langfuse_skills(
        {
            "langfuse.trace.id": "trace-a",
            "langfuse.observation.skills_available": _nested_list(5000),
        }
    )

    assert result["fi.external.langfuse.skills_status"] == "invalid"
    assert result["fi.external.langfuse.skills"] == {"langfuse.trace.id": "trace-a"}


def test_non_string_attribute_keys_are_ignored():
    meta = {float("nan"): "ignored", "skills": ["a"]}
    result = normalize_langfuse_skills(
        {
            float("nan"): "ignored",
            "langfuse.trace.id": "trace-a",
            "langfuse.observation.metadata": meta,
        }
    )

    assert result["fi.external.langfuse.skills_status"] == "retained"
    assert result["fi.external.langfuse.skills"] == {
        "langfuse.trace.id": "trace-a",
        "skills": ["a"],
    }
