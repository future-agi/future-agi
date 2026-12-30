"""A synthetic source trace and a reviewed test case for the capture tests."""

import json
from uuid import uuid4

import pytest
from django.utils import timezone

from model_hub.services.skills_hub.v12 import trace_source
from tracer.models.project import Project


@pytest.fixture
def trace(principal, monkeypatch):
    """The trace reference and the stored span the capture reads, as the span
    reader returns it. Only that read is a stand-in: authorization, extraction
    and transactions stay real. A test may change ``row`` before it reads."""
    project = Project.no_workspace_objects.create(
        organization_id=principal.scope.organization_id,
        workspace_id=principal.scope.workspace_id,
        name="Synthetic source",
        model_type="GenerativeLLM",
        trace_type="observe",
    )
    now = timezone.now()
    row = {
        "start_time": now,
        "observation_type": "generation",
        "service_name": "synthetic-app",
        "version_ns": 1,
        "input": json.dumps(
            {
                "messages": [
                    {"role": "system", "content": "Private system instructions"},
                    {"role": "user", "content": "Check a synthetic refund."},
                    {
                        "role": "assistant",
                        "content": "Failed answer must not become expected truth",
                        "reasoning": "never copy",
                    },
                    {
                        "role": "tool",
                        "content": [
                            {"type": "text", "text": "Refund operation completed."},
                            {"type": "thinking", "text": "Private reasoning"},
                        ],
                    },
                ]
            }
        ),
        "output": "Wrong answer",
        "metadata": "{}",
        "attributes_extra": "{}",
        "attrs_string": {},
    }
    ref = {
        "project_id": project.pk,
        "trace_id": "synthetic-trace",
        "span_id": "synthetic-span",
        "start_time": now,
    }

    def newest_spans(asked):
        assert asked["project_id"] == str(project.pk)
        assert asked["trace_id"] == ref["trace_id"]
        assert asked["span_id"] == ref["span_id"]
        assert set(row) == set(trace_source._SOURCE_FIELDS)
        return [dict(row)]

    monkeypatch.setattr(trace_source, "_newest_spans", newest_spans)
    return ref, row


def case_input():
    return {
        "id": str(uuid4()),
        "title": "Reviewed synthetic refund",
        "source_group_id": "cannot-forge-lineage",
        "prompt": "Check a synthetic refund for [redacted].",
        "fixtures": [],
        "expected_trigger": None,
        "checks": [
            {
                "id": str(uuid4()),
                "kind": "contains",
                "critical": True,
                "config": {"text": "review", "case_sensitive": False},
            }
        ],
        "reviewed": True,
    }
