"""A multi-agent call's workers, from the spans the app exported: who was delegated what, what each did, what came back."""

import json
from pathlib import Path

import pytest

from simulate.serializers.call_workers_v3 import (
    CallWorkerEventSerializer,
    CallWorkerSerializer,
)
from simulate.services import (
    harness_worker_states,
    harness_worker_timeline,
    harness_workers,
)
from simulate.services.harness_worker_timeline import worker_timeline
from simulate.tests.test_harness_versioning_backfill import (  # noqa: F401 - fixture
    storage as storage,
)
from tfc.utils.serializer_fields import JsonValueField

RUN = "run-1"
DECLARED = [
    {"id": "order_lookup", "name": "Order-lookup worker"},
    {"id": "refund", "name": "Refund worker"},
    {"id": "audit", "name": "Audit worker"},
]


def _span(span_id, parent, kind, name, start, end=None, **extra):
    return {
        "span_id": span_id,
        "parent_span_id": parent,
        "observation_type": kind,
        "name": name,
        "start_time": start,
        "end_time": end,
        "status": extra.pop("status", "OK"),
        "attributes": extra.pop("attributes", {}),
        **extra,
    }


# A coordinator running each worker as a tool (OpenAI Agents SDK `Agent.as_tool`): the delegating call is a tool span,
# the worker an agent span inside it, the worker's own calls tool spans under that.
SPANS = [
    _span("s1", None, "agent", "Returns coordinator", "t01", "t20"),
    _span("s1a", "s1", "llm", "response", "t02", "t03"),
    _span(
        "s2",
        "s1",
        "tool",
        "order_lookup",
        "t04",
        "t09",
        input='{"input": "inspect order 1042"}',
    ),
    _span(
        "s3",
        "s2",
        "agent",
        "Order-lookup worker",
        "t05",
        "t08",
        attributes={"graph.node.id": "Order-lookup worker"},
        input="inspect order 1042",
        output="order 1042 is eligible; refund RF-7 exists",
    ),
    _span("s4", "s3", "tool", "get_order", "t06", "t06"),
    _span("s5", "s3", "tool", "list_refunds", "t07", "t07"),
    _span("s6", "s1", "tool", "refund", "t10", "t15"),
    _span("s7", "s6", "agent", "Refund worker", "t11", "t14", output="reused RF-7"),
    _span("s8", "s7", "tool", "issue_refund", "t12", "t12", status="ERROR"),
    _span("s9", "s1", "tool", "send_reply", "t16", "t16"),
]


def test_each_worker_has_a_stable_id_and_each_hand_off_a_matching_return():
    timeline = worker_timeline(SPANS, DECLARED, run_key=RUN)

    workers = {one["id"]: one for one in timeline["workers"]}
    assert (
        workers["order_lookup"]["worker_id"] == "run-1/order_lookup"
        and workers["order_lookup"]["observed"]
    )
    assert (
        workers["refund"]["name"] == "Refund worker" and workers["refund"]["observed"]
    )
    # Declared names are not proof: a worker with no spans of its own is not observed.
    assert workers["audit"]["observed"] is False
    assert not any(one["undeclared"] for one in timeline["workers"])

    events = [
        (one["type"], one["worker_id"], one.get("tool")) for one in timeline["events"]
    ]
    assert events == [
        ("delegated", "run-1/order_lookup", None),
        ("tool_call", "run-1/order_lookup", "get_order"),
        ("tool_call", "run-1/order_lookup", "list_refunds"),
        ("returned", "run-1/order_lookup", None),
        ("delegated", "run-1/refund", None),
        ("tool_call", "run-1/refund", "issue_refund"),
        ("returned", "run-1/refund", None),
        # The coordinator's own call names no worker.
        ("tool_call", None, "send_reply"),
    ]
    delegated = {
        one["worker_id"]: one
        for one in timeline["events"]
        if one["type"] == "delegated"
    }
    returned = {
        one["worker_id"]: one for one in timeline["events"] if one["type"] == "returned"
    }
    assert (
        delegated["run-1/order_lookup"]["delegation_id"]
        == returned["run-1/order_lookup"]["delegation_id"]
        == "s2"
    )
    assert delegated["run-1/order_lookup"]["task"] == "inspect order 1042"
    assert returned["run-1/refund"]["result"] == "reused RF-7"
    assert [one["seq"] for one in timeline["events"]] == list(range(1, 9))
    assert {one["attribution"] for one in timeline["events"]} == {"reported"}
    assert (
        next(one for one in timeline["events"] if one.get("tool") == "issue_refund")[
            "status"
        ]
        == "error"
    )


def test_the_same_spans_give_the_same_ids_on_a_retry_of_the_trial():
    first = worker_timeline(SPANS, DECLARED, run_key=RUN)
    again = worker_timeline(list(reversed(SPANS)), DECLARED, run_key=RUN)
    assert first == again


def test_a_worker_nested_without_a_launching_tool_call_and_an_undeclared_one_are_still_seen():
    spans = [
        _span("a", None, "agent", "coordinator", "t1", "t9"),
        _span("al", "a", "llm", "generation", "t1", "t1"),
        _span("b", "a", "agent", "researcher", "t2", None),
        _span("c", "b", "tool", "search", "t3", "t3"),
    ]
    timeline = worker_timeline(spans, [], run_key=RUN)

    [worker] = timeline["workers"]
    assert (worker["worker_id"], worker["undeclared"]) == ("run-1/researcher", True)
    # Still running when the spans were read: delegated, no return.
    assert [(one["type"], one.get("delegation_id")) for one in timeline["events"]] == [
        ("delegated", "b"),
        # The call names the hand-off it ran in, read from the span tree.
        ("tool_call", "b"),
    ]
    assert timeline["events"][1]["worker_id"] == "run-1/researcher"


def test_no_agent_spans_means_no_worker_was_observed():
    timeline = worker_timeline(
        [_span("x", None, "llm", "response", "t1", "t2")], DECLARED, run_key=RUN
    )
    assert [one["observed"] for one in timeline["workers"]] == [False, False, False]
    assert timeline["events"] == []


def test_a_tool_call_with_no_agent_above_it_is_unattributed_not_the_coordinator_s():
    orphan = _span("o1", None, "tool", "send_reply", "t30", "t30")
    events = worker_timeline([*SPANS, orphan], DECLARED, run_key=RUN)["events"]
    by_span = {one.get("span_id"): one for one in events if one["type"] == "tool_call"}
    assert (
        by_span["o1"]["worker_id"] is None
        and by_span["o1"]["attribution"] == "unattributed"
    )
    assert (
        by_span["s9"]["worker_id"] is None
        and by_span["s9"]["attribution"] == "reported"
    )


def test_a_parent_loop_in_broken_spans_does_not_hang():
    spans = [_span("p", "q", "tool", "x", "t1"), _span("q", "p", "tool", "y", "t2")]
    assert [
        one["worker_id"] for one in worker_timeline(spans, [], run_key=RUN)["events"]
    ] == [None, None]


class _Span:
    def __init__(self, raw):
        self.id = raw["span_id"]
        self.parent_span_id = raw["parent_span_id"] or ""
        self.name = raw["name"]
        self.observation_type = raw["observation_type"]
        self.start_time = None
        self.end_time = None
        self.status = raw["status"]
        self.input = raw.get("input", "")
        self.output = raw.get("output", "")
        self.attrs_string = raw["attributes"]
        # The reader's span record (`CHSpan`) carries these too.
        self.trace_id = raw.get("trace_id", "t1")
        self.model = raw.get("model", "")
        self.total_tokens = raw.get("tokens", 0)


class _Reader:
    def __init__(self, spans, fail=None):
        self.spans, self.asked, self.fail, self.cap_ms = spans, None, fail, None

    def list_by_trace_ids(
        self, trace_ids, *, project_id=None, include_heavy=True, limit=None
    ):
        from tracer.services.clickhouse import application_read_policy

        self.asked = (trace_ids, project_id)
        self.include_heavy, self.limit = include_heavy, limit
        self.cap_ms = application_read_policy._application_read_execution_cap_ms.get()
        if self.fail:
            raise self.fail
        return [_Span(one) for one in self.spans][:limit]

    def close(self):
        pass


def _forget(call):
    """Drop a call's stored record, so the next read is judged alone rather than against the one before it."""
    from simulate.services.harness_workers import WORKERS_KEY

    call.refresh_from_db()
    call.call_metadata = {
        key: value
        for key, value in (call.call_metadata or {}).items()
        if key != WORKERS_KEY
    }
    call.save(update_fields=["call_metadata"])


def _traced(project_id="p1"):
    from simulate.services.run_traces_v3 import RunTrace, RunTraces

    return RunTraces(
        project_id=project_id,
        traces=[RunTrace("t1", "run", None, "OK", 1, None)] if project_id else [],
    )


@pytest.mark.django_db
def test_a_call_keeps_its_worker_timeline_with_the_declared_workers(
    user, workspace, storage, settings, monkeypatch
):
    from unittest.mock import patch

    from simulate.models import CallExecution, HarnessEnvironmentVersion
    from simulate.services import harness_workers
    from simulate.tests.test_harness_versioning_picks import _create, _environment

    settings.HARNESS_VERSIONING_ENABLED = True
    settings.HARNESS_BUNDLE_CERTIFY_ENABLED = False
    environment = _environment(user, workspace, "workers-record", storage)
    version = environment.environment_version
    HarnessEnvironmentVersion._base_manager.filter(id=version.id).update(
        documents={
            **(version.documents or {}),
            "contract": {
                **(version.documents or {}).get("contract", {}),
                "workers": DECLARED,
            },
        }
    )
    run = _create(environment, key="w")
    call = CallExecution.objects.filter(test_execution_id=run.test_execution_id).first()
    reader = _Reader(SPANS)

    with (
        patch(
            "simulate.services.harness_workers.list_run_traces", return_value=_traced()
        ),
        patch("simulate.services.harness_workers.get_reader", return_value=reader),
    ):
        timeline = harness_workers.record_call_workers(str(call.id))

    call.refresh_from_db()
    stored = call.call_metadata[harness_workers.WORKERS_KEY]
    assert stored == timeline and stored["collected_at"]
    assert reader.asked == (["t1"], "p1")
    # The project the spans were read from is kept, so the record can open them in Traces.
    assert stored["project_id"] == "p1"
    # The read is lean, bounded in rows and in time.
    assert reader.include_heavy is False
    assert reader.cap_ms == harness_workers.SPAN_READ_CAP_MS
    assert stored["collection"] == "complete"

    # More spans than the bound: the earliest are kept and the timeline says it is partial.
    _forget(call)
    with (
        patch(
            "simulate.services.harness_workers.list_run_traces", return_value=_traced()
        ),
        patch("simulate.services.harness_workers.get_reader", return_value=reader),
        patch.object(harness_workers, "MAX_SPANS", 2),
    ):
        assert (
            harness_workers.record_call_workers(str(call.id))["collection"] == "partial"
        )

    # A read that fails or runs out of time is kept as unavailable and returned, not raised into three reads.
    _forget(call)
    with (
        patch(
            "simulate.services.harness_workers.list_run_traces", return_value=_traced()
        ),
        patch(
            "simulate.services.harness_workers.get_reader",
            return_value=_Reader(SPANS, fail=TimeoutError("read cap")),
        ),
    ):
        failed = harness_workers.record_call_workers(str(call.id))
    assert failed["collection"] == "unavailable"
    assert not any(one["observed"] for one in failed["workers"])
    workers = {one["id"]: one for one in stored["workers"]}
    assert (
        workers["order_lookup"]["worker_id"] == f"{run.run_id}/order_lookup"
        and workers["order_lookup"]["observed"]
    )
    assert workers["audit"]["observed"] is False

    # A declared multi-agent call with no spans and no attributed rows is still recorded: every declared worker
    # reads not observed, so the later read runs and the API never answers 204.
    _forget(call)
    with patch(
        "simulate.services.harness_workers.list_run_traces", return_value=_traced(None)
    ):
        unseen = harness_workers.record_call_workers(str(call.id))
    assert unseen is not None and unseen["collection"] == "no_evidence"
    assert unseen["events"] == []
    assert {one["id"] for one in unseen["workers"]} >= {"order_lookup", "audit"}
    assert not any(one["observed"] for one in unseen["workers"])

    # No spans reach us, but the runtime named the worker of a sealed tool call: that alone is a timeline.
    call.provider_call_data = {
        "livekit": {
            "tool_calls": [
                {
                    "name": "get_order",
                    "ok": True,
                    "at": 1.0,
                    "worker_id": "order_lookup",
                }
            ]
        }
    }
    call.save(update_fields=["provider_call_data"])
    _forget(call)
    with (
        patch(
            "simulate.services.harness_workers.list_run_traces",
            return_value=_traced(None),
        ),
        patch(
            "simulate.services.harness_workers.get_reader",
            side_effect=AssertionError("no spans to read"),
        ),
    ):
        reported = harness_workers.record_call_workers(str(call.id))
    assert [(one["worker_id"], one["tool"]) for one in reported["events"]] == [
        (f"{run.run_id}/order_lookup", "get_order")
    ]

    # A hand-off whose launcher the runtime could not name is still read, as the coordinator's.
    call.provider_call_data = {
        "livekit": {
            "tool_calls": [
                {
                    "name": "start_async_task",
                    "ok": True,
                    "at": 1.0,
                    "ended_at": 5.0,
                    "delegated_to": "researcher",
                    "result": "done",
                }
            ]
        }
    }
    call.save(update_fields=["provider_call_data"])
    _forget(call)
    with (
        patch(
            "simulate.services.harness_workers.list_run_traces",
            return_value=_traced(None),
        ),
        patch(
            "simulate.services.harness_workers.get_reader",
            side_effect=AssertionError("no spans to read"),
        ),
    ):
        launched = harness_workers.record_call_workers(str(call.id))
    assert [
        (one["type"], one["worker_id"], one.get("by")) for one in launched["events"]
    ] == [
        ("delegated", f"{run.run_id}/researcher", None),
        ("returned", f"{run.run_id}/researcher", None),
    ]

    # One agent calling tools, no worker declared and no hand-off: nothing is kept on the call.
    single = [
        _span("root", None, "agent", "coordinator", "t0000"),
        _span("c1", "root", "tool", "lookup", "t0001"),
    ]
    call.provider_call_data, call.call_metadata = {}, {}
    call.save(update_fields=["provider_call_data", "call_metadata"])
    with (
        patch(
            "simulate.services.harness_workers.list_run_traces", return_value=_traced()
        ),
        patch(
            "simulate.services.harness_workers.get_reader", return_value=_Reader(single)
        ),
        patch.object(harness_workers, "declared_workers", return_value=[]),
    ):
        assert harness_workers.record_call_workers(str(call.id)) is None
    call.refresh_from_db()
    assert harness_workers.WORKERS_KEY not in call.call_metadata


@pytest.mark.django_db
def test_declared_workers_come_from_the_version_the_run_was_pinned_to(
    user, workspace, storage, settings
):
    import uuid

    from simulate.models import HarnessEnvironmentVersion, HostedHarnessJob
    from simulate.services.harness_workers import declared_workers
    from simulate.tests.test_harness_versioning_picks import _create, _environment

    settings.HARNESS_VERSIONING_ENABLED = True
    settings.HARNESS_BUNDLE_CERTIFY_ENABLED = False
    environment = _environment(user, workspace, "workers-pinned", storage)
    pinned = environment.environment_version
    contract = (pinned.documents or {}).get("contract", {})
    HarnessEnvironmentVersion._base_manager.filter(id=pinned.id).update(
        documents={
            **(pinned.documents or {}),
            "contract": {**contract, "workers": DECLARED},
        }
    )
    run = _create(environment, key="p")
    job = HostedHarnessJob.no_workspace_objects.get(
        test_execution_id=run.test_execution_id
    )
    assert job.environment_version_id == pinned.id

    # The environment moves on to a version declaring other workers after the run started.
    moved = HarnessEnvironmentVersion._base_manager.get(id=pinned.id)
    moved.pk, moved.id = None, uuid.uuid4()
    moved.version_number = (pinned.version_number or 0) + 100
    moved.hash = "sha256:moved"
    moved.documents = {
        **(pinned.documents or {}),
        "contract": {**contract, "workers": [{"id": "later"}]},
    }
    moved.save()
    HostedHarnessJob.no_workspace_objects.filter(id=job.environment_id).update(
        environment_version=moved
    )
    job = HostedHarnessJob.no_workspace_objects.get(id=job.id)

    assert [one["id"] for one in declared_workers(job)] == [
        one["id"] for one in DECLARED
    ]


def test_a_record_that_may_still_change_is_read_once_more_later():
    from datetime import UTC, datetime

    now = datetime(2026, 11, 13, tzinfo=UTC)
    whole = {"workers": [{"observed": True}], "collection": "complete"}

    def due(record, *, second_read=False):
        later = harness_workers.with_later_read(
            {**record}, now, second_read=second_read
        )
        return "next_read_at" in later

    # A declared worker not seen yet, or a read that was not whole, may change with the spans still arriving.
    assert due({**whole, "workers": [{"observed": True}, {"observed": False}]})
    assert due({**whole, "tree_complete": False})
    assert due({**whole, "collection": "partial"})
    assert due({**whole, "collection": "unavailable"})
    # Built from the sandbox's rows alone, every worker seen and the tree whole: the spans may still be on the way.
    assert due({**whole, "spans_received": False})
    assert not due(whole)
    # The later read is the last: it schedules none, and clears the one it was.
    assert not due(
        {**whole, "collection": "partial", "next_read_at": "x"}, second_read=True
    )


def test_when_times_tie_a_hand_off_comes_first_and_its_return_last():
    spans = [
        _span("a", None, "agent", "coordinator", "t1", "t1"),
        _span("al", "a", "llm", "generation", "t1", "t1"),
        _span("b", "a", "agent", "researcher", "t1", "t1"),
        _span("c", "b", "tool", "search", "t1", "t1"),
    ]
    assert [
        one["type"] for one in worker_timeline(spans, [], run_key=RUN)["events"]
    ] == [
        "delegated",
        "tool_call",
        "returned",
    ]


@pytest.mark.django_db
def test_the_trial_view_reads_the_kept_timeline_and_says_when_there_is_none(
    user, workspace, storage, settings, auth_client
):
    from simulate.models import CallExecution
    from simulate.services.harness_workers import WORKERS_KEY
    from simulate.services.scoring_status import locked_call_metadata_update
    from simulate.tests.test_harness_versioning_picks import _create, _environment

    settings.HARNESS_VERSIONING_ENABLED = True
    settings.HARNESS_BUNDLE_CERTIFY_ENABLED = False
    run = _create(_environment(user, workspace, "workers-view", storage), key="v")
    call = CallExecution.objects.filter(test_execution_id=run.test_execution_id).first()
    url = f"/simulate/v3/call-executions/{call.id}/workers/"

    missing = auth_client.get(url)
    timeline = {
        **worker_timeline(SPANS, DECLARED, run_key=RUN),
        "collected_at": "2026-10-31T12:00:00Z",
    }
    locked_call_metadata_update(
        call.id, lambda metadata: metadata.update({WORKERS_KEY: timeline}) or True
    )
    found = auth_client.get(url)

    assert (missing.status_code, missing.content) == (204, b"")
    assert found.status_code == 200, found.content
    assert [one["type"] for one in found.json()["events"]][:2] == [
        "delegated",
        "tool_call",
    ]
    assert {one["id"] for one in found.json()["workers"]} == {
        "order_lookup",
        "refund",
        "audit",
    }
    # The response carries the documented fields only, not every key the stored record keeps, plus the arranged steps.
    # The call's messages, and how many were cut, are stored for grouping only: the API returns them as `turns`.
    assert set(found.json()) == (set(timeline) - {"messages", "messages_omitted"}) | {
        "steps",
        "turns",
        "depth",
        "parallel",
        "overlap_unknown",
        "worker_depths",
        "asynchronous",
        "counts",
        "cut_off",
        "beyond_boundary",
        "pending",
        "placements",
        "stopped_by_user",
        "state",
        "project_id",
    }
    first = found.json()["steps"][0]
    assert (first["kind"], first["parent"], first["depth"]) == ("handoff", None, 1)
    assert found.json()["depth"] >= 1
    # A step read from a span carries its span id, for opening it in Traces; stored-only keys stay out.
    assert found.json()["events"][1]["span_id"] == timeline["events"][1]["span_id"]
    assert "runtime_event_id" not in found.json()["events"][1]


@pytest.mark.django_db
def test_a_call_whose_first_read_has_not_run_says_its_record_is_still_coming(
    user, workspace, storage, settings, auth_client
):
    from datetime import timedelta

    from django.utils import timezone

    from simulate.models import CallExecution
    from simulate.tests.test_harness_versioning_picks import _create, _environment

    settings.HARNESS_VERSIONING_ENABLED = True
    settings.HARNESS_BUNDLE_CERTIFY_ENABLED = False
    run = _create(_environment(user, workspace, "workers-due", storage), key="d")
    call = CallExecution.objects.filter(test_execution_id=run.test_execution_id).first()
    url = f"/simulate/v3/call-executions/{call.id}/workers/"

    CallExecution.objects.filter(id=call.id).update(
        status=CallExecution.CallStatus.COMPLETED, completed_at=timezone.now()
    )
    just_ended = auth_client.get(url)
    # A call the user stopped is due its read too: never "no workers" before it has run.
    CallExecution.objects.filter(id=call.id).update(
        status=CallExecution.CallStatus.CANCELLED
    )
    just_stopped = auth_client.get(url)
    CallExecution.objects.filter(id=call.id).update(
        status=CallExecution.CallStatus.COMPLETED
    )
    # Past the first read and its grace, which found nothing and left no note: the later read is still to run.
    CallExecution.objects.filter(id=call.id).update(
        completed_at=timezone.now() - timedelta(seconds=400)
    )
    between_reads = auth_client.get(url)
    CallExecution.objects.filter(id=call.id).update(
        completed_at=timezone.now() - timedelta(days=1)
    )
    long_ended = auth_client.get(url)

    # Just ended: the read is still to run, so the client checks again instead of reading "no workers".
    assert just_ended.status_code == 202, just_ended.content
    assert just_ended.json()["pending"] is True
    assert just_stopped.status_code == 202, just_stopped.content
    assert just_stopped.json()["next_read_at"]
    assert between_reads.status_code == 202, between_reads.content
    assert between_reads.json()["pending"] is True
    assert long_ended.status_code == 204


@pytest.mark.django_db
def test_a_call_still_being_read_says_whether_its_version_declares_any_participant(
    user, workspace, storage, settings, auth_client
):
    """A single-agent app's call is still read after it ends; the 202 says no participant is declared, so the drawer
    shows no Participants tab meanwhile. A version that declares one says so, and the tab waits for the record."""
    from django.utils import timezone

    from simulate.models import CallExecution
    from simulate.services.harness_worker_states import job_for_call
    from simulate.tests.test_harness_versioning_picks import _create, _environment

    settings.HARNESS_VERSIONING_ENABLED = True
    settings.HARNESS_BUNDLE_CERTIFY_ENABLED = False
    run = _create(_environment(user, workspace, "workers-declared", storage), key="d")
    call = CallExecution.objects.filter(test_execution_id=run.test_execution_id).first()
    CallExecution.objects.filter(id=call.id).update(
        status=CallExecution.CallStatus.CANCELLED, completed_at=timezone.now()
    )
    url = f"/simulate/v3/call-executions/{call.id}/workers/"
    version = job_for_call(call).environment_version
    documents = dict(version.documents or {})
    documents["contract"] = {**(documents.get("contract") or {}), "workers": []}
    type(version).objects.filter(id=version.id).update(documents=documents)

    single = auth_client.get(url)
    assert single.status_code == 202, single.content
    assert single.json()["participants_declared"] is False

    documents["contract"]["workers"] = [{"id": "refund", "name": "Refund worker"}]
    type(version).objects.filter(id=version.id).update(documents=documents)
    multi = auth_client.get(url)
    assert multi.status_code == 202, multi.content
    assert multi.json()["participants_declared"] is True


@pytest.mark.django_db
def test_another_workspace_or_organization_cannot_read_a_call_s_workers(
    user, workspace, storage, settings, auth_client
):
    from accounts.models import Organization, Workspace
    from simulate.models import CallExecution, RunTest
    from simulate.services.harness_workers import WORKERS_KEY
    from simulate.services.scoring_status import locked_call_metadata_update
    from simulate.tests.test_harness_versioning_picks import _create, _environment

    settings.HARNESS_VERSIONING_ENABLED = True
    settings.HARNESS_BUNDLE_CERTIFY_ENABLED = False
    run = _create(_environment(user, workspace, "workers-scope", storage), key="s")
    call = CallExecution.objects.filter(test_execution_id=run.test_execution_id).first()
    timeline = {
        **worker_timeline(SPANS, DECLARED, run_key=RUN),
        "collected_at": "2026-10-31T12:00:00Z",
    }
    locked_call_metadata_update(
        call.id, lambda metadata: metadata.update({WORKERS_KEY: timeline}) or True
    )
    url = f"/simulate/v3/call-executions/{call.id}/workers/"
    run_tests = RunTest.no_workspace_objects.filter(id=call.test_execution.run_test_id)
    assert auth_client.get(url).status_code == 200

    other_workspace = Workspace.no_workspace_objects.create(
        name="Other workers workspace",
        organization=workspace.organization,
        is_default=False,
        is_active=True,
        created_by=user,
    )
    run_tests.update(workspace=other_workspace)
    assert auth_client.get(url).status_code == 404

    run_tests.update(
        workspace=workspace,
        organization=Organization.objects.create(name="Other workers organization"),
    )
    assert auth_client.get(url).status_code == 404


@pytest.mark.django_db
def test_a_rerun_keeps_the_earlier_attempt_s_worker_record_and_trial_state(
    user, workspace, storage, settings, auth_client
):
    from simulate.models import CallExecution
    from simulate.models.test_execution import CallExecutionSnapshot
    from simulate.services.call_rerun import clear_call_for_rerun
    from simulate.services.harness_workers import WORKERS_KEY
    from simulate.services.hosted_harness_ingestion import TRIAL_STATE_KEY
    from simulate.tests.test_harness_versioning_picks import _create, _environment

    settings.HARNESS_VERSIONING_ENABLED = True
    settings.HARNESS_BUNDLE_CERTIFY_ENABLED = False
    run = _create(_environment(user, workspace, "workers-rerun-kept", storage), key="k")
    call = CallExecution.objects.filter(test_execution_id=run.test_execution_id).first()
    timeline = {
        **worker_timeline(SPANS, DECLARED, run_key=RUN),
        "collected_at": "2026-10-31T12:00:00Z",
    }
    trial = {"state_changes": [{"who": "worker:refund", "committed": 1}]}
    call.call_metadata = {WORKERS_KEY: timeline, TRIAL_STATE_KEY: trial}
    call.save(update_fields=["call_metadata"])
    url = f"/simulate/v3/call-executions/{call.id}/workers/"
    before = auth_client.get(url).json()

    clear_call_for_rerun(call)
    snapshot = CallExecutionSnapshot.objects.get(call_execution=call)
    current = auth_client.get(url)
    earlier = auth_client.get(url, {"attempt": str(snapshot.id)})

    detail = auth_client.get(f"/simulate/v3/call-executions/{call.id}/").json()
    [attempt] = detail.get("result", detail)["earlier_attempts"]

    # The new attempt starts with no record; the earlier one reads as it was, with its trial state served beside it.
    assert current.status_code == 204
    assert earlier.status_code == 200, earlier.content
    assert earlier.json()["state"] == "recorded"
    # The earlier attempt reads as the call did before the rerun, from the slim record kept on the call.
    assert earlier.json() == before
    assert {one["id"] for one in earlier.json()["workers"]} == {
        one["id"] for one in timeline["workers"]
    }
    assert (attempt["attempt"], attempt["kept"]) == (str(snapshot.id), True)
    assert attempt["trial_state"]["state_changes"][0]["who"] == "worker:refund"
    # The page names each attempt by the server's count: the earlier one is 1, the call itself 2.
    assert (attempt["number"], detail.get("result", detail)["attempt_number"]) == (1, 2)


@pytest.mark.django_db
def test_an_attempt_kept_before_records_reads_not_kept_and_another_call_s_attempt_is_not_found(
    user, workspace, storage, settings, auth_client
):
    from simulate.models import CallExecution
    from simulate.models.test_execution import CallExecutionSnapshot
    from simulate.tests.test_harness_versioning_picks import _create, _environment

    settings.HARNESS_VERSIONING_ENABLED = True
    settings.HARNESS_BUNDLE_CERTIFY_ENABLED = False
    environment = _environment(user, workspace, "workers-rerun-old", storage)
    call, other = (
        CallExecution.objects.get(
            test_execution_id=_create(environment, key=key).test_execution_id
        )
        for key in ("o1", "o2")
    )
    old = CallExecutionSnapshot.objects.create(
        call_execution=call, rerun_type=CallExecutionSnapshot.RerunType.CALL_AND_EVAL
    )
    others = CallExecutionSnapshot.objects.create(
        call_execution=other,
        rerun_type=CallExecutionSnapshot.RerunType.CALL_AND_EVAL,
    )
    url = f"/simulate/v3/call-executions/{call.id}/workers/"

    not_kept = auth_client.get(url, {"attempt": str(old.id)})
    # Snapshotted before attempts kept their record: said so, never read as "no other agents".
    assert not_kept.status_code == 200, not_kept.content
    assert (not_kept.json()["state"], not_kept.json()["workers"]) == ("not_kept", [])
    # Another call's attempt, in the same workspace, is not this call's to read.
    assert auth_client.get(url, {"attempt": str(others.id)}).status_code == 404
    assert auth_client.get(url, {"attempt": str(call.id)}).status_code == 404
    # An evals-only rerun kept no attempt of the call: not one to read.
    evals_only = CallExecutionSnapshot.objects.create(
        call_execution=call,
        rerun_type=CallExecutionSnapshot.RerunType.EVAL_ONLY,
    )
    assert auth_client.get(url, {"attempt": str(evals_only.id)}).status_code == 404


@pytest.mark.django_db
def test_a_read_that_fails_says_so_and_a_read_that_found_no_hand_off_ends_the_wait(
    user, workspace, storage, settings, auth_client
):
    from django.utils import timezone

    from simulate.models import CallExecution
    from simulate.services.harness_workers import mark_read
    from simulate.tests.test_harness_versioning_picks import _create, _environment

    settings.HARNESS_VERSIONING_ENABLED = True
    settings.HARNESS_BUNDLE_CERTIFY_ENABLED = False
    environment = _environment(user, workspace, "workers-read", storage)
    failed, single = (
        CallExecution.objects.get(
            test_execution_id=_create(environment, key=key).test_execution_id
        )
        for key in ("r1", "r2")
    )
    # Both just ended, so without a read each would still answer that its record is coming.
    CallExecution.objects.filter(id__in=[failed.id, single.id]).update(
        status=CallExecution.CallStatus.COMPLETED, completed_at=timezone.now()
    )

    mark_read(failed.id, failed=True)
    mark_read(single.id, failed=False)
    unread = auth_client.get(f"/simulate/v3/call-executions/{failed.id}/workers/")
    alone = auth_client.get(f"/simulate/v3/call-executions/{single.id}/workers/")

    assert unread.status_code == 200, unread.content
    assert unread.json()["state"] == "unreadable"
    assert alone.status_code == 204


# The activity wrapper closes stale database connections around the call.
@pytest.mark.django_db
def test_a_worker_read_out_of_retries_marks_the_call_unreadable(monkeypatch):
    from dataclasses import asdict

    from simulate.tasks import alk_sim
    from simulate.types import CallWorkersRead

    marked = []
    monkeypatch.setattr(alk_sim, "attempt_reset", lambda _call: None)
    monkeypatch.setattr(alk_sim, "record_worker_timeline", lambda *_a, **_k: 1 / 0)
    monkeypatch.setattr(
        alk_sim,
        "mark_read",
        lambda call, failed, attempt=None: marked.append((call, failed)),
    )

    with pytest.raises(ZeroDivisionError):
        alk_sim.record_call_workers(asdict(CallWorkersRead("c1")))

    assert marked == [("c1", True)]


@pytest.mark.django_db
@pytest.mark.parametrize(
    ("second_read", "found", "read_again"),
    [
        # The app's spans may land after the first read: one that found nothing reads once more.
        (False, None, True),
        (True, None, False),
        (False, {"workers": []}, False),
        (False, {"workers": [], "next_read_at": "2026-11-17T09:10:00+00:00"}, True),
    ],
)
def test_a_first_read_that_found_nothing_reads_again_later_and_the_later_one_ends_it(
    monkeypatch, second_read, found, read_again
):
    from dataclasses import asdict

    from simulate.tasks import alk_sim
    from simulate.types import CallWorkersRead

    scheduled = []
    monkeypatch.setattr(alk_sim, "attempt_reset", lambda _call: None)
    monkeypatch.setattr(alk_sim, "record_worker_timeline", lambda *_a, **_k: found)
    monkeypatch.setattr(
        alk_sim.record_call_workers,
        "apply_async",
        lambda args, **_k: scheduled.append(args[0]),
    )

    alk_sim.record_call_workers(asdict(CallWorkersRead("c1", second_read=second_read)))

    assert [one["second_read"] for one in scheduled] == ([True] if read_again else [])


def test_the_first_read_is_tied_to_the_attempt_it_was_scheduled_for(monkeypatch):
    from datetime import UTC, datetime
    from uuid import uuid4

    from simulate.tasks import alk_sim

    scheduled = []
    reset = datetime(2026, 11, 17, 9, tzinfo=UTC)
    monkeypatch.setattr(alk_sim, "attempt_reset", lambda _call: reset)
    monkeypatch.setattr(
        alk_sim.record_call_workers,
        "apply_async",
        lambda args, **_k: scheduled.append(args[0]),
    )

    alk_sim.dispatch_worker_read(uuid4())

    # A rerun before this read runs moves the reset on, and the activity then leaves the new attempt alone.
    assert [one["attempt"] for one in scheduled] == [reset.isoformat()]


def test_framework_containers_and_empty_agent_inputs_as_the_openai_agents_instrumentation_writes_them():
    # traceAI's OpenAI Agents nesting: the SDK's workflow is an agent span above the coordinator, a chain sits between
    # each delegating tool call and its worker, and agent spans carry an empty object for input and output.
    spans = [
        _span("w", None, "agent", "Agent workflow", "t00", "t30"),
        _span("wc", "w", "chain", "Agent workflow", "t00", "t30", input="{}"),
        _span("c", "wc", "agent", "Returns coordinator", "t01", "t29", input="{}"),
        _span("ct", "c", "chain", "turn", "t02", "t10"),
        _span("cl", "ct", "llm", "generation", "t02", "t03"),
        _span(
            "d",
            "ct",
            "tool",
            "order_lookup",
            "t04",
            "t09",
            input='{"input": "Order 1043"}',
            output="1043 is eligible",
        ),
        _span("dc", "d", "chain", "Agent workflow", "t04", "t09", input="{}"),
        _span(
            "o",
            "dc",
            "agent",
            "Order-lookup worker",
            "t05",
            "t08",
            input="{}",
            output="{}",
        ),
        _span("ot", "o", "chain", "turn", "t05", "t07"),
        _span("og", "ot", "tool", "get_order", "t06", "t06"),
    ]
    timeline = worker_timeline(spans, DECLARED[:1], run_key=RUN)

    assert [(one["id"], one["undeclared"]) for one in timeline["workers"]] == [
        ("order_lookup", False)
    ]
    assert [
        (one["type"], one["worker_id"], one.get("tool")) for one in timeline["events"]
    ] == [
        ("delegated", "run-1/order_lookup", None),
        ("tool_call", "run-1/order_lookup", "get_order"),
        ("returned", "run-1/order_lookup", None),
    ]
    delegated, _, returned = timeline["events"]
    assert delegated["delegation_id"] == returned["delegation_id"] == "d"
    assert delegated["by"] is None
    assert (delegated["task"], returned["result"]) == ("Order 1043", "1043 is eligible")


def test_a_parent_running_several_agents_is_their_coordinator_even_without_work_of_its_own():
    spans = [
        _span("crew", None, "agent", "crew", "t1", "t9"),
        _span("r", "crew", "agent", "researcher", "t2", "t4"),
        _span("rl", "r", "llm", "generation", "t2", "t3"),
        _span("w", "crew", "agent", "writer", "t5", "t8"),
        _span("wl", "w", "llm", "generation", "t5", "t6"),
    ]
    workers = worker_timeline(spans, [], run_key=RUN)["workers"]
    assert [one["id"] for one in workers] == ["researcher", "writer"]


def test_tool_calls_a_runtime_attributes_to_a_worker_join_the_timeline_without_repeating_a_span():
    # CrewAI's event bus names the agent and task of an in-process tool call; no span covers it.
    declared = [
        {"id": "shakespearean_bard", "name": "Shakespearean bard"},
        {"id": "x_post_verifier"},
    ]
    traced = [
        {
            "name": "write_post",
            "ok": True,
            "at": 1730454600.5,
            "worker_id": "shakespearean_bard",
            "task_label": "Write a post",
            "runtime_ids": {"event_id": "e2", "parent_event_id": "e1"},
        },
        {
            "name": "verify_post",
            "ok": False,
            "at": 1730454601.0,
            "worker_id": "x_post_verifier",
        },
        {
            "name": "lookup",
            "ok": True,
            "at": 1730454602.0,
            "worker_label": "Researcher",
        },
        {"name": "send_reply", "ok": True, "at": 1730454603.0},
    ]
    timeline = worker_timeline([], declared, run_key=RUN, traced_calls=traced)

    workers = {one["id"]: one for one in timeline["workers"]}
    assert (
        workers["shakespearean_bard"]["observed"]
        and not workers["shakespearean_bard"]["undeclared"]
    )
    assert workers["shakespearean_bard"]["instance_ids"] == ["shakespearean_bard"]
    assert workers["researcher"]["undeclared"]
    events = [
        (one["worker_id"], one["tool"], one["status"]) for one in timeline["events"]
    ]
    assert events == [
        ("run-1/shakespearean_bard", "write_post", "ok"),
        ("run-1/x_post_verifier", "verify_post", "error"),
        ("run-1/researcher", "lookup", "ok"),
    ]
    first = timeline["events"][0]
    assert (
        first["task"],
        first["runtime_event_id"],
        first["runtime_parent_event_id"],
    ) == ("Write a post", "e2", "e1")
    assert (
        first["at"] == "2024-11-01T09:50:00.500000+00:00"
        and first["attribution"] == "reported"
    )

    # The same call seen in the worker's spans, named by its span id, is shown once.
    both = worker_timeline(
        SPANS,
        DECLARED,
        run_key=RUN,
        traced_calls=[
            {
                "name": "get_order",
                "worker_label": "Order-lookup worker",
                "span_id": "s4",
            }
        ],
    )
    assert [one.get("tool") for one in both["events"]].count("get_order") == 1


def test_a_declared_worker_a_runtime_names_by_an_opaque_id_and_its_label_is_a_worker_not_the_coordinator():
    # CrewAI's observer gives each agent a hashed key and its role as the label; a flow's verifier may be the only
    # agent that calls a tool, with no hand-off recorded.
    declared = [
        {"id": "shakespearean_bard", "name": "Shakespearean Bard"},
        {"id": "x_post_verifier", "name": "X Post Verifier"},
    ]
    traced = [
        {
            "name": "Character Counter Tool",
            "ok": True,
            "at": 1730454600.0,
            "worker_id": "1853305b0351f75f",
            "worker_label": "X Post Verifier\n",
            "task_label": "verify_x_post",
        }
    ]

    timeline = worker_timeline([], declared, run_key=RUN, traced_calls=traced)

    workers = {one["id"]: one for one in timeline["workers"]}
    assert (
        workers["x_post_verifier"]["observed"]
        and not workers["x_post_verifier"]["undeclared"]
    )
    assert workers["x_post_verifier"]["instance_ids"] == ["1853305b0351f75f"]
    assert not workers["shakespearean_bard"]["observed"]
    assert [(one["worker_id"], one["tool"]) for one in timeline["events"]] == [
        ("run-1/x_post_verifier", "Character Counter Tool")
    ]


@pytest.mark.parametrize(
    "hand_off",
    [
        # A crew's agent run sealed as a tool call named for the worker.
        {"name": "X Post Verifier", "arguments": {"task": "Verify the post"}},
        # The same hand-off sealed as its own record kind, with no tool name.
        {"kind": "handoff", "arguments": {"task": "Verify the post"}},
    ],
)
def test_a_crew_hand_off_reads_the_same_as_a_tool_call_or_as_its_own_record(hand_off):
    row = {
        **hand_off,
        "ok": True,
        "at": 10.0,
        "ended_at": 12.0,
        "worker_label": "ShakespeareXPostFlow",
        "delegated_to": "X Post Verifier",
        "result": "valid",
    }
    declared = [{"id": "x_post_verifier", "name": "X Post Verifier"}]

    timeline = worker_timeline([], declared, run_key=RUN, traced_calls=[row])

    assert [
        (one["type"], one["worker_id"], one.get("task"), one.get("result"))
        for one in timeline["events"]
    ] == [
        ("delegated", "run-1/x_post_verifier", "Verify the post", None),
        ("returned", "run-1/x_post_verifier", None, "valid"),
    ]
    assert timeline["coordinator"] == {"name": "ShakespeareXPostFlow"}


def test_hand_offs_in_the_sealed_trace_give_each_worker_a_delegation_and_a_return_without_spans():
    # The sandbox reads any framework's spans and seals who made each call and which call handed work out.
    traced = [
        {
            "name": "order_lookup",
            "ok": True,
            "at": 1730454600.0,
            "ended_at": 1730454602.0,
            "worker_label": "Returns coordinator",
            "delegated_to": "Order-lookup worker",
            "arguments": {"input": "order 1043"},
            "result": "delivered 3 days ago",
            "runtime_ids": {"event_id": "t1"},
        },
        {
            "name": "get_order",
            "ok": True,
            "at": 1730454601.0,
            "worker_label": "Order-lookup worker",
        },
        {
            "name": "refund_worker",
            "ok": False,
            "at": 1730454603.0,
            "ended_at": 1730454604.0,
            "worker_label": "Returns coordinator",
            "delegated_to": "Refund worker",
            "arguments": {"input": "refund 1043"},
        },
        {
            "name": "issue_refund",
            "ok": False,
            "at": 1730454603.5,
            "worker_label": "Refund worker",
        },
        {
            "name": "send_reply",
            "ok": True,
            "at": 1730454605.0,
            "worker_label": "Returns coordinator",
        },
    ]
    timeline = worker_timeline([], DECLARED, run_key=RUN, traced_calls=traced)

    assert sorted(one["id"] for one in timeline["workers"] if one["observed"]) == [
        "order_lookup",
        "refund",
    ]
    events = [
        (
            one["type"],
            one["worker_id"],
            one.get("tool") or one.get("task") or one.get("result"),
            one.get("status"),
        )
        for one in timeline["events"]
    ]
    assert events == [
        ("delegated", "run-1/order_lookup", "order 1043", None),
        ("tool_call", "run-1/order_lookup", "get_order", "ok"),
        ("returned", "run-1/order_lookup", "delivered 3 days ago", "ok"),
        ("delegated", "run-1/refund", "refund 1043", None),
        ("tool_call", "run-1/refund", "issue_refund", "error"),
        ("returned", "run-1/refund", None, "error"),
        ("tool_call", None, "send_reply", "ok"),
    ]
    first, back = timeline["events"][0], timeline["events"][2]
    assert (
        first["by"] is None and first["delegation_id"] == back["delegation_id"] == "t1"
    )


def test_a_long_answer_is_cut_with_a_mark_that_it_goes_on_and_a_short_one_is_kept_whole():
    long_answer = "word " * 500
    long_task = "step " * 300
    traced = [
        {
            "name": "ask",
            "ok": True,
            "at": 1730454600.0,
            "ended_at": 1730454602.0,
            "worker_label": "Coordinator",
            "delegated_to": "Writer",
            "arguments": {"input": "draft"},
            "result": long_answer,
        },
        {
            "name": "ask",
            "ok": True,
            "at": 1730454603.0,
            "ended_at": 1730454604.0,
            "worker_label": "Coordinator",
            "delegated_to": "Writer",
            "arguments": {"input": long_task},
            "result": long_task,
        },
    ]
    events = worker_timeline([], [], run_key=RUN, traced_calls=traced)["events"]
    returned = [one["result"] for one in events if one["type"] == "returned"]
    assert (
        returned[0].endswith("word…")
        and len(returned[0]) <= 2001
        and long_answer.startswith(returned[0][:-1])
    )
    # A task or an answer up to 2,000 characters is kept whole.
    assert returned[1] == long_task.strip()
    tasks = [one["task"] for one in events if one["type"] == "delegated"]
    assert tasks == ["draft", long_task.strip()]


def test_the_one_agent_of_an_app_that_hands_nothing_out_is_not_a_worker():
    traced = [
        {
            "name": "lookup",
            "ok": True,
            "at": 1730454600.0,
            "worker_label": "Support agent",
        }
    ]
    timeline = worker_timeline([], [], run_key=RUN, traced_calls=traced)
    assert timeline["workers"] == []
    assert [(one["worker_id"], one["tool"]) for one in timeline["events"]] == [
        (None, "lookup")
    ]


def test_a_declared_worker_that_hands_work_out_stays_a_worker_under_the_root_that_passed_it_control():
    # The root passes control with a tool, not a nested hand-off; the declared worker then runs another agent as a tool.
    traced = [
        {
            "name": "transfer_to_agent",
            "ok": True,
            "at": 1730454600.0,
            "worker_label": "root_agent",
            "arguments": {"agent_name": "researcher"},
            # As the harness records a control pass: its kind and the agent it went to.
            "kind": "transferred",
            "delegated_to": "researcher",
        },
        {
            "name": "find_sources",
            "ok": True,
            "at": 1730454601.0,
            "ended_at": 1730454603.0,
            "worker_label": "researcher",
            "kind": "delegated",
            "delegated_to": "source_finder",
            "arguments": {"request": "tides"},
            "result": "three sources",
        },
    ]
    declared = [
        {"id": "researcher", "name": "researcher"},
        {"id": "writer", "name": "writer"},
    ]
    timeline = worker_timeline([], declared, run_key=RUN, traced_calls=traced)

    workers = {
        one["id"]: (one["observed"], one["undeclared"]) for one in timeline["workers"]
    }
    # The root that passed control is the coordinator, and the control pass is the node the hand-off nests under.
    assert workers == {
        "researcher": (True, False),
        "writer": (False, False),
        "source_finder": (True, True),
    }
    assert timeline["coordinator"] == {"name": "root_agent"}
    assert [
        (one["type"], one["worker_id"], one.get("by")) for one in timeline["events"]
    ] == [
        ("transferred", "run-1/researcher", None),
        ("delegated", "run-1/source_finder", "run-1/researcher"),
        ("returned", "run-1/source_finder", None),
    ]


def test_background_jobs_launched_by_an_unnamed_agent_are_its_hand_offs_and_overlap():
    # Two jobs a supervisor launched run at once; the runtime names each job's agent but not the supervisor.
    traced = [
        {
            "name": "start_async_task",
            "ok": True,
            "at": 1730454608.4,
            "ended_at": 1730454645.5,
            "delegated_to": "coder",
            "arguments": "coder",
            "result": "code done",
            "runtime_ids": {"event_id": "a"},
        },
        {
            "name": "start_async_task",
            "ok": True,
            "at": 1730454608.5,
            "ended_at": 1730454655.2,
            "delegated_to": "researcher",
            "arguments": "researcher",
            "result": "research done",
            "runtime_ids": {"event_id": "b"},
        },
        {
            "name": "analyze_topic",
            "ok": True,
            "at": 1730454612.6,
            "worker_label": "researcher",
        },
        {
            "name": "run_code_check",
            "ok": True,
            "at": 1730454624.1,
            "worker_label": "coder",
        },
    ]
    events = worker_timeline([], [], run_key=RUN, traced_calls=traced)["events"]
    assert [
        (one["type"], (one["worker_id"] or "").split("/")[-1], one.get("by"))
        for one in events
    ] == [
        ("delegated", "coder", None),
        ("delegated", "researcher", None),
        ("tool_call", "researcher", None),
        ("tool_call", "coder", None),
        ("returned", "coder", None),
        ("returned", "researcher", None),
    ]


def test_a_record_says_whether_the_app_s_spans_were_received():
    assert worker_timeline(SPANS, DECLARED, run_key=RUN)["spans_received"] is True
    assert (
        worker_timeline([], DECLARED, run_key=RUN, traced_calls=_hand_offs())[
            "spans_received"
        ]
        is False
    )


def test_a_tool_named_like_a_control_pass_is_an_ordinary_call_without_the_recorded_kind():
    # A tool's name is not a record that control passed: only the harness's recorded kind is.
    traced = [
        {
            "name": "transfer_to_billing_agent",
            "ok": True,
            "at": 1730454600.0,
            "worker_label": "triage",
        },
        {
            "name": "lookup",
            "ok": True,
            "at": 1730454601.0,
            "ended_at": 1730454602.0,
            "worker_label": "billing_agent",
            "delegated_to": "ledger_agent",
            "result": "found",
        },
    ]
    events = worker_timeline([], [], run_key=RUN, traced_calls=traced)["events"]
    assert "transferred" not in [one["type"] for one in events]
    assert ("delegated", "run-1/ledger_agent") in [
        (one["type"], one["worker_id"]) for one in events
    ]


def test_a_hand_off_stamped_after_it_ended_comes_before_its_return_with_its_start_unknown():
    # A runtime that writes a hand-off line once it is over stamps the line's own time, later than its end.
    traced = [
        {
            "name": "transfer_to_agent",
            "ok": True,
            "at": 1730454620.0,
            "ended_at": 1730454614.0,
            "worker_label": "root_agent",
            "arguments": {"agent_name": "inspiration_agent"},
            "kind": "transferred",
            "delegated_to": "inspiration_agent",
        },
        {
            "name": "place_agent",
            "ok": True,
            "at": 1730454620.9,
            "ended_at": 1730454618.9,
            "worker_label": "inspiration_agent",
            "kind": "delegated",
            "delegated_to": "place_agent",
            "result": "three places",
        },
        {
            "name": "poi_agent",
            "ok": True,
            "at": 1730454636.9,
            "ended_at": 1730454634.7,
            "worker_label": "inspiration_agent",
            "kind": "delegated",
            "delegated_to": "poi_agent",
            "result": "five sights",
        },
    ]
    events = worker_timeline([], [], run_key=RUN, traced_calls=traced)["events"]

    assert [(one["type"], one["worker_id"].split("/")[-1]) for one in events] == [
        ("transferred", "inspiration_agent"),
        ("delegated", "place_agent"),
        ("returned", "place_agent"),
        ("delegated", "poi_agent"),
        ("returned", "poi_agent"),
    ]
    assert [one["at"] for one in events if one["type"] == "delegated"] == [None, None]
    assert events[0]["at"] == "2024-11-01T09:50:14+00:00"


def test_a_hand_off_and_its_return_say_who_what_and_when():
    timeline = worker_timeline(SPANS, DECLARED, run_key=RUN)

    delegated = next(one for one in timeline["events"] if one["type"] == "delegated")
    returned = next(one for one in timeline["events"] if one["type"] == "returned")
    assert (delegated["worker_id"], delegated["task"], delegated["at"]) == (
        "run-1/order_lookup",
        "inspect order 1042",
        "t05",
    )
    assert (returned["worker_id"], returned["result"], returned["at"]) == (
        "run-1/order_lookup",
        "order 1042 is eligible; refund RF-7 exists",
        "t08",
    )


def test_simulated_people_in_the_world_are_never_shown_as_workers():
    # The world's own record of what simulated actors did: their rows name the actor, never a worker.
    acted = [
        {
            "name": "crm.approve_discount",
            "ok": True,
            "at": 1730454600.5,
            "actor_id": "manager",
        },
        {
            "name": "slack.post_message",
            "ok": True,
            "at": 1730454601.0,
            "actor_id": "coworker",
        },
    ]
    with_actors = worker_timeline(SPANS, DECLARED, run_key=RUN, traced_calls=acted)

    assert with_actors == worker_timeline(SPANS, DECLARED, run_key=RUN)
    assert not {"manager", "coworker"} & {one["id"] for one in with_actors["workers"]}


def _hand_offs(result="delivered 3 days ago"):
    return [
        {
            "name": "order_lookup",
            "ok": True,
            "at": 1730454600.0,
            "ended_at": 1730454602.0,
            "worker_label": "Returns coordinator",
            "delegated_to": "Order-lookup worker",
            "arguments": {"input": "order 1043"},
            "result": "eligible",
        },
        {
            "name": "get_order",
            "ok": True,
            "at": 1730454601.0,
            "worker_label": "Order-lookup worker",
            "arguments": {"order_id": "1043"},
            "result": result,
        },
        {
            "name": "list_refunds",
            "ok": False,
            "at": 1730454601.5,
            "worker_label": "Order-lookup worker",
            "arguments": {"order_id": "1043"},
            "error": "store unavailable",
        },
    ]


def test_each_tool_call_keeps_its_input_and_output_and_a_long_one_is_cut():
    long_result = {"rows": ["x" * 50] * 100}
    timeline = worker_timeline(
        [], DECLARED, run_key=RUN, traced_calls=_hand_offs(long_result)
    )
    calls = {
        one["tool"]: one for one in timeline["events"] if one["type"] == "tool_call"
    }

    assert calls["get_order"]["input"] == {"order_id": "1043"}
    assert (
        calls["get_order"]["output"].endswith("…")
        and len(calls["get_order"]["output"]) == 2001
    )
    # A failed call shows what it failed with.
    assert calls["list_refunds"]["output"] == "store unavailable"
    short = worker_timeline(
        [], DECLARED, run_key=RUN, traced_calls=_hand_offs({"status": "delivered"})
    )
    assert [
        one["output"] for one in short["events"] if one.get("tool") == "get_order"
    ] == [{"status": "delivered"}]
    # Spans carry theirs as text: JSON reads back as data, anything else stays text, nothing is None.
    spans = worker_timeline(SPANS, DECLARED, run_key=RUN)
    by_tool = {
        one["tool"]: one for one in spans["events"] if one["type"] == "tool_call"
    }
    assert (
        by_tool["get_order"]["input"] is None and by_tool["get_order"]["output"] is None
    )


def _team(leads, helpers, leaves, calls):
    """A coordinator with `leads` workers, each handing to `helpers`, each to `leaves`, each making `calls` tool
    calls with 2 KB inputs and outputs; distinct names, so every agent is its own worker.
    """
    big = "y" * 2000
    spans, count = [_span("root", None, "agent", "coordinator", "t0000")], [0]

    def at():
        count[0] += 1
        return f"t{count[0]:04d}"

    for lead in range(leads):
        lead_id = f"l{lead}"
        spans.append(_span(lead_id, "root", "agent", f"lead {lead}", at()))
        for helper in range(helpers):
            helper_id = f"{lead_id}h{helper}"
            spans.append(
                _span(helper_id, lead_id, "agent", f"helper {lead}.{helper}", at())
            )
            for leaf in range(leaves):
                leaf_id = f"{helper_id}f{leaf}"
                spans.append(
                    _span(
                        leaf_id,
                        helper_id,
                        "agent",
                        f"leaf {lead}.{helper}.{leaf}",
                        at(),
                    )
                )
                for call in range(calls):
                    spans.append(
                        _span(
                            f"{leaf_id}c{call}",
                            leaf_id,
                            "tool",
                            "lookup",
                            at(),
                            input=big,
                            output=big,
                        )
                    )
    return spans


def test_a_large_team_s_record_stays_bounded():
    # 10 leads x 3 helpers x 3 leaves: 129 agents, 3 levels below the coordinator, 900 tool calls with 2 KB each way.
    timeline = worker_timeline(_team(10, 3, 3, 10), [], run_key=RUN)

    calls = [one for one in timeline["events"] if one["type"] == "tool_call"]
    assert timeline["events_omitted"] > 0
    # The first calls keep their input and output; past the size limit a call keeps its tool, worker and time.
    assert calls[0]["input"] == "y" * 2000 and "input_omitted" not in calls[0]
    assert calls[-1]["input"] is None and calls[-1]["input_omitted"] is True
    assert calls[-1]["tool"] == "lookup" and calls[-1]["worker_id"] and calls[-1]["at"]


def test_a_record_past_its_step_limit_keeps_the_first_steps_and_counts_the_rest():
    timeline = worker_timeline(_team(5, 2, 2, 120), [], run_key=RUN)

    # Every step is either kept or counted as left out.
    every = 5 * 2 * 2 * 120 + 5 + 5 * 2 + 5 * 2 * 2
    assert len(timeline["events"]) + timeline["events_omitted"] == every
    assert timeline["events_omitted"] > 0
    assert [one["seq"] for one in timeline["events"][:3]] == [1, 2, 3]


def test_the_caller_s_request_and_the_coordinator_s_reply_frame_the_hand_offs():
    turns = [
        {"role": "user", "text": "Hello", "at": "2024-11-01T09:49:56"},
        {
            "role": "user",
            "text": "Please refund order 1043",
            "at": "2024-11-01T09:49:58",
        },
        {"role": "agent", "text": "Let me check", "at": "2024-11-01T09:49:59"},
        {"role": "user", "text": "Still there?", "at": "2024-11-01T09:50:01"},
        {"role": "agent", "text": "Your refund is issued", "at": "2024-11-01T09:50:03"},
        {"role": "agent", "text": "Anything else?", "at": "2024-11-01T09:50:05"},
    ]
    timeline = worker_timeline(
        [],
        DECLARED,
        run_key=RUN,
        traced_calls=_hand_offs(),
        turns=turns,
        started_at="2024-11-01T09:49:55",
    )

    assert timeline["coordinator"] == {"name": "Returns coordinator"}
    assert timeline["started_at"] == "2024-11-01T09:49:55"
    # Every message is kept on the steps' clock, so the API can group the steps by turn.
    assert [(one["role"], one["text"]) for one in timeline["messages"]] == [
        (one["role"], one["text"]) for one in turns
    ]


def test_a_request_reply_or_coordinator_not_seen_is_none_so_it_reads_unknown():
    # No messages: the hand-offs are known, the request and the reply are not.
    unseen = worker_timeline([], DECLARED, run_key=RUN, traced_calls=_hand_offs())
    assert unseen["started_at"] is None and unseen["messages"] == []
    # Nothing handed out: no request or reply belongs to a hand-off.
    alone = worker_timeline(
        [],
        DECLARED,
        run_key=RUN,
        turns=[{"role": "user", "text": "hi", "at": "2024-11-01T09:49:58"}],
    )
    assert alone["coordinator"] is None
    # From spans alone the coordinator is the top-level agent.
    assert worker_timeline(SPANS, DECLARED, run_key=RUN)["coordinator"] == {
        "name": "Returns coordinator"
    }


@pytest.mark.django_db
def test_a_recorded_timeline_places_the_call_s_messages_on_the_tool_calls_clock(
    user, workspace, storage, settings
):
    from unittest.mock import patch

    from simulate.models import CallExecution
    from simulate.models.chat_message import ChatMessageModel
    from simulate.services import harness_workers
    from simulate.tests.test_harness_versioning_picks import _create, _environment

    settings.HARNESS_VERSIONING_ENABLED = True
    settings.HARNESS_BUNDLE_CERTIFY_ENABLED = False
    environment = _environment(user, workspace, "workers-turns", storage)
    run = _create(environment, key="t")
    call = CallExecution.objects.filter(test_execution_id=run.test_execution_id).first()
    # The first hand-off was sealed 5.9 s into the call, at this epoch second.
    sealed = _hand_offs()
    sealed[0]["start_time_ms"] = 5900
    call.provider_call_data = {"livekit": {"tool_calls": sealed}}
    call.save(update_fields=["provider_call_data"])
    for role, text, offset in (
        ("user", "Refund order 1043", 4300),
        ("assistant", "Refund issued", 17100),
    ):
        ChatMessageModel.objects.create(
            call_execution=call,
            role=role,
            messages=[text],
            content=[{"role": role, "content": text, "start_time_ms": offset}],
            session_id=f"alk-chat-{call.id}",
            tool_calls=[],
            organization=call.test_execution.run_test.organization,
            workspace=call.test_execution.run_test.workspace,
        )
    # Another speaker's line is neither the caller's request nor the agent's reply.
    ChatMessageModel.objects.create(
        call_execution=call,
        role="system",
        messages=["Meera: ask for 20%"],
        content=[
            {"role": "system", "content": "Meera: ask for 20%", "start_time_ms": 5000}
        ],
        session_id=f"alk-chat-{call.id}",
        tool_calls=[],
        organization=call.test_execution.run_test.organization,
        workspace=call.test_execution.run_test.workspace,
    )

    with patch(
        "simulate.services.harness_workers.list_run_traces", return_value=_traced(None)
    ):
        timeline = harness_workers.record_call_workers(str(call.id))

    assert timeline["started_at"] == "2024-11-01T09:49:54.100000+00:00"
    said = {one["text"]: one["at"] for one in timeline["messages"]}
    assert said["Refund order 1043"] == "2024-11-01T09:49:58.400000+00:00"
    assert said["Refund issued"] == "2024-11-01T09:50:11.200000+00:00"


def test_a_tool_call_shown_at_a_text_call_s_end_keeps_the_clock_it_ran_on():
    from datetime import UTC, datetime
    from types import SimpleNamespace

    started = datetime(2024, 11, 1, 9, 50, tzinfo=UTC)
    start = started.timestamp()
    call = SimpleNamespace(started_at=started)
    # Ran 12 s in, after the 10 s call ended: shown at its end, kept as observed.
    bounded = [
        {
            "name": "lookup",
            "at": start + 12,
            "start_time_ms": 10000,
            "observed_start_time_ms": 12000,
        },
    ]
    assert harness_workers._clock_start(call, bounded) == start
    # A row that was never bounded reads as it always did.
    unbounded = [{"name": "lookup", "at": start + 12, "start_time_ms": 12000}]
    assert harness_workers._clock_start(call, unbounded) == start


@pytest.mark.django_db
def test_a_text_call_s_messages_keep_when_they_were_said_in_receipt_order(
    user, workspace, storage, settings
):
    from django.utils import timezone

    from simulate.models import CallExecution
    from simulate.models.chat_message import ChatMessageModel
    from simulate.tests.test_harness_versioning_picks import _create, _environment

    settings.HARNESS_VERSIONING_ENABLED = True
    settings.HARNESS_BUNDLE_CERTIFY_ENABLED = False
    run = _create(_environment(user, workspace, "workers-bounded", storage), key="b")
    call = CallExecution.objects.filter(test_execution_id=run.test_execution_id).first()
    # Written out of receipt order; the reply was said after the call ended.
    for ordinal, role, text, offset, observed in (
        (1, "assistant", "Refund issued", 10000, 12000),
        (0, "user", "Refund order 1043", 4300, None),
    ):
        item = {"role": role, "content": text, "start_time_ms": offset}
        if observed is not None:
            item["observed_start_time_ms"] = observed
        ChatMessageModel.objects.create(
            call_execution=call,
            role=role,
            messages=[text],
            content=[item],
            session_id=f"alk-chat-{call.id}",
            tool_calls=[],
            receipt_ordinal=ordinal,
            organization=call.test_execution.run_test.organization,
            workspace=call.test_execution.run_test.workspace,
        )
    # A zero-span receipt stores every row at one instant.
    ChatMessageModel.objects.filter(call_execution=call).update(
        created_at=timezone.now()
    )

    # A rerun snapshot keeps the bounded time it displays, and when it was said.
    kept = harness_workers.timed_messages(call)
    assert kept == [
        {
            "speaker_role": "user",
            "content": "Refund order 1043",
            "start_time_ms": 4300,
        },
        {
            "speaker_role": "assistant",
            "content": "Refund issued",
            "start_time_ms": 10000,
            "observed_start_time_ms": 12000,
        },
    ]
    # The worker record places each message on the clock it was said on.
    assert harness_workers._transcript_said(kept) == [
        (4300, "user", "Refund order 1043"),
        (12000, "agent", "Refund issued"),
    ]


@pytest.mark.django_db
def test_a_requester_with_no_organization_is_refused_before_any_call_is_read(
    django_assert_num_queries,
):
    from types import SimpleNamespace

    from django.http import Http404

    from simulate.views.run_results_v3 import _call_for_request

    request = SimpleNamespace(
        organization=None, user=SimpleNamespace(organization=None)
    )
    with django_assert_num_queries(0), pytest.raises(Http404):
        _call_for_request(request, "00000000-0000-0000-0000-000000000000")


@pytest.mark.django_db
def test_a_voice_call_s_messages_come_from_its_transcript_when_it_has_no_chat_messages(
    user, workspace, storage, settings
):
    from simulate.models import CallExecution, CallTranscript
    from simulate.services import harness_workers
    from simulate.tests.test_harness_versioning_picks import _create, _environment

    settings.HARNESS_VERSIONING_ENABLED = True
    settings.HARNESS_BUNDLE_CERTIFY_ENABLED = False
    run = _create(_environment(user, workspace, "workers-voice", storage), key="o")
    call = CallExecution.objects.filter(test_execution_id=run.test_execution_id).first()
    sealed = _hand_offs()
    sealed[0]["start_time_ms"] = 5900
    for role, text, offset in (
        ("user", "Refund order 1043", 4300),
        ("system", "Ask for 20%", 5000),
        ("assistant", "Refund issued", 17100),
    ):
        CallTranscript.objects.create(
            call_execution=call, speaker_role=role, content=text, start_time_ms=offset
        )

    turns = harness_workers._call_turns(call, sealed)

    # Only the caller's and the agent's lines, on the tool calls' clock.
    assert turns == [
        {
            "role": "user",
            "text": "Refund order 1043",
            "at": "2024-11-01T09:49:58.400000+00:00",
        },
        {
            "role": "agent",
            "text": "Refund issued",
            "at": "2024-11-01T09:50:11.200000+00:00",
        },
    ]


def test_a_worker_returning_its_whole_conversation_is_summarised_by_its_last_message():
    from simulate.services.harness_worker_text import summary

    returned = json.dumps(
        {
            "messages": [
                "content='Implement a token bucket rate limiter' additional_kwargs={}",
                "content='' additional_kwargs={'refusal': None}",
                "content='Done: limiter.py with tests' additional_kwargs={}",
                {"content": "", "type": "ai"},
            ]
        }
    )

    assert summary(returned) == "Done: limiter.py with tests"
    assert summary("Refund RF-8 issued") == "Refund RF-8 issued"


def test_a_finished_job_is_one_hand_off_and_one_still_running_has_no_return():
    from simulate.services.harness_worker_timeline import worker_timeline

    finished = {
        "name": "start_async_task",
        "delegated_to": "coder",
        "arguments": "build",
        "at": 10.0,
        "ended_at": 40.0,
        "result": "done",
        "worker_label": "agent",
    }
    running = {
        "name": "start_async_task",
        "delegated_to": "researcher",
        "arguments": "read",
        "at": 11.0,
        "worker_label": "agent",
    }
    tool = {
        "name": "analyze_topic",
        "worker_label": "researcher",
        "at": 20.0,
        "ended_at": 20.5,
    }

    timeline = worker_timeline(
        [], [], run_key="run-1", traced_calls=[finished, running, tool]
    )

    kinds = [(e["type"], e["worker_id"].split("/")[-1]) for e in timeline["events"]]
    assert kinds.count(("delegated", "coder")) == 1
    assert ("returned", "coder") in kinds
    assert ("delegated", "researcher") in kinds and (
        "returned",
        "researcher",
    ) not in kinds


def test_a_falsy_answer_is_kept_and_only_a_missing_one_is_unknown():
    from simulate.services.harness_worker_text import summary

    assert [summary(one) for one in (0, False, None, "")] == ["0", "False", None, None]


def test_escaped_line_breaks_in_an_answer_read_as_line_breaks():
    from simulate.services.harness_worker_text import summary

    assert (
        summary("# Plan\\n\\nStep one\\nIt\\'s done") == "# Plan\n\nStep one\nIt's done"
    )
    assert (
        summary("Line one\nLine two with a literal \\n kept")
        == "Line one\nLine two with a literal \\n kept"
    )


def _sealed(
    name, at, *, by, kind, span, parent="", relationship="observed", to=None, ended=None
):
    """A sealed tool-trace row as the harness writes it with recorded relationships."""
    row = {
        "name": name,
        "ok": True,
        "at": at,
        "arguments": {},
        "result": "ok",
        "worker_label": by,
        "kind": kind,
        "span_id": span,
        "parent_span_id": parent,
        "relationship": relationship,
    }
    if to:
        row["delegated_to"] = to
    if ended:
        row["ended_at"] = ended
    return row


def _placed(timeline):
    from simulate.services.harness_worker_steps import worker_steps

    steps = worker_steps(timeline["events"])["steps"]
    keys = {s["key"]: s for s in steps}
    return [
        (
            s["kind"],
            (s.get("call") or {}).get("tool") or s["worker_id"],
            (
                (s["handoff"] or {}).get("delegation_id")
                if s["kind"] == "handoff"
                else None
            ),
            (
                (keys[s["parent"]]["handoff"] or {}).get("delegation_id")
                if s["parent"] is not None
                else None
            ),
            s["relationship"],
        )
        for s in steps
    ]


def test_two_overlapping_hand_offs_to_one_worker_place_each_call_by_its_recorded_parent():
    # Two hand-offs open at once: delegated A, delegated B, search_b, search_a, returned B, returned A.
    rows = [
        _sealed(
            "search",
            1.0,
            by="Lead",
            kind="delegated",
            span="A",
            to="Searcher",
            ended=6.0,
        ),
        _sealed(
            "search",
            2.0,
            by="Lead",
            kind="delegated",
            span="B",
            to="Searcher",
            ended=5.0,
        ),
        _sealed(
            "search_b", 3.0, by="Searcher", kind="tool_call", span="t1", parent="B"
        ),
        _sealed(
            "search_a", 4.0, by="Searcher", kind="tool_call", span="t2", parent="A"
        ),
    ]
    placed = _placed(worker_timeline([], DECLARED, run_key=RUN, traced_calls=rows))
    tools = {name: parent for kind, name, _, parent, _ in placed if kind == "tool_call"}
    assert tools == {"search_b": "B", "search_a": "A"}


def test_a_control_pass_is_read_from_the_recorded_kind_and_the_leaf_tool_sits_under_it():
    rows = [
        _sealed(
            "transfer_to_agent",
            1.0,
            by="root",
            kind="transferred",
            span="T",
            to="researcher",
            relationship="unknown",
        ),
        _sealed(
            "search", 2.0, by="researcher", kind="tool_call", span="t1", parent="T"
        ),
    ]
    timeline = worker_timeline([], DECLARED, run_key=RUN, traced_calls=rows)
    assert [e["type"] for e in timeline["events"]] == ["transferred", "tool_call"]
    placed = _placed(timeline)
    assert [(kind, parent, rel) for kind, _, _, parent, rel in placed] == [
        ("handoff", None, "unknown"),
        ("tool_call", "T", "observed"),
    ]


def test_a_call_the_harness_could_not_place_stays_at_the_top_as_unknown():
    rows = [
        _sealed(
            "lookup",
            1.0,
            by="Lead",
            kind="delegated",
            span="A",
            to="Searcher",
            ended=5.0,
        ),
        _sealed(
            "search",
            2.0,
            by="Searcher",
            kind="tool_call",
            span="t1",
            relationship="unknown",
        ),
    ]
    placed = _placed(worker_timeline([], DECLARED, run_key=RUN, traced_calls=rows))
    assert [(kind, parent, rel) for kind, _, _, parent, rel in placed] == [
        ("handoff", None, "observed"),
        ("tool_call", None, "unknown"),
    ]


def test_per_field_omitted_flags_are_kept_from_the_harness():
    rows = [
        _sealed(
            "lookup",
            1.0,
            by="Lead",
            kind="delegated",
            span="A",
            to="Searcher",
            ended=5.0,
        ),
        {
            **_sealed(
                "search", 2.0, by="Searcher", kind="tool_call", span="t1", parent="A"
            ),
            "input_omitted": True,
        },
    ]
    events = worker_timeline([], DECLARED, run_key=RUN, traced_calls=rows)["events"]
    tool = next(e for e in events if e["type"] == "tool_call")
    assert tool.get("input_omitted") is True and not tool.get("output_omitted")


def test_each_worker_carries_the_model_and_tokens_of_its_own_model_calls():
    spans = [
        _span("a", None, "agent", "coordinator", "t1", "t9"),
        _span("al", "a", "llm", "plan", "t1", "t1", model="coord-model", tokens=50),
        _span("b", "a", "agent", "researcher", "t2", "t8"),
        _span("bl1", "b", "llm", "think", "t3", "t3", model="worker-model", tokens=100),
        _span("bl2", "b", "llm", "answer", "t4", "t4", model="worker-model", tokens=20),
    ]
    [worker] = worker_timeline(spans, [], run_key=RUN)["workers"]
    # The coordinator's own model call is not the worker's.
    assert (worker["model"], worker["tokens"]) == ("worker-model", 120)


def test_a_worker_that_used_two_models_names_both():
    spans = [
        _span("a", None, "agent", "coordinator", "t1", "t9"),
        _span("al", "a", "llm", "plan", "t1", "t1", model="coord-model", tokens=50),
        _span("b", "a", "agent", "researcher", "t2", "t8"),
        _span("bl1", "b", "llm", "think", "t3", "t3", model="small-model", tokens=10),
        _span("bl2", "b", "llm", "answer", "t4", "t4", model="large-model", tokens=20),
        _span("bl3", "b", "llm", "check", "t5", "t5", model="small-model", tokens=5),
    ]
    [worker] = worker_timeline(spans, [], run_key=RUN)["workers"]
    assert (worker["model"], worker["tokens"]) == ("small-model, large-model", 35)


def test_messages_past_the_record_s_limit_are_counted_as_left_out(monkeypatch):
    monkeypatch.setattr(harness_worker_timeline, "_MAX_TURNS", 2)
    turns = [
        {"role": "user", "text": f"m{n}", "at": f"2024-11-01T09:50:0{n}"}
        for n in range(5)
    ]
    timeline = worker_timeline([], DECLARED, run_key=RUN, turns=turns)
    assert [one["text"] for one in timeline["messages"]] == ["m0", "m1"]
    assert timeline["messages_omitted"] == 3


def test_a_nested_hand_off_from_spans_names_the_hand_off_its_maker_ran_in():
    spans = [
        _span("a", None, "agent", "coordinator", "t1", "t9"),
        _span("al", "a", "llm", "route", "t1", "t1"),
        _span("b", "a", "agent", "planner", "t2", "t8"),
        _span("bl", "b", "llm", "plan", "t2", "t2"),
        _span("c", "b", "agent", "searcher", "t3", "t7"),
        _span("ct", "c", "tool", "search", "t4", "t4", trace_id="tr1"),
    ]
    events = worker_timeline(spans, [], run_key=RUN)["events"]
    nested = next(
        e
        for e in events
        if e["type"] == "delegated" and e["worker_id"] == "run-1/searcher"
    )
    tool = next(e for e in events if e["type"] == "tool_call")
    assert (nested["delegation_id"], nested["parent_delegation_id"]) == ("c", "b")
    assert (tool["delegation_id"], tool["trace_id"]) == ("c", "tr1")


def test_the_workers_contract_allows_string_payloads_and_the_parts_that_can_be_missing():
    event = CallWorkerEventSerializer()
    for name in ("input", "output"):
        assert isinstance(event.fields[name], JsonValueField)
    swagger = Path(__file__).resolve().parents[3] / "api_contracts/openapi/swagger.json"
    definitions = json.loads(swagger.read_text())["definitions"]

    def nullable(schema):
        target = (
            definitions[schema["$ref"].rsplit("/", 1)[1]]
            if "$ref" in schema
            else schema
        )
        return bool(schema.get("x-nullable") or target.get("x-nullable"))

    payload = definitions["CallWorkerEvent"]["properties"]
    assert payload["input"]["x-json-value"] and payload["output"]["x-json-value"]
    step = definitions["CallWorkerStep"]["properties"]
    turn = definitions["CallWorkerRound"]["properties"]
    response = definitions["CallWorkersResponse"]["properties"]
    assert nullable(step["handoff"]) and nullable(step["returned"])
    assert nullable(turn["request"]) and nullable(turn["response"])
    assert nullable(response["coordinator"])
    # A tool-call row's call, and every event in the list, is always there.
    assert not nullable(step["call"])
    assert not nullable(
        definitions["CallWorkersResponse"]["properties"]["events"]["items"]
    )


def test_a_hand_off_read_from_spans_keeps_the_span_it_was_made_in():
    spans = [
        _span("a", None, "agent", "coordinator", "t1", "t9"),
        _span("al", "a", "llm", "route", "t1", "t1"),
        # A worker run as a tool: the hand-off is the tool call that launched it.
        _span("lt", "a", "tool", "ask_planner", "t2", "t8", trace_id="tr1"),
        _span("b", "lt", "agent", "planner", "t2", "t8"),
        _span("bl", "b", "llm", "plan", "t2", "t2"),
        # A worker nested with no launching call: the hand-off is its own agent span.
        _span("c", "b", "agent", "searcher", "t3", "t7"),
        _span("ct", "c", "tool", "search", "t4", "t4", trace_id="tr1"),
    ]
    events = worker_timeline(spans, [], run_key=RUN)["events"]
    handed = {e["worker_id"]: e["span_id"] for e in events if e["type"] == "delegated"}
    assert handed == {"run-1/planner": "lt", "run-1/searcher": "c"}


# A coordinator handing work to a researcher, with times the timeline can compare.
_RESEARCH = [
    _span(
        "c", None, "agent", "coordinator", "2024-11-01T09:50:00", "2024-11-01T09:51:00"
    ),
    _span("cl", "c", "llm", "route", "2024-11-01T09:50:00", "2024-11-01T09:50:00"),
    _span(
        "r", "c", "agent", "researcher", "2024-11-01T09:50:01", "2024-11-01T09:50:59"
    ),
]
_T0 = 1730454600.0  # 2024-11-01T09:50:00Z


def _search_span(span_id, q, second):
    at = f"2024-11-01T09:50:{second:02d}"
    return _span(
        span_id,
        "r",
        "tool",
        "search",
        at,
        at,
        input=None if q is None else json.dumps({"q": q}),
    )


def _search_row(q, second, **extra):
    return {
        "name": "search",
        "ok": True,
        "worker_label": "researcher",
        "at": _T0 + second,
        **({"arguments": {"q": q}} if q is not None else {}),
        **extra,
    }


def _searches(spans, rows):
    events = worker_timeline(spans, [], run_key=RUN, traced_calls=rows)["events"]
    return sorted(
        json.dumps(one.get("input"), sort_keys=True)
        for one in events
        if one["type"] == "tool_call"
    )


def test_a_sealed_call_the_spans_did_not_show_is_kept_whatever_order_the_rows_come_in():
    # The review's case: a span for search(q=a), and sealed rows for B then A.
    spans = [*_RESEARCH, _search_span("ra", "a", 2)]
    for rows in (
        [_search_row("b", 2), _search_row("a", 2)],
        [_search_row("a", 2), _search_row("b", 2)],
    ):
        assert _searches(spans, rows) == ['{"q": "a"}', '{"q": "b"}']


def test_three_overlapping_calls_are_each_shown_once_whatever_order_the_rows_come_in():
    spans = [
        *_RESEARCH,
        _search_span("a", "a", 2),
        _search_span("b", "b", 2),
        _search_span("x", "c", 3),
    ]
    for rows in (
        [_search_row("c", 3), _search_row("b", 2), _search_row("a", 2)],
        [_search_row("b", 2), _search_row("a", 2), _search_row("c", 3)],
    ):
        assert _searches(spans, rows) == ['{"q": "a"}', '{"q": "b"}', '{"q": "c"}']


def test_alike_calls_are_each_shown_once():
    spans = [
        *_RESEARCH,
        _search_span("a1", "x", 2),
        _search_span("a2", "x", 2),
        _search_span("a3", "x", 3),
    ]
    rows = [_search_row("x", 2), _search_row("x", 3), _search_row("x", 2)]
    assert len(_searches(spans, rows)) == 3


def test_a_row_naming_a_span_is_its_call_and_a_row_naming_no_span_is_another():
    spans = [*_RESEARCH, _search_span("a", "x", 2), _search_span("b", "y", 2)]
    rows = [
        _search_row("y", 2, span_id="b"),
        # The same input and time as span a, but its own id: a second call whose span this read did not get.
        _search_row("x", 2, span_id="zzz"),
    ]
    assert _searches(spans, rows) == ['{"q": "x"}', '{"q": "x"}', '{"q": "y"}']


def test_a_row_is_matched_by_its_runtime_event_id():
    spans = [*_RESEARCH, _search_span("a", "x", 2)]
    # Nothing but the id says which call it is.
    row = {
        "name": "search",
        "ok": True,
        "worker_label": "researcher",
        "runtime_ids": {"event_id": "a"},
    }
    assert len(_searches(spans, [row])) == 1


def test_every_id_is_matched_before_any_row_without_one():
    spans = [*_RESEARCH, _search_span("a1", "x", 2), _search_span("a2", "x", 2)]
    rows = [
        _search_row("x", 2),
        _search_row("x", 2, runtime_ids={"event_id": "a1"}),
        _search_row("x", 2, runtime_ids={"event_id": "a2"}),
    ]
    events = worker_timeline(spans, [], run_key=RUN, traced_calls=rows)["events"]
    tools = [one for one in events if one["type"] == "tool_call"]
    assert len(tools) == 3
    # Each span once, and the row without an id is the third call.
    assert sorted(one.get("span_id") or "" for one in tools) == ["", "a1", "a2"]


def test_a_tool_row_and_a_hand_off_row_with_the_same_id_are_not_taken_for_each_other():
    spans = [
        *_RESEARCH[:2],
        _span(
            "h",
            "c",
            "tool",
            "ask_researcher",
            "2024-11-01T09:50:01",
            "2024-11-01T09:50:05",
            input='{"input": "find"}',
        ),
        _span(
            "r1",
            "h",
            "agent",
            "researcher",
            "2024-11-01T09:50:01",
            "2024-11-01T09:50:05",
        ),
        _span(
            "r1l", "r1", "llm", "think", "2024-11-01T09:50:02", "2024-11-01T09:50:02"
        ),
    ]
    rows = [
        {
            "name": "lookup",
            "ok": True,
            "worker_label": "researcher",
            "at": _T0 + 2,
            "arguments": {"k": 1},
            "runtime_ids": {"event_id": "h"},
        },
        {
            "name": "ask_researcher",
            "ok": True,
            "worker_label": "coordinator",
            "delegated_to": "researcher",
            "at": _T0 + 1,
            "ended_at": _T0 + 5,
            "arguments": {"input": "find"},
            "runtime_ids": {"event_id": "h"},
        },
    ]
    events = worker_timeline(spans, [], run_key=RUN, traced_calls=rows)["events"]
    kinds = [(one["type"], one.get("tool")) for one in events]
    assert kinds.count(("delegated", None)) == 1
    assert ("tool_call", "lookup") in kinds


def test_an_input_on_one_side_only_does_not_pick_a_span():
    # The span recorded no input; rows B then A both fall in its time. Neither can be told to be its call.
    spans = [*_RESEARCH, _search_span("a", None, 2)]
    assert _searches(spans, [_search_row("b", 2), _search_row("a", 2)]) == [
        "null",
        '{"q": "a"}',
        '{"q": "b"}',
    ]


def test_time_alone_matches_a_row_and_a_span_that_are_each_others_only_candidate():
    spans = [*_RESEARCH, _search_span("a", "x", 2)]
    # Within the window, the boundary included: the same call.
    for second in (2, 7):
        assert len(_searches(spans, [_search_row(None, second)])) == 1
    # Further apart: another call.
    assert len(_searches(spans, [_search_row(None, 8)])) == 2


def test_rows_and_spans_with_no_input_are_not_taken_for_alike_calls():
    # Two spans and two rows, none with an input, all in the same seconds: time alone can't pair them.
    spans = [*_RESEARCH, _search_span("a1", None, 2), _search_span("a2", None, 2)]
    assert len(_searches(spans, [_search_row(None, 2), _search_row(None, 2)])) == 4


def test_a_row_that_cannot_be_told_apart_is_kept_rather_than_dropped():
    spans = [*_RESEARCH, _search_span("a", "a", 2), _search_span("b", "b", 3)]
    # No id, input or time: it could be either span's call, or a third one.
    bare = {"name": "search", "ok": True, "worker_label": "researcher"}
    assert len(_searches(spans, [bare])) == 3
    # Nor when only its time is known and two different calls fit it.
    assert len(_searches(spans, [{**bare, "at": _T0 + 2.5}])) == 3
    # Nor is it taken to be the only span's call when nothing says so.
    assert len(_searches(spans[:-1], [bare])) == 2


def test_a_row_with_no_id_is_matched_by_time_to_a_call_whose_input_was_unread():
    from tracer.services.clickhouse.v2.trajectory_hydration import (
        CONTENT_UNAVAILABLE_TEXT,
    )

    # Only the stored preview of the span's input could be read: it holds the marker.
    unread = _span(
        "a",
        "r",
        "tool",
        "search",
        "2024-11-01T09:50:02",
        "2024-11-01T09:50:02",
        input=CONTENT_UNAVAILABLE_TEXT,
        content_unavailable=["input"],
    )
    spans = [*_RESEARCH, unread]
    rows = [_search_row("a", 2)]
    events = worker_timeline(spans, [], run_key=RUN, traced_calls=rows)["events"]
    # The marker is never compared with the row's input: the row is the span's call by
    # time, shown once, with the row's input in place of the marker.
    (call,) = [one for one in events if one["type"] == "tool_call"]
    assert call["span_id"] == "a"
    assert call["row"] == 0
    assert call["input"] == {"q": "a"}
    assert "content_unavailable" not in call
    # Two rows in its time: the marker tells neither apart, so both are kept.
    assert len(_searches(spans, [_search_row("b", 2), _search_row("a", 2)])) == 3


def test_a_row_with_no_id_is_the_call_of_a_span_whose_output_was_unread():
    from tracer.services.clickhouse.v2.trajectory_hydration import (
        CONTENT_UNAVAILABLE_TEXT,
    )

    unread = _span(
        "a",
        "r",
        "tool",
        "search",
        "2024-11-01T09:50:02",
        "2024-11-01T09:50:02",
        input=json.dumps({"q": "a"}),
        output=CONTENT_UNAVAILABLE_TEXT,
        content_unavailable=["output"],
    )
    spans = [*_RESEARCH, unread]
    rows = [_search_row("a", 2, result={"hits": 3})]
    events = worker_timeline(spans, [], run_key=RUN, traced_calls=rows)["events"]
    # The marker is not an outcome that differs from the row's: one call, shown with
    # the row's output in place of the marker.
    (call,) = [one for one in events if one["type"] == "tool_call"]
    assert call["span_id"] == "a"
    assert call["row"] == 0
    assert call["output"] == {"hits": 3}
    assert "content_unavailable" not in call


def test_a_sealed_hand_off_the_spans_did_not_show_is_kept_whatever_order_the_rows_come_in():
    spans = [
        *_RESEARCH[:2],
        _span(
            "h1",
            "c",
            "tool",
            "ask_researcher",
            "2024-11-01T09:50:02",
            "2024-11-01T09:50:05",
            input='{"input": "find a"}',
        ),
        _span(
            "r1",
            "h1",
            "agent",
            "researcher",
            "2024-11-01T09:50:02",
            "2024-11-01T09:50:05",
        ),
        _span(
            "r1l", "r1", "llm", "think", "2024-11-01T09:50:03", "2024-11-01T09:50:03"
        ),
    ]

    def handed(task, second):
        return {
            "name": "ask_researcher",
            "ok": True,
            "at": _T0 + second,
            "ended_at": _T0 + second + 1,
            "worker_label": "coordinator",
            "delegated_to": "researcher",
            "arguments": {"input": task},
            "result": f"found {task}",
        }

    for rows in (
        [handed("find b", 2), handed("find a", 2)],
        [handed("find a", 2), handed("find b", 2)],
    ):
        events = worker_timeline(spans, [], run_key=RUN, traced_calls=rows)["events"]
        tasks = sorted(one["task"] for one in events if one["type"] == "delegated")
        assert tasks == ["find a", "find b"]


@pytest.mark.django_db
def test_a_later_read_never_replaces_a_complete_record_with_less(
    user, workspace, storage, settings
):
    from unittest.mock import patch

    from simulate.models import CallExecution, HarnessEnvironmentVersion
    from simulate.services import harness_workers
    from simulate.tests.test_harness_versioning_picks import _create, _environment

    settings.HARNESS_VERSIONING_ENABLED = True
    settings.HARNESS_BUNDLE_CERTIFY_ENABLED = False
    environment = _environment(user, workspace, "workers-late-read", storage)
    version = environment.environment_version
    HarnessEnvironmentVersion._base_manager.filter(id=version.id).update(
        documents={
            **(version.documents or {}),
            "contract": {
                **(version.documents or {}).get("contract", {}),
                "workers": DECLARED,
            },
        }
    )
    run = _create(environment, key="l")
    call = CallExecution.objects.filter(test_execution_id=run.test_execution_id).first()

    def read(reader=None, project_id="p1", *, second_read=True):
        with (
            patch(
                "simulate.services.harness_workers.list_run_traces",
                return_value=_traced(project_id),
            ),
            patch("simulate.services.harness_workers.get_reader", return_value=reader),
        ):
            harness_workers.record_call_workers(str(call.id), second_read=second_read)
        call.refresh_from_db()
        return call.call_metadata[harness_workers.WORKERS_KEY]

    read(_Reader(SPANS), second_read=False)
    # The planned second read finds the same spans; it ends the read schedule.
    first = read(_Reader(SPANS))
    assert first["collection"] == "complete"
    assert "next_read_at" not in first
    observed = {one["id"] for one in first["workers"] if one["observed"]}
    assert observed

    # A read after it times out: the complete record stays as it was.
    assert read(_Reader(SPANS, fail=TimeoutError("read cap"))) == first
    # Nor does a read that finds nothing at all, or only part of the spans, take its place.
    assert read(project_id=None) == first
    with patch.object(harness_workers, "MAX_SPANS", 2):
        assert read(_Reader(SPANS)) == first


def _record(collection, tools, observed=(), spans=True, **extra):
    return {
        "collection": collection,
        "spans_received": spans,
        "events_omitted": 0,
        "events": [
            {
                "type": "tool_call",
                "tool": tool,
                "span_id": tool,
                "worker_id": "a",
                "at": None,
            }
            for tool in tools
        ],
        "workers": [
            {"worker_id": name, "observed": name in observed, "instance_ids": [name]}
            for name in ("a", "b")
        ],
        **extra,
    }


def _tools(record):
    return sorted(one["tool"] for one in record["events"])


def test_a_later_read_keeps_every_event_either_read_found():
    from simulate.services.harness_workers import kept_record

    # Two reads that got as far, each with an event the other lacks: both are kept.
    kept = kept_record(
        _record("complete", ["A", "B", "C"]), _record("complete", ["A", "B", "D"])
    )
    assert _tools(kept) == ["A", "B", "C", "D"]
    # A first read before any span arrived, from the sandbox's rows alone, and a later read that hit the row bound:
    # the later read's spans are added, and the record says the read was partial.
    rows_only = _record("complete", ["A", "B"], spans=False)
    later = _record("partial", [str(n) for n in range(400)])
    kept = kept_record(rows_only, later)
    assert len(kept["events"]) == 402 and kept["collection"] == "partial"
    # A fuller read replaces a partial one.
    assert (
        kept_record(_record("partial", ["A"]), _record("complete", ["A"]))["collection"]
        == "complete"
    )
    # Two calls alike in everything recorded, without ids, stay two however the reads split them.
    alike = {"type": "tool_call", "tool": "X", "worker_id": "a", "at": None}
    one_seen = {**_record("complete", ["A"]), "events": [dict(alike)]}
    both_seen = {**_record("partial", ["A"]), "events": [dict(alike), dict(alike)]}
    assert _tools(kept_record(both_seen, one_seen)) == ["X", "X"]
    # A read that failed leaves the complete record as it was.
    stored = _record("complete", ["A", "B"], {"a"})
    assert (
        kept_record(stored, _record("unavailable", [], spans=False))["collection"]
        == "complete"
    )


def test_a_merged_record_keeps_the_payload_bound_of_one_read():
    from simulate.services.harness_workers import kept_record

    big = "y" * 1500

    def heavy(prefix):
        record = _record("complete", [f"{prefix}{n}" for n in range(30)])
        for one in record["events"]:
            one["input"] = big
        return record

    kept = kept_record(heavy("a"), heavy("b"))
    assert len(kept["events"]) == 60
    spent = sum(
        len(json.dumps(one["input"]))
        for one in kept["events"]
        if one["input"] is not None
    )
    assert spent <= harness_worker_timeline.PAYLOAD_BUDGET
    assert any(one.get("input_omitted") for one in kept["events"])


def test_a_later_read_keeps_every_worker_either_read_observed():
    from simulate.services.harness_workers import kept_record

    kept = kept_record(
        _record("complete", ["A"], {"a"}), _record("complete", ["A", "B"], {"b"})
    )
    assert {one["worker_id"] for one in kept["workers"] if one["observed"]} == {
        "a",
        "b",
    }


def test_on_a_tie_the_later_read_gives_the_record_its_other_fields():
    from simulate.services.harness_workers import kept_record

    kept = kept_record(
        _record("complete", ["A"], coordinator={"name": "first"}),
        _record("complete", ["A"], coordinator={"name": "second"}),
    )
    assert kept["coordinator"] == {"name": "second"}


def test_a_record_without_a_collection_ranks_below_a_partial_read():
    from simulate.services.harness_workers import kept_record

    legacy = {
        key: value
        for key, value in _record("complete", ["A"]).items()
        if key != "collection"
    }
    kept = kept_record(legacy, _record("partial", ["A", "B", "C"]))
    assert kept["collection"] == "partial" and _tools(kept) == ["A", "B", "C"]


def test_nothing_stored_yet_keeps_the_read_as_it_is():
    from simulate.services.harness_workers import kept_record

    read = _record("no_evidence", [], spans=False)
    assert kept_record(None, read) is read


def test_a_control_pass_in_both_the_spans_and_the_sealed_rows_is_one_transfer():
    # The spans read the pass as a hand-off from tool span T; the harness recorded it as a transfer with the same id.
    spans = [
        *_RESEARCH[:2],
        _span(
            "T",
            "c",
            "tool",
            "transfer_to_agent",
            "2024-11-01T09:50:01",
            "2024-11-01T09:50:05",
        ),
        _span(
            "r1",
            "T",
            "agent",
            "researcher",
            "2024-11-01T09:50:01",
            "2024-11-01T09:50:05",
        ),
        _span(
            "r1l", "r1", "llm", "think", "2024-11-01T09:50:02", "2024-11-01T09:50:02"
        ),
    ]
    rows = [
        {
            **_sealed(
                "transfer_to_agent",
                _T0 + 1,
                by="coordinator",
                kind="transferred",
                span="T",
                to="researcher",
            ),
        }
    ]
    events = worker_timeline(spans, [], run_key=RUN, traced_calls=rows)["events"]
    hand_offs = [
        (one["type"], one["delegation_id"])
        for one in events
        if one["type"] in ("delegated", "transferred", "returned")
    ]
    assert hand_offs == [("transferred", "T")]


def test_a_span_shows_only_the_sealed_call_whose_outcome_it_shares():
    # One successful span; the sealed rows hold a failed and a successful call with the same input.
    spans = [*_RESEARCH, _search_span("a", "x", 2)]
    spans[-1]["output"] = "found"
    rows = [
        _search_row("x", 2, ok=False, error="timed out"),
        _search_row("x", 2, result="found"),
    ]
    events = worker_timeline(spans, [], run_key=RUN, traced_calls=rows)["events"]
    assert sorted(
        (one["status"], one.get("output"))
        for one in events
        if one["type"] == "tool_call"
    ) == [("error", "timed out"), ("ok", "found")]


def test_a_control_pass_the_spans_saw_only_as_a_tool_call_is_one_transfer():
    spans = [
        *_RESEARCH,
        _span(
            "T",
            "c",
            "tool",
            "transfer_to_agent",
            "2024-11-01T09:50:01",
            "2024-11-01T09:50:01",
        ),
    ]
    rows = [
        _sealed(
            "transfer_to_agent",
            _T0 + 1,
            by="coordinator",
            kind="transferred",
            span="T",
            to="researcher",
        )
    ]
    events = worker_timeline(spans, [], run_key=RUN, traced_calls=rows)["events"]
    assert [
        (one["type"], one.get("delegation_id") or one.get("span_id"))
        for one in events
        if "T" in (one.get("delegation_id"), one.get("span_id"))
    ] == [("transferred", "T")]


# A coordinator handing work to a researcher through a launching tool span, for hand-off matching.
_LAUNCHED = [
    _span("root", None, "agent", "root", "2024-11-01T09:50:00", "2024-11-01T09:50:30"),
    _span(
        "t1",
        "root",
        "tool",
        "ask_researcher",
        "2024-11-01T09:50:01",
        "2024-11-01T09:50:20",
        input='{"input": "find x"}',
    ),
]
_RESEARCH_DECLARED = [
    {"id": "researcher", "name": "researcher"},
    {"id": "writer", "name": "writer"},
]


def _hand_off_row(**fields):
    return {
        "name": "ask_researcher",
        "arguments": {"input": "find x"},
        "ok": True,
        "result": "x found",
        "at": _T0 + 1,
        "ended_at": _T0 + 20,
        "worker_id": "root",
        "delegated_to": "researcher",
        **fields,
    }


def test_a_sealed_hand_off_and_a_span_hand_off_that_ended_otherwise_are_both_kept():
    spans = [
        *_LAUNCHED,
        _span(
            "a1",
            "t1",
            "agent",
            "researcher",
            "2024-11-01T09:50:02",
            "2024-11-01T09:50:19",
            input="find x",
            output="boom",
            status="ERROR",
        ),
    ]
    events = worker_timeline(
        spans, _RESEARCH_DECLARED, run_key=RUN, traced_calls=[_hand_off_row()]
    )["events"]
    assert sorted(
        (one["status"], one["result"]) for one in events if one["type"] == "returned"
    ) == [("error", "boom"), ("ok", "x found")]


def test_a_hand_off_by_one_agent_is_not_taken_for_another_agent_s_hand_off_of_the_same_task():
    spans = [
        _span(
            "root", None, "agent", "root", "2024-11-01T09:50:00", "2024-11-01T09:50:30"
        ),
        _span(
            "t0",
            "root",
            "tool",
            "ask_writer",
            "2024-11-01T09:50:00",
            "2024-11-01T09:50:25",
        ),
        _span(
            "w1", "t0", "agent", "writer", "2024-11-01T09:50:00", "2024-11-01T09:50:24"
        ),
        _span(
            "t1",
            "w1",
            "tool",
            "ask_researcher",
            "2024-11-01T09:50:01",
            "2024-11-01T09:50:20",
            input='{"input": "find x"}',
        ),
        _span(
            "a1",
            "t1",
            "agent",
            "researcher",
            "2024-11-01T09:50:02",
            "2024-11-01T09:50:19",
            input="find x",
            output="x found",
        ),
    ]
    rows = [_hand_off_row(at=_T0 + 1.5)]
    events = worker_timeline(spans, _RESEARCH_DECLARED, run_key=RUN, traced_calls=rows)[
        "events"
    ]
    assert sorted(
        str(one.get("by"))
        for one in events
        if one["type"] == "delegated" and one["worker_id"] == f"{RUN}/researcher"
    ) == ["None", f"{RUN}/writer"]


def _researcher_run(unread):
    """The researcher's run, each side in `unread` read only as the marker."""
    from tracer.services.clickhouse.v2.trajectory_hydration import (
        CONTENT_UNAVAILABLE_TEXT,
    )

    return _span(
        "a1",
        "t1",
        "agent",
        "researcher",
        "2024-11-01T09:50:02",
        "2024-11-01T09:50:19",
        input=CONTENT_UNAVAILABLE_TEXT if "input" in unread else "find x",
        output=CONTENT_UNAVAILABLE_TEXT if "output" in unread else "x found",
        content_unavailable=list(unread),
    )


def test_a_hand_off_row_with_no_id_is_matched_by_time_to_a_span_whose_task_was_unread():
    spans = [*_LAUNCHED, _researcher_run(["input"])]
    events = worker_timeline(
        spans, _RESEARCH_DECLARED, run_key=RUN, traced_calls=[_hand_off_row()]
    )["events"]
    # The marker is never compared with the row's task: the row is the span's hand-off
    # by time, shown once, with the row's task in place of the marker.
    (handed,) = [one for one in events if one["type"] == "delegated"]
    assert (handed["span_id"], handed["row"], handed["task"]) == ("t1", 0, "find x")
    # Two rows in its time: the marker tells neither apart, so both are kept.
    rows = [_hand_off_row(arguments={"input": "find y"}), _hand_off_row()]
    events = worker_timeline(spans, _RESEARCH_DECLARED, run_key=RUN, traced_calls=rows)[
        "events"
    ]
    assert [one["type"] for one in events].count("delegated") == 3


def test_a_hand_off_row_with_no_id_is_the_hand_off_of_a_span_whose_answer_was_unread():
    for unread in (["output"], ["input", "output"]):
        events = worker_timeline(
            [*_LAUNCHED, _researcher_run(unread)],
            _RESEARCH_DECLARED,
            run_key=RUN,
            traced_calls=[_hand_off_row()],
        )["events"]
        # The marker is no answer that differs from the row's: one hand-off, shown
        # with the row's task and answer.
        (handed,) = [one for one in events if one["type"] == "delegated"]
        (back,) = [one for one in events if one["type"] == "returned"]
        assert (handed["row"], handed["task"]) == (0, "find x")
        assert (back["row"], back["result"]) == (0, "x found")


def test_a_hand_off_row_naming_its_span_gives_the_task_the_span_could_not_read():
    from tracer.services.clickhouse.v2.trajectory_hydration import (
        CONTENT_UNAVAILABLE_TEXT,
    )

    spans = [*_LAUNCHED, _researcher_run(["input"])]
    rows = [_hand_off_row(span_id="t1")]
    events = worker_timeline(spans, _RESEARCH_DECLARED, run_key=RUN, traced_calls=rows)[
        "events"
    ]
    (handed,) = [one for one in events if one["type"] == "delegated"]
    assert (handed["span_id"], handed["task"]) == ("t1", "find x")
    # A row that kept no task leaves the marker as it is.
    rows = [_hand_off_row(span_id="t1", arguments=None)]
    events = worker_timeline(spans, _RESEARCH_DECLARED, run_key=RUN, traced_calls=rows)[
        "events"
    ]
    (handed,) = [one for one in events if one["type"] == "delegated"]
    assert handed["task"] == CONTENT_UNAVAILABLE_TEXT


def test_a_transfer_recorded_on_the_agent_run_replaces_the_hand_off_of_its_launching_tool():
    spans = [
        _span(
            "root", None, "agent", "root", "2024-11-01T09:50:00", "2024-11-01T09:50:30"
        ),
        _span(
            "t1",
            "root",
            "tool",
            "transfer_to_researcher",
            "2024-11-01T09:50:01",
            "2024-11-01T09:50:20",
        ),
        _span(
            "a1",
            "t1",
            "agent",
            "researcher",
            "2024-11-01T09:50:02",
            "2024-11-01T09:50:19",
        ),
        _span(
            "s1",
            "a1",
            "tool",
            "search",
            "2024-11-01T09:50:03",
            "2024-11-01T09:50:04",
            input='{"q": "a"}',
        ),
    ]
    rows = [
        {
            "name": "researcher",
            "arguments": {},
            "ok": True,
            "at": _T0 + 2,
            "worker_id": "root",
            "delegated_to": "researcher",
            "runtime_ids": {"event_id": "a1"},
            "span_id": "a1",
            "kind": "transferred",
            "relationship": "unknown",
        }
    ]
    timeline = worker_timeline(
        spans, _RESEARCH_DECLARED, run_key=RUN, traced_calls=rows
    )
    assert [
        (one["type"], one.get("delegation_id"))
        for one in timeline["events"]
        if one["type"] != "tool_call"
    ] == [("transferred", "a1")]
    placed = _placed(timeline)
    assert [(kind, name, parent) for kind, name, _, parent, _ in placed] == [
        ("handoff", f"{RUN}/researcher", None),
        ("tool_call", "search", "a1"),
    ]


def test_a_later_read_with_spans_does_not_repeat_a_call_the_first_read_took_from_its_row():
    from simulate.services.harness_workers import kept_record

    spans = [
        *_LAUNCHED,
        _span(
            "a1",
            "t1",
            "agent",
            "researcher",
            "2024-11-01T09:50:02",
            "2024-11-01T09:50:19",
        ),
        _span(
            "s1",
            "a1",
            "tool",
            "search",
            "2024-11-01T09:50:03",
            "2024-11-01T09:50:04",
            input='{"q": "a"}',
            output='"r"',
        ),
    ]
    rows = [
        {
            "name": "search",
            "arguments": {"q": "a"},
            "ok": True,
            "result": "r",
            "at": _T0 + 3,
            "worker_id": "researcher",
        }
    ]
    first = worker_timeline([], _RESEARCH_DECLARED, run_key=RUN, traced_calls=rows)
    later = worker_timeline(spans, _RESEARCH_DECLARED, run_key=RUN, traced_calls=rows)
    for stored, read in ((first, later), (later, first)):
        kept = kept_record(stored, read)
        assert [
            one["tool"] for one in kept["events"] if one["type"] == "tool_call"
        ] == ["search"]


def test_the_coordinator_s_own_calls_in_the_rows_do_not_make_it_a_worker():
    spans = [
        *_LAUNCHED,
        _span(
            "a1",
            "t1",
            "agent",
            "researcher",
            "2024-11-01T09:50:02",
            "2024-11-01T09:50:19",
        ),
        _span(
            "s1", "a1", "tool", "search", "2024-11-01T09:50:03", "2024-11-01T09:50:04"
        ),
        _span(
            "s9",
            "root",
            "tool",
            "send_reply",
            "2024-11-01T09:50:25",
            "2024-11-01T09:50:26",
        ),
    ]
    rows = [
        {
            "name": "search",
            "arguments": {},
            "ok": True,
            "at": _T0 + 3,
            "worker_id": "researcher",
            "span_id": "s1",
        },
        {
            "name": "send_reply",
            "arguments": {},
            "ok": True,
            "at": _T0 + 25,
            "worker_id": "root",
            "span_id": "s9",
        },
    ]
    timeline = worker_timeline(
        spans, _RESEARCH_DECLARED, run_key=RUN, traced_calls=rows
    )
    assert timeline["coordinator"] == {"name": "root"}
    assert "root" not in {one["id"] for one in timeline["workers"]}


def test_a_receipt_sub_goal_names_the_task_or_one_worker_as_its_subject():
    from simulate.serializers.hosted_harness import HarnessSubGoalSerializer

    worker = {
        "name": "lookup_read_only",
        "held": False,
        "reason": "wrote an order",
        "judged": False,
        "verdict": "fail",
        "subject": "worker:order_lookup",
    }
    task = {"name": "reply_truthful", "held": True, "reason": None, "judged": False}
    for goal in (worker, task):
        assert HarnessSubGoalSerializer(data=goal).is_valid()
    assert not HarnessSubGoalSerializer(
        data={**task, "subject": "order_lookup"}
    ).is_valid()


@pytest.mark.parametrize(
    "subject", ["worker:Order lookup", "worker:order-lookup_2", "task"]
)
def test_a_worker_subject_the_harness_accepts_is_accepted_on_the_receipt(subject):
    """The harness keeps a worker's id as its source names it, spaces included; one refused subject would refuse the
    whole receipt and lose the call's result (same rule as agent-learning-kit's catalogue).
    """
    from simulate.serializers.hosted_harness import HarnessSubGoalSerializer

    goal = {
        "name": "g",
        "held": True,
        "reason": None,
        "judged": False,
        "subject": subject,
    }
    assert HarnessSubGoalSerializer(data=goal).is_valid()


@pytest.mark.parametrize("subject", ["worker:", "worker:   ", "agent"])
def test_a_blank_or_unknown_subject_is_still_refused(subject):
    from simulate.serializers.hosted_harness import HarnessSubGoalSerializer

    goal = {
        "name": "g",
        "held": True,
        "reason": None,
        "judged": False,
        "subject": subject,
    }
    assert not HarnessSubGoalSerializer(data=goal).is_valid()


def test_a_worker_s_own_failed_check_never_fails_the_scenario_and_is_labelled_as_the_worker_s():
    from simulate.selectors.agent_fix import judged_sub_goals
    from simulate.services.hosted_harness_ingestion import _receipt_evaluations

    receipt = {
        "status": "passed",
        "sub_goals": [
            {"name": "refund_issued", "held": True, "verdict": "pass"},
            {
                "name": "lookup_read_only",
                "held": False,
                "verdict": "fail",
                "subject": "worker:order_lookup",
            },
        ],
        "evaluations": [],
    }
    # Fix my agent reads the task's checks only: the scenario passed.
    assert judged_sub_goals(receipt) == {"refund_issued": True}
    # The worker's check is still published, carrying whose it is.
    worker = [
        one
        for one in _receipt_evaluations(receipt)
        if one["name"] == "lookup_read_only"
    ]
    assert worker == [
        {
            "name": "lookup_read_only",
            "kind": "checkpoint",
            "passed": False,
            "reason": "",
            "subject": "worker:order_lookup",
        }
    ]


def _ended(trial, past_deadline=()):
    from simulate.services.harness_workers import worker_states

    spans = [
        _span("c", None, "agent", "coordinator", "t0", "t9"),
        _span("cl", "c", "llm", "generation", "t0", "t0"),
        _span("d1", "c", "tool", "order_lookup", "t1", "t3"),
        _span("o", "d1", "agent", "Order-lookup worker", "t1", "t3"),
        _span("og", "o", "tool", "get_order", "t2", "t2"),
        _span("d2", "c", "tool", "refund", "t4", "t5"),
        _span("r", "d2", "agent", "Refund worker", "t4", "t5", status="ERROR"),
        _span("d3", "c", "tool", "audit", "t6", None),
        _span("a", "d3", "agent", "Audit worker", "t6", None),
        _span("al", "a", "llm", "generation", "t6", "t6"),
    ]
    declared = [*DECLARED, {"id": "notifier", "name": "Notifier"}]
    timeline = worker_states(
        worker_timeline(spans, declared, run_key=RUN),
        trial=trial,
        past_deadline=past_deadline,
    )
    return {one["id"]: one["state"] for one in timeline["workers"]}, timeline


def test_each_worker_ends_in_one_state_and_a_worker_still_out_takes_the_trial_s_ending():
    states, timeline = _ended("ended")
    # Returned: done, or failed when its return carries an error. Still out when the trial ended: no return, nothing
    # more claimed about why.
    assert states == {
        "order_lookup": "completed",
        "refund": "failed",
        "audit": "no_return",
        "notifier": "not_observed",
    }
    # Its partial events are kept, and no return is made up for it.
    kinds = [(one["type"], one["worker_id"]) for one in timeline["events"]]
    assert ("delegated", "run-1/audit") in kinds
    assert ("returned", "run-1/audit") not in kinds
    for trial, still_out in [
        ("infrastructure", "infrastructure"),
        ("cancel_requested", "cancel_requested"),
        ("cancelled", "cancelled"),
    ]:
        states, _ = _ended(trial)
        # A worker that already ended keeps its state whatever happened to the trial after.
        assert (states["order_lookup"], states["refund"], states["audit"]) == (
            "completed",
            "failed",
            still_out,
        )


def test_a_worker_refused_past_its_deadline_reads_past_it_even_when_it_still_returned():
    from types import SimpleNamespace

    from simulate.services.harness_workers import deadline_refused
    from simulate.services.hosted_harness_ingestion import TRIAL_STATE_KEY

    # The deadline refused its later world calls; it went on and returned, but never finished as asked.
    states, _ = _ended("ended", past_deadline={"order_lookup"})
    assert (states["order_lookup"], states["refund"]) == ("deadline_passed", "failed")
    # One that did not come back ends past its deadline, never cut short by the trial's own ending.
    states, _ = _ended("ended", past_deadline={"audit"})
    assert states["audit"] == "deadline_passed"

    def entry(who, code):
        return {"who": who, "refused_actions": [{"action": "x", "code": code}]}

    call = SimpleNamespace(
        call_metadata={
            TRIAL_STATE_KEY: {
                "state_changes": [
                    entry("worker:refund", "deadline_passed"),
                    entry("worker:order_lookup", "not_permitted"),
                    entry("agent", "deadline_passed"),
                ]
            }
        }
    )
    assert deadline_refused(call) == {"refund"}
    assert deadline_refused(SimpleNamespace(call_metadata={})) == set()


def test_a_worker_with_one_hand_off_back_and_another_still_out_takes_the_trial_s_ending():
    from simulate.services.harness_workers import worker_states

    spans = [
        _span("c", None, "agent", "coordinator", "t0", "t9"),
        _span("d1", "c", "tool", "refund", "t1", "t2"),
        _span("r1", "d1", "agent", "Refund worker", "t1", "t2"),
        _span("d2", "c", "tool", "refund", "t3", None),
        _span("r2", "d2", "agent", "Refund worker", "t3", None),
    ]
    for trial, still_out in [("ended", "no_return"), ("cancelled", "cancelled")]:
        timeline = worker_states(
            worker_timeline(spans, DECLARED, run_key=RUN), trial=trial
        )
        states = {one["id"]: one.get("state") for one in timeline["workers"]}
        # The first refund came back; the second never did. The earlier return does not make the worker done.
        assert states["refund"] == still_out


def test_a_worker_seen_only_in_the_world_s_refusals_is_past_its_deadline_not_unobserved():
    states, timeline = _ended("ended", past_deadline={"notifier"})
    # The world refusing it is the world seeing it, so it is never "Not observed".
    assert states["notifier"] == "deadline_passed"
    notifier = next(one for one in timeline["workers"] if one["id"] == "notifier")
    assert notifier["observed"] is True


def test_a_trial_s_ending_is_read_from_its_call_its_receipt_and_its_job():
    from types import SimpleNamespace

    from simulate.models import CallExecution, HostedHarnessJob
    from simulate.services.harness_workers import trial_ending

    def call(status, receipt=None):
        return SimpleNamespace(
            status=status,
            call_metadata={"hosted_harness_receipt": receipt} if receipt else {},
        )

    stopped = SimpleNamespace(state=HostedHarnessJob.State.CANCELED, failure=None)
    stopping = SimpleNamespace(state=HostedHarnessJob.State.RUNNING, failure=None)
    lost = SimpleNamespace(
        state=HostedHarnessJob.State.FAILED, failure={"domain": "infrastructure"}
    )
    cancelled = CallExecution.CallStatus.CANCELLED
    assert trial_ending(call(cancelled), stopped) == "cancelled"
    # Stopping our observation is not a confirmed cancel.
    assert trial_ending(call(cancelled), stopping) == "cancel_requested"
    assert (
        trial_ending(
            call("completed", {"failure": {"domain": "connectivity"}}), stopping
        )
        == "infrastructure"
    )
    assert (
        trial_ending(call("completed", {"failure": {"domain": "agent"}}), stopping)
        == "ended"
    )
    assert trial_ending(call("completed", {"failure": None}), stopping) == "ended"
    # A scenario's own problem is not an infrastructure fault.
    for failure in (
        {"domain": "simulator", "code": "worker_limits_not_enforced"},
        {"domain": "simulator", "code": "evidence_missing"},
        {"domain": "artifact", "code": "evidence_missing"},
        {"domain": "environment"},
        {"domain": "grading", "code": "check_broken"},
    ):
        assert (
            trial_ending(call("completed", {"failure": failure}), stopping) == "ended"
        )
    # Other grading failures (not check_broken) remain infrastructure.
    assert (
        trial_ending(
            call(
                "completed",
                {"failure": {"domain": "grading", "code": "benchmark_grading_error"}},
            ),
            stopping,
        )
        == "infrastructure"
    )
    # A call the job closed without a receipt ended the way the job did.
    assert trial_ending(call(CallExecution.CallStatus.FAILED), lost) == "infrastructure"


def test_an_unmeasured_trial_ends_like_one_with_missing_evidence_whatever_domain_was_stored():
    from types import SimpleNamespace

    from simulate.constants.hosted_harness import FAILURE_DOMAIN_BY_CODE
    from simulate.models import HostedHarnessJob
    from simulate.services.harness_worker_states import (
        _ENDED_FAILURE_CODES,
        trial_ending,
    )

    job = SimpleNamespace(state=HostedHarnessJob.State.RUNNING, failure=None)

    def ending(code, domain):
        receipt = {"failure": {"domain": domain, "code": code}}
        return trial_ending(
            SimpleNamespace(
                status="completed", call_metadata={"hosted_harness_receipt": receipt}
            ),
            job,
        )

    # New receipts store "artifact"; rows ingested before the domain moved still hold "simulator".
    for domain in ("artifact", "simulator"):
        assert ending("evidence_unmeasured", domain) == "ended"
        assert ending("evidence_unmeasured", domain) == ending(
            "evidence_missing", domain
        )
    # Every code the shared map settles counts as ended, so the two cannot drift.
    assert frozenset(FAILURE_DOMAIN_BY_CODE) <= _ENDED_FAILURE_CODES
    for code, domain in FAILURE_DOMAIN_BY_CODE.items():
        assert ending(code, domain) == "ended"
    # An artifact failure the map does not settle is still an infrastructure ending.
    assert ending("bundle_unreadable", "artifact") == "infrastructure"


@pytest.mark.django_db
def test_a_cancelled_run_reads_each_call_it_cut_short(
    user, workspace, storage, settings, django_capture_on_commit_callbacks
):
    from unittest.mock import patch

    from django.utils import timezone

    from simulate.models import CallExecution, HostedHarnessJob
    from simulate.services.hosted_harness import project_terminal_job_onto_run
    from simulate.tests.test_harness_versioning_picks import _create, _environment

    settings.HARNESS_VERSIONING_ENABLED = True
    settings.HARNESS_BUNDLE_CERTIFY_ENABLED = False
    run = _create(_environment(user, workspace, "workers-cancel", storage), key="c")
    call = CallExecution.objects.filter(test_execution_id=run.test_execution_id).first()
    CallExecution.objects.filter(id=call.id).update(
        status=CallExecution.CallStatus.ONGOING
    )
    # Still reading pending (its start arrives with its receipt), so it may have workers' evidence: it is read too.
    waiting = CallExecution.objects.get(id=call.id)
    waiting.pk = None
    waiting.id = None
    waiting.status = CallExecution.CallStatus.PENDING
    waiting.save()
    # Only registered with the provider: no read is queued for it.
    registered = CallExecution.objects.get(id=call.id)
    registered.pk = None
    registered.id = None
    registered.status = CallExecution.CallStatus.REGISTERED
    registered.save()
    HostedHarnessJob.no_workspace_objects.filter(id=run.id).update(
        state=HostedHarnessJob.State.CANCELED
    )
    run.refresh_from_db()
    with (
        patch("simulate.services.hosted_harness.dispatch_worker_read") as read,
        django_capture_on_commit_callbacks(execute=True),
    ):
        project_terminal_job_onto_run(run, timezone.now())
    # A call cut short keeps what its workers did before the end.
    assert {one.args[0] for one in read.call_args_list} == {call.id, waiting.id}


def test_a_worker_seen_only_through_its_tool_calls_gets_no_invented_end_state():
    from simulate.services.harness_workers import worker_states

    traced = [
        {"name": "get_order", "ok": True, "at": 1.0, "worker_id": "order_lookup"},
        {"name": "issue_refund", "ok": True, "at": 2.0, "worker_id": "refund"},
    ]
    timeline = worker_timeline([], DECLARED, run_key=RUN, traced_calls=traced)
    workers = worker_states(timeline, trial="ended")["workers"]
    # No hand-off was recorded, so nothing says the worker was still out when the trial ended.
    assert [one.get("state") for one in workers if one["observed"]] == [
        "observed_no_end",
        "observed_no_end",
    ]
    # The world refusing one past its deadline is still a recorded end.
    late = worker_states(timeline, trial="ended", past_deadline={"refund"})["workers"]
    assert {one["id"]: one.get("state") for one in late}["refund"] == "deadline_passed"


@pytest.mark.parametrize(
    "code, refused, shown",
    [
        ("world_rule", True, "world_rule"),
        ("door_failed", False, None),
        ("upstream_unreachable", False, None),
    ],
)
def test_only_a_call_the_world_refused_carries_its_refusal_code_in_the_timeline(
    code, refused, shown
):
    from simulate.services.harness_worker_events import recorded_timeline

    row = {
        "name": "get_order",
        "ok": False,
        "refused": refused,
        "at": 1.0,
        "worker_id": "order_lookup",
        "error": "it did not go through",
        "refusal_code": code,
    }
    sealed_event = {
        "type": "tool_call",
        "id": "ev-1",
        "worker_id": "order_lookup",
        "relationship": "unknown",
        "at": 1.0,
        "status": "error",
    }
    from_rows = worker_timeline([], DECLARED, run_key=RUN, traced_calls=[row])
    from_events = recorded_timeline(
        [],
        DECLARED,
        run_key=RUN,
        traced_calls=[{**row, "worker_events": [sealed_event]}],
    )

    # A failure of ours is never shown as the world refusing the call.
    for timeline in (from_rows, from_events):
        [event] = [one for one in timeline["events"] if one["tool"] == "get_order"]
        assert event.get("refusal_code") == shown


def test_a_worker_refused_past_its_deadline_by_its_own_calls_ends_past_its_deadline():
    from simulate.services.harness_workers import worker_states

    traced = [
        {
            "name": "get_order",
            "ok": False,
            "refused": True,
            "at": 1.0,
            "worker_id": "order_lookup",
            "error": "the deadline for order_lookup has passed",
            "refusal_code": "deadline_passed",
        },
        {"name": "list_refunds", "ok": True, "at": 2.0, "worker_id": "refund"},
    ]
    timeline = worker_timeline([], DECLARED, run_key=RUN, traced_calls=traced)
    refused = next(e for e in timeline["events"] if e["tool"] == "get_order")
    assert refused["refusal_code"] == "deadline_passed"
    states = {
        one["id"]: one.get("state")
        for one in worker_states(timeline, trial="ended")["workers"]
    }
    # The world's own refusal is the record; a worker with no such call gets no invented end.
    assert (states["order_lookup"], states["refund"]) == (
        "deadline_passed",
        "observed_no_end",
    )


def test_a_worker_handed_control_gets_no_end_state_since_a_control_pass_never_returns():
    from simulate.services.harness_workers import worker_states

    traced = [
        {
            "name": "transfer_to_agent",
            "ok": True,
            "at": 1.0,
            "worker_label": "root_agent",
            "kind": "transferred",
            "delegated_to": "inspiration_agent",
        },
    ]
    timeline = worker_timeline([], [], run_key=RUN, traced_calls=traced)
    states = {
        one["id"]: one.get("state")
        for one in worker_states(timeline, trial="ended")["workers"]
    }
    assert states["inspiration_agent"] == "observed_no_end"


# An early read can lack the top-level agent span (it ends last); the sealed rows the harness wrote while the call ran
# still say who did what.
_EARLY_T0 = "2026-11-09T10:00:"


def _early_spans(with_root):
    def at(second):
        return f"{_EARLY_T0}{second:02d}"

    spans = [
        _span(
            "t1",
            "root",
            "tool",
            "ask_researcher",
            at(1),
            at(20),
            input='{"input":"find x"}',
            output='"x found"',
        ),
        _span(
            "a1",
            "t1",
            "agent",
            "researcher",
            at(2),
            at(19),
            input="find x",
            output="x found",
        ),
        _span(
            "s1", "a1", "tool", "search", at(3), at(4), input='{"q":"a"}', output='"r"'
        ),
    ]
    if with_root:
        spans.insert(0, _span("root", None, "agent", "root", at(0), at(30)))
    return spans


def _early_rows(search_ok=True):
    from datetime import UTC, datetime

    def ep(second):
        return datetime(2026, 11, 9, 10, 0, second, tzinfo=UTC).timestamp()

    return [
        {
            "name": "ask_researcher",
            "arguments": {"input": "find x"},
            "ok": True,
            "result": "x found",
            "at": ep(1),
            "ended_at": ep(20),
            "worker_id": "root",
            "delegated_to": "researcher",
            "span_id": "t1",
            "runtime_ids": {"event_id": "t1"},
            "kind": "delegated",
            "relationship": "observed",
        },
        {
            "name": "search",
            "arguments": {"q": "a"},
            "ok": search_ok,
            "refused": not search_ok,
            "result": "r" if search_ok else "refused",
            "at": ep(3),
            "ended_at": ep(4),
            "worker_id": "researcher",
            "span_id": "s1",
            "runtime_ids": {"event_id": "s1"},
            "kind": "tool_call",
            "relationship": "observed",
            "parent_span_id": "t1",
        },
    ]


_RESEARCHER = [{"id": "researcher", "name": "researcher"}]


def test_a_read_missing_the_top_level_span_keeps_each_call_with_the_worker_the_harness_recorded():
    timeline = worker_timeline(
        _early_spans(False), _RESEARCHER, run_key=RUN, traced_calls=_early_rows()
    )
    shape = [
        (e["type"], e.get("worker_id"), e.get("delegation_id"))
        for e in timeline["events"]
    ]
    assert shape == [
        ("delegated", f"{RUN}/researcher", "t1"),
        ("tool_call", f"{RUN}/researcher", "t1"),
        ("returned", f"{RUN}/researcher", "t1"),
    ]
    assert timeline["coordinator"] == {"name": "root"}


def test_a_call_the_harness_graded_as_refused_stays_refused_when_its_span_says_ok():
    timeline = worker_timeline(
        _early_spans(True),
        _RESEARCHER,
        run_key=RUN,
        traced_calls=_early_rows(search_ok=False),
    )
    (search,) = [e for e in timeline["events"] if e["type"] == "tool_call"]
    assert (search["status"], search["output"]) == ("error", "refused")


def test_merging_an_early_read_and_a_whole_one_shows_one_hand_off_and_keeps_the_whole_read():
    early = {
        **worker_timeline(_early_spans(False), _RESEARCHER, run_key=RUN),
        "collection": "complete",
        "spans_received": True,
        "tree_complete": False,
    }
    whole = {
        **worker_timeline(_early_spans(True), _RESEARCHER, run_key=RUN),
        "collection": "complete",
        "spans_received": True,
        "tree_complete": True,
    }
    for first, second in ((early, whole), (whole, early)):
        merged = harness_workers.kept_record(first, second)
        kinds = [
            (e["type"], e.get("tool") or e.get("worker_id")) for e in merged["events"]
        ]
        assert kinds == [
            ("delegated", f"{RUN}/researcher"),
            ("tool_call", "search"),
            ("returned", f"{RUN}/researcher"),
        ]
        assert merged["coordinator"] == {"name": "root"}


def test_two_reads_that_got_as_far_keep_the_later_one():
    one = {
        "events": [
            {"type": "tool_call", "span_id": "x", "tool": "a"},
            {"type": "tool_call", "span_id": "y", "tool": "b"},
        ],
        "workers": [],
        "spans_received": True,
        "collection": "complete",
        "tree_complete": True,
        "coordinator": {"name": "old"},
    }
    two = {
        "events": [{"type": "tool_call", "span_id": "x", "tool": "a"}],
        "workers": [],
        "spans_received": True,
        "collection": "complete",
        "tree_complete": True,
        "coordinator": {"name": "new"},
    }
    assert harness_workers.kept_record(one, two)["coordinator"] == {"name": "new"}


def test_a_trace_without_its_top_level_span_is_not_whole():
    from types import SimpleNamespace as S

    assert harness_workers._has_roots(
        [S(trace_id="t", parent_span_id=None), S(trace_id="t", parent_span_id="a")]
    )
    assert not harness_workers._has_roots(
        [S(trace_id="t", parent_span_id="root"), S(trace_id="u", parent_span_id=None)]
    )


def test_a_malformed_sealed_row_is_kept_and_never_stops_the_record():
    from types import SimpleNamespace as S

    rows = [
        {"worker_id": "refund", "name": "pay", "runtime_ids": ["e1"], "at": 5.0},
        {"worker_id": "refund", "name": "pay", "at": float("inf")},
        {"worker_id": "refund", "name": "pay", "at": 6.0, "ended_at": 1e20},
        {"worker_id": "refund", "name": "pay", "ended_at": float("nan")},
    ]
    timeline = worker_timeline([], DECLARED, run_key=RUN, traced_calls=rows)
    assert [one["tool"] for one in timeline["events"]] == ["pay"] * 4
    assert sorted(str(one["at"]) for one in timeline["events"]) == [
        "1970-01-01T00:00:05+00:00",
        "1970-01-01T00:00:06+00:00",
        "None",
        "None",
    ]
    # A tool call's clock that no date can hold is no clock: the call's own start is used instead.
    sealed = [{"at": float("inf"), "start_time_ms": 0}]
    assert harness_workers._clock_start(S(started_at=None), sealed) is None


def test_a_cycle_in_the_recorded_parents_invents_no_worker():
    spans = [
        _span("a", "b", "agent", "coordinator", "t1", "t9"),
        _span("b", "a", "agent", "researcher", "t2", "t8"),
        _span("c", "b", "tool", "search", "t3", "t4"),
    ]
    assert worker_timeline(spans, [], run_key=RUN)["workers"] == []
    alone = [_span("a", "a", "agent", "coordinator", "t1", "t9")]
    alone.append(_span("c", "a", "tool", "search", "t3", "t4"))
    assert worker_timeline(alone, [], run_key=RUN)["workers"] == []


@pytest.mark.django_db
def test_a_rerun_reads_only_the_traces_of_its_own_attempt(
    user, workspace, storage, settings
):
    from datetime import UTC, timedelta
    from unittest.mock import patch

    from simulate.models import CallExecution
    from simulate.models.test_execution import CallExecutionSnapshot
    from simulate.services.run_traces_v3 import RunTrace, RunTraces
    from simulate.tests.test_harness_versioning_picks import _create, _environment

    settings.HARNESS_VERSIONING_ENABLED = True
    settings.HARNESS_BUNDLE_CERTIFY_ENABLED = False
    run = _create(_environment(user, workspace, "workers-rerun", storage), key="r")
    call = CallExecution.objects.filter(test_execution_id=run.test_execution_id).first()
    reset = CallExecutionSnapshot.objects.create(
        call_execution=call,
        rerun_type=CallExecutionSnapshot.RerunType.CALL_AND_EVAL,
    ).snapshot_timestamp
    before = (reset - timedelta(minutes=5)).astimezone(UTC).replace(tzinfo=None)
    after = (reset + timedelta(minutes=1)).astimezone(UTC).replace(tzinfo=None)

    class _Timed(_Span):
        def __init__(self, raw, start):
            super().__init__(raw)
            self.start_time = start

    def team(trace, start, worker):
        return [
            _Timed(
                _span(f"{trace}r", None, "agent", "coordinator", "t", trace_id=trace),
                start,
            ),
            _Timed(
                _span(f"{trace}l", f"{trace}r", "llm", "gen", "t", trace_id=trace),
                start,
            ),
            _Timed(
                _span(f"{trace}w", f"{trace}r", "agent", worker, "t", trace_id=trace),
                start,
            ),
            _Timed(
                _span(f"{trace}c", f"{trace}w", "tool", "pay", "t", trace_id=trace),
                start,
            ),
        ]

    # The earlier attempt's trace without its root (so its start is unknown to the trace list), and this attempt's.
    spans = team("old", before, "auditor") + team("new", after, "refund")

    class _Read(_Reader):
        def list_by_trace_ids(self, trace_ids, **kwargs):
            self.asked = trace_ids
            return [one for one in spans if one.trace_id in trace_ids]

    reader = _Read([])
    traces = RunTraces(
        project_id="p1",
        traces=[
            RunTrace("gone", "run", before, "OK", 1, None),
            RunTrace("old", None, None, None, None, None),
            RunTrace("new", "run", after, "OK", 1, None),
        ],
    )
    with (
        patch("simulate.services.harness_workers.list_run_traces", return_value=traces),
        patch("simulate.services.harness_workers.get_reader", return_value=reader),
        patch.object(harness_workers, "declared_workers", return_value=[]),
    ):
        timeline = harness_workers.record_call_workers(str(call.id))
    # A trace the list dates before the reset is not read; one it cannot date is read, then left out by its spans.
    assert reader.asked == ["old", "new"]
    assert [one["id"] for one in timeline["workers"]] == ["refund"]
    assert {one["trace_id"] for one in timeline["events"]} == {"new"}


@pytest.mark.django_db
def test_a_later_read_scheduled_before_a_rerun_does_not_run():
    from dataclasses import asdict
    from datetime import UTC, datetime
    from unittest.mock import patch

    from simulate.tasks import alk_sim
    from simulate.types import CallWorkersRead

    due = {
        "workers": [{"observed": False}],
        "next_read_at": "2026-11-13T00:10:00+00:00",
    }
    first, second = (
        datetime(2026, 11, 13, tzinfo=UTC),
        datetime(2026, 11, 14, tzinfo=UTC),
    )
    with (
        patch.object(alk_sim, "record_worker_timeline", return_value=due) as read,
        patch.object(alk_sim.record_call_workers, "apply_async") as again,
        patch.object(alk_sim, "attempt_reset", return_value=first),
    ):
        alk_sim.record_call_workers(asdict(CallWorkersRead("c1")))
        later = again.call_args.kwargs["args"][0]
        alk_sim.record_call_workers(later)
        assert read.call_count == 2
    with (
        patch.object(alk_sim, "record_worker_timeline", return_value=due) as read,
        patch.object(alk_sim.record_call_workers, "apply_async"),
        patch.object(alk_sim, "attempt_reset", return_value=second),
    ):
        # Reset again since the later read was scheduled: that read is the earlier attempt's, and it does not run.
        alk_sim.record_call_workers(later)
        assert not read.called
    with (
        patch.object(alk_sim, "record_worker_timeline", return_value={"workers": []}),
        patch.object(alk_sim.record_call_workers, "apply_async") as again,
        patch.object(alk_sim, "attempt_reset", return_value=None),
    ):
        # A record with no later read due schedules none.
        alk_sim.record_call_workers(asdict(CallWorkersRead("c1")))
        assert not again.called


def test_a_call_s_tool_calls_are_counted_once_without_hand_offs_or_world_actor_actions():
    from simulate.selectors.call_detail import tool_call_count

    # A hosted chat call keeps the same calls in its transcript and its tool trace.
    transcript = [
        {
            "tool_calls": [
                {"name": "lookup"},
                {"name": "refund", "delegated_to": "refunds"},
            ]
        },
        {"tool_calls": None},
    ]
    calls = [
        {"name": "lookup", "kind": "agent_call"},
        {"name": "refund", "kind": "agent_call", "delegated_to": "refunds"},
        {"name": "cancel", "kind": "world_actor_action"},
    ]
    assert tool_call_count(transcript, calls) == 1
    # A call with no tool trace counts its transcript's calls.
    assert tool_call_count(transcript, calls[2:]) == 1


_TOOL_CALLS_ONLY = [
    {"name": "get_order", "ok": True, "at": 1.0, "worker_id": "order_lookup"},
    {"name": "list_refunds", "ok": True, "at": 2.0, "worker_id": "refund"},
]

_ASYNC_SPANS = [
    _span("c1", None, "agent", "supervisor", "t01", "t20", trace_id="tr-main"),
    _span(
        "c2",
        "c1",
        "tool",
        "start_async_task",
        "t02",
        "t03",
        trace_id="tr-main",
        output="Launched async subagent. task_id: job-r",
    ),
]

_LAUNCHED_JOB_ROWS = [
    {
        "at": 1.0,
        "ok": True,
        "kind": "tool_call",
        "name": "start_async_task",
        "agent": "agent",
        "span_id": "a9",
        "ended_at": 1.1,
        "worker_id": "agent",
        "worker_label": "agent",
        "relationship": "unknown",
        "parent_span_id": "",
        "runtime_ids": {"event_id": "a9"},
        "result": "Launched async subagent. task_id: 01a1",
    },
    {
        "at": 1.7,
        "ok": True,
        "kind": "delegated",
        "name": "start_async_task",
        "agent": "agent",
        "span_id": "e4",
        "ended_at": 78.5,
        "worker_id": "agent",
        "worker_label": "agent",
        "delegated_to": "coder",
        "relationship": "unknown",
        "parent_span_id": "",
        "runtime_ids": {"event_id": "e4", "parent_event_id": "a9"},
        "result": "Here is the implementation",
    },
    {
        "at": 36.0,
        "ok": True,
        "kind": "tool_call",
        "name": "run_code_check",
        "agent": "coder",
        "span_id": "48",
        "ended_at": 36.1,
        "worker_id": "coder",
        "worker_label": "coder",
        "relationship": "observed",
        "parent_span_id": "e4",
        "runtime_ids": {"event_id": "48"},
    },
]


def _cut_short_run(user, workspace, storage, settings, key):
    """A run with its job and one attempt on the current attempt number, and the run's call."""
    from datetime import timedelta

    from django.utils import timezone

    from simulate.models import CallExecution, HostedHarnessAttempt, HostedHarnessJob
    from simulate.tests.test_harness_versioning_picks import _create, _environment

    settings.HARNESS_VERSIONING_ENABLED = True
    settings.HARNESS_BUNDLE_CERTIFY_ENABLED = False
    run = _create(_environment(user, workspace, f"workers-{key}", storage), key=key)
    job = HostedHarnessJob.no_workspace_objects.get(
        test_execution_id=run.test_execution_id
    )
    job.current_attempt_number = 1
    job.save(update_fields=["current_attempt_number"])
    attempt = HostedHarnessAttempt.no_workspace_objects.create(
        job=job,
        attempt_number=1,
        token_hash="t" * 64,
        fence_hash="f" * 64,
        expires_at=timezone.now() + timedelta(hours=1),
    )
    call = CallExecution.objects.filter(test_execution_id=run.test_execution_id).first()
    return job, attempt, call


@pytest.mark.django_db
def test_user_canceled_receipt_on_a_failed_call_reads_cancel_requested_then_cancelled(
    user, workspace, storage, settings
):
    from simulate.models import CallExecution, HostedHarnessJob

    job, _attempt, call = _cut_short_run(user, workspace, storage, settings, "uc")
    # Ingested by a platform that did not yet mark a user stop cancelled: the call reads FAILED.
    call.status = CallExecution.CallStatus.FAILED
    call.call_metadata = {
        "hosted_harness_receipt": {
            "failure": {"code": "user_canceled", "domain": "platform_sync"}
        }
    }
    job.state = HostedHarnessJob.State.RUNNING
    assert harness_worker_states.trial_ending(call, job) == "cancel_requested"
    job.state = HostedHarnessJob.State.CANCELED
    assert harness_worker_states.trial_ending(call, job) == "cancelled"


@pytest.mark.django_db
def test_only_a_cancel_the_user_asked_for_reads_stopped_by_the_user(
    user, workspace, storage, settings
):
    from simulate.models import CallExecution, HostedHarnessJob
    from simulate.services.hosted_harness import DELETE_CANCEL_REASON

    job, _attempt, call = _cut_short_run(user, workspace, storage, settings, "sbu")
    CallExecution.objects.filter(id=call.id).update(
        status=CallExecution.CallStatus.CANCELLED
    )
    call.refresh_from_db()
    for reason, by_user in (
        ("user_canceled", True),
        ("fix_ended", False),
        (DELETE_CANCEL_REASON, False),
    ):
        HostedHarnessJob.no_workspace_objects.filter(id=job.id).update(
            state=HostedHarnessJob.State.CANCELED, cancel_reason=reason
        )
        # Cancelled either way; only the user's own Stop says the user stopped it.
        assert harness_worker_states.stopped_by_user(call, None) is by_user


@pytest.mark.django_db
def test_an_earlier_attempt_the_user_stopped_keeps_its_own_ending_after_a_rerun(
    user, workspace, storage, settings, auth_client
):
    """Stop, then rerun: the earlier attempt keeps the user's stop and each worker it cut short keeps that attempt's
    own ending and cleanup; the current attempt says its own."""
    from datetime import timedelta

    from django.utils import timezone

    from simulate.models import CallExecution, HostedHarnessAttempt, HostedHarnessJob
    from simulate.models.test_execution import CallExecutionSnapshot
    from simulate.services.call_rerun import clear_call_for_rerun
    from simulate.services.harness_workers import WORKERS_KEY

    job, sandbox, call = _cut_short_run(user, workspace, storage, settings, "sbr")

    def cut_short(collected: str) -> dict:
        timeline = worker_timeline(SPANS, DECLARED, run_key=RUN)
        workers = [
            {**one, "state": "cancel_requested"} if one["id"] == "refund" else one
            for one in timeline["workers"]
        ]
        return {**timeline, "workers": workers, "collected_at": collected}

    # Attempt 1: stopped by the user while the refund worker was out; its sandbox went with the stop.
    CallExecution.objects.filter(id=call.id).update(
        status=CallExecution.CallStatus.CANCELLED,
        completed_at=timezone.now(),
        call_metadata={
            **(call.call_metadata or {}),
            WORKERS_KEY: cut_short("2026-11-17T10:00:00+00:00"),
        },
    )
    HostedHarnessJob.no_workspace_objects.filter(id=job.id).update(
        state=HostedHarnessJob.State.CANCELED, cancel_reason="user_canceled"
    )
    HostedHarnessAttempt.no_workspace_objects.filter(id=sandbox.id).update(
        cleanup_verified_at=timezone.now()
    )
    call.refresh_from_db()

    # The rerun: a new sandbox attempt, still running, with the refund worker out again.
    clear_call_for_rerun(call)
    stopped = CallExecutionSnapshot.objects.get(call_execution=call)
    HostedHarnessJob.no_workspace_objects.filter(id=job.id).update(
        state=HostedHarnessJob.State.RUNNING, cancel_reason="", current_attempt_number=2
    )
    HostedHarnessAttempt.no_workspace_objects.create(
        job=job,
        attempt_number=2,
        token_hash="u" * 64,
        fence_hash="g" * 64,
        expires_at=timezone.now() + timedelta(hours=1),
    )
    CallExecution.objects.filter(id=call.id).update(
        status=CallExecution.CallStatus.CANCELLED,
        call_metadata={
            **(call.call_metadata or {}),
            WORKERS_KEY: cut_short("2026-11-17T11:00:00+00:00"),
        },
    )
    call.refresh_from_db()
    url = f"/simulate/v3/call-executions/{call.id}/workers/"

    def refund(body: dict) -> dict:
        return next(one for one in body["workers"] if one["id"] == "refund")

    earlier = auth_client.get(url, {"attempt": str(stopped.id)})
    assert earlier.status_code == 200, earlier.content
    assert earlier.json()["stopped_by_user"] is True
    assert refund(earlier.json())["state"] == "cancelled"
    assert refund(earlier.json())["cleanup"]["status"] == "stopped_with_sandbox"
    # The current attempt: its stop is not confirmed and its sandbox is still up.
    latest = auth_client.get(url)
    assert latest.status_code == 200, latest.content
    assert latest.json()["stopped_by_user"] is False
    assert refund(latest.json())["state"] == "cancel_requested"
    assert refund(latest.json())["cleanup"]["status"] == "still_running"


@pytest.mark.django_db
def test_record_call_workers_and_the_view_pick_the_execution_s_job(
    user, workspace, storage, settings
):
    from simulate.models import HostedHarnessExecution

    job, _attempt, call = _cut_short_run(user, workspace, storage, settings, "jb")
    # Without an execution row, the job of the call's test execution.
    assert harness_worker_states.job_for_call(call) == job
    HostedHarnessExecution.objects.update_or_create(
        call_execution=call, defaults={"job": job}
    )
    assert harness_worker_states.job_for_call(call) == job


@pytest.mark.django_db
def test_cleanup_stopped_with_sandbox_when_verified(user, workspace, storage, settings):
    from django.utils import timezone

    job, attempt, call = _cut_short_run(user, workspace, storage, settings, "cv")
    attempt.cleanup_verified_at = timezone.now()
    attempt.save(update_fields=["cleanup_verified_at"])
    cleanup = harness_worker_states.worker_cleanup(
        call, job, attempt, {"state": "cancelled"}
    )
    assert cleanup == {
        "status": "stopped_with_sandbox",
        "at": attempt.cleanup_verified_at.isoformat(),
    }


@pytest.mark.django_db
def test_cleanup_still_running_while_the_attempt_lives_or_the_cancel_window_is_open(
    user, workspace, storage, settings
):
    from simulate.models import HostedHarnessJob

    job, attempt, call = _cut_short_run(user, workspace, storage, settings, "sr")
    assert (
        harness_worker_states.worker_cleanup(
            call, job, attempt, {"state": "no_return"}
        )["status"]
        == "still_running"
    )
    # The cancel window: the job reads canceled and the attempt is marked, but its sandbox is not removed yet.
    attempt.terminal_stage = "canceled"
    attempt.save(update_fields=["terminal_stage"])
    job.state = HostedHarnessJob.State.CANCELED
    assert (
        harness_worker_states.worker_cleanup(
            call, job, attempt, {"state": "cancel_requested"}
        )["status"]
        == "still_running"
    )


@pytest.mark.django_db
def test_cleanup_unknown_when_the_guest_ended_without_verified_cleanup(
    user, workspace, storage, settings
):
    from simulate.models import HostedHarnessJob

    job, attempt, call = _cut_short_run(user, workspace, storage, settings, "uk")
    attempt.terminal_event_received = True
    attempt.save(update_fields=["terminal_event_received"])
    job.state = HostedHarnessJob.State.COMPLETED
    assert harness_worker_states.worker_cleanup(
        call, job, attempt, {"state": "deadline_passed"}
    ) == {
        "status": "unknown",
        "at": None,
    }


@pytest.mark.django_db
def test_a_worker_that_returned_or_never_ran_has_no_cleanup(
    user, workspace, storage, settings
):
    job, attempt, call = _cut_short_run(user, workspace, storage, settings, "nc")
    for state in ("completed", "failed", "not_observed"):
        assert (
            harness_worker_states.worker_cleanup(call, job, attempt, {"state": state})
            is None
        )


@pytest.mark.django_db
def test_old_record_without_cleanup_serves_as_is(
    user, workspace, storage, settings, auth_client
):
    from simulate.services.harness_workers import WORKERS_KEY
    from simulate.services.scoring_status import locked_call_metadata_update

    _job, _attempt, call = _cut_short_run(user, workspace, storage, settings, "old")
    timeline = {
        **worker_timeline(SPANS, DECLARED, run_key=RUN),
        "collected_at": "2026-10-31T12:00:00Z",
    }
    locked_call_metadata_update(
        call.id, lambda metadata: metadata.update({WORKERS_KEY: timeline}) or True
    )
    found = auth_client.get(f"/simulate/v3/call-executions/{call.id}/workers/")
    assert found.status_code == 200, found.content
    for worker in found.json()["workers"]:
        stored = next(one for one in timeline["workers"] if one["id"] == worker["id"])
        # Only a cut-short worker gains a computed cleanup; nothing else is added.
        if stored.get("state") in harness_worker_states.CUT_SHORT_STATES:
            assert worker["cleanup"]["status"] in {
                "stopped_with_sandbox",
                "still_running",
                "unknown",
            }
        else:
            assert "cleanup" not in worker


def test_a_worker_seen_only_through_tool_calls_claims_no_end_in_a_cut_short_trial():
    from simulate.services.harness_workers import worker_states

    timeline = worker_timeline([], DECLARED, run_key=RUN, traced_calls=_TOOL_CALLS_ONLY)
    for trial in ("cancel_requested", "cancelled", "infrastructure"):
        workers = {
            one["id"]: one for one in worker_states(timeline, trial=trial)["workers"]
        }
        # It may have finished long before the stop: never read cancelled or as a hand-off still open.
        assert workers["refund"]["state"] == "observed_no_end"
        # A declared worker that never acted is still not observed, never cut short.
        assert workers["audit"]["state"] == "not_observed"


def test_every_worker_is_served_with_a_state_even_one_seen_only_through_tool_calls():
    from simulate.serializers.call_workers_v3 import CallWorkerSerializer
    from simulate.services.harness_workers import worker_states

    timeline = worker_timeline([], DECLARED, run_key=RUN, traced_calls=_TOOL_CALLS_ONLY)
    workers = {
        one["id"]: one for one in worker_states(timeline, trial="ended")["workers"]
    }
    assert workers["refund"]["state"] == "observed_no_end"
    # A record kept before every worker had a state is served with one.
    kept = {
        **timeline,
        "workers": [
            {key: value for key, value in one.items() if key != "state"}
            for one in worker_states(timeline, trial="ended")["workers"]
        ],
    }
    served = harness_worker_states.served_workers(None, kept)["workers"]
    assert {one["id"]: one["state"] for one in served} == {
        one["id"]: one["state"] for one in workers.values()
    }
    # The contract requires it.
    assert CallWorkerSerializer().fields["state"].required


@pytest.mark.django_db
def test_served_workers_confirms_a_requested_cancel_once_the_job_reads_canceled(
    user, workspace, storage, settings
):
    from django.utils import timezone

    from simulate.models import CallExecution, HostedHarnessJob
    from simulate.services.harness_worker_states import served_workers

    job, attempt, call = _cut_short_run(user, workspace, storage, settings, "tco")
    call.status = CallExecution.CallStatus.CANCELLED
    call.save(update_fields=["status"])
    HostedHarnessJob.no_workspace_objects.filter(id=job.id).update(
        state=HostedHarnessJob.State.CANCELED
    )
    attempt.cleanup_verified_at = timezone.now()
    attempt.save(update_fields=["cleanup_verified_at"])
    timeline = worker_timeline([], DECLARED, run_key=RUN, traced_calls=_TOOL_CALLS_ONLY)
    for one in timeline["workers"]:
        if one["id"] == "refund":
            one["state"] = "cancel_requested"
    refund = next(
        one
        for one in served_workers(call, timeline)["workers"]
        if one["id"] == "refund"
    )
    assert (refund["state"], refund["cleanup"]["status"]) == (
        "cancelled",
        "stopped_with_sandbox",
    )


def test_a_worker_the_harness_stopped_ends_past_its_deadline_with_when_it_was_stopped():
    from simulate.services.harness_workers import worker_states

    timeline = worker_timeline([], DECLARED, run_key=RUN, traced_calls=_TOOL_CALLS_ONLY)
    workers = {
        one["id"]: one
        for one in worker_states(timeline, trial="ended", stopped={"refund": 1700.5})[
            "workers"
        ]
    }
    assert (workers["refund"]["state"], workers["refund"]["stopped_at"]) == (
        "deadline_passed",
        1700.5,
    )
    assert "stopped_at" not in workers["order_lookup"]


def test_a_stopped_worker_s_cleanup_is_stopped_alone_and_a_refused_one_is_not():
    cleanup = harness_worker_states.worker_cleanup(
        None, None, None, {"state": "deadline_passed", "stopped_at": 0.0}
    )
    assert cleanup == {"status": "stopped", "at": "1970-01-01T00:00:00+00:00"}
    # Refused only, with no job to read: nothing to say about its process.
    assert (
        harness_worker_states.worker_cleanup(
            None, None, None, {"state": "deadline_passed"}
        )
        is None
    )


def test_stopped_workers_are_read_from_the_trial_s_world_changes():
    from types import SimpleNamespace

    from simulate.services.hosted_harness_ingestion import TRIAL_STATE_KEY

    call = SimpleNamespace(
        call_metadata={
            TRIAL_STATE_KEY: {
                "stopped_workers": [
                    {
                        "worker": "refund",
                        "process": "refund-worker",
                        "at": 12.5,
                        "reason": "deadline_passed",
                    },
                    {"worker": "", "at": 1.0},
                    {"worker": "audit", "at": True},
                ]
            }
        }
    )
    assert harness_worker_states.stopped_workers(call) == {"refund": 12.5}


def _job_run(span_id, trace, run_key, start):
    return _span(
        span_id,
        None,
        "agent",
        "researcher",
        start,
        None,
        trace_id=trace,
        attributes={"gen_ai.conversation.id": run_key, "graph.node.id": "researcher"},
    )


def test_a_span_only_job_is_never_placed_by_its_run_key_in_a_tool_s_output():
    # The launching tool's output and an unrelated tool's prose both name the job's run key; neither is a recorded link.
    prose = _span(
        "c3",
        "c1",
        "tool",
        "refund_order",
        "t02",
        "t03",
        trace_id="tr-main",
        output="order 1 refunded",
    )
    for run_key in ("job-r", "1"):
        spans = [*_ASYNC_SPANS, prose, _job_run("j1", "tr-job", run_key, "t04")]
        events = worker_timeline(spans, [], run_key=RUN)["events"]
        assert not any(one.get("launch") == "async" for one in events)
        assert not any(
            one.get("parent_delegation_id") in ("c2", "c3") for one in events
        )


def test_a_sealed_job_hand_off_joined_to_its_launch_is_asynchronous_not_unknown():
    from simulate.services.harness_worker_steps import worker_steps

    declared = [
        {"id": "coder", "name": "coder"},
        {"id": "researcher", "name": "researcher"},
    ]
    events = worker_timeline(
        [], declared, run_key=RUN, traced_calls=_LAUNCHED_JOB_ROWS
    )["events"]
    (hand_off,) = [one for one in events if one["type"] == "delegated"]
    assert (hand_off.get("launch"), hand_off.get("relationship")) == ("async", None)
    # The job's own call still sits in its hand-off, and the launching call stays the coordinator's.
    (check,) = [one for one in events if one.get("tool") == "run_code_check"]
    assert check["delegation_id"] == hand_off["delegation_id"]
    assert [one["tool"] for one in events if one.get("tool") == "start_async_task"] == [
        "start_async_task"
    ]
    assert worker_steps(events)["asynchronous"] == 1


def test_a_hand_off_whose_parent_event_is_another_hand_off_is_not_a_launch():
    rows = [dict(one) for one in _LAUNCHED_JOB_ROWS]
    rows[0] = {**rows[0], "delegated_to": "researcher"}
    events = worker_timeline([], [], run_key=RUN, traced_calls=rows)["events"]
    assert not any(one.get("launch") == "async" for one in events)


def test_a_transcript_row_of_tool_calls_says_which_of_them_hand_work_on():
    from simulate.selectors.call_detail import tagged_function_calls, transcript_turns

    rows = [
        {"role": "tool", "tool_calls": [{"name": "lookup"}]},
        {"role": "tool", "tool_calls": [{"name": "refund", "delegated_to": "refunds"}]},
        {
            "role": "tool",
            "tool_calls": [
                {"name": "to_billing", "delegated_to": "billing", "kind": "transferred"}
            ],
        },
        {
            "role": "tool",
            "tool_calls": [{"name": "lookup"}, {"name": "refund", "delegated_to": "r"}],
        },
    ]
    turns = transcript_turns(rows, [], chat=True)

    assert [one["handoffs"] for one in turns] == [0, 1, 1, 1]
    # Each kind of row is labelled apart, and a mixed row is never labelled as only one kind.
    assert len({one["tool_label"] for one in turns}) == 4
    # A function call carries the same label as a transcript row of only that call; an actor's action carries none.
    calls = tagged_function_calls(
        [*(row["tool_calls"][0] for row in rows[:3]), {"name": "x", "actor_id": "boss"}]
    )
    assert [one.get("tool_label") for one in calls] == [
        *(one["tool_label"] for one in turns[:3]),
        None,
    ]


def test_each_tool_call_says_when_it_finished_on_every_path():
    from simulate.services.harness_worker_events import recorded_timeline

    row = {
        "name": "get_order",
        "ok": True,
        "at": 1_763_000_000.0,
        "ended_at": 1_763_000_002.5,
        "worker_label": "Order-lookup worker",
    }
    sealed_event = {
        "type": "tool_call",
        "id": "ev-9",
        "worker_id": "order_lookup",
        "relationship": "unknown",
        "at": 1_763_000_000.0,
        "ended_at": 1_763_000_002.5,
        "status": "ok",
    }
    from_rows = worker_timeline([], DECLARED, run_key=RUN, traced_calls=[row])
    from_events = recorded_timeline(
        [],
        DECLARED,
        run_key=RUN,
        traced_calls=[{**row, "worker_events": [sealed_event]}],
    )
    from_spans = worker_timeline(SPANS, DECLARED, run_key=RUN)

    def ends(timeline):
        return {
            one["tool"]: one["ended_at"]
            for one in timeline["events"]
            if one["type"] == "tool_call"
        }

    assert (
        ends(from_rows)
        == ends(from_events)
        == {"get_order": "2025-11-13T02:13:22.500000+00:00"}
    )
    assert ends(from_spans)["issue_refund"] == "t12"
    # A call the record never saw finish says so.
    unfinished = worker_timeline(
        [], DECLARED, run_key=RUN, traced_calls=[{**row, "ended_at": None}]
    )
    assert ends(unfinished) == {"get_order": None}


def test_a_worker_s_model_and_tokens_come_from_its_spans_when_the_call_was_sealed_with_worker_events():
    from simulate.services.harness_worker_events import recorded_timeline

    spans = [
        *SPANS,
        _span(
            "s1b",
            "s1",
            "llm",
            "response",
            "t02",
            "t03",
            model="coord-model",
            tokens=900,
        ),
        _span(
            "s3l",
            "s3",
            "llm",
            "response",
            "t05",
            "t06",
            model="lookup-model",
            tokens=70,
        ),
        _span("s7l", "s7", "llm", "response", "t11", "t12", model="model-a", tokens=40),
        _span("s7m", "s7", "llm", "response", "t13", "t13", model="model-b", tokens=2),
    ]
    handed = {
        "type": "delegated",
        "id": "ev-1",
        "worker_id": "refund",
        "by": "Returns coordinator",
        "relationship": "observed",
        "at": 1_763_000_000.0,
    }
    row = {
        "name": "refund",
        "arguments": {"input": "refund order 1042"},
        "ok": True,
        "at": 1_763_000_000.0,
        "worker_id": "Returns coordinator",
        "delegated_to": "refund",
        "worker_events": [handed, {**handed, "type": "returned", "status": "ok"}],
    }

    timeline = recorded_timeline(spans, DECLARED, run_key=RUN, traced_calls=[row])

    seen = {one["id"]: one for one in timeline["workers"] if one["observed"]}
    assert (seen["refund"]["model"], seen["refund"]["tokens"]) == (
        "model-a, model-b",
        42,
    )
    # The spans name the usage of workers the sealed events found; they add no worker and never the coordinator's.
    assert set(seen) == {"refund"}
    assert not any(
        one.get("tokens") for one in timeline["workers"] if one["id"] != "refund"
    )


def test_a_call_sealed_with_worker_events_is_read_from_them_and_an_older_one_from_its_spans():
    from simulate.services.harness_worker_events import recorded_timeline

    row = {
        "name": "refund",
        "arguments": {"input": "refund order 1042"},
        "result": "RF-8",
        "ok": True,
        "at": 1_763_000_000.0,
        "ended_at": 1_763_000_004.0,
        "worker_id": "Returns coordinator",
        "delegated_to": "refund",
    }
    handed = {
        "type": "delegated",
        "id": "ev-1",
        "worker_id": "refund",
        "by": "Returns coordinator",
        "parent_id": "",
        "relationship": "observed",
        "tool": "refund",
        "at": 1_763_000_000.0,
    }
    events = [
        handed,
        {**handed, "type": "returned", "at": 1_763_000_004.0, "status": "ok"},
    ]

    sealed = recorded_timeline(
        SPANS, DECLARED, run_key=RUN, traced_calls=[{**row, "worker_events": events}]
    )
    older = recorded_timeline(SPANS, DECLARED, run_key=RUN, traced_calls=[row])

    # The sealed events are the record: the spans' hand-offs and calls are not placed beside them.
    assert [
        (one["type"], one["worker_id"], one.get("delegation_id"))
        for one in sealed["events"]
    ] == [("delegated", "run-1/refund", "ev-1"), ("returned", "run-1/refund", "ev-1")]
    assert sealed["coordinator"] == {"name": "Returns coordinator"}
    observed = {one["id"] for one in sealed["workers"] if one["observed"]}
    assert observed == {"refund"}
    # A row sealed before worker events is still read with the call's spans.
    assert {one["id"] for one in older["workers"] if one["observed"]} >= {
        "order_lookup",
        "refund",
    }
    assert any(one.get("tool") == "get_order" for one in older["events"])


def _exported(span_id, parent, kind, name, attributes, *, model="", total=0):
    """One span as the reader returns it after the collector wrote it: the instrumentor's attributes as sent, and the
    `model` / `total_tokens` columns the collector derives from them (`fi-collector/pkg/adapter/adapter.go`:
    `gen_ai.request.model` or `llm.model_name`, `gen_ai.usage.total_tokens` or input plus output)."""
    from datetime import UTC, datetime

    from tracer.services.clickhouse.v2.span_reader import CHSpan

    return CHSpan(
        id=span_id,
        project_id="p1",
        trace_id="t1",
        parent_span_id=parent or "",
        name=name,
        observation_type=kind,
        operation_name="",
        start_time=datetime(2026, 11, 17, 10, tzinfo=UTC),
        end_time=None,
        latency_ms=0,
        model=model,
        provider="openai" if model else "",
        prompt_tokens=0,
        completion_tokens=0,
        total_tokens=total,
        cost=None,
        status="OK",
        status_message="",
        org_id=None,
        project_version_id=None,
        end_user_id=None,
        trace_session_id=None,
        prompt_version_id=None,
        prompt_label_id=None,
        custom_eval_config_id=None,
        input="",
        output="",
        tags="",
        span_events="",
        metadata="",
        resource_attrs="",
        attributes_extra="",
        attrs_string={key: str(value) for key, value in attributes.items()},
    )


def test_each_worker_s_model_and_tokens_on_a_sealed_call_come_from_the_framework_spans_as_exported():
    """The traceAI LangChain instrumentor on a LangGraph supervisor, and the traceAI OpenAI Agents instrumentor, as
    the harness installs them: each model call's worker is the one the sealed events name."""
    from simulate.services.harness_worker_events import recorded_timeline

    exported = [
        # LangGraph: the supervisor graph, a `refund_agent` subgraph built by create_react_agent, its model calls
        # (CHAIN nodes, no agent span) carrying the namespace and agent name LangGraph puts in their metadata.
        _exported("g0", None, "chain", "LangGraph", {"gen_ai.span.kind": "CHAIN"}),
        _exported(
            "g1",
            "g0",
            "chain",
            "refund_agent",
            {
                "gen_ai.span.kind": "CHAIN",
                "graph.node.id": "refund_agent",
                "langgraph_node": "refund_agent",
                "langgraph_checkpoint_ns": "refund_agent:9f0c",
            },
        ),
        _exported(
            "g2",
            "g1",
            "llm",
            "ChatOpenAI",
            {
                "gen_ai.span.kind": "LLM",
                "gen_ai.request.model": "gpt-4o-mini-2024-07-18",
                "gen_ai.usage.input_tokens": 812,
                "gen_ai.usage.output_tokens": 64,
                "gen_ai.usage.total_tokens": 876,
                # The agent is named `refund_agent` but added to the supervisor as the node `refunds`.
                "langgraph_node": "agent",
                "langgraph_checkpoint_ns": "refunds:9f0c|agent:1a2b",
                "lc_agent_name": "refund_agent",
            },
            model="gpt-4o-mini-2024-07-18",
            total=876,
        ),
        # A hand-built subgraph names no agent: its namespace does.
        _exported(
            "g5",
            "g0",
            "llm",
            "ChatOpenAI",
            {
                "gen_ai.span.kind": "LLM",
                "gen_ai.request.model": "gpt-4o-mini-2024-07-18",
                "gen_ai.usage.total_tokens": 24,
                "langgraph_node": "tools",
                "langgraph_checkpoint_ns": "refund_agent:5e5e|tools:0d0d",
            },
            model="gpt-4o-mini-2024-07-18",
            total=24,
        ),
        # The supervisor's own model call: the coordinator's, never a worker's.
        _exported(
            "g3",
            "g0",
            "llm",
            "ChatOpenAI",
            {
                "gen_ai.span.kind": "LLM",
                "gen_ai.request.model": "gpt-4o",
                "gen_ai.usage.total_tokens": 1500,
                "langgraph_node": "supervisor",
                "langgraph_checkpoint_ns": "supervisor:77aa",
            },
            model="gpt-4o",
            total=1500,
        ),
        # OpenAI Agents SDK: an agent span per agent (named by it, `graph.node.id` too), its responses under it,
        # reporting input and output only.
        _exported(
            "a1",
            None,
            "agent",
            "Returns coordinator",
            {"gen_ai.span.kind": "AGENT", "graph.node.id": "Returns coordinator"},
        ),
        _exported(
            "a2",
            "a1",
            "agent",
            "Order-lookup worker",
            {"gen_ai.span.kind": "AGENT", "graph.node.id": "Order-lookup worker"},
        ),
        _exported(
            "a3",
            "a2",
            "llm",
            "response",
            {
                "gen_ai.span.kind": "LLM",
                "gen_ai.request.model": "gpt-4.1",
                "gen_ai.usage.input_tokens": 300,
                "gen_ai.usage.output_tokens": 45,
            },
            model="gpt-4.1",
            total=345,
        ),
        # A model call whose instrumentor reported no usage: no count, not zero.
        _exported(
            "a4",
            "a2",
            "llm",
            "response",
            {"gen_ai.span.kind": "LLM", "gen_ai.request.model": "gpt-4.1"},
            model="gpt-4.1",
        ),
    ]
    spans = [harness_workers._span_dict(one) for one in exported]
    assert spans[-1]["tokens"] is None

    def handed(worker, ident):
        return {
            "type": "delegated",
            "id": ident,
            "worker_id": worker,
            "by": "supervisor",
            "relationship": "observed",
            "at": 1_763_000_000.0,
        }

    rows = [
        {
            "name": f"transfer_to_{worker}",
            "arguments": {"input": "help"},
            "ok": True,
            "at": 1_763_000_000.0,
            "worker_id": "supervisor",
            "delegated_to": worker,
            "worker_events": [
                handed(worker, ident),
                {**handed(worker, ident), "type": "returned", "status": "ok"},
            ],
        }
        for worker, ident in (("refund_agent", "ev-1"), ("order_lookup", "ev-2"))
    ]

    timeline = recorded_timeline(spans, DECLARED, run_key=RUN, traced_calls=rows)

    seen = {one["id"]: one for one in timeline["workers"] if one["observed"]}
    assert set(seen) == {"refund_agent", "order_lookup"}
    assert (seen["refund_agent"]["model"], seen["refund_agent"]["tokens"]) == (
        "gpt-4o-mini-2024-07-18",
        900,
    )
    assert (seen["order_lookup"]["model"], seen["order_lookup"]["tokens"]) == (
        "gpt-4.1",
        345,
    )
    # The supervisor's 1,500 tokens are no worker's.
    assert sum(one.get("tokens") or 0 for one in timeline["workers"]) == 900 + 345


def test_a_tool_call_whose_input_could_not_be_read_keeps_the_marker_and_names_the_side():
    """A compacted span whose input only its stored preview could be read of: the record keeps a fixed marker, never
    the preview, and the tool call names the side, so comparing trials never reads the marker as the call's input."""
    from dataclasses import replace

    from tracer.services.clickhouse.v2.trajectory_hydration import (
        CONTENT_INLINE,
        CONTENT_MISSING,
        CONTENT_UNAVAILABLE_TEXT,
    )

    preview = "refund order A1 for 50, only the stored preview"
    exported = [
        _exported(
            "r1", None, "agent", "Refund worker", {"graph.node.id": "Refund worker"}
        ),
        replace(
            _exported("r2", "r1", "tool", "issue_refund", {}),
            input=preview,
            output='{"refund": "RF-7"}',
            content_state=(CONTENT_MISSING, CONTENT_INLINE),
        ),
        replace(
            _exported("r3", "r1", "tool", "send_reply", {}), input='{"text": "done"}'
        ),
    ]

    events = worker_timeline(
        [harness_workers._span_dict(one) for one in exported], DECLARED, run_key=RUN
    )["events"]

    calls = {one["tool"]: one for one in events if one["type"] == "tool_call"}
    assert calls["issue_refund"]["input"] == CONTENT_UNAVAILABLE_TEXT
    assert calls["issue_refund"]["content_unavailable"] == ["input"]
    assert calls["issue_refund"]["output"] == {"refund": "RF-7"}
    assert calls["send_reply"]["input"] == {"text": "done"}
    assert "content_unavailable" not in calls["send_reply"]
    assert preview not in json.dumps(events, default=str)


def test_a_sealed_row_matched_by_span_id_fills_in_the_sides_the_span_could_not_read():
    """A sealed row recorded the call's input and output in full: where it names a span whose sides could only be
    read as their stored previews, the call shows the row's input and output, and no side is flagged unreadable."""
    from dataclasses import replace

    from tracer.services.clickhouse.v2.trajectory_hydration import (
        CONTENT_MISSING,
        CONTENT_UNAVAILABLE_TEXT,
    )

    preview = "refund order A1 for 50, only the stored preview"
    exported = [
        _exported(
            "r1", None, "agent", "Refund worker", {"graph.node.id": "Refund worker"}
        ),
        replace(
            _exported("r2", "r1", "tool", "issue_refund", {}),
            input=preview,
            output=preview,
            content_state=(CONTENT_MISSING, CONTENT_MISSING),
        ),
    ]

    def spans():
        return [harness_workers._span_dict(one) for one in exported]

    row = {
        "name": "issue_refund",
        "arguments": {"order": "A1", "amount": 50},
        "result": {"refund": "RF-7"},
        "ok": True,
        "at": 1_763_000_000.0,
        "worker_id": "refund",
        "span_id": "r2",
    }

    timeline = worker_timeline(spans(), DECLARED, run_key=RUN, traced_calls=[row])

    (call,) = [one for one in timeline["events"] if one["type"] == "tool_call"]
    assert call["span_id"] == "r2"
    assert call["row"] == 0
    assert call["input"] == {"order": "A1", "amount": 50}
    assert call["output"] == {"refund": "RF-7"}
    assert "content_unavailable" not in call

    # A row that kept no input leaves the input flagged; its output still fills in.
    kept_no_input = {**row, "arguments": None}
    timeline = worker_timeline(
        spans(), DECLARED, run_key=RUN, traced_calls=[kept_no_input]
    )
    (call,) = [one for one in timeline["events"] if one["type"] == "tool_call"]
    assert call["input"] == CONTENT_UNAVAILABLE_TEXT
    assert call["content_unavailable"] == ["input"]
    assert call["output"] == {"refund": "RF-7"}


def test_a_worker_is_matched_by_its_id_before_any_name_and_an_ambiguous_name_is_undeclared():
    declared = [
        {"id": "billing", "name": "Support"},
        {"id": "support", "name": "Billing"},
        {"id": "a1", "name": "Helper"},
        {"id": "a2", "name": "Helper"},
    ]
    spans = [
        _span("root", None, "agent", "Coordinator", "t01", "t20"),
        _span("w1", "root", "agent", "support", "t02", "t05"),
        _span("w1t", "w1", "tool", "lookup", "t03", "t03"),
        _span("w2", "root", "agent", "Helper", "t06", "t09"),
        _span("w2t", "w2", "tool", "lookup", "t07", "t07"),
    ]
    workers = {
        one["id"]: one
        for one in worker_timeline(spans, declared, run_key=RUN)["workers"]
        if one["observed"]
    }
    # `support` is the id of the worker named Billing, never the worker named Support.
    assert workers["support"]["undeclared"] is False
    assert workers["support"]["name"] == "Billing"
    # Two declared workers are named Helper: the span is neither of them.
    assert workers["helper"]["undeclared"] is True


def test_sub_agents_named_only_generically_are_each_their_own_participant():
    spans = [
        _span("root", None, "agent", "Coordinator", "t01", "t20"),
        _span("x1", "root", "agent", "agent", "t02", "t05"),
        _span("x1t", "x1", "tool", "search", "t03", "t03"),
        _span("x2", "root", "agent", "agent", "t06", "t09"),
        _span("x2t", "x2", "tool", "search", "t07", "t07"),
    ]
    observed = [
        one
        for one in worker_timeline(spans, [], run_key=RUN)["workers"]
        if one["observed"]
    ]
    assert len(observed) == 2
    assert all(one["undeclared"] for one in observed)


def test_a_worker_the_trial_says_bypassed_its_channel_says_so_on_the_worker_record():
    # As ALK seals it for the live trial where the Refund worker issued a refund on the shared address.
    metadata = {
        "harness_trial_state": {
            "notices": [
                {
                    "code": "worker_channel_bypassed",
                    "message": "Refund worker reached the world without their own channel, so their limits were "
                    "not held for those calls; their own checks were not graded.",
                    "workers": ["refund"],
                }
            ]
        }
    }
    timeline = worker_timeline(SPANS, DECLARED, run_key=RUN)
    served = {
        one["id"]: one["channel_bypassed"]
        for one in harness_worker_states.served_workers(None, timeline, metadata)[
            "workers"
        ]
    }
    assert served["refund"] is True
    assert served["order_lookup"] is False and served["audit"] is False
    # A trial with no such notice, or an older record read without the call's metadata, flags no one.
    assert not any(
        one["channel_bypassed"]
        for one in harness_worker_states.served_workers(None, timeline)["workers"]
    )
    from datetime import UTC, datetime

    from simulate.services.harness_worker_steps import served_record

    record = served_record(
        harness_worker_states.served_workers(None, timeline, metadata),
        datetime(2026, 11, 17, 12, tzinfo=UTC),
    )
    data = CallWorkerSerializer(record["workers"], many=True).data
    assert {one["id"]: one["channel_bypassed"] for one in data}["refund"] is True


# The trial's world changes as a live trial sealed them: the Refund worker had a 3 s deadline, returned, and the door
# refused each of its three later calls past it.
_REFUND_PAST_DEADLINE = {
    "harness_trial_state": {
        "state_changes": [
            {
                "who": "worker:refund",
                "attempted": 3,
                "refused": 3,
                "committed": 0,
                "refused_actions": [
                    {
                        "code": "deadline_passed",
                        "action": "list_refunds",
                        "reason": "the deadline for refund has passed",
                    }
                ]
                * 3,
            },
            {
                "who": "worker:order_lookup",
                "attempted": 7,
                "refused": 1,
                "committed": 0,
                "refused_actions": [
                    {
                        "code": "not_permitted",
                        "action": "update_order_status",
                        "reason": "orders.update_status is not permitted for order_lookup",
                    }
                ],
            },
        ]
    }
}


def test_a_worker_the_door_refused_past_its_deadline_never_reads_finished_though_it_returned(
    monkeypatch,
):
    from datetime import UTC, datetime

    from simulate.services.harness_worker_steps import served_record

    timeline = worker_timeline(SPANS, DECLARED, run_key=RUN)
    assert any(
        one["type"] == "returned" and one["worker_id"] == "run-1/refund"
        for one in timeline["events"]
    )
    ended = harness_worker_states.worker_states(
        timeline,
        trial="completed",
        past_deadline=harness_worker_states.refused_past_deadline(
            _REFUND_PAST_DEADLINE
        ),
    )
    states = {one["id"]: one.get("state") for one in ended["workers"]}
    assert states["refund"] == "deadline_passed"
    # Refused for its permissions, not its deadline: still as it ended.
    assert states["order_lookup"] == "completed"

    # A record kept before the door's refusals counted is served past its deadline too.
    kept = {
        **timeline,
        "workers": [
            {**one, "state": "completed"} if one["id"] == "refund" else one
            for one in ended["workers"]
        ],
    }
    # A worker cut short is served with its cleanup, read from the call's job: none here.
    monkeypatch.setattr(harness_worker_states, "_execution", lambda _call: None)
    monkeypatch.setattr(
        harness_worker_states, "_job_of", lambda _call, _execution: None
    )
    record = served_record(
        harness_worker_states.served_workers(None, kept, _REFUND_PAST_DEADLINE),
        datetime(2026, 11, 17, 12, tzinfo=UTC),
    )
    refund = next(one for one in record["workers"] if one["id"] == "refund")
    assert (refund["state"], refund["past_deadline"]) == ("deadline_passed", True)


def test_a_request_with_no_organization_reads_no_call_s_workers():
    from types import SimpleNamespace

    from django.http import Http404

    from simulate.views.run_results_v3 import _call_for_request

    nobody = SimpleNamespace(organization=None, user=SimpleNamespace(organization=None))
    with pytest.raises(Http404):
        _call_for_request(nobody, "00000000-0000-0000-0000-000000000001")


@pytest.mark.django_db
@pytest.mark.parametrize(
    ("world", "held"),
    [
        (
            {
                "door": True,
                "worker_channels": True,
                "state_changes": [{"who": "worker:refund", "attempted": 2}],
            },
            "held_at_world",
        ),
        # Held for the others, but the refund worker never reached the door in this trial.
        ({"door": True, "worker_channels": True, "state_changes": []}, "unknown"),
        (
            {"door": True, "state_changes": [{"who": "worker:refund", "attempted": 2}]},
            "unknown",
        ),
        ({"recorded": False, "why": "tools_inside_agent"}, "not_enforced"),
    ],
)
def test_a_separate_worker_reads_held_only_when_the_ingested_trial_shows_its_channel(
    organization, workspace, world, held
):
    from simulate.models import CallExecution
    from simulate.tests.test_harness_call_actors import _ingest

    metadata: dict = {}
    _ingest(
        organization,
        workspace,
        "held-" + held,
        CallExecution.SimulationCallType.TEXT,
        {
            "messages": [{"role": "assistant", "content": "Done."}],
            "world_actors": world,
        },
        metadata,
    )
    timeline = worker_timeline(SPANS, DECLARED, run_key=RUN)
    workers = harness_worker_states.served_workers(
        None, timeline, metadata, {"refund": "separate"}
    )["workers"]
    assert next(one for one in workers if one["id"] == "refund")["enforcement"] == held


def test_each_worker_says_how_the_world_held_it_in_the_trial_and_in_the_contract():
    from simulate.services.harness_environment import _contract_worker
    from simulate.services.hosted_harness_ingestion import _world_change_fields

    timeline = worker_timeline(SPANS, DECLARED, run_key=RUN)
    bindings = {"order_lookup": "separate", "refund": "separate", "audit": "shared"}

    def served(world, notices=()):
        # The trial as ingestion keeps it from the world record ALK seals.
        trial = {
            **_world_change_fields(world),
            # Ingestion keeps the world's state changes as sealed beside the fields above.
            **(
                {"state_changes": world["state_changes"]}
                if world.get("state_changes")
                else {}
            ),
            **({"notices": list(notices)} if notices else {}),
            # And the workers the harness stopped, or whose deadline did not hold, kept beside them as sealed.
            **{
                key: world[key]
                for key in ("stopped_workers", "unenforced_deadlines")
                if world.get(key)
            },
        }
        workers = harness_worker_states.served_workers(
            None, timeline, {"harness_trial_state": trial}, bindings
        )["workers"]
        return {one["id"]: one["enforcement"] for one in workers}

    ran = [
        {"who": "worker:order_lookup", "attempted": 1},
        {"who": "worker:refund", "attempted": 2},
    ]
    proxied = {"door": True, "worker_channels": True, "state_changes": ran}
    assert served(proxied) == {
        "order_lookup": "held_at_world",
        "refund": "held_at_world",
        "audit": "not_enforced",
    }
    # A worker that made no call at the door in this trial is not known to have been held, as in voice call 66bd3ae2.
    only_lookup = {"door": True, "worker_channels": True, "state_changes": ran[:1]}
    assert served(only_lookup) == {
        "order_lookup": "held_at_world",
        "refund": "unknown",
        "audit": "not_enforced",
    }
    # Stopped at its own deadline before any call at the door (G3, call 3fa596ee): its deadline was enforced, so it
    # never reads "not confirmed" beside "Stopped when its deadline passed".
    stopped = {
        **only_lookup,
        "stopped_workers": [
            {
                "worker": "refund",
                "process": "refund",
                "at": 1794988795.067226,
                "reason": "deadline_passed",
            }
        ],
    }
    assert served(stopped) == {
        "order_lookup": "held_at_world",
        "refund": "held_at_world",
        "audit": "not_enforced",
    }
    # A separate worker that kept running after its cancel (review on #4137): its deadline did not hold, so its limits
    # read not enforced even though its calls reached the door; by the notice or the sealed list alike.
    ran_on = {"worker": "refund", "reason": "it kept running after its cancel"}
    by_notice = {
        "code": "worker_deadline_not_enforced",
        "message": "Not held.",
        "workers": ["refund"],
    }
    for trial_shape, notices in (
        ({**proxied, "unenforced_deadlines": [ran_on]}, ()),
        (proxied, [by_notice]),
    ):
        assert served(trial_shape, notices) == {
            "order_lookup": "held_at_world",
            "refund": "not_enforced",
            "audit": "not_enforced",
        }
    # The harness could not read which workers it stopped (ALK `world_actors.stopped_workers_unreadable`): every
    # separate worker's limits are not confirmed, even one seen at the door, never "enforced" or "none stopped".
    unreadable = {**proxied, "stopped_workers_unreadable": True}
    assert served(unreadable) == {
        "order_lookup": "unknown",
        "refund": "unknown",
        "audit": "not_enforced",
    }
    # A door that stood but held no worker on its own channel (the door inside the agent, or a proxy sealed before
    # per-worker limits) is no evidence of a hold.
    assert served({"door": True, "state_changes": []}) == {
        "order_lookup": "unknown",
        "refund": "unknown",
        "audit": "not_enforced",
    }
    # The agent ran its own tools: no door saw them, so no worker was held.
    assert set(served({"recorded": False, "why": "tools_inside_agent"}).values()) == {
        "not_enforced"
    }
    # A record from before the harness said whether a door stood says nothing either way.
    assert served({})["refund"] == "unknown"
    unheld = {"code": "worker_limits_not_enforced", "message": "Limits not held."}
    assert set(served(proxied, [unheld]).values()) == {"not_enforced"}
    bypass = {
        "code": "worker_channel_bypassed",
        "message": "Bypassed.",
        "workers": ["refund"],
    }
    assert served(proxied, [bypass]) == {
        "order_lookup": "held_at_world",
        "refund": "bypassed",
        "audit": "not_enforced",
    }
    # The contract's cards have no trial: a separate worker's hold is not known, a shared one's is not enforced.
    separate = _contract_worker(
        {"id": "refund", "binding": "separate", "tools": ["issue_refund"]}
    )
    shared = _contract_worker({"id": "audit", "binding": "shared"})
    assert (separate["enforcement"], shared["enforcement"]) == (
        "unknown",
        "not_enforced",
    )
    # Said in product words: no channel, door or world in what the card shows.
    assert (
        separate["enforcement_label"]
        == "Not confirmed yet: no run has shown this participant's own calls"
    )
    assert shared["enforcement_label"] == (
        "Limits can't be enforced: this participant runs inside the app, so its calls can't be told apart"
    )


def _nothing_recorded(declared_ids):
    """A record whose read found nothing: no spans, no hand-offs, every declared worker not observed."""
    return {
        "events": [],
        "messages": [],
        "workers": [
            {
                "id": one,
                "name": one,
                "state": "not_observed",
                "observed": False,
                "worker_id": f"agent/{one}",
                "undeclared": False,
                "instance_ids": [],
            }
            for one in declared_ids
        ],
        "collection": "no_evidence",
        "project_id": None,
        "started_at": None,
        "coordinator": None,
        "collected_at": "2026-11-18T06:35:38.646461+00:00",
        "tree_complete": True,
        "events_omitted": 0,
        "spans_received": False,
        "messages_omitted": 0,
    }


@pytest.mark.django_db
@pytest.mark.parametrize(
    ("job_failure", "lost"),
    [
        (
            {
                "code": "sandbox_disappeared",
                "stage": "running",
                "domain": "infrastructure",
                "message": "provider sandbox disappeared before terminal delivery",
            },
            True,
        ),
        (None, False),
    ],
)
def test_a_call_lost_to_infrastructure_never_reads_as_an_app_that_sent_nothing(
    user, workspace, storage, settings, auth_client, job_failure, lost
):
    """A call whose sandbox vanished before it sealed (job failed, domain infrastructure, no receipt) kept nothing: the
    record says the attempt was lost and its workers are not known. A call that ended normally with no traces keeps
    today's reading: nothing recorded, workers not observed."""
    from simulate.models import CallExecution, HostedHarnessJob
    from simulate.services.harness_workers import WORKERS_KEY

    job, _attempt, call = _cut_short_run(
        user, workspace, storage, settings, "il" if lost else "ok"
    )
    HostedHarnessJob.no_workspace_objects.filter(id=job.id).update(
        state=HostedHarnessJob.State.FAILED
        if lost
        else HostedHarnessJob.State.COMPLETED,
        failure=job_failure,
    )
    CallExecution.objects.filter(id=call.id).update(
        status=CallExecution.CallStatus.FAILED
        if lost
        else CallExecution.CallStatus.COMPLETED,
        ended_reason="provider sandbox disappeared before terminal delivery"
        if lost
        else None,
        call_metadata={WORKERS_KEY: _nothing_recorded(["order_lookup", "refund"])},
    )

    body = auth_client.get(f"/simulate/v3/call-executions/{call.id}/workers/").json()

    assert body["collection"] == ("infrastructure_lost" if lost else "no_evidence")
    assert {one["state"] for one in body["workers"]} == {
        "unknown" if lost else "not_observed"
    }


@pytest.mark.django_db
def test_a_read_in_flight_when_the_call_is_rerun_never_writes_onto_the_new_attempt(
    user, workspace, storage, settings
):
    """The read starts on attempt 1; while its spans are being read, the user reruns the call. The read's record and
    its read note belong to attempt 1, so neither lands on attempt 2."""
    from unittest.mock import patch

    from simulate.models import CallExecution
    from simulate.services import harness_workers
    from simulate.services.call_rerun import clear_call_for_rerun
    from simulate.tests.test_harness_versioning_picks import _create, _environment

    settings.HARNESS_VERSIONING_ENABLED = True
    settings.HARNESS_BUNDLE_CERTIFY_ENABLED = False
    run = _create(_environment(user, workspace, "workers-fence", storage), key="f")
    call = CallExecution.objects.filter(test_execution_id=run.test_execution_id).first()

    class _RerunWhileReading(_Reader):
        def list_by_trace_ids(self, *args, **kwargs):
            clear_call_for_rerun(
                CallExecution.objects.get(id=call.id), clear_metadata=False
            )
            return super().list_by_trace_ids(*args, **kwargs)

    with (
        patch(
            "simulate.services.harness_workers.list_run_traces", return_value=_traced()
        ),
        patch(
            "simulate.services.harness_workers.get_reader",
            return_value=_RerunWhileReading(SPANS),
        ),
    ):
        written = harness_workers.record_call_workers(str(call.id))

    call.refresh_from_db()
    assert written is None
    assert harness_workers.WORKERS_KEY not in call.call_metadata
    assert harness_workers.READ_KEY not in call.call_metadata
    # A failed-read note for the replaced attempt is dropped the same way.
    harness_workers.mark_read(call.id, failed=True, attempt=None)
    call.refresh_from_db()
    assert harness_workers.READ_KEY not in call.call_metadata


@pytest.mark.django_db
def test_a_rerun_while_the_read_lists_the_call_s_traces_never_lets_the_old_attempt_through(
    user, workspace, storage, settings
):
    """The rerun lands during the trace list, before any span is read: the read stays attempt 1's, so its record and
    read note never land on attempt 2."""
    from unittest.mock import patch

    from simulate.models import CallExecution
    from simulate.services import harness_workers
    from simulate.services.call_rerun import clear_call_for_rerun
    from simulate.tests.test_harness_versioning_picks import _create, _environment

    settings.HARNESS_VERSIONING_ENABLED = True
    settings.HARNESS_BUNDLE_CERTIFY_ENABLED = False
    run = _create(_environment(user, workspace, "workers-fence-list", storage), key="g")
    call = CallExecution.objects.filter(test_execution_id=run.test_execution_id).first()

    def rerun_while_listing(*args, **kwargs):
        clear_call_for_rerun(
            CallExecution.objects.get(id=call.id), clear_metadata=False
        )
        return _traced()

    with (
        patch(
            "simulate.services.harness_workers.list_run_traces",
            side_effect=rerun_while_listing,
        ),
        patch(
            "simulate.services.harness_workers.get_reader", return_value=_Reader(SPANS)
        ),
    ):
        written = harness_workers.record_call_workers(str(call.id))

    call.refresh_from_db()
    assert written is None
    assert harness_workers.WORKERS_KEY not in call.call_metadata
    assert harness_workers.READ_KEY not in call.call_metadata


@pytest.mark.django_db
def test_an_attempt_rerun_before_its_first_read_is_read_from_its_snapshot(
    user, workspace, storage, settings, auth_client
):
    """The user reruns the call in the delay before its first worker read: that attempt never got a read of its own,
    so its record is built from the tool calls its snapshot sealed, never 204 for ever."""
    from simulate.models import CallExecution
    from simulate.models.test_execution import CallExecutionSnapshot
    from simulate.services.call_rerun import clear_call_for_rerun
    from simulate.tests.test_harness_versioning_picks import _create, _environment

    settings.HARNESS_VERSIONING_ENABLED = True
    settings.HARNESS_BUNDLE_CERTIFY_ENABLED = False
    run = _create(_environment(user, workspace, "workers-early", storage), key="e")
    call = CallExecution.objects.filter(test_execution_id=run.test_execution_id).first()
    handed = {
        "type": "delegated",
        "id": "ev-1",
        "worker_id": "refund",
        "by": "Returns coordinator",
        "relationship": "observed",
        "at": 1_763_000_000.0,
    }
    sealed = {
        "name": "refund",
        "arguments": {"input": "refund order 1042"},
        "ok": True,
        "at": 1_763_000_000.0,
        "worker_id": "Returns coordinator",
        "delegated_to": "refund",
        "worker_events": [handed, {**handed, "type": "returned", "status": "ok"}],
    }
    CallExecution.objects.filter(id=call.id).update(
        status=CallExecution.CallStatus.COMPLETED,
        provider_call_data={"livekit": {"tool_calls": [sealed]}},
    )
    call.refresh_from_db()

    clear_call_for_rerun(call, clear_metadata=False)
    snapshot = CallExecutionSnapshot.objects.get(call_execution=call)
    earlier = auth_client.get(
        f"/simulate/v3/call-executions/{call.id}/workers/",
        {"attempt": str(snapshot.id)},
    )

    assert earlier.status_code == 200, earlier.content
    body = earlier.json()
    assert body["state"] == "recorded"
    assert [one["kind"] for one in body["steps"] if one["kind"] == "handoff"] == [
        "handoff"
    ]
    assert body["spans_received"] is False


@pytest.mark.django_db
@pytest.mark.parametrize("sealed_events", [True, False])
def test_a_span_store_that_cannot_be_reached_never_loses_a_sealed_record(
    user, workspace, storage, settings, sealed_events
):
    """Listing the call's traces times out. A call whose tool calls carry the harness's sealed worker events is still
    recorded from them (spans only add models and tokens); a call that sealed none still fails the read, as before."""
    from unittest.mock import patch

    from simulate.models import CallExecution
    from simulate.services import harness_workers
    from simulate.tests.test_harness_versioning_picks import _create, _environment

    settings.HARNESS_VERSIONING_ENABLED = True
    settings.HARNESS_BUNDLE_CERTIFY_ENABLED = False
    run = _create(
        _environment(user, workspace, f"workers-ch-{sealed_events}", storage), key="c"
    )
    call = CallExecution.objects.filter(test_execution_id=run.test_execution_id).first()
    handed = {
        "type": "delegated",
        "id": "ev-1",
        "worker_id": "refund",
        "by": "Returns coordinator",
        "relationship": "observed",
        "at": 1_763_000_000.0,
    }
    row = {
        "name": "refund",
        "arguments": {"input": "refund order 1042"},
        "ok": True,
        "at": 1_763_000_000.0,
        "worker_id": "Returns coordinator",
        "delegated_to": "refund",
    }
    if sealed_events:
        row["worker_events"] = [handed, {**handed, "type": "returned", "status": "ok"}]
    CallExecution.objects.filter(id=call.id).update(
        provider_call_data={"livekit": {"tool_calls": [row]}}
    )

    with patch(
        "simulate.services.harness_workers.list_run_traces",
        side_effect=TimeoutError("clickhouse timed out"),
    ):
        if sealed_events:
            timeline = harness_workers.record_call_workers(str(call.id))
        else:
            with pytest.raises(TimeoutError):
                harness_workers.record_call_workers(str(call.id))
            return

    call.refresh_from_db()
    stored = call.call_metadata[harness_workers.WORKERS_KEY]
    assert stored == timeline and stored["collection"] == "complete"
    assert any(one["type"] == "delegated" for one in stored["events"])


class _ClosingFails(_Reader):
    def close(self):
        raise TimeoutError("clickhouse timed out")


@pytest.mark.django_db
@pytest.mark.parametrize("fails_at", ["creating the client", "closing it"])
def test_a_span_reader_that_fails_to_open_or_close_never_loses_a_sealed_record(
    user, workspace, storage, settings, fails_at
):
    """The trace list answers but the span store times out when its client is made, or when it is closed: the call's
    sealed worker events are still its record, and the read still says it ran."""
    from unittest.mock import patch

    from simulate.models import CallExecution
    from simulate.services import harness_workers
    from simulate.tests.test_harness_versioning_picks import _create, _environment

    settings.HARNESS_VERSIONING_ENABLED = True
    settings.HARNESS_BUNDLE_CERTIFY_ENABLED = False
    run = _create(
        _environment(user, workspace, f"workers-rd-{fails_at[:5]}", storage), key="r"
    )
    call = CallExecution.objects.filter(test_execution_id=run.test_execution_id).first()
    handed = {
        "type": "delegated",
        "id": "ev-1",
        "worker_id": "refund",
        "by": "Returns coordinator",
        "relationship": "observed",
        "at": 1_763_000_000.0,
    }
    CallExecution.objects.filter(id=call.id).update(
        provider_call_data={
            "livekit": {
                "tool_calls": [
                    {
                        "name": "refund",
                        "arguments": {"input": "refund order 1042"},
                        "ok": True,
                        "at": 1_763_000_000.0,
                        "worker_id": "Returns coordinator",
                        "delegated_to": "refund",
                        "worker_events": [
                            handed,
                            {**handed, "type": "returned", "status": "ok"},
                        ],
                    }
                ]
            }
        }
    )
    reader = (
        {"side_effect": TimeoutError("clickhouse timed out")}
        if fails_at == "creating the client"
        else {"return_value": _ClosingFails(SPANS)}
    )

    with (
        patch(
            "simulate.services.harness_workers.list_run_traces", return_value=_traced()
        ),
        patch("simulate.services.harness_workers.get_reader", **reader),
    ):
        timeline = harness_workers.record_call_workers(str(call.id))

    call.refresh_from_db()
    stored = call.call_metadata[harness_workers.WORKERS_KEY]
    assert stored == timeline and stored["collection"] == "complete"
    assert any(one["type"] == "delegated" for one in stored["events"])


@pytest.mark.django_db
def test_a_failed_dispatch_during_a_rerun_never_marks_the_new_attempt_unreadable(
    user, workspace, storage, settings
):
    """Attempt 1's read fails to enqueue, and the user reruns the call between reading the attempt and noting the
    failure: the failure belongs to attempt 1, so attempt 2 never reads as unreadable."""
    from unittest.mock import patch

    from simulate.models import CallExecution
    from simulate.services import harness_workers
    from simulate.services.call_rerun import clear_call_for_rerun
    from simulate.tasks import alk_sim
    from simulate.tests.test_harness_versioning_picks import _create, _environment

    settings.HARNESS_VERSIONING_ENABLED = True
    settings.HARNESS_BUNDLE_CERTIFY_ENABLED = False
    run = _create(_environment(user, workspace, "workers-dispatch", storage), key="d")
    call = CallExecution.objects.filter(test_execution_id=run.test_execution_id).first()

    def rerun_then_fail(*args, **kwargs):
        clear_call_for_rerun(
            CallExecution.objects.get(id=call.id), clear_metadata=False
        )
        raise ConnectionError("broker unreachable")

    with patch.object(
        alk_sim.record_call_workers, "apply_async", side_effect=rerun_then_fail
    ):
        alk_sim.dispatch_worker_read(call.id)

    call.refresh_from_db()
    assert harness_workers.attempt_reset(call.id) is not None
    assert harness_workers.READ_KEY not in call.call_metadata


@pytest.mark.django_db
@pytest.mark.parametrize("modality", ["voice", "text"])
def test_an_attempt_rerun_before_its_first_read_keeps_its_turns_from_the_snapshot(
    user, workspace, storage, settings, auth_client, modality
):
    """A two-turn attempt rerun before its read ran: its hand-off was made after the caller's second message, so the
    record built from its snapshot puts it in turn 2 with that turn's request and reply, read from the transcript or
    chat the snapshot kept (the call's own rows now belong to the new attempt, and a text call's are replaced)."""
    from datetime import UTC, datetime

    from simulate.models import CallExecution, CallTranscript
    from simulate.models.chat_message import ChatMessageModel
    from simulate.models.test_execution import CallExecutionSnapshot
    from simulate.services.call_rerun import clear_call_for_rerun
    from simulate.tests.test_harness_versioning_picks import _create, _environment

    settings.HARNESS_VERSIONING_ENABLED = True
    settings.HARNESS_BUNDLE_CERTIFY_ENABLED = False
    run = _create(
        _environment(user, workspace, "workers-early-turns", storage), key="t"
    )
    call = CallExecution.objects.filter(test_execution_id=run.test_execution_id).first()
    start = 1_763_000_000.0
    handed = {
        "type": "delegated",
        "id": "ev-1",
        "worker_id": "refund",
        "by": "Returns coordinator",
        "relationship": "observed",
        "at": start + 30,
    }
    sealed = {
        "name": "refund",
        "arguments": {"input": "refund order 1042"},
        "ok": True,
        "at": start + 30,
        "start_time_ms": 30_000,
        "worker_id": "Returns coordinator",
        "delegated_to": "refund",
        "worker_events": [
            handed,
            {**handed, "type": "returned", "status": "ok", "at": start + 35},
        ],
    }
    CallExecution.objects.filter(id=call.id).update(
        status=CallExecution.CallStatus.COMPLETED,
        started_at=datetime.fromtimestamp(start, tz=UTC),
        provider_call_data={"livekit": {"tool_calls": [sealed]}},
    )
    for role, text, offset in (
        ("user", "Hi, I need help with an order", 1_000),
        ("assistant", "Sure, which order?", 5_000),
        ("user", "Refund order 1042 please", 20_000),
        ("assistant", "Your refund is issued", 40_000),
    ):
        if modality == "voice":
            CallTranscript.objects.create(
                call_execution=call,
                speaker_role=role,
                content=text,
                start_time_ms=offset,
            )
        else:
            ChatMessageModel.objects.create(
                call_execution=call,
                role=role,
                messages=[text],
                content=[{"role": role, "content": text, "start_time_ms": offset}],
                session_id=f"alk-chat-{call.id}",
                tool_calls=[],
                organization=call.test_execution.run_test.organization,
                workspace=call.test_execution.run_test.workspace,
            )
    call.refresh_from_db()

    clear_call_for_rerun(call, clear_metadata=False)
    # The new attempt's ingestion replaces a text call's messages.
    ChatMessageModel.objects.filter(call_execution=call).delete()
    snapshot = CallExecutionSnapshot.objects.get(call_execution=call)
    body = auth_client.get(
        f"/simulate/v3/call-executions/{call.id}/workers/",
        {"attempt": str(snapshot.id)},
    ).json()

    # The call's start, from the clock the sealed tool calls count from.
    assert datetime.fromisoformat(body["started_at"]).timestamp() == start
    handoff = next(one for one in body["steps"] if one["kind"] == "handoff")
    assert handoff["turn"] == 2
    second = next(one for one in body["turns"] if one["turn"] == 2)
    assert second["request"]["text"] == "Refund order 1042 please"
    assert second["response"]["text"] == "Your refund is issued"
    assert second["handoffs"] == [handoff["key"]]
