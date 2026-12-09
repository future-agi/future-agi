"""Replay cases for the voice workflows (CallExecutionWorkflow and the two dispatchers).

All activities are deterministic stubs registered by name. The workflows send their activities to
``tasks_s`` / ``tasks_l`` / ``tasks_xl`` (not the harness queue), so every ``drive`` starts extra
activity-only workers on those queues for the duration of the run (the harness has no hook for that).
Ids are synthetic.
"""

from __future__ import annotations

import asyncio
import inspect
from collections.abc import Callable
from contextlib import AsyncExitStack, asynccontextmanager
from typing import Any

from temporalio import activity
from temporalio.client import WorkflowExecutionStatus
from temporalio.exceptions import ApplicationError
from temporalio.worker import Worker

from ee.voice.temporal.types.phone_number_dispatcher import (
    PhoneNumberGrantedSignal,
    PhoneNumberReleaseSignal,
    PhoneNumberRequest,
)
from simulate.temporal.types.call_execution import CallExecutionInput
from tfc.temporal.tests.replay.other.harness import Case

CALL_EXEC = (
    "ee.voice.temporal.workflows.call_execution_workflow",
    "CallExecutionWorkflow",
)
CALL_DISP = (
    "ee.voice.temporal.workflows.call_dispatcher_workflow",
    "CallDispatcherWorkflow",
)
PHONE_DISP = (
    "ee.voice.temporal.workflows.phone_number_dispatcher_workflow",
    "PhoneNumberDispatcherWorkflow",
)

_QUEUES = ["tasks_s", "tasks_l", "tasks_xl"]


def _fail(msg: str, retryable: bool = False) -> ApplicationError:
    return ApplicationError(msg, non_retryable=not retryable)


# ---------------------------------------------------------------- stub activities

_PREPARE_INBOUND = {
    "is_outbound": False,
    "system_prompt": "synthetic prompt",
    "voice_settings": {"max_call_duration_in_minutes": 5},
    "metadata": {},
    "provider": "livekit",
    "call_data": {"call_id": "call-1"},
    "client_provider": "livekit",
}
_PREPARE_OUTBOUND_SIP = {
    "is_outbound": True,
    "system_prompt": "synthetic prompt",
    "voice_settings": {"max_call_duration_in_minutes": 5},
    "metadata": {},
    "provider": "vapi",
    "call_data": {"call_id": "call-1"},
    "client_uses_own_provider": True,
    "client_api_key": "synthetic-key",
    "client_assistant_id": "client-asst-1",
    "client_phone_number": "+15550100",
    "client_provider": "vapi",
    "enable_tool_evaluation": True,
}
_PREPARE_WEB_BRIDGE = {
    **_PREPARE_INBOUND,
    "is_outbound": False,
    "connection_type": "web_livekit_bridge",
    "metadata": {
        "agent_definition_id": "agent-def-1",
        "livekit_max_concurrency": "3",
        "customer_livekit_url": "wss://synthetic.invalid",
    },
}

_FETCH_OK = {
    "success": True,
    "message_count": 6,
    "has_agent_message": True,
    "has_customer_message": True,
}

_DEFAULTS: dict[str, Any] = {
    "check_call_balance": {"sufficient": True, "current_balance": 10.0},
    "prepare_call": _PREPARE_INBOUND,
    "request_call_slot": None,
    "request_phone_number_slot": None,
    "acquire_phone_number": {
        "success": True,
        "phone_id": "phone-1",
        "phone_number": "+15550123",
        "provider_phone_id": "vphone-1",
    },
    "initiate_call": {
        "success": True,
        "provider_call_id": "pc-1",
        "provider_data": {"assistant_id": "sys-asst-1"},
    },
    "run_bridge": {"ok": True},
    "update_call_status": None,
    "monitor_call_until_complete": {
        "success": True,
        "status": "ended",
        "duration_seconds": 42,
        "end_reason": "customer-ended-call",
    },
    "release_call_slot": None,
    "release_phone_number": None,
    "release_phone_number_slot": None,
    "signal_call_analyzing": None,
    "signal_call_completed": None,
    "fetch_and_persist_call_result": _FETCH_OK,
    "deduct_call_cost": {"ok": True},
    "calculate_conversation_metrics": {"ok": True},
    "fetch_client_call_data": {"success": True},
    "calculate_voice_csat_score": {"success": True, "csat_score": 4.0},
    "run_simulate_evaluations": {"success": True},
    "run_tool_call_evaluation": {"success": True},
    "persist_processing_skip_state": None,
    "report_workflow_error": None,
    # dispatchers
    "signal_slots_granted_batch": None,
    "acquire_and_signal_phone_numbers_batch": {
        "success_count": 1,
        "failed_count": 0,
        "failed_call_ids": [],
        "successful_grants": {},
    },
}


def _one_arg(name: str, behaviour: Any) -> Callable:
    @activity.defn(name=name)
    async def stub(inp: Any = None) -> Any:
        res = behaviour(inp) if callable(behaviour) else behaviour
        if inspect.isawaitable(res):
            res = await res
        return res

    return stub


def _stubs(**over: Any) -> list[Callable]:
    """All stub activities; ``over`` maps activity name -> value or callable(input) overriding the default."""
    table = {**_DEFAULTS, **over}
    acts = [
        _one_arg(n, b) for n, b in table.items() if n != "sync_available_phone_numbers"
    ]
    sync_value = table.get("sync_available_phone_numbers", 2)

    @activity.defn(name="sync_available_phone_numbers")
    async def sync_phones() -> int:
        return sync_value

    return [*acts, sync_phones]


@asynccontextmanager
async def _activity_workers(env, activities):
    async with AsyncExitStack() as stack:
        for q in _QUEUES:
            await stack.enter_async_context(
                Worker(env.client, task_queue=q, activities=activities)
            )
        yield


async def _poll(fn: Callable, pred: Callable, tries: int = 400):
    for _ in range(tries):
        try:
            val = await fn()
            if pred(val):
                return val
        except Exception:  # query before first workflow task etc.
            pass
        await asyncio.sleep(0.05)
    raise AssertionError("drive: condition not reached")


# ---------------------------------------------------------------- CallExecutionWorkflow


def _exec_input(call_id: str, eval_only: bool = False) -> CallExecutionInput:
    return CallExecutionInput(
        call_id=call_id,
        org_id="org-synth-1",
        workspace_id="ws-synth-1",
        test_workflow_id="test-wf-synth-1",
        test_execution_id="test-exec-synth-1",
        eval_only=eval_only,
    )


def _call_case(
    cid: str,
    *,
    legacy: bool = True,
    cancel_at: str | None = None,
    cancel_via: str = "signal",
    ended: tuple = ("completed", 42, "customer-ended-call"),
    skip_ended: bool = False,
    wait_timeout: bool = False,
    eval_only: bool = False,
    **over: Any,
) -> Case:
    acts = _stubs(**over)

    async def drive(handle, env):
        async with _activity_workers(env, acts):
            sent: set[str] = set()

            async def act(state: str, signal: str, *args: Any):
                if state in sent:
                    return
                sent.add(state)
                await handle.signal(
                    signal, args=list(args)
                ) if args else await handle.signal(signal)

            if wait_timeout:
                await _poll(
                    lambda: handle.query("get_status"),
                    lambda s: s["status"] == "WAITING_FOR_SLOT",
                )
                await handle.signal("slot_granted")
                await env.sleep(2400)  # lets the call_ended wait_condition time out
            while True:
                desc = await handle.describe()
                if desc.status != WorkflowExecutionStatus.RUNNING:
                    break
                try:
                    status = (await handle.query("get_status"))["status"]
                except Exception:
                    await asyncio.sleep(0.05)
                    continue
                if cancel_at == status and "cancel" not in sent:
                    sent.add("cancel")
                    if cancel_via == "signal":
                        await handle.signal("cancel")
                    else:
                        await handle.cancel()
                elif status == "WAITING_FOR_SLOT" and cancel_at != status:
                    await act(status, "slot_granted")
                elif status == "REQUESTING_PHONE" and cancel_at != status:
                    await act(
                        status,
                        "phone_number_granted",
                        PhoneNumberGrantedSignal(
                            call_id="call-1",
                            phone_id="phone-1",
                            phone_number="+15550123",
                            phone_number_id="vphone-1",
                        ),
                    )
                elif status == "MONITORING" and cancel_at != status and not skip_ended:
                    await act(status, "call_ended", *ended)
                await asyncio.sleep(0.05)

    return Case(
        cid,
        CALL_EXEC,
        args=[_exec_input("call-1", eval_only)],
        activities=acts,
        drive=drive,
        legacy=legacy,
    )


CALL_CASES = [
    # LiveKit inbound happy path: signal-based monitor, all evals, validity gating
    _call_case("voice-call-exec-inbound-livekit"),
    # outbound SIP: phone dispatcher request/grant, polling monitor with provider_config, client data fetch
    _call_case(
        "voice-call-exec-outbound-sip",
        prepare_call=_PREPARE_OUTBOUND_SIP,
    ),
    # web bridge: agent concurrency in slot request, run_bridge activity, client data for web bridge
    _call_case(
        "voice-call-exec-web-bridge",
        prepare_call=_PREPARE_WEB_BRIDGE,
        initiate_call={
            "success": True,
            "provider_call_id": "pc-2",
            "provider_data": {"bridge_type": "livekit_bridge", "room_name": "room-1"},
        },
    ),
    # eval-only rerun
    _call_case("voice-call-exec-eval-only", eval_only=True),
    # eval-only where evaluation raises: failure branch
    _call_case(
        "voice-call-exec-eval-only-error",
        eval_only=True,
        run_simulate_evaluations=lambda _i: (_ for _ in ()).throw(
            _fail("eval exploded")
        ),
    ),
    # insufficient balance
    _call_case(
        "voice-call-exec-no-balance",
        check_call_balance={"sufficient": False, "current_balance": 0.0},
    ),
    # prepare_call reports an error
    _call_case(
        "voice-call-exec-prepare-error",
        prepare_call={
            "is_outbound": False,
            "error": "unsupported setup",
            "reason": "Synthetic reason.",
        },
    ),
    # initiate_call reports failure
    _call_case(
        "voice-call-exec-initiate-failed",
        initiate_call={"success": False, "error": "provider refused"},
    ),
    # agent reports failure through call_ended
    _call_case(
        "voice-call-exec-agent-failed",
        ended=("failed", 7, "tts-crash"),
        monitor_call_until_complete={
            "success": False,
            "status": "failed",
            "error": "provider failure",
        },
        fetch_and_persist_call_result={
            "success": True,
            "message_count": 0,
            "has_agent_message": False,
            "has_customer_message": False,
        },
    ),
    # silence timeout and no transcript -> processing skipped (no CSAT / evals)
    _call_case(
        "voice-call-exec-silence-skip",
        ended=("ended", 3, "silence-timed-out"),
        monitor_call_until_complete={
            "success": True,
            "status": "ended",
            "duration_seconds": 3,
            "end_reason": "silence-timed-out",
        },
        fetch_and_persist_call_result={
            "success": True,
            "message_count": 0,
            "has_agent_message": False,
            "has_customer_message": False,
        },
    ),
    # silence timeout but agent spoke only (partial conversation)
    _call_case(
        "voice-call-exec-silence-partial",
        ended=("ended", 30, "silence-timed-out"),
        monitor_call_until_complete={
            "success": True,
            "status": "ended",
            "duration_seconds": 30,
            "end_reason": "silence-timed-out",
        },
        fetch_and_persist_call_result={
            "success": True,
            "message_count": 2,
            "has_agent_message": True,
            "has_customer_message": False,
        },
    ),
    # post-persistence / eval activities failing and retrying
    _call_case(
        "voice-call-exec-post-failures",
        prepare_call=_PREPARE_OUTBOUND_SIP,
        deduct_call_cost=lambda _i: (_ for _ in ()).throw(_fail("deduct failed")),
        calculate_voice_csat_score=lambda _i: (_ for _ in ()).throw(
            _fail("csat failed")
        ),
        run_tool_call_evaluation=lambda _i: (_ for _ in ()).throw(
            _fail("tool eval failed")
        ),
        fetch_client_call_data={"success": False, "error": "client data unavailable"},
    ),
    # no call_ended signal: LiveKit monitor timeout
    _call_case(
        "voice-call-exec-monitor-timeout",
        wait_timeout=True,
        monitor_call_until_complete={"success": False, "error": "poll timeout"},
    ),
    # cancellation by signal while waiting for a slot
    _call_case("voice-call-exec-cancel-slot", cancel_at="WAITING_FOR_SLOT"),
    # cancellation by signal while waiting for a phone (outbound); legacy has no such wait
    _call_case(
        "voice-call-exec-cancel-phone",
        legacy=False,
        cancel_at="REQUESTING_PHONE",
        prepare_call=_PREPARE_OUTBOUND_SIP,
    ),
    # real Temporal cancel while monitoring (no legacy: the polling monitor has no wait to cancel)
    _call_case(
        "voice-call-exec-cancel-monitor",
        legacy=False,
        cancel_at="MONITORING",
        cancel_via="request",
    ),
]


# ---------------------------------------------------------------- CallDispatcherWorkflow


def _call_dispatcher_case(
    cid: str, *, flaky_batch: bool = False, reap: bool = True
) -> Case:
    attempts = {"n": 0}

    def batch(_inp):
        attempts["n"] += 1
        if flaky_batch and attempts["n"] == 1:
            raise _fail("signal batch failed")

    acts = _stubs(signal_slots_granted_batch=batch)

    async def drive(handle, env):
        legacy = handle.id.endswith("-legacy")
        status = lambda: handle.query("get_status")  # noqa: E731
        async with _activity_workers(env, acts):
            await handle.signal("update_limits", {"app_limit": 3, "org_limit": 2})
            req = lambda wf, call, org, **kw: handle.signal(  # noqa: E731
                "request_slot",
                {"workflow_id": wf, "call_id": call, "org_id": org, **kw},
            )
            await req("wf-a", "call-a", "org-1")
            await _poll(status, lambda s: s["total_granted"] >= 1)
            await req(
                "wf-b",
                "call-b",
                "org-1",
                agent_definition_id="agent-1",
                agent_concurrency_limit=1,
            )
            await req(
                "wf-c",
                "call-c",
                "org-1",
                agent_definition_id="agent-1",
                agent_concurrency_limit=1,
            )
            await req("wf-d", "call-d", "org-1")  # blocked by org limit 2
            await _poll(
                status, lambda s: s["total_granted"] >= 2 and s["pending_count"] >= 2
            )
            await handle.signal(
                "release_slot", "call-b"
            )  # frees agent slot, call-c can go
            await _poll(status, lambda s: s["total_granted"] >= 3)
            await handle.signal(
                "release_slot", "call-d"
            )  # still pending: removed from queue
            await handle.signal("release_slot", "call-unknown")
            await handle.query("get_org_status", "org-1")
            await _poll(status, lambda s: s["pending_count"] == 0)
            if not legacy:
                if reap:
                    await env.sleep(
                        2500
                    )  # periodic wake-ups; stale reaper releases the remaining slots
                    await _poll(status, lambda s: s["active_count"] == 0)
                else:
                    await env.sleep(70)  # one periodic wake-up (timer fired)

    return Case(
        cid, CALL_DISP, activities=acts, drive=drive, terminate=True, legacy=True
    )


# ---------------------------------------------------------------- PhoneNumberDispatcherWorkflow


def _phone_dispatcher_case(cid: str, *, failing: bool, reap: bool = True) -> Case:
    calls = {"n": 0}

    def batch(inp):
        calls["n"] += 1
        grants = inp["grants"]
        if failing and calls["n"] == 1:
            raise _fail("acquire failed")
        ids = [g["call_id"] for g in grants]
        if failing and calls["n"] == 2:
            return {
                "success_count": 0,
                "failed_count": len(ids),
                "failed_call_ids": ids,
                "successful_grants": {},
            }
        return {
            "success_count": len(ids),
            "failed_count": 0,
            "failed_call_ids": [],
            "successful_grants": {i: f"phone-{i}" for i in ids},
        }

    acts = _stubs(acquire_and_signal_phone_numbers_batch=batch)

    async def drive(handle, env):
        status = lambda: handle.query("get_status")  # noqa: E731
        req = lambda call, org: handle.signal(  # noqa: E731
            "request_phone_number",
            PhoneNumberRequest(
                call_id=call,
                org_id=org,
                workflow_id=f"wf-{call}",
                call_direction="outbound",
            ),
        )
        async with _activity_workers(env, acts):
            await _poll(status, lambda s: s["app_limit"] == 2)  # synced from DB stub
            await req("call-a", "org-1")
            await _poll(status, lambda s: s["total_granted"] >= 1)
            await req("call-b", "org-1")
            await _poll(status, lambda s: s["total_granted"] >= 2)
            await req("call-c", "org-2")  # app limit (2) reached: stays pending
            await handle.signal("update_limits", {"org_limit": 4})
            await handle.signal(
                "release_phone_number_signal",
                PhoneNumberReleaseSignal(call_id="call-a"),
            )
            await _poll(status, lambda s: s["total_granted"] >= 3)
            await handle.signal(
                "release_phone_number_signal",
                PhoneNumberReleaseSignal(call_id="call-c"),
            )
            await handle.signal(
                "release_phone_number_signal",
                PhoneNumberReleaseSignal(call_id="call-zzz"),
            )
            if reap:
                await env.sleep(2500)  # reaper releases stale slots and their phones
                await _poll(status, lambda s: s["active_count"] == 0)
            else:
                await env.sleep(70)  # one periodic wake-up (timer fired)

    return Case(cid, PHONE_DISP, activities=acts, drive=drive, terminate=True)


CASES = [
    *CALL_CASES,
    _call_dispatcher_case("voice-call-dispatcher-flow"),
    _call_dispatcher_case(
        "voice-call-dispatcher-batch-retry", flaky_batch=True, reap=False
    ),
    _phone_dispatcher_case("voice-phone-dispatcher-flow", failing=False),
    _phone_dispatcher_case(
        "voice-phone-dispatcher-batch-failure", failing=True, reap=False
    ),
]
