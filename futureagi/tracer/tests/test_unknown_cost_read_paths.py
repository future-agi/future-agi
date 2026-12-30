"""Unknown native billing must not be rendered as a verified zero charge."""


import pytest

from tracer.services.trajectdb.query_builders.trace_detail import (
    compute_trace_summary_and_graph,
)

pytestmark = pytest.mark.unit


def test_trace_detail_unknown_billable_cost_survives_mixed_known_spans():
    tree = [
        {
            "observation_span": {
                "id": "root",
                "name": "agent.turn",
                "observation_type": "agent",
                "cost": 0,
                "span_attributes": {
                    "fi.cost.kind": "unknown",
                    "fi.usage.contribution": "none",
                },
            },
            "children": [
                {
                    "observation_span": {
                        "id": "known",
                        "observation_type": "llm",
                        "cost": 1.25,
                    },
                    "children": [],
                },
                {
                    "observation_span": {
                        "id": "unknown",
                        "observation_type": "llm",
                        "cost": 0,
                        "span_attributes": {"fi.cost.kind": "unknown"},
                    },
                    "children": [],
                },
            ],
        }
    ]
    summary, _ = compute_trace_summary_and_graph(tree)
    assert summary["total_cost"] is None


def test_trace_detail_nonadditive_unknown_does_not_poison_confirmed_cost():
    tree = [
        {
            "observation_span": {
                "id": "root",
                "observation_type": "agent",
                "cost": 0,
                "span_attributes": {
                    "fi.cost.kind": "unknown",
                    "fi.usage.contribution": "none",
                },
            },
            "children": [
                {
                    "observation_span": {
                        "id": "known",
                        "observation_type": "llm",
                        "cost": 1.25,
                    },
                    "children": [],
                }
            ],
        }
    ]
    summary, _ = compute_trace_summary_and_graph(tree)
    assert summary["total_cost"] == 1.25


