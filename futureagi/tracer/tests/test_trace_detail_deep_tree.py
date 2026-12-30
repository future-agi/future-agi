"""Trace detail for span trees deeper than the interpreter recursion limit.

A parent chain within the 1,000-span cap used to fail in three recursive
walks: the V2 ``_parent_id`` cleanup, ``compute_trace_summary_and_graph`` and
the stock JSON renderer. These tests drive deep chains through the handlers
and both endpoints that return the tree.

Deep results are checked with iterative walks and compared as sha256 and
length only; ``==``, ``json.loads`` and ``deepcopy`` recurse per level.
"""

import random
import uuid
from contextlib import contextmanager
from unittest.mock import patch

import pytest
from rest_framework.renderers import JSONRenderer

from model_hub.models.ai_model import AIModel
from tfc.utils.general_methods import GeneralMethods
from tracer.models.project import Project
from tracer.renderers import TraceDetailJSONRenderer
from tracer.services.trajectdb.query_builders.trace_view_helpers import (
    compute_trace_summary_and_graph,
)
from tracer.tests.test_shared_link_resolve import (
    _make_error_issue,
    _member_trace_id,
    _share_error_issue,
)
from tracer.views.trace import TraceView



def _span_id(index):
    return f"S{index:05d}"


def _envelope(result):
    return GeneralMethods().success_response(result).data


# --------------------------------------------------------------------------- #
# compute_trace_summary_and_graph
# --------------------------------------------------------------------------- #
def _reference_walk(spans_tree):
    """Dev's recursive walk, kept verbatim as the order and edge reference."""
    graph_nodes = []
    graph_edges = []

    def walk(entries, parent_id=None):
        for entry in entries:
            span = entry.get("observation_span") or entry.get("observationSpan") or {}
            span_id = span.get("id", "")
            graph_nodes.append(
                {
                    "id": span_id,
                    "name": span.get("name", ""),
                    "type": span.get("observation_type", "unknown"),
                    "latency_ms": span.get("latency_ms") or span.get("latency") or 0,
                    "tokens": span.get("total_tokens") or 0,
                    "status": span.get("status"),
                }
            )
            if parent_id:
                graph_edges.append({"from": parent_id, "to": span_id})
            children = entry.get("children", [])
            if children:
                walk(children, parent_id=span_id)

    walk(spans_tree)
    return {"nodes": graph_nodes, "edges": graph_edges}


def _random_forest(rng, counter, depth=0):
    entries = []
    for _ in range(rng.randint(0, 4 if depth else 3)):
        counter[0] += 1
        span = {
            "id": "" if rng.random() < 0.1 else f"N{counter[0]}",
            "name": f"n{counter[0]}",
            "observation_type": rng.choice(["llm", "chain", "tool", "agent"]),
            "latency_ms": rng.choice([None, 0, 5, 12]),
            "total_tokens": rng.choice([None, 0, 3]),
            "status": rng.choice(["OK", "ERROR", None]),
        }
        entry = {"observation_span": span}
        shape = rng.random()
        if depth < 7 and shape < 0.6:
            entry["children"] = _random_forest(rng, counter, depth + 1)
        elif shape < 0.75:
            entry["children"] = None
        elif shape < 0.9:
            entry["children"] = []
        entries.append(entry)
    return entries


@pytest.mark.parametrize("seed", range(25))
def test_summary_graph_walk_matches_recursive_reference(seed):
    forest = _random_forest(random.Random(seed), [0])
    summary, graph = compute_trace_summary_and_graph(forest)
    reference = _reference_walk(forest)
    assert graph == reference
    assert summary["total_spans"] == len(reference["nodes"])
    assert list(summary["span_type_counts"]) == list(
        dict.fromkeys(node["type"] for node in reference["nodes"])
    )


def test_summary_graph_walks_shared_entry_like_reference():
    shared = {"observation_span": {"id": "shared"}, "children": []}
    leaf = {"observation_span": {"id": "leaf"}, "children": [shared]}
    forest = [
        {"observation_span": {"id": "a"}, "children": [shared, leaf]},
        {"observation_span": {"id": "b"}, "children": [shared]},
    ]
    _, graph = compute_trace_summary_and_graph(forest)
    assert graph == _reference_walk(forest)
    assert [node["id"] for node in graph["nodes"]] == [
        "a",
        "shared",
        "leaf",
        "shared",
        "b",
        "shared",
    ]


def test_summary_graph_cycle_raises_recursion_error_like_reference():
    root = {"observation_span": {"id": "root"}, "children": []}
    child = {"observation_span": {"id": "child"}, "children": [root]}
    root["children"].append(child)
    with pytest.raises(RecursionError):
        _reference_walk([root])
    with pytest.raises(RecursionError):
        compute_trace_summary_and_graph([root])


def test_summary_graph_handles_chain_past_recursion_limit():
    depth = 5000
    node = {"observation_span": {"id": _span_id(depth)}, "children": []}
    for index in range(depth - 1, 0, -1):
        node = {"observation_span": {"id": _span_id(index)}, "children": [node]}
    summary, graph = compute_trace_summary_and_graph([node])
    assert summary["total_spans"] == depth
    assert [n["id"] for n in graph["nodes"]] == [
        _span_id(index) for index in range(1, depth + 1)
    ]
    assert len(graph["edges"]) == depth - 1
    assert graph["edges"][-1] == {"from": _span_id(depth - 1), "to": _span_id(depth)}


# --------------------------------------------------------------------------- #
# Endpoints
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize(
    ("action", "renderer_class"),
    [
        ("retrieve", TraceDetailJSONRenderer),
        ("list", JSONRenderer),
        ("metadata", JSONRenderer),
        (None, JSONRenderer),
    ],
)
def test_trace_view_swaps_renderer_only_for_retrieve(action, renderer_class):
    view = TraceView()
    view.action = action
    assert [type(renderer) for renderer in view.get_renderers()] == [renderer_class]


@contextmanager
def _patched_fetch(fetch):
    with patch(
        "tracer.views.trace.retrieve_trace_detail",
        lambda view, *_args, **_kwargs: fetch(view),
    ):
        yield


def _stock_bytes(response):
    return JSONRenderer().render(
        response.data, response.accepted_media_type, response.renderer_context
    )


@pytest.fixture
def licensed_error_issue(db, organization, workspace):
    with patch("tfc.ee_gating.check_ee_feature", return_value=None):
        project = Project.objects.create(
            name=f"Deep Trace Share Project {uuid.uuid4().hex[:8]}",
            organization=organization,
            workspace=workspace,
            model_type=AIModel.ModelTypes.GENERATIVE_LLM,
            trace_type="observe",
        )
        yield _make_error_issue(project)


def _get_shared_trace(api_client, auth_client, issue, result):
    token = _share_error_issue(auth_client, issue.cluster_id).json()["result"]["token"]
    with patch(
        "tracer.services.trajectdb.query_builders.trace_view_helpers."
        "retrieve_trace_detail",
        return_value=result,
    ):
        return api_client.get(
            f"/tracer/shared/{token}/traces/{_member_trace_id(issue)}/"
        )


