"""Branch metadata usage follows the scheduled Temporal activity and branch slot."""

import asyncio
import sys
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from threading import Event
from types import ModuleType, SimpleNamespace
from unittest.mock import Mock

import pytest
from temporalio.testing import ActivityEnvironment

from tfc.temporal.simulate import activities
from tfc.temporal.simulate.types import PrepareScenarioInput, ProcessSingleBranchInput


_AGENT_CONTEXT = {"organization_id": "example-org"}
_BRANCH = {"path": ["example-node"]}


@pytest.fixture
def branch_events(monkeypatch):
    events = []
    generator = Mock()
    generator.return_value.get_branch_with_messages_and_prompts.side_effect = (
        lambda branch, graph_id: branch
    )
    modules = {
        "ee.agenthub.scenario_graph.graph_generator": {
            "ConversationGraphGenerator": generator,
        },
        "ee.agenthub.scenario_graph.services.branch_metadata": {
            "create_branch_metadata_dict": lambda branch: (
                {"branch_name": branch["path"][0]},
                {"total_cost": 0.01, "token_usage": {}},
            ),
        },
        "ee.usage.schemas.event_types": {
            "BillingEventType": SimpleNamespace(SYNTHETIC_DATA_GENERATION="synthetic"),
        },
        "ee.usage.schemas.events": {"UsageEvent": lambda **kwargs: kwargs},
        "ee.usage.services.metering": {
            "check_usage": lambda *args: SimpleNamespace(allowed=True),
        },
        "ee.usage.services.config": {
            "BillingConfig": SimpleNamespace(
                get=lambda: SimpleNamespace(calculate_ai_credits=lambda amount: 1),
            ),
        },
        "ee.usage.services.emitter": {"emit": events.append},
    }
    for name, attributes in modules.items():
        module = ModuleType(name)
        vars(module).update(attributes)
        monkeypatch.setitem(sys.modules, name, module)
    monkeypatch.setattr(activities, "token_usage_properties", lambda usage: {})
    monkeypatch.setattr("django.db.close_old_connections", Mock())
    return events


async def _run_attempt(fn, input, *, attempt, run_id="run-1", activity_id="act-1"):
    env = ActivityEnvironment()
    env.info = replace(
        env.info, workflow_run_id=run_id, activity_id=activity_id, attempt=attempt
    )
    return await env.run(fn, input)


class _CompletionLost(BaseException):
    """Simulate worker loss, not a selection error returned as a FAILED result."""


@pytest.mark.unit
def test_prepare_retry_reuses_distinct_ids_for_branch_slots(monkeypatch, branch_events):
    monkeypatch.setattr(
        activities.Scenarios.objects,
        "get",
        Mock(
            return_value=SimpleNamespace(organization=SimpleNamespace(id="example-org"))
        ),
    )
    setup_results = [
        {"status": "COMPLETED", "graph_id": graph_id, "agent_context": _AGENT_CONTEXT}
        for graph_id in ("graph-first", "graph-rebuilt", "graph-new-run")
    ]
    monkeypatch.setattr(
        activities, "_setup_graph_scenario_sync", Mock(side_effect=setup_results)
    )
    monkeypatch.setattr(activities, "_extract_intents_sync", Mock(return_value={}))
    # Identical payloads still represent three independently metered slots.
    monkeypatch.setattr(
        activities,
        "_get_branches_sync",
        Mock(
            return_value={
                "status": "COMPLETED",
                "branches": [dict(_BRANCH) for _ in range(3)],
            }
        ),
    )

    def select(metadata, *_args):
        assert len(metadata) == 3
        if len(branch_events) == 3:
            raise _CompletionLost
        return {"status": "COMPLETED", "selected_metadata": []}

    monkeypatch.setattr(activities, "_select_branches_sync", select)
    fn = activities.prepare_scenario_activity
    input = PrepareScenarioInput(scenario_id="example-scenario", validated_data={})

    with pytest.raises(_CompletionLost):
        asyncio.run(_run_attempt(fn, input, attempt=1))
    assert len(branch_events) == 3

    retry = asyncio.run(_run_attempt(fn, input, attempt=2))
    assert retry.status == "COMPLETED"
    assert retry.graph_id == "graph-rebuilt"
    assert len(branch_events) == 6

    new_run = asyncio.run(_run_attempt(fn, input, attempt=1, run_id="run-2"))
    assert new_run.status == "COMPLETED"
    assert len(branch_events) == 9

    # The threads need not emit in the same order on each attempt.
    first_ids = {event.get("event_id") for event in branch_events[:3]}
    retry_ids = {event.get("event_id") for event in branch_events[3:6]}
    new_ids = {event.get("event_id") for event in branch_events[6:9]}
    assert None not in first_ids
    assert len(first_ids) == 3
    assert retry_ids == first_ids
    assert None not in new_ids
    assert len(new_ids) == 3
    assert new_ids.isdisjoint(first_ids)


@pytest.mark.unit
def test_direct_branch_retry_reuses_id_only_for_same_run_and_activity(branch_events):
    fn = activities.process_single_branch_activity
    input = ProcessSingleBranchInput(_BRANCH, "example-graph", _AGENT_CONTEXT)

    for attempt in (
        {"attempt": 1},
        {"attempt": 2},
        {"attempt": 1, "run_id": "run-2"},
        {"attempt": 1, "activity_id": "act-2"},
    ):
        result = asyncio.run(_run_attempt(fn, input, **attempt))
        assert result.status == "COMPLETED"

    assert len(branch_events) == 4
    first, retried, new_run, new_activity = (
        event.get("event_id") for event in branch_events
    )
    assert first is not None
    assert first == retried
    assert None not in (new_run, new_activity)
    assert len({first, new_run, new_activity}) == 3


@pytest.mark.unit
def test_branch_without_activity_context_still_emits(branch_events):
    result = activities._process_single_branch_sync(
        _BRANCH, "example-graph", _AGENT_CONTEXT, "voice"
    )

    assert result["status"] == "COMPLETED"
    assert len(branch_events) == 1
    assert branch_events[0]["properties"]["source"] == "simulate_process_single_branch"
    assert "event_id" not in branch_events[0]


@pytest.mark.unit
def test_prepare_retry_keeps_each_branch_id_when_branches_come_back_reordered(
    monkeypatch, branch_events
):
    monkeypatch.setattr(
        activities.Scenarios.objects,
        "get",
        Mock(
            return_value=SimpleNamespace(organization=SimpleNamespace(id="example-org"))
        ),
    )
    monkeypatch.setattr(
        activities,
        "_setup_graph_scenario_sync",
        Mock(
            return_value={
                "status": "COMPLETED",
                "graph_id": "example-graph",
                "agent_context": _AGENT_CONTEXT,
            }
        ),
    )
    monkeypatch.setattr(activities, "_extract_intents_sync", Mock(return_value={}))
    # The retry lists the same three branches in another order.
    listings = (["a", "b", "c"], ["c", "a", "b"])
    monkeypatch.setattr(
        activities,
        "_get_branches_sync",
        Mock(
            side_effect=[
                {"status": "COMPLETED", "branches": [{"path": [x]} for x in labels]}
                for labels in listings
            ]
        ),
    )
    monkeypatch.setattr(
        sys.modules["ee.agenthub.scenario_graph.services.branch_metadata"],
        "create_branch_metadata_dict",
        lambda branch: (
            {"branch_name": branch["path"][0]},
            {"total_cost": 0.01, "token_usage": {"example_branch": branch["path"][0]}},
        ),
    )
    monkeypatch.setattr(activities, "token_usage_properties", lambda usage: usage)

    def select(metadata, *_args):
        if len(branch_events) == 3:
            raise _CompletionLost
        return {"status": "COMPLETED", "selected_metadata": []}

    monkeypatch.setattr(activities, "_select_branches_sync", select)
    fn = activities.prepare_scenario_activity
    input = PrepareScenarioInput(scenario_id="example-scenario", validated_data={})

    with pytest.raises(_CompletionLost):
        asyncio.run(_run_attempt(fn, input, attempt=1))
    retry = asyncio.run(_run_attempt(fn, input, attempt=2))
    assert retry.status == "COMPLETED"
    assert len(branch_events) == 6

    ids_by_branch = {}
    for event in branch_events:
        branch = event["properties"]["example_branch"]
        ids_by_branch.setdefault(branch, set()).add(event.get("event_id"))
    assert sorted(ids_by_branch) == ["a", "b", "c"]
    for ids in ids_by_branch.values():
        assert len(ids) == 1
        assert None not in ids
    assert len(set().union(*ids_by_branch.values())) == 3


@pytest.fixture
def regenerated_prepare(monkeypatch, branch_events):
    """Stub graph generation and branch LLM calls, not the fan-out or emission."""

    def configure(retry_listing, *, before_first_c=None, first_b_published=None):
        graph_data = {
            "graph-first": ("bc", 10),
            "graph-retry": (retry_listing, 20),
            "graph-new-run": (retry_listing, 30),
        }
        monkeypatch.setattr(
            activities.Scenarios.objects,
            "get",
            Mock(
                return_value=SimpleNamespace(
                    organization=SimpleNamespace(id="example-org")
                )
            ),
        )
        monkeypatch.setattr(
            activities,
            "_setup_graph_scenario_sync",
            Mock(
                side_effect=[
                    {
                        "status": "COMPLETED",
                        "graph_id": graph_id,
                        "agent_context": _AGENT_CONTEXT,
                    }
                    for graph_id in graph_data
                ]
            ),
        )
        monkeypatch.setattr(activities, "_extract_intents_sync", Mock(return_value={}))

        def get_branches(graph_id, _agent_context):
            return {
                "status": "COMPLETED",
                "branches": [{"path": [label]} for label in graph_data[graph_id][0]],
            }

        monkeypatch.setattr(activities, "_get_branches_sync", get_branches)
        generator = sys.modules[
            "ee.agenthub.scenario_graph.graph_generator"
        ].ConversationGraphGenerator
        generator.return_value.get_branch_with_messages_and_prompts.side_effect = (
            lambda branch, graph_id: {**branch, "graph_id": graph_id}
        )

        def metadata(branch):
            label, graph_id = branch["path"][0], branch["graph_id"]
            if before_first_c is not None and (graph_id, label) == ("graph-first", "c"):
                before_first_c()
            tokens = graph_data[graph_id][1] + {"a": 1, "b": 2, "c": 3}[label]
            return (
                {"branch_name": label, "graph_id": graph_id},
                {
                    "total_cost": 0.01,
                    "token_usage": {"example_branch": label, "input_tokens": tokens},
                },
            )

        monkeypatch.setattr(
            sys.modules["ee.agenthub.scenario_graph.services.branch_metadata"],
            "create_branch_metadata_dict",
            metadata,
        )
        monkeypatch.setattr(activities, "token_usage_properties", lambda usage: usage)

        def emit(event):
            branch_events.append(event)
            if first_b_published is not None and (
                event["properties"]["source_id"], _branch_label(event)
            ) == ("graph-first", "b"):
                first_b_published.set()

        monkeypatch.setattr(sys.modules["ee.usage.services.emitter"], "emit", emit)

        def select(metadata, *_args):
            if metadata[0]["graph_id"] == "graph-first":
                raise _CompletionLost("after branch metadata published")
            return {"status": "COMPLETED", "selected_metadata": []}

        monkeypatch.setattr(activities, "_select_branches_sync", select)
        input = PrepareScenarioInput(scenario_id="example-scenario", validated_data={})

        def run(**attempt_info):
            return asyncio.run(
                _run_attempt(
                    activities.prepare_scenario_activity, input, **attempt_info
                )
            )

        return run

    return configure


def _branch_label(event):
    return event["properties"]["example_branch"]


def _assert_branch_events_kept(events, expected_tokens):
    kept = {}
    for event in events:
        kept.setdefault(event.get("event_id") or object(), event)

    assert all(event.get("event_id") for event in events), (
        "branch event missing event_id"
    )
    actual = sorted(
        (_branch_label(event), event["properties"]["input_tokens"])
        for event in kept.values()
    )
    expected = sorted(expected_tokens.items())
    assert actual == expected, (
        f"first-wins consumer kept {actual}, expected {expected}"
    )
    for event in events:
        assert _branch_label(event) == _branch_label(kept[event["event_id"]]), (
            "different branches shared an event_id"
        )
    return set(kept)


def _assert_new_run_has_disjoint_ids(run, events, previous_ids, listing):
    start = len(events)
    result = run(attempt=1, run_id="run-2")
    assert result.status == "COMPLETED"
    assert result.graph_id == "graph-new-run"
    new_ids = _assert_branch_events_kept(
        events[start:], {label: 30 + "abc".index(label) + 1 for label in listing}
    )
    assert new_ids.isdisjoint(previous_ids)


@pytest.mark.unit
@pytest.mark.parametrize("retry_listing", ["abc", "ac"], ids=["insert", "replace"])
def test_regenerated_branch_membership(
    regenerated_prepare, branch_events, retry_listing
):
    run = regenerated_prepare(retry_listing)

    with pytest.raises(_CompletionLost, match="after branch metadata published"):
        run(attempt=1)
    assert sorted(map(_branch_label, branch_events)) == ["b", "c"]

    retry = run(attempt=2)
    assert retry.status == "COMPLETED"
    assert retry.graph_id == "graph-retry"
    assert sorted(map(_branch_label, branch_events[2:])) == list(retry_listing)

    ids = _assert_branch_events_kept(branch_events, {"a": 21, "b": 12, "c": 13})
    _assert_new_run_has_disjoint_ids(run, branch_events, ids, retry_listing)


@pytest.mark.unit
def test_partial_branch_fanout(regenerated_prepare, branch_events):
    first_b_published = Event()

    def before_first_c():
        assert first_b_published.wait(10), "first attempt did not publish b"
        raise _CompletionLost("before c published")

    run = regenerated_prepare(
        "abc", before_first_c=before_first_c, first_b_published=first_b_published
    )
    with pytest.raises(_CompletionLost, match="before c published"):
        run(attempt=1)
    assert list(map(_branch_label, branch_events)) == ["b"]

    retry = run(attempt=2)
    assert retry.status == "COMPLETED"
    assert retry.graph_id == "graph-retry"
    assert sorted(map(_branch_label, branch_events[1:])) == ["a", "b", "c"]

    ids = _assert_branch_events_kept(branch_events, {"a": 21, "b": 12, "c": 23})
    _assert_new_run_has_disjoint_ids(run, branch_events, ids, "abc")


@pytest.mark.unit
def test_overlapping_regeneration_after_partial_publish(
    regenerated_prepare, branch_events
):
    first_b_published, first_c_waiting, release_first_c = Event(), Event(), Event()

    def before_first_c():
        first_c_waiting.set()
        assert release_first_c.wait(10), "first attempt was not released"

    run = regenerated_prepare(
        "abc", before_first_c=before_first_c, first_b_published=first_b_published
    )
    with ThreadPoolExecutor(max_workers=1) as pool:
        first = pool.submit(run, attempt=1)
        try:
            assert first_b_published.wait(10), "first attempt did not publish b"
            assert first_c_waiting.wait(10), "first attempt did not start c"
            assert list(map(_branch_label, branch_events)) == ["b"]

            retry = run(attempt=2)
            assert retry.status == "COMPLETED"
            assert retry.graph_id == "graph-retry"
            assert sorted(map(_branch_label, branch_events[1:])) == ["a", "b", "c"]
        finally:
            release_first_c.set()
        with pytest.raises(_CompletionLost, match="after branch metadata published"):
            first.result(timeout=10)

    assert list(map(_branch_label, branch_events[4:])) == ["c"]
    assert branch_events[-1]["properties"]["source_id"] == "graph-first"
    ids = _assert_branch_events_kept(branch_events, {"a": 21, "b": 12, "c": 23})
    _assert_new_run_has_disjoint_ids(run, branch_events, ids, "abc")


@pytest.mark.unit
def test_regenerated_branch_keyed_by_hydrated_input(monkeypatch, branch_events):
    """The branch id follows the input the metadata step reads, not raw node ids.

    Attempts 1 and 2 list the same raw path, but the regenerated graph gives it
    another prompt, so attempt 2 is new work. Attempt 3 lists new node ids whose
    hydrated input equals attempt 1's, so it repeats attempt 1's work.
    """
    graphs = {
        "graph-1": (["node-1", "node-2"], "Track an order"),
        "graph-2": (["node-1", "node-2"], "Cancel an order"),
        "graph-3": (["node-3", "node-4"], "Track an order"),
    }
    monkeypatch.setattr(
        activities.Scenarios.objects,
        "get",
        Mock(
            return_value=SimpleNamespace(organization=SimpleNamespace(id="example-org"))
        ),
    )
    monkeypatch.setattr(
        activities,
        "_setup_graph_scenario_sync",
        Mock(
            side_effect=[
                {
                    "status": "COMPLETED",
                    "graph_id": graph_id,
                    "agent_context": _AGENT_CONTEXT,
                }
                for graph_id in graphs
            ]
        ),
    )
    monkeypatch.setattr(activities, "_extract_intents_sync", Mock(return_value={}))
    monkeypatch.setattr(
        activities,
        "_get_branches_sync",
        lambda graph_id, _context: {
            "status": "COMPLETED",
            "branches": [{"path": graphs[graph_id][0]}],
        },
    )
    generator = sys.modules[
        "ee.agenthub.scenario_graph.graph_generator"
    ].ConversationGraphGenerator
    generator.return_value.get_branch_with_messages_and_prompts.side_effect = (
        lambda branch, graph_id: {
            "graph_id": graph_id,
            "detailedPath": [{"name": "Order workflow", "prompt": graphs[graph_id][1]}],
        }
    )
    monkeypatch.setattr(
        sys.modules["ee.agenthub.scenario_graph.services.branch_metadata"],
        "create_branch_metadata_dict",
        lambda branch: (
            {"branch_name": "Order workflow", "graph_id": branch["graph_id"]},
            {
                "total_cost": 0.01,
                "token_usage": {"example_prompt": branch["detailedPath"][0]["prompt"]},
            },
        ),
    )
    monkeypatch.setattr(activities, "token_usage_properties", lambda usage: usage)

    def select(metadata, *_args):
        if metadata[0]["graph_id"] != "graph-3":
            raise _CompletionLost("after branch metadata published")
        return {"status": "COMPLETED", "selected_metadata": []}

    monkeypatch.setattr(activities, "_select_branches_sync", select)
    fn = activities.prepare_scenario_activity
    input = PrepareScenarioInput(scenario_id="example-scenario", validated_data={})

    for attempt in (1, 2):
        with pytest.raises(_CompletionLost):
            asyncio.run(_run_attempt(fn, input, attempt=attempt))
    final = asyncio.run(_run_attempt(fn, input, attempt=3))
    assert final.status == "COMPLETED"
    assert final.graph_id == "graph-3"

    prompts = [event["properties"]["example_prompt"] for event in branch_events]
    assert prompts == ["Track an order", "Cancel an order", "Track an order"]
    ids = [event.get("event_id") for event in branch_events]
    assert None not in ids
    kept = {}
    for event in branch_events:
        kept.setdefault(event["event_id"], event["properties"]["example_prompt"])
    assert sorted(kept.values()) == [
        "Cancel an order",
        "Track an order",
    ], f"first-wins consumer kept {sorted(kept.values())}"
    assert ids[0] == ids[2]
