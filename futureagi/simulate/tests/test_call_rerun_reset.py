"""A call-and-eval rerun keeps the call's result in a snapshot, then resets the row to how a new call starts. A hosted
rerun also drops the call's metadata except its row id and the keys it names; a native rerun keeps it, less the eval
flags."""

from __future__ import annotations

import datetime
import importlib.util
import sys
import types
from unittest.mock import MagicMock, patch

import pytest

from simulate.models.test_execution import CallExecution, CallExecutionSnapshot
from simulate.services.call_rerun import clear_call_for_rerun
from simulate.services.harness_worker_states import ATTEMPTS_KEY, MAX_KEPT_ATTEMPTS
from simulate.tests.test_rerun_api import (
    agent_definition,
    call_execution,
    customer_cost_breakdown,
    dataset_for_scenario,
    run_test,
    scenario,
    simulator_agent,
    test_execution,
)

pytestmark = pytest.mark.django_db

FIXTURES = (
    agent_definition,
    call_execution,
    dataset_for_scenario,
    run_test,
    scenario,
    simulator_agent,
    test_execution,
)


def _finished(call):
    call.provider_call_data = {"vapi": {"id": "x"}}
    call.customer_call_id = "customer-1"
    call.storage_cost_cents = 1.5
    call.cost_cents = 12
    call.duration_seconds = 30
    call.transcript_available = True
    call.tool_outputs = {"t": 1}
    call.call_metadata = {
        **call.call_metadata,
        "row_id": "row-1",
        "attempt_id": "a-1",
        "alk_batch_claimed": True,
    }
    call.save()
    return call


def test_a_hosted_rerun_resets_the_row_and_keeps_only_its_row_id_and_named_keys(
    call_execution,
):
    call = _finished(call_execution)

    clear_call_for_rerun(call, keep_metadata_keys=("attempt_id",))
    call.refresh_from_db()

    assert (call.status, call.service_provider_call_id) == (
        CallExecution.CallStatus.PENDING,
        None,
    )
    # Reset as a native rerun resets: no provider payload, no customer call id, no storage cost.
    assert (
        call.provider_call_data,
        call.customer_call_id,
        call.storage_cost_cents,
    ) == (None, None, None)
    assert (call.cost_cents, call.duration_seconds, call.transcript_available) == (
        None,
        None,
        False,
    )
    assert (call.eval_outputs, call.tool_outputs) == ({}, {})
    snapshot = CallExecutionSnapshot.objects.get(call_execution=call)
    # With the closed attempt's kept record, by its snapshot's id.
    assert call.call_metadata == {
        "row_id": "row-1",
        "attempt_id": "a-1",
        ATTEMPTS_KEY: {
            str(snapshot.id): call.call_metadata[ATTEMPTS_KEY][str(snapshot.id)]
        },
    }
    assert (
        snapshot.provider_call_data,
        snapshot.cost_cents,
        snapshot.service_provider_call_id,
    ) == (
        {"vapi": {"id": "x"}},
        12,
        "vapi-test-123",
    )


def test_single_rerun_snapshots_customer_costs_before_reset(call_execution):
    breakdown = customer_cost_breakdown()
    call_execution.customer_cost_cents = 9
    call_execution.customer_cost_breakdown = breakdown
    call_execution.save(
        update_fields=["customer_cost_cents", "customer_cost_breakdown"]
    )

    clear_call_for_rerun(call_execution)

    call_execution.refresh_from_db()
    assert call_execution.customer_cost_cents is None
    assert call_execution.customer_cost_breakdown is None
    snapshot = CallExecutionSnapshot.objects.get(call_execution=call_execution)
    assert snapshot.customer_cost_cents == 9
    assert snapshot.customer_cost_breakdown == breakdown


def test_a_native_rerun_keeps_the_metadata_less_the_eval_flags(call_execution):
    call = _finished(call_execution)

    clear_call_for_rerun(call, clear_metadata=False)
    call.refresh_from_db()

    assert (
        "eval_started" not in call.call_metadata
        and "eval_completed" not in call.call_metadata
    )
    assert call.call_metadata["alk_batch_claimed"] is True
    assert call.call_metadata["base_prompt"] == "You are a test agent"


def test_a_native_rerun_never_carries_the_earlier_attempt_s_worker_record_into_the_new_one(
    call_execution,
):
    from simulate.models.test_execution import CallExecutionSnapshot
    from simulate.services.harness_workers import READ_KEY, WORKERS_KEY

    call = _finished(call_execution)
    record = {"workers": [{"id": "refund"}], "events": []}
    call.call_metadata = {
        **call.call_metadata,
        WORKERS_KEY: record,
        READ_KEY: {"at": "2026-11-17T09:00:00+00:00", "failed": False},
    }
    call.save()

    clear_call_for_rerun(call, clear_metadata=False)
    call.refresh_from_db()

    # The new attempt starts with no record of its own; the earlier one is kept by its snapshot's id.
    assert WORKERS_KEY not in call.call_metadata and READ_KEY not in call.call_metadata
    assert call.call_metadata["alk_batch_claimed"] is True
    snapshot = CallExecutionSnapshot.objects.get(call_execution=call)
    kept = call.call_metadata[ATTEMPTS_KEY][str(snapshot.id)]
    assert (kept[WORKERS_KEY], kept[READ_KEY]["failed"]) == (record, False)
    # Only what the attempt's worker record and trial read: not the call's other metadata.
    assert "alk_batch_claimed" not in kept and "row_id" not in kept


@pytest.mark.parametrize("clear_metadata", [True, False])
def test_each_rerun_keeps_the_earlier_attempts_and_only_the_latest_ten(
    call_execution, clear_metadata
):
    from simulate.services.harness_workers import WORKERS_KEY

    call = _finished(call_execution)
    for index in range(MAX_KEPT_ATTEMPTS + 2):
        call.call_metadata = {
            **call.call_metadata,
            WORKERS_KEY: {"workers": [{"id": f"w{index}"}], "events": []},
        }
        call.save()
        clear_call_for_rerun(call, clear_metadata=clear_metadata)
        call.refresh_from_db()

    snapshots = list(
        CallExecutionSnapshot.objects.filter(call_execution=call).order_by(
            "snapshot_timestamp"
        )
    )
    kept = call.call_metadata[ATTEMPTS_KEY]
    # A reset keeps the attempts; the two oldest are dropped, the latest ten kept with their own record.
    assert set(kept) == {str(one.id) for one in snapshots[2:]}
    assert [
        kept[str(one.id)][WORKERS_KEY]["workers"][0]["id"] for one in snapshots[2:]
    ] == [f"w{index}" for index in range(2, MAX_KEPT_ATTEMPTS + 2)]


def test_a_kept_attempt_holds_only_what_its_worker_answer_and_trial_view_read(
    call_execution,
):
    from simulate.constants.hosted_harness import TRIAL_STATE_KEY
    from simulate.services.harness_workers import READ_KEY, WORKERS_KEY
    from simulate.services.hosted_harness_ingestion import WORLD_ACTIONS_KEY

    call = _finished(call_execution)
    call.call_metadata = {
        **call.call_metadata,
        WORKERS_KEY: {"workers": [{"id": "refund"}], "events": []},
        READ_KEY: {"at": "2026-11-17T09:00:00+00:00", "failed": False},
        TRIAL_STATE_KEY: {"state_changes": [{"who": "worker:refund", "attempted": 1}]},
        WORLD_ACTIONS_KEY: [
            {
                "actor_id": "a1",
                "action": "approve",
                "refusal_code": "x",
                "result": {"big": "x" * 500},
            }
        ],
        "hosted_harness_receipt": {
            "sub_goals": [{"name": "s"}],
            "failure": None,
            "call": {"transcript": "x" * 500},
        },
    }
    call.save()

    clear_call_for_rerun(call, clear_metadata=False)
    call.refresh_from_db()

    [kept] = call.call_metadata[ATTEMPTS_KEY].values()
    assert set(kept) <= {
        WORKERS_KEY,
        READ_KEY,
        TRIAL_STATE_KEY,
        WORLD_ACTIONS_KEY,
        "hosted_harness_receipt",
        "sub_goals",
        "harness_attempt_end",
        "kept_at",
    }
    # The receipt and the world's actions only in the fields the views read.
    assert kept["hosted_harness_receipt"] == {
        "sub_goals": [{"name": "s"}],
        "failure": None,
    }
    assert kept[WORLD_ACTIONS_KEY] == [
        {"actor_id": "a1", "action": "approve", "refusal_code": "x"}
    ]
    assert "alk_batch_claimed" not in kept and "base_prompt" not in kept
    # The live call keeps none of them: the new attempt's trial, receipt and record start empty.
    assert not {
        WORKERS_KEY,
        READ_KEY,
        TRIAL_STATE_KEY,
        WORLD_ACTIONS_KEY,
        "hosted_harness_receipt",
    } & set(call.call_metadata)
    assert call.call_metadata["alk_batch_claimed"] is True


def test_an_attempt_record_past_the_size_bound_is_not_kept(call_execution, monkeypatch):
    from simulate.services import call_rerun
    from simulate.services.harness_workers import WORKERS_KEY

    call = _finished(call_execution)
    call.call_metadata = {
        **call.call_metadata,
        WORKERS_KEY: {"workers": [{"id": "w"}], "events": []},
    }
    call.save()
    clear_call_for_rerun(call, clear_metadata=False)
    call.refresh_from_db()
    monkeypatch.setattr(call_rerun, "MAX_KEPT_ATTEMPT_BYTES", 64)
    call.call_metadata = {
        **call.call_metadata,
        WORKERS_KEY: {"workers": [{"id": "big" * 50}], "events": []},
    }
    call.save()

    clear_call_for_rerun(call, clear_metadata=False)
    call.refresh_from_db()

    # The oversized attempt reads "not kept"; the one before it is kept as it was.
    first, _second = CallExecutionSnapshot.objects.filter(call_execution=call).order_by(
        "snapshot_timestamp"
    )
    assert list(call.call_metadata[ATTEMPTS_KEY]) == [str(first.id)]


def test_a_rerun_keeps_what_the_row_holds_now_not_what_it_held_when_loaded(
    call_execution,
):
    call = _finished(call_execution)
    # A worker read or a receipt writes the row after the rerun loaded it.
    CallExecution.objects.filter(id=call.id).update(
        call_metadata={**call.call_metadata, "written_meanwhile": True}
    )

    clear_call_for_rerun(call, clear_metadata=False)
    call.refresh_from_db()

    assert call.call_metadata["written_meanwhile"] is True


def test_call_rerun_clears_provider_end_reason_ttfw_and_media_connected_offset(
    call_execution,
):
    call = _finished(call_execution)
    call.call_metadata = {
        **call.call_metadata,
        "provider_end_reason": "inactivity",
        "ttfw_ms": 1500,
        "media_connected_offset_ms": 12000,
        "alk_batch_claimed": True,
    }
    call.save()

    clear_call_for_rerun(call, clear_metadata=False)
    call.refresh_from_db()

    assert "provider_end_reason" not in call.call_metadata
    assert "ttfw_ms" not in call.call_metadata
    assert "media_connected_offset_ms" not in call.call_metadata
    assert call.call_metadata["alk_batch_claimed"] is True


_SEEDED_AT = datetime.datetime(2026, 1, 2, 3, 4, 5, tzinfo=datetime.UTC)


def _bulk_rerun(monkeypatch, *calls):
    """The native bulk call-and-evaluations rerun, with no workflow record made."""
    from simulate.views import run_test

    monkeypatch.setattr(
        run_test, "_create_rerun_call_execution", lambda call_execution: None
    )
    done, failed = (
        run_test.TestExecutionRerunView()._prepare_call_executions_for_rerun_bulk(
            CallExecution.objects.filter(id__in=[call.id for call in calls]),
            "call_and_eval",
        )
    )
    assert (sorted(done), failed) == (sorted(str(call.id) for call in calls), [])


# What a finished attempt leaves on the call that no column of the attempt history keeps.
_OLD_ATTEMPT = {
    "error_message": "the line dropped",
    "customer_latency_metrics": {"systemMetrics": {"model": 900.0}},
    "customer_log_url": "https://example.test/old-attempt.log",
    "logs_ingested_at": _SEEDED_AT,
    "logs_summary": {"total_entries": 2},
    "customer_logs_summary": {"total_entries": 2},
}


def _with_old_attempt(call):
    for name, value in _OLD_ATTEMPT.items():
        setattr(call, name, value)
    call.save(update_fields=list(_OLD_ATTEMPT))
    return call


def _log_entry(call, source):
    from simulate.models.call_log_entry import CallLogEntry

    return CallLogEntry.objects.create(
        call_execution=call,
        source=source,
        provider=CallLogEntry.Provider.VAPI,
        logged_at=_SEEDED_AT,
        level=30,
        severity_text="INFO",
        category="model",
        body=f"{source} line of the old attempt",
        payload={},
    )


def _rerun(path, call, monkeypatch):
    from simulate.views import run_test

    if path == "single":
        run_test.CallExecutionRerunView()._clear_call_execution_data(call)
    elif path == "bulk":
        _bulk_rerun(monkeypatch, call)
    else:
        clear_call_for_rerun(call)


@pytest.mark.parametrize("path", ["single", "bulk", "hosted"])
def test_every_call_rerun_clears_the_old_attempt_s_error_latency_and_log_columns(
    call_execution, monkeypatch, path
):
    call = _with_old_attempt(_finished(call_execution))

    _rerun(path, call, monkeypatch)
    call.refresh_from_db()

    assert {name: getattr(call, name) for name in _OLD_ATTEMPT} == dict.fromkeys(
        _OLD_ATTEMPT
    )


def test_the_results_page_shows_no_earlier_error_while_pending_or_after_failing(
    call_execution, monkeypatch
):
    from simulate.services.run_results_v3 import build_call_rows
    from simulate.services.run_results_v3_queries import (
        build_run_analytics,
        run_calls_queryset,
    )

    call = _with_old_attempt(_finished(call_execution))
    call.call_metadata = {
        **call.call_metadata,
        "row_id": "00000000-0000-4000-8000-000000000001",
    }
    call.save(update_fields=["call_metadata"])
    _bulk_rerun(monkeypatch, call)
    execution = call.test_execution

    def row():
        rows, _ = build_call_rows(
            execution,
            list(run_calls_queryset(execution)),
            [],
            set(),
            runnable_ids=set(),
        )
        (one,) = [one for one in rows if one["id"] == str(call.id)]
        return one

    assert row()["error_message"] is None
    # The new attempt fails without saying why: nothing falls back to the old attempt's error.
    CallExecution.objects.filter(id=call.id).update(
        status=CallExecution.CallStatus.FAILED
    )
    reasons = [
        entry["reason"] for entry in build_run_analytics(execution)["failure_breakdown"]
    ]
    assert reasons and not any("line dropped" in reason for reason in reasons)
    assert "line dropped" not in (row()["outcome_reason"] or "")


@pytest.mark.parametrize("path", ["single", "bulk"])
def test_after_a_rerun_the_logs_tab_shows_only_the_new_attempt(
    call_execution, monkeypatch, path
):
    from simulate.models.call_log_entry import CallLogEntry

    call = _with_old_attempt(_finished(call_execution))
    _log_entry(call, CallLogEntry.LogSource.CUSTOMER)
    _log_entry(call, CallLogEntry.LogSource.AGENT)
    other = CallExecution.objects.create(
        test_execution=call.test_execution, scenario=call.scenario
    )
    other_entry = _log_entry(other, CallLogEntry.LogSource.CUSTOMER)

    _rerun(path, call, monkeypatch)

    # The logs tab reads the call's customer entries; the sandbox log view reads every source.
    assert not CallLogEntry.objects.filter(
        call_execution=call, source=CallLogEntry.LogSource.CUSTOMER
    ).exists()
    assert not CallLogEntry.no_workspace_objects.filter(call_execution=call).exists()
    # Hidden, not removed: both rows are kept, marked at one time.
    kept = list(CallLogEntry.all_objects.filter(call_execution=call))
    assert len(kept) == 2 and all(entry.deleted for entry in kept)
    (marked_at,) = {entry.deleted_at for entry in kept}
    assert marked_at is not None
    assert CallLogEntry.objects.filter(id=other_entry.id).exists()

    # A second rerun does not move the first attempt's mark.
    call.refresh_from_db()
    _rerun(path, call, monkeypatch)
    assert {
        entry.deleted_at
        for entry in CallLogEntry.all_objects.filter(call_execution=call)
    } == {marked_at}


def _stub_log_task():
    """The voice log task, as a stub: the call logs view imports it only where the voice code is installed."""
    task = MagicMock()
    module = types.ModuleType("ee.voice.tasks.call_log_tasks")
    module.ingest_call_logs_task = task
    modules = {"ee.voice.tasks.call_log_tasks": module}
    for parent in ("ee", "ee.voice", "ee.voice.tasks"):
        try:
            present = (
                parent in sys.modules or importlib.util.find_spec(parent) is not None
            )
        except ModuleNotFoundError:
            present = False
        if not present:
            modules[parent] = types.ModuleType(parent)
    return task, patch.dict(sys.modules, modules)


def test_after_a_rerun_the_logs_tab_fetches_the_new_attempt_s_log(
    auth_client, call_execution
):
    from simulate.models.call_log_entry import CallLogEntry

    call = _with_old_attempt(_finished(call_execution))
    _log_entry(call, CallLogEntry.LogSource.CUSTOMER)
    clear_call_for_rerun(call)
    new_log = "https://example.test/new-attempt.log"
    call.provider_call_data = {"vapi": {"artifact": {"logUrl": new_log}}}
    call.save(update_fields=["provider_call_data"])

    task, stubbed = _stub_log_task()
    with stubbed:
        response = auth_client.get(f"/simulate/call-executions/{call.id}/logs/")

    assert response.status_code == 200
    assert (response.json().get("results") or {}).get("results") == []
    task.apply_async.assert_called_once_with(
        args=(str(call.id), new_log),
        kwargs={
            "verify_ssl": False,
            "source": CallLogEntry.LogSource.CUSTOMER,
            "call_id": None,
        },
    )
    call.refresh_from_db()
    assert call.customer_log_url == new_log


@pytest.mark.parametrize(
    "route",
    [
        "/simulate/test-executions/{test_execution}/rerun-calls/",
        "/simulate/run-tests/{run_test}/rerun-test-executions/",
    ],
)
def test_an_evaluations_only_rerun_leaves_the_columns_and_the_log_alone(
    auth_client, run_test, test_execution, call_execution, route
):
    from simulate.models.call_log_entry import CallLogEntry

    call = _with_old_attempt(call_execution)
    entries = [
        _log_entry(call, CallLogEntry.LogSource.CUSTOMER),
        _log_entry(call, CallLogEntry.LogSource.AGENT),
    ]
    body = (
        {"call_execution_ids": [str(call.id)]}
        if "rerun-calls" in route
        else {"test_execution_ids": [str(test_execution.id)]}
    )

    with patch("simulate.temporal.client.rerun_call_executions") as dispatch:
        dispatch.return_value = {"workflow_id": "test-workflow-id", "merged": False}
        response = auth_client.post(
            route.format(test_execution=test_execution.id, run_test=run_test.id),
            {"rerun_type": "eval_only", **body},
            format="json",
        )

    assert response.status_code == 200
    call.refresh_from_db()
    assert {name: getattr(call, name) for name in _OLD_ATTEMPT} == _OLD_ATTEMPT
    assert CallLogEntry.objects.filter(id__in=[one.id for one in entries]).count() == 2


def test_the_bulk_rerun_writes_every_column_the_reset_clears_of_the_old_attempt():
    assert set(_OLD_ATTEMPT) <= set(CallExecution.RESET_FIELDS)
