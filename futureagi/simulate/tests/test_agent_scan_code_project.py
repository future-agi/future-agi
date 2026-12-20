"""Unit tests for optional code_project propagation on AgentScan serializers."""

from __future__ import annotations

import uuid
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from simulate.serializers.agent_reading import AGENT_SCAN_SCHEMA, AgentScanSerializer
from simulate.serializers.response.agent_connect import AgentScanResponseSerializer
from simulate.views.agent_connect import _scan_body


def _base_found_agent(**overrides):
    agent = {
        "name": "support-agent",
        "subfolder": "",
        "entry": "main.py",
        "entry_options": [],
        "framework": {"name": "langgraph", "version": "0.2.0", "label": "LangGraph"},
        "confidence": "high",
        "evidence": ["main.py"],
        "env_names": ["OPENAI_API_KEY"],
        "required_env_names": ["OPENAI_API_KEY"],
        "required_env_choices": [],
        "estimates": {"tools": 2, "prompt_files": 1},
        "instrumentation": "traceai",
    }
    agent.update(overrides)
    return agent


@pytest.mark.unit
@pytest.mark.parametrize(
    ("raw_value", "expected"),
    [
        ("support-bot-prod", "support-bot-prod"),
        (None, None),
        ("", ""),
    ],
)
def test_agent_scan_serializer_accepts_optional_code_project(raw_value, expected):
    payload = {
        "schema_version": AGENT_SCAN_SCHEMA,
        "status": "found",
        "commit_sha": "a" * 40,
        "agents": [_base_found_agent(code_project=raw_value)],
        "truncated": False,
        "error": None,
    }
    serializer = AgentScanSerializer(data=payload)
    assert serializer.is_valid(), serializer.errors
    assert serializer.validated_data["agents"][0]["code_project"] == expected


@pytest.mark.unit
def test_agent_scan_serializer_defaults_omitted_code_project_to_none():
    payload = {
        "schema_version": AGENT_SCAN_SCHEMA,
        "status": "found",
        "commit_sha": "b" * 40,
        "agents": [_base_found_agent()],
        "truncated": False,
        "error": None,
    }
    serializer = AgentScanSerializer(data=payload)
    assert serializer.is_valid(), serializer.errors
    assert serializer.validated_data["agents"][0]["code_project"] is None


@pytest.mark.unit
def test_scan_body_and_response_serializer_preserve_or_null_code_project():
    scan = SimpleNamespace(
        id=uuid.uuid4(),
        status="found",
        organization_id=uuid.uuid4(),
        workspace_id=uuid.uuid4(),
        source={"kind": "github", "repository": "acme/support", "ref": "main"},
        report={
            "commit_sha": "c" * 40,
            "agents": [
                _base_found_agent(code_project="  my-tracing-project  "),
                _base_found_agent(name="blank-agent", code_project="   "),
                _base_found_agent(name="omitted-agent"),
            ],
            "truncated": False,
            "error": None,
        },
        failure=None,
    )

    with patch(
        "simulate.views.agent_connect.agent_connect.existing_connected_agents",
        return_value=[None, None, None],
    ):
        body = _scan_body(scan)

    serialized = AgentScanResponseSerializer(body).data
    assert [agent["code_project"] for agent in serialized["agents"]] == [
        "my-tracing-project",
        None,
        None,
    ]
