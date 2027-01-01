"""Hosted-runner activities for SimulationRunnerWorkflow (plan §9).

Run on the ``simulation_runner`` queue, polled by the dedicated simulation-runner
worker. ``run_hosted_sdk_job`` spawns the released SDK as a child process — the
runner orchestrates the SDK, it does not run simulation logic itself.

IMPORTANT: DB-touching activities recycle the ORM connection via ``_run_db``,
which calls ``close_old_connections()`` INSIDE the ``thread_sensitive`` executor
thread — the same thread that issues the query. Django connections are
thread-local, so recycling from the async activity body heals the wrong thread
and leaves the executor's stale (server-closed) handle in place (PgBouncer pool
safety).
"""

from __future__ import annotations

import asyncio
import contextlib
import functools
import hashlib
import json
import os
import random
import shutil
import tempfile
import time
from collections.abc import Callable
from typing import Any, TypeVar

import structlog
from asgiref.sync import sync_to_async
from django.conf import settings
from django.db import close_old_connections
from django.db.models import F, Func, JSONField, TextField, Value
from django.db.models.functions import Cast
from django.utils import timezone
from temporalio import activity
from temporalio.exceptions import ApplicationError

from simulate.temporal.types.hosted_runner import (
    AcquireRunnerSlotInput,
    AcquireRunnerSlotOutput,
    BuildRunnerJobInput,
    BuildRunnerJobOutput,
    FinalizeRunnerInput,
    ReleaseRunnerSlotInput,
    RunHostedJobInput,
    RunHostedJobOutput,
)
from tfc.ee_loader import is_cloud_env

logger = structlog.get_logger(__name__)

# Per-worker cap on concurrent child processes. Real capacity tuning (weighted
# units per §9.2) lands in Slice 4; this is a simple safety ceiling.
_MAX_CONCURRENCY = int(os.getenv("ALK_RUNNER_MAX_CONCURRENCY", "4"))
_child_semaphore = asyncio.Semaphore(_MAX_CONCURRENCY)
_active_job_ids: set[str] = set()

# Retention bounds for preserved failed-run artifact roots on shared runner disk.
_FAILED_RUN_RETENTION_SECONDS = float(
    os.getenv("ALK_RUNNER_FAILED_RETENTION_SECONDS", str(24 * 3600))
)
_FAILED_RUN_MAX_BYTES = int(
    os.getenv("ALK_RUNNER_FAILED_MAX_BYTES", str(512 * 1024 * 1024))
)
_FAILED_RUN_MAX_DIRS = int(os.getenv("ALK_RUNNER_FAILED_MAX_DIRS", "100"))

# Each sink purpose has one worker source and one child destination.
_SINK_ENV_BY_PURPOSE = {
    "api_key": ("FI_API_KEY", "FI_API_KEY"),
    "secret_key": ("FI_SECRET_KEY", "FI_SECRET_KEY"),
    "internal_api_secret": ("INTERNAL_API_SECRET", "FI_INTERNAL_SUBMIT_SECRET"),
}


@functools.lru_cache(maxsize=1)
def _customer_provider_env_keys() -> frozenset[str]:
    """Env keys that carry a CUSTOMER provider's secret. Derived from the profile
    table so a new provider cannot silently miss the C5 rule; LiveKit falls out
    because its api_key_env is None."""
    from simulate.services.hosted_runner import _PROVIDER_PROFILES

    return frozenset(
        p["api_key_env"] for p in _PROVIDER_PROFILES.values() if p.get("api_key_env")
    )


def _is_customer_provider_env_key(name: str) -> bool:
    return name in _customer_provider_env_keys() or name == "VAPI_PUBLIC_API_KEY"


_CHILD_SLOT_HEARTBEAT_SECONDS = float(
    os.getenv("ALK_RUNNER_SLOT_HEARTBEAT_SECONDS", "20")
)

# Offload serialized StartRunnerJob payloads above this byte threshold to
# private object storage so Temporal history stays well under its 2 MB
# payload limit on large or text-heavy dataset runs.
_DEFAULT_INLINE_JOB_JSON_MAX_BYTES = 256 * 1024
_HOSTED_RUNNER_JOB_STORAGE_PREFIX = "harness-bundles/hosted-runner-jobs/"


def _inline_job_json_max_bytes() -> int:
    raw = os.getenv("ALK_RUNNER_INLINE_JOB_JSON_MAX_BYTES")
    if raw is not None:
        try:
            return max(0, int(raw))
        except ValueError:
            pass
    return _DEFAULT_INLINE_JOB_JSON_MAX_BYTES


def _runner_job_storage_key(
    test_execution_id: str, job_id: str, payload_bytes: bytes
) -> str:
    digest = hashlib.sha256(payload_bytes).hexdigest()[:16]
    safe_exec = "".join(
        ch if ch.isalnum() or ch in ("-", "_") else "_"
        for ch in str(test_execution_id or "unknown")
    )
    safe_job = "".join(
        ch if ch.isalnum() or ch in ("-", "_") else "_" for ch in str(job_id or "job")
    )
    return f"{_HOSTED_RUNNER_JOB_STORAGE_PREFIX}{safe_exec}/{safe_job}-{digest}.json"


async def _encode_runner_job_payload(
    *,
    test_execution_id: str,
    job_id: str,
    job: dict[str, Any],
) -> tuple[str, str | None]:
    """Return ``(job_json, job_storage_key)``, offloading large payloads."""
    serialized = json.dumps(job)
    payload_bytes = serialized.encode("utf-8")
    if len(payload_bytes) <= _inline_job_json_max_bytes():
        return serialized, None

    from simulate.services.harness_storage import put_private

    storage_key = _runner_job_storage_key(test_execution_id, job_id, payload_bytes)
    await asyncio.to_thread(
        put_private,
        storage_key,
        payload_bytes,
        "application/json",
    )
    logger.info(
        "hosted_runner_job_payload_offloaded",
        job_id=job_id,
        test_execution_id=test_execution_id,
        payload_bytes=len(payload_bytes),
        storage_key=storage_key,
    )
    return "", storage_key


async def _load_runner_job_payload(input: RunHostedJobInput) -> dict[str, Any]:
    """Load the StartRunnerJob document from private storage or inline JSON."""
    if input.job_storage_key:
        if not input.job_storage_key.startswith(
            _HOSTED_RUNNER_JOB_STORAGE_PREFIX
        ) or ".." in input.job_storage_key.split("/"):
            raise ApplicationError(
                f"invalid hosted runner job storage key: {input.job_storage_key}",
                type="hosted_run_invalid_job_storage_key",
                non_retryable=True,
            )
        from simulate.services.harness_storage import read_private

        raw_bytes = await asyncio.to_thread(read_private, input.job_storage_key)
        parsed = json.loads(raw_bytes.decode("utf-8"))
    else:
        parsed = json.loads(input.job_json)
    if not isinstance(parsed, dict):
        raise ApplicationError(
            "hosted runner job payload must be a JSON object",
            type="hosted_run_invalid_job_payload",
            non_retryable=True,
        )
    return parsed


_T = TypeVar("_T")


async def _run_db(fn: Callable[..., _T], /, *args: Any, **kwargs: Any) -> _T:
    """Recycle the ORM connection and run ``fn`` on the query's own thread.

    ``close_old_connections()`` must fire INSIDE the worker
    executor thread that issues the query: Django connections are thread-local,
    so recycling from the async activity body heals the wrong thread and leaves
    the executor's stale (server-closed) handle in place.
    """

    def _call() -> _T:
        close_old_connections()
        try:
            return fn(*args, **kwargs)
        finally:
            close_old_connections()

    return await sync_to_async(_call, thread_sensitive=False)()


@activity.defn(name="build_runner_job")
async def build_runner_job(input: BuildRunnerJobInput) -> BuildRunnerJobOutput:
    from simulate.services.hosted_runner import (
        build_start_runner_job,
        child_run_seconds,
    )
    from simulate.temporal.constants import (
        HOSTED_RUNNER_CHAT_MODE,
        HOSTED_RUNNER_CHAT_TIMEOUT_SECONDS,
    )

    job = await _run_db(
        build_start_runner_job,
        test_execution_id=input.test_execution_id,
        run_test_id=input.run_test_id,
        scenario_ids=input.scenario_ids,
        mode=input.mode,
        call_execution_ids=list(input.call_execution_ids or []),
    )
    # "or {}" — an explicit "params": null must not crash child_run_seconds,
    # which indexes into params via .get().
    voice_params = (job.get("voice") or {}).get("params") or {}
    # Keyed on mode, matching the workflow's own branch (D15) — not on
    # whether params happen to be present, so the two decisions can't drift.
    run_seconds = (
        HOSTED_RUNNER_CHAT_TIMEOUT_SECONDS
        if job["mode"] == HOSTED_RUNNER_CHAT_MODE
        else child_run_seconds(voice_params)
    )
    job_json, job_storage_key = await _encode_runner_job_payload(
        test_execution_id=input.test_execution_id,
        job_id=job["job_id"],
        job=job,
    )
    return BuildRunnerJobOutput(
        job_id=job["job_id"],
        run_id=job["metadata"]["run_id"],
        mode=job["mode"],
        job_json=job_json,
        run_seconds=run_seconds,
        job_storage_key=job_storage_key,
    )


@activity.defn(name="run_hosted_sdk_job")
async def run_hosted_sdk_job(input: RunHostedJobInput) -> RunHostedJobOutput:
    """Spawn the SDK child, stream its status lines as heartbeats, await exit."""
    from simulate.temporal.constants import HOSTED_RUNNER_CHAT_MODE

    # Chat has no budget to derive, matching build_runner_job's own
    # chat/not-chat split; this activity never replays, so — unlike the
    # workflow — it is safe to refuse here, before any child slot or DID
    # lease is touched.
    has_budget = isinstance(input.run_seconds, (int, float)) and input.run_seconds > 0
    if input.mode != HOSTED_RUNNER_CHAT_MODE and not has_budget:
        raise ApplicationError(
            "this run was built by an older worker and carries no time "
            "budget; start it again",
            type="hosted_run_budget_missing",
            non_retryable=True,
        )
    job = await _load_runner_job_payload(input)
    # Refuse a secret_env ref that names a denied value before any child slot,
    # scratch dir or DID lease is taken. _child_environment and
    # _resolve_voice_secret_env repeat the check for their own callers.
    _refuse_denied_secret_env_sources(job)
    _sink_env_bindings(job)
    # Patched workflows admit via the global/per-org slot ledger before dispatch
    # and pass requeue_on_busy=True so a busy worker yields immediately instead
    # of burning this activity's start_to_close budget while another worker sits
    # idle. Legacy unpatched histories keep the local blocking wait.
    if input.requeue_on_busy:
        if not await _try_acquire_child_slot():
            return RunHostedJobOutput(
                phase="worker_busy",
                return_code=0,
                detail="worker_at_child_capacity",
            )
    else:
        await _acquire_child_slot()

    # SIP is the only mode that touches the DID pool (mirrors the native
    # _needs_phone gate). Lease before spawning, inject the slot into the job,
    # release in finally. Web/chat never lease.
    did_slot = None
    work_dir: str | None = None
    run_root: str | None = None
    proc: asyncio.subprocess.Process | None = None
    return_code: int | None = None
    last_slot_renew = time.monotonic()
    cleanup_offloaded = False
    _active_job_ids.add(input.job_id)
    try:
        # Scratch + run-root setup can fail (disk full, bad ALK_RUNNER_RUN_ROOT).
        # Keep it INSIDE the try so the finally still releases the child slot
        # rather than leaking it — otherwise repeated setup failures exhaust the
        # semaphore and every later job blocks forever. (Acquire stays outside so
        # a cancel mid-acquire can't over-release a slot it never took.)
        #
        # Scratch holds only job.json + status.jsonl; the run artifacts
        # (report/events/submission) go to a durable, absolute run root OUTSIDE the
        # scratch so a failed run leaves evidence (§9.2 preserve crash artifacts).
        work_dir = tempfile.mkdtemp(prefix=f"alk-runner-{input.job_id}-")
        run_root = os.path.join(_runs_base(), input.job_id)
        os.makedirs(run_root, exist_ok=True)
        job_path = os.path.join(work_dir, "job.json")
        status_path = os.path.join(work_dir, "status.jsonl")

        # Read originator up front so transient DID pool exhaustion on an
        # outbound originator run waits/retries cleanly before falling through
        # to the non-retryable configuration guard below.
        voice = job.get("voice") or {}
        # "or {}" throughout, incl. transport — an explicit "transport": null must
        # not raise AttributeError instead of falling through the guard.
        transport = (voice.get("agent_definition") or {}).get("transport") or {}
        originator = transport.get("inbound_call_originator")

        if input.mode == "voice_sip":
            telephony_provider = _job_telephony_provider(job)
            run_seconds = input.run_seconds if input.run_seconds is not None else 0
            # A non-default carrier's inbound run cannot fall back to the
            # SDK's own rule (see below), so it waits out a full pool like an
            # originator run instead of failing on the first busy check.
            carrier_inbound = (
                telephony_provider != _DEFAULT_TELEPHONY_PROVIDER
                and transport.get("kind") == "sip_inbound"
            )
            did_slot = await _acquire_did_slot_with_wait(
                input.job_id,
                run_seconds,
                originator=originator,
                provider=telephony_provider,
                wait=carrier_inbound,
            )
            if did_slot:
                _inject_did_slot(job, did_slot)
            elif carrier_inbound:
                # Without a slot the SDK provisions its own rule on the
                # worker's default inbound trunk, which belongs to the default
                # carrier. Refuse rather than run this carrier's call there.
                raise ApplicationError(
                    "Phone simulation on the "
                    f"{telephony_provider} carrier needs a leased number from "
                    "that carrier's pool but none was leased; check that "
                    "ALK_SIM_SLOT_LEASE_SCRIPT is configured on the runner "
                    "worker and that the carrier's pool has slots",
                    type="did_lease_required",
                    non_retryable=True,
                )
        # leased_did lives in metadata, not voice.params — the SDK splats
        # voice.params into a closed-kwarg function and a stray key raises TypeError.
        inbound_did = (job.get("metadata") or {}).get("leased_did")
        # A whitespace-only DID is not a phone number — treat it the
        # same as absent rather than letting it satisfy the guard.
        if isinstance(inbound_did, str) and not inbound_did.strip():
            inbound_did = None
        if originator and not inbound_did:
            raise ApplicationError(
                "Outbound simulation needs a leased phone number (DID) for the "
                f"{originator} originator but none was injected; check that "
                "ALK_SIM_SLOT_LEASE_SCRIPT is configured on the runner worker "
                "and that the leased pool slot carries a phone number",
                type="inbound_originator_requires_leased_did",
                non_retryable=True,
            )

        # A leased slot that names a routing rule but no room can never route
        # a call to the simulator; catch this before spawning, not only when
        # the child's dispatch check fails mid-run.
        kind = transport.get("kind")  # the same transport dict the DID guard reads
        rule = str(did_slot.get("dispatch_rule_name") or "").strip() if did_slot else ""
        room = str(did_slot.get("room_name") or "").strip() if did_slot else ""
        if did_slot and kind == "sip_inbound" and rule and not room:
            # A malformed lease is exactly the case this guard exists for, so
            # the id itself can be missing too — fall back rather than
            # rendering the literal "None" into an operator-facing message.
            slot_id = did_slot.get("slot_id") or did_slot.get("slot") or "<unknown>"
            raise ApplicationError(
                f"Leased phone-number slot {slot_id} names a routing rule "
                "but no room, so calls on it cannot reach the simulator; "
                "check the pool lease script output",
                type="leased_slot_requires_room",
                non_retryable=True,
            )

        with open(job_path, "w", encoding="utf-8") as handle:
            handle.write(json.dumps(job))

        python = os.getenv("ALK_RUNNER_PYTHON", "python")
        child_env = _child_environment(job)
        child_env.update(await _resolve_voice_secret_env(job))
        child_env.update(await _resolve_target_secret_env(job))
        child_env["FI_RUN_ROOT"] = run_root
        last: dict[str, Any] = {"phase": "pending"}
        return_code = 1

        if input.org_id:
            with contextlib.suppress(Exception):
                if activity.info().attempt > 1:
                    from simulate.services.hosted_runner_slots import (
                        renew_runner_slot,
                    )

                    await asyncio.to_thread(
                        renew_runner_slot, input.job_id, input.org_id
                    )
                    last_slot_renew = time.monotonic()

        proc = await asyncio.create_subprocess_exec(
            python,
            "-m",
            "fi.simulate.hosted.child_entrypoint",
            job_path,
            "--status-file",
            status_path,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT,
            env=child_env,
            cwd=work_dir,
        )

        async def _periodic_heartbeat() -> None:
            nonlocal last_slot_renew
            interval = max(1.0, float(_CHILD_SLOT_HEARTBEAT_SECONDS))
            while True:
                await asyncio.sleep(interval)
                activity.heartbeat(last.get("phase", "running"))
                if input.org_id and time.monotonic() - last_slot_renew >= 30.0:
                    from simulate.services.hosted_runner_slots import (
                        renew_runner_slot,
                    )

                    with contextlib.suppress(Exception):
                        await asyncio.to_thread(
                            renew_runner_slot, input.job_id, input.org_id
                        )
                    last_slot_renew = time.monotonic()

        hb_task = asyncio.create_task(_periodic_heartbeat())
        try:
            assert proc.stdout is not None
            async for raw in proc.stdout:
                line = raw.decode("utf-8", "replace").strip()
                if not line:
                    continue
                parsed = _parse_status_line(line)
                if parsed is not None:
                    last = parsed
                    activity.heartbeat(parsed.get("phase"))
                    if input.org_id and time.monotonic() - last_slot_renew >= 30.0:
                        from simulate.services.hosted_runner_slots import (
                            renew_runner_slot,
                        )

                        await asyncio.to_thread(
                            renew_runner_slot, input.job_id, input.org_id
                        )
                        last_slot_renew = time.monotonic()
                else:
                    # Surface the SDK child's engine logs + tracebacks (stderr is
                    # merged into stdout). These were previously dropped, hiding
                    # why a run produced no turns / failed. Truncate for sanity.
                    activity.logger.info(
                        "alk_child[%s] %s",
                        input.job_id[:8],
                        _without_url_secrets(job, line)[:2000],
                    )
            return_code = await proc.wait()
        except asyncio.CancelledError:
            await _terminate(proc)
            raise
        finally:
            hb_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await hb_task
            # Remove both scratch and run-root artifacts on a clean exit so
            # finished runs do not accumulate on the shared runner disk.
            # On non-zero exit, keep the run root for diagnostics (bounded by
            # the retention sweeper below) and clean up scratch.
            if return_code == 0:
                shutil.rmtree(work_dir, ignore_errors=True)
                shutil.rmtree(run_root, ignore_errors=True)
            else:
                shutil.rmtree(work_dir, ignore_errors=True)
                activity.logger.warning(
                    f"hosted job {input.job_id} exited {return_code}; "
                    f"artifacts preserved at {run_root}"
                )
        cleanup_offloaded = True
    finally:
        # A typed raise above (the DID guard, or credential resolution) exits
        # before the child is ever spawned, so the inner try/finally's rmtree
        # (only reached once create_subprocess_exec succeeds) never runs and
        # the scratch dir leaks. `proc is None` here means exactly that: no
        # child was started, so nothing else could still be reading work_dir.
        if proc is None and work_dir is not None:
            shutil.rmtree(work_dir, ignore_errors=True)
            if run_root is not None:
                with contextlib.suppress(OSError):
                    os.rmdir(run_root)
        _active_job_ids.discard(input.job_id)
        exclude_ids = set(_active_job_ids)
        if proc is not None and return_code != 0:
            exclude_ids.add(input.job_id)
        with contextlib.suppress(Exception):
            await asyncio.to_thread(_sweep_run_roots, _runs_base(), exclude=exclude_ids)
        if did_slot is not None:
            await _release_did_slot(did_slot)
        if input.org_id:
            from simulate.services.hosted_runner_slots import release_runner_slot

            with contextlib.suppress(Exception):
                await asyncio.to_thread(release_runner_slot, input.job_id, input.org_id)
        if cleanup_offloaded and input.job_storage_key:
            from simulate.services.harness_storage import remove_private

            with contextlib.suppress(Exception):
                await asyncio.to_thread(remove_private, input.job_storage_key)
        _child_semaphore.release()

    return RunHostedJobOutput(
        phase=last.get("phase", "failed"),
        return_code=return_code,
        report_hash=last.get("report_hash"),
        submission_status=last.get("submission_status"),
        detail=_without_url_secrets(job, last.get("detail")),
    )


async def _try_acquire_child_slot(timeout: float = 0.05) -> bool:
    try:
        async with asyncio.timeout(timeout):
            await _child_semaphore.acquire()
        return True
    except TimeoutError:
        return False


async def _acquire_child_slot() -> None:
    while True:
        try:
            async with asyncio.timeout(_CHILD_SLOT_HEARTBEAT_SECONDS):
                await _child_semaphore.acquire()
            return
        except TimeoutError:
            activity.heartbeat("waiting_for_child_slot")


@activity.defn(name="acquire_hosted_runner_slot")
async def acquire_hosted_runner_slot(
    input: AcquireRunnerSlotInput,
) -> AcquireRunnerSlotOutput:
    from simulate.services.hosted_runner_slots import try_acquire_runner_slot

    admitted, reason = await asyncio.to_thread(
        try_acquire_runner_slot, input.job_id, input.org_id
    )
    if admitted:
        await _run_db(_record_status_reason, input.test_execution_id, None)
    else:
        await _run_db(
            _record_status_reason, input.test_execution_id, "waiting_for_capacity"
        )
    return AcquireRunnerSlotOutput(admitted=admitted, reason=reason)


@activity.defn(name="release_hosted_runner_slot")
async def release_hosted_runner_slot(input: ReleaseRunnerSlotInput) -> None:
    from simulate.services.hosted_runner_slots import release_runner_slot

    await asyncio.to_thread(release_runner_slot, input.job_id, input.org_id)


STATUS_REASON_KEY = "status_reason"


def _record_status_reason(execution_id: Any, reason: str | None) -> None:
    """Set or remove only execution_metadata["status_reason"], in one UPDATE."""
    from simulate.models.test_execution import TestExecution

    metadata = Func(
        F("execution_metadata"),
        template=(
            "(CASE WHEN jsonb_typeof(%(expressions)s) = 'object' "
            "THEN %(expressions)s ELSE '{}'::jsonb END)"
        ),
        output_field=JSONField(),
    )
    if reason:
        value = Func(
            metadata,
            Value([STATUS_REASON_KEY]),
            Value(reason, output_field=JSONField()),
            function="jsonb_set",
            output_field=JSONField(),
        )
    else:
        value = Func(
            metadata,
            Cast(Value(STATUS_REASON_KEY), TextField()),
            template="(%(expressions)s)",
            arg_joiner=" - ",
            output_field=JSONField(),
        )
    updated = TestExecution.no_workspace_objects.filter(id=execution_id).update(
        execution_metadata=value
    )
    if updated:
        from simulate.utils.websocket_notifications import (
            schedule_test_execution_update,
        )

        schedule_test_execution_update(execution_id)


@activity.defn(name="finalize_hosted_execution")
async def finalize_hosted_execution(input: FinalizeRunnerInput) -> str:
    """Advance the TestExecution to a terminal state.

    On a failed child the execution is marked FAILED directly; otherwise the
    status is driven by the ingestion + eval rollup (``monitor_test_execution_for_chat``),
    which we trigger here so it settles even if the last PATCH already fired.
    """
    from simulate.models.test_execution import CallExecution, TestExecution
    from simulate.services.alk_simulate_ingestion import (
        PLATFORM_RESULT_SINKS,
        RESULT_SINK_KEY,
        SDK_RESULT_SINK,
    )

    def _is_sdk_sink_execution(execution: TestExecution | None) -> bool:
        if execution is None:
            return False
        metadata = execution.execution_metadata
        return isinstance(metadata, dict) and metadata.get(RESULT_SINK_KEY) == (
            SDK_RESULT_SINK
        )

    def _runner_owned_calls(execution_id, *, statuses, sdk_sink: bool):
        qs = CallExecution.objects.filter(
            test_execution_id=execution_id,
            status__in=statuses,
            deleted=False,
        )
        if sdk_sink:
            # On an SDK-started execution, a hosted-runner job only owns calls
            # explicitly handed over to the platform; never sweep the SDK's own
            # in-flight calls.
            qs = qs.filter(
                **{f"call_metadata__{RESULT_SINK_KEY}__in": PLATFORM_RESULT_SINKS}
            )
        return qs

    if input.job_phase == "completed":
        from simulate.tasks.chat_sim import monitor_test_execution_for_chat

        def _fail_unsettled_ongoing() -> None:
            # A completed child means every result had its chance to land. A row
            # still ONGOING started its call but never got a result (a lost
            # result PATCH) — fail it so it can't display "ongoing" forever.
            # PENDING rows (never started — e.g. an over-provisioned batch) are
            # left untouched, unchanged from before this transition existed.
            execution = (
                TestExecution.no_workspace_objects.filter(id=input.test_execution_id)
                .only("execution_metadata")
                .first()
            )
            _runner_owned_calls(
                input.test_execution_id,
                statuses=[CallExecution.CallStatus.ONGOING],
                sdk_sink=_is_sdk_sink_execution(execution),
            ).update(
                status=CallExecution.CallStatus.FAILED,
                completed_at=timezone.now(),
            )
            _record_status_reason(input.test_execution_id, None)

        await _run_db(_fail_unsettled_ongoing)
        await _run_db(monitor_test_execution_for_chat, input.test_execution_id)
        return "rolled_up"

    def _mark_terminal() -> str:
        execution = TestExecution.no_workspace_objects.get(id=input.test_execution_id)
        sdk_sink = _is_sdk_sink_execution(execution)
        open_statuses = [
            CallExecution.CallStatus.PENDING,
            CallExecution.CallStatus.ONGOING,
        ]
        if input.job_phase == "cancelled":
            _runner_owned_calls(
                execution.id,
                statuses=open_statuses,
                sdk_sink=sdk_sink,
            ).update(
                status=CallExecution.CallStatus.CANCELLED,
                completed_at=timezone.now(),
            )
            if (
                sdk_sink
                and CallExecution.objects.filter(
                    test_execution=execution,
                    status__in=open_statuses,
                    deleted=False,
                ).exists()
            ):
                return "cancelled"
            execution.status = TestExecution.ExecutionStatus.CANCELLED
            execution.save(update_fields=["status"])
            _record_status_reason(execution.id, input.status_reason or "stopped")
            return "cancelled"
        # A run already scoring is not turned failed by a failed runner
        # child: its finished calls are being graded, and the settle ends it.
        scoring = execution.status == TestExecution.ExecutionStatus.EVALUATING
        if execution.status not in (
            TestExecution.ExecutionStatus.COMPLETED,
            TestExecution.ExecutionStatus.CANCELLED,
        ):
            # The child is gone, so no result can land on a call it left
            # open. A scoring run can hold such calls too (an eval rerun of a
            # finished call moves a run still in transport into scoring), and
            # nothing would ever end the run while they stay open.
            _runner_owned_calls(
                execution.id,
                statuses=open_statuses,
                sdk_sink=sdk_sink,
            ).update(
                status=CallExecution.CallStatus.FAILED,
                completed_at=timezone.now(),
            )
        has_sdk_in_flight = (
            sdk_sink
            and CallExecution.objects.filter(
                test_execution=execution,
                status__in=open_statuses,
                deleted=False,
            ).exists()
        )
        if not has_sdk_in_flight and execution.status not in (
            TestExecution.ExecutionStatus.COMPLETED,
            TestExecution.ExecutionStatus.CANCELLED,
            TestExecution.ExecutionStatus.EVALUATING,
        ):
            execution.status = TestExecution.ExecutionStatus.FAILED
            execution.save(update_fields=["status"])
            _record_status_reason(execution.id, input.status_reason)
        if scoring:
            from simulate.services.scoring_status import settle_run

            # Its scoring may be closed already, with those calls the only
            # thing still holding it.
            settle_run(execution.id)
        return "failed"

    return await _run_db(_mark_terminal)


def _runs_base() -> str:
    return os.getenv("ALK_RUNNER_RUN_ROOT") or os.path.join(
        tempfile.gettempdir(), "alk-runner-runs"
    )


def _dir_tree_size_and_mtime(path: str) -> tuple[int, float]:
    """Return ``(total_bytes, newest_mtime)`` for a directory tree without following symlinks."""
    total_bytes = 0
    try:
        newest_mtime = os.lstat(path).st_mtime
    except OSError:
        return 0, 0.0
    for root, dirs, files in os.walk(path, followlinks=False):
        for name in dirs:
            entry_path = os.path.join(root, name)
            try:
                st = os.lstat(entry_path)
                if st.st_mtime > newest_mtime:
                    newest_mtime = st.st_mtime
            except OSError:
                continue
        for name in files:
            entry_path = os.path.join(root, name)
            try:
                st = os.lstat(entry_path)
                total_bytes += st.st_size
                if st.st_mtime > newest_mtime:
                    newest_mtime = st.st_mtime
            except OSError:
                continue
    return total_bytes, newest_mtime


def _sweep_run_roots(
    base_dir: str,
    *,
    exclude: set[str] | None = None,
    now: float | None = None,
    max_age_seconds: float | None = None,
    max_bytes: int | None = None,
    max_dirs: int | None = None,
) -> int:
    """Enforce age, count, and total-byte bounds on preserved run roots.

    Active job directories passed in ``exclude`` are never removed.
    Returns the number of directories deleted.
    """
    if not os.path.isdir(base_dir):
        return 0

    excluded = exclude or set()
    now_ts = time.time() if now is None else now
    age_limit = (
        _FAILED_RUN_RETENTION_SECONDS if max_age_seconds is None else max_age_seconds
    )
    byte_limit = _FAILED_RUN_MAX_BYTES if max_bytes is None else max_bytes
    dir_limit = _FAILED_RUN_MAX_DIRS if max_dirs is None else max_dirs

    removed = 0
    retained: list[tuple[float, int, str]] = []
    try:
        entries = list(os.scandir(base_dir))
    except OSError:
        return 0

    for entry in entries:
        if entry.name in excluded:
            continue
        try:
            if entry.is_symlink() or not entry.is_dir(follow_symlinks=False):
                continue
        except OSError:
            continue
        size_bytes, mtime = _dir_tree_size_and_mtime(entry.path)
        if age_limit >= 0 and (now_ts - mtime) > age_limit:
            shutil.rmtree(entry.path, ignore_errors=True)
            removed += 1
        else:
            retained.append((mtime, size_bytes, entry.path))

    # Evict oldest directories first until both count and byte budgets are satisfied.
    retained.sort(key=lambda item: item[0])
    total_bytes = sum(item[1] for item in retained)
    while retained and (
        (dir_limit >= 0 and len(retained) > dir_limit)
        or (byte_limit >= 0 and total_bytes > byte_limit)
    ):
        _mtime, size_bytes, path = retained.pop(0)
        shutil.rmtree(path, ignore_errors=True)
        total_bytes -= size_bytes
        removed += 1

    return removed


# Worker env names the child inherits. Everything else in the worker env is
# dropped. Each entry cites where agent-learning-kit (fc38bf93f, paths relative
# to its src/ tree) reads the name, or "runtime" for interpreter, locale, CA
# and proxy basics. Names the runner sets itself (FI_*, LIVEKIT_API_KEY,
# LIVEKIT_API_SECRET, LIVEKIT_INBOUND_DID, VAPI_API_KEY, RETELL_API_KEY,
# ALK_RUNNER_TARGET_API_KEY) are overlaid after filtering and are not listed.
# Google Cloud identity and project names (GOOGLE_APPLICATION_CREDENTIALS,
# GOOGLE_CLOUD_PROJECT, VERTEX_PROJECT, GOOGLE_CLOUD_LOCATION, VERTEX_LOCATION)
# are left out on purpose: the worker's own cloud identity does not reach the
# child. Gemini voices use GEMINI_API_KEY / GOOGLE_API_KEY, or a separate
# simulator-speech credential the runner sets from the HOSTED_SIMULATOR_*
# names (_SIMULATOR_GOOGLE_ENV_OVERLAY).
_CHILD_ENV_ALLOW_EXACT = frozenset(
    {
        # runtime: interpreter lookup and import path
        "PATH",
        "PYTHONPATH",
        # runtime: interpreter output, encoding and hygiene knobs
        "PYTHONUNBUFFERED",
        "PYTHONIOENCODING",
        "PYTHONUTF8",
        "PYTHONHASHSEED",
        "PYTHONDONTWRITEBYTECODE",
        # runtime: locale (other LC_* names via _CHILD_ENV_ALLOW_PREFIXES)
        "LANG",
        "LC_ALL",
        # runtime: home, temp dir and time zone
        "HOME",
        "TMPDIR",
        "TZ",
        # runtime: CA bundles
        "SSL_CERT_FILE",
        "SSL_CERT_DIR",
        "REQUESTS_CA_BUNDLE",
        # runtime: proxies, both spellings
        "HTTP_PROXY",
        "HTTPS_PROXY",
        "NO_PROXY",
        "ALL_PROXY",
        "http_proxy",
        "https_proxy",
        "no_proxy",
        "all_proxy",
        # fi/simulate/endpoints/actor_sources.py:37,57;
        # fi/simulate/hosted/targets.py:41
        "ALK_UNSAFE_INPROCESS_CODE_ACTORS",
        # fi/simulate/simulation/livekit_models.py:69
        "OPENAI_API_KEY",
        # fi/simulate/simulation/livekit_models.py:70
        "OPENAI_BASE_URL",
        # fi/simulate/simulation/livekit_models.py:63
        "SIMULATOR_LLM_API_KEY",
        # fi/simulate/simulation/livekit_models.py:64-67
        "SIMULATOR_LLM_BASE_URL",
        # fi/simulate/simulation/livekit_models.py:75-77
        "SIMULATOR_LLM_API_KEY_HEADER",
        # fi/simulate/simulation/livekit_models.py:341
        "SIMULATOR_LLM_THINKING",
        # fi/simulate/simulation/livekit_models.py:462-466
        "SIMULATOR_LLM_FALLBACK_MODELS",
        # fi/agentcc.py:57
        "AGENTCC_API_KEY",
        # fi/agentcc.py:60
        "AGENTCC_BASE_URL",
        # fi/simulate/simulation/livekit_models.py:120
        "DEEPGRAM_API_KEY",
        # fi/simulate/simulation/livekit_models.py:137
        "CARTESIA_API_KEY",
        # fi/simulate/simulation/livekit_models.py:98
        "ELEVEN_API_KEY",
        "ELEVENLABS_API_KEY",
        # fi/simulate/simulation/livekit_models.py:247
        "GEMINI_API_KEY",
        "GOOGLE_API_KEY",
        # fi/simulate/simulation/engines/livekit.py:586
        "ALK_VOICE_MAX_CASE_CONCURRENCY",
        # fi/simulate/simulation/engines/livekit.py, caller barge-in selection
        # (a fraction of calls; "0" turns optional interruptions off)
        "HARNESS_CALLER_BARGE_IN_RATE",
        # fi/simulate/simulation/engines/livekit.py:5999
        "LIVEKIT_INBOUND_TRUNK_ID",
        # fi/simulate/endpoints/vapi.py:86
        "VAPI_ASSISTANT_ID",
        # fi/simulate/endpoints/vapi.py:87
        "VAPI_PHONE_NUMBER_ID",
        # fi/simulate/endpoints/vapi.py:101
        "VAPI_PUBLIC_API_KEY",
        # fi/simulate/endpoints/vapi.py:76
        "VAPI_API_BASE_URL",
        # fi/simulate/endpoints/retell.py:171
        "RETELL_API_BASE_URL",
    }
)
_CHILD_ENV_ALLOW_PREFIXES = (
    # runtime: locale categories (LC_CTYPE, LC_MESSAGES, ...)
    "LC_",
)


def _is_child_env_allowed(key: str) -> bool:
    return key in _CHILD_ENV_ALLOW_EXACT or key.startswith(_CHILD_ENV_ALLOW_PREFIXES)


# Worker env names the DID lease helper may see: interpreter, TLS/proxy, and
# runtime basics, plus the lease-store paths it reads. The helper
# ($ALK_SIM_SLOT_LEASE_SCRIPT) does not read LiveKit, carrier, or admin
# credentials from this environment, so none are forwarded. A test pins the
# list here.
_DID_LEASE_ENV_ALLOW_EXACT = frozenset(
    {
        "PATH",
        "PYTHONPATH",
        "PYTHONUNBUFFERED",
        "PYTHONIOENCODING",
        "PYTHONUTF8",
        "PYTHONHASHSEED",
        "PYTHONDONTWRITEBYTECODE",
        "LANG",
        "LC_ALL",
        "HOME",
        "TMPDIR",
        "TZ",
        "SSL_CERT_FILE",
        "SSL_CERT_DIR",
        "REQUESTS_CA_BUNDLE",
        "HTTP_PROXY",
        "HTTPS_PROXY",
        "NO_PROXY",
        "ALL_PROXY",
        "http_proxy",
        "https_proxy",
        "no_proxy",
        "all_proxy",
        "SIM_SLOT_LEASE_STORE",
        # Lease store of the Telnyx pool. The helper reads carrier API keys
        # from its own configuration, never from this environment.
        "SIM_SLOT_LEASE_STORE_TELNYX",
    }
)


def _did_lease_environment() -> dict[str, str]:
    """Build the DID lease helper's environment from an allowlist of worker
    names, so the helper never inherits the worker's admin tokens or other
    credentials."""
    return {
        k: v
        for k, v in os.environ.items()
        if k in _DID_LEASE_ENV_ALLOW_EXACT or k.startswith(_CHILD_ENV_ALLOW_PREFIXES)
    }


# (worker name, child name) pairs the runner overlays after filtering. They
# carry a credential limited to simulator speech (Gemini TTS in Vertex mode),
# never the platform key: the worker's own GOOGLE_* values are not a fallback,
# and the HOSTED_SIMULATOR_* names themselves stay off the allowlist.
# docker-compose.distributed.yml sets them on worker-simulation-runner (its
# defaults are the runner's own Google settings, an operator choice made in
# that file, not here) and deploy/env-reference.toml documents them; a runner
# whose simulator uses Vertex or Google speech without them fails its calls.
# While those defaults leave the child with the runner's own credential,
# _warn_if_simulator_google_shared logs that once per process.
_SIMULATOR_GOOGLE_ENV_OVERLAY = (
    (
        "HOSTED_SIMULATOR_GOOGLE_APPLICATION_CREDENTIALS",
        "GOOGLE_APPLICATION_CREDENTIALS",
    ),
    ("HOSTED_SIMULATOR_GOOGLE_CLOUD_PROJECT", "GOOGLE_CLOUD_PROJECT"),
    ("HOSTED_SIMULATOR_GOOGLE_CLOUD_LOCATION", "GOOGLE_CLOUD_LOCATION"),
    ("HOSTED_SIMULATOR_GOOGLE_GENAI_USE_VERTEXAI", "GOOGLE_GENAI_USE_VERTEXAI"),
)

# Records that the shared-credential warning has been logged, so a process
# logs it at most once however many children it starts.
_SIMULATOR_GOOGLE_SHARED_WARNING = {"logged": False}


def _credential_file_digest(path: str) -> str | None:
    """sha256 of a credential file's bytes, or None when it cannot be read or
    is empty. An empty file (the Compose /dev/null mount when no Google
    credential is configured) is no credential, so it never counts as shared.
    The OSError is dropped unlogged: its text carries the path."""
    try:
        with open(path, "rb") as handle:
            content = handle.read()
    except OSError:
        return None
    if not content:
        return None
    return hashlib.sha256(content).hexdigest()


def _warn_if_simulator_google_shared(worker_env: dict[str, str]) -> None:
    """Log once per process when the child would get the runner's own Google
    credential: both credential names are set and their files hold the same
    bytes. GOOGLE_CLOUD_PROJECT joins the shared list when the two project
    values are also equal and non-empty. The log carries setting NAMES only,
    never a path, file content, digest or project id. The runner's own
    GOOGLE_* values are read here for this comparison only, never copied."""
    if _SIMULATOR_GOOGLE_SHARED_WARNING["logged"]:
        return
    simulator_path = worker_env.get("HOSTED_SIMULATOR_GOOGLE_APPLICATION_CREDENTIALS")
    runner_path = worker_env.get("GOOGLE_APPLICATION_CREDENTIALS")
    if not simulator_path or not runner_path:
        return
    simulator_digest = _credential_file_digest(simulator_path)
    if simulator_digest is None:
        return
    if simulator_digest != _credential_file_digest(runner_path):
        return
    shared = ["GOOGLE_APPLICATION_CREDENTIALS"]
    simulator_project = worker_env.get("HOSTED_SIMULATOR_GOOGLE_CLOUD_PROJECT")
    runner_project = worker_env.get("GOOGLE_CLOUD_PROJECT")
    if simulator_project and simulator_project == runner_project:
        shared.append("GOOGLE_CLOUD_PROJECT")
    _SIMULATOR_GOOGLE_SHARED_WARNING["logged"] = True
    logger.warning(
        "hosted_simulator_google_credentials_shared",
        shared_settings=shared,
        detail=(
            "The simulated caller uses the runner's own Google credential. "
            "Separation needs HOSTED_SIMULATOR_GOOGLE_APPLICATION_CREDENTIALS "
            "(and HOSTED_SIMULATOR_GOOGLE_CLOUD_PROJECT) set to a credential "
            "distinct from the runner's."
        ),
    )


# Backend-only names. The child never inherits these (none is on the allowlist
# above); this list is what _refuse_denied_secret_env_sources checks, so a
# secret_env ref cannot hand one of them to the child by name either.
_CHILD_ENV_DENY_EXACT = frozenset(
    {
        "INTERNAL_API_SECRET",
        "SECRET_KEY",
        "DJANGO_SECRET_KEY",
        "DATABASE_URL",
        "PGPASSWORD",
        # Worker-side runner values. The child only ever receives a target key
        # resolved from the customer's ProviderCredentials and a submit secret
        # set from the sink ref, both overlaid after filtering.
        "ALK_RUNNER_TARGET_API_KEY",
        "ALK_RUNNER_INTERNAL_SECRET",
        "FI_INTERNAL_SUBMIT_SECRET",
        # Database and ClickHouse logins. The child talks to the platform only
        # through the ingestion API, never to a store directly.
        "PG_PASSWORD",
        "PG_USER",
        "CH_PASSWORD",
        "CH_USERNAME",
        "CH25_PASSWORD",
        "CH25_USER",
        "PROPERTY_CATALOG_CH_PASSWORD",
        # Backend encryption key and object-store keys the child never uses.
        "INTEGRATION_ENCRYPTION_KEY",
        "S3_SECRET_KEY",
        "GCS_HMAC_SECRET_KEY",
        "MINIO_ROOT_PASSWORD",
        # Gateway admin/internal/webhook/harness secrets. Exact names on
        # purpose: the child's own gateway values (AGENTCC_API_KEY,
        # AGENTCC_BASE_URL) are on the allowlist, so no AGENTCC_ prefix.
        "AGENTCC_INTERNAL_API_KEY",
        "AGENTCC_ADMIN_TOKEN",
        "AGENTCC_ADMIN_TOKEN_PREVIOUS",
        "AGENTCC_WEBHOOK_SECRET",
        "AGENTCC_HARNESS_API_KEY",
        # Channel-layer broker URL (carries its credentials).
        "CHANNEL_REDIS_URL",
        # An org-bound platform API key pair (and the SDK's alias names for
        # it). If the child had it, its sink would send it instead of the
        # job's internal submit secret. Refused as a secret_env source only:
        # a sink ref with purpose api_key/secret_key is still overlaid after
        # filtering (_SINK_ENV_BY_PURPOSE).
        "FI_API_KEY",
        "FI_SECRET_KEY",
        "FUTURE_AGI_API_KEY",
        "FUTURE_AGI_SECRET_KEY",
        "AGENT_LEARNING_API_KEY",
        "AGENT_LEARNING_SECRET_KEY",
    }
)
_CHILD_ENV_DENY_PREFIXES = (
    # Database, workflow, task-broker, cache, ClickHouse and channel-layer
    # settings: backend-only connection details and logins.
    "POSTGRES_",
    "PGBOUNCER_",
    "PG_",
    "TEMPORAL_",
    "CELERY_",
    "RABBITMQ_",
    "REDIS_",
    "CLICKHOUSE_",
    "CH_",
    "CHANNEL_",
    # SQL workbench store logins.
    "SQL_WORKBENCH_",
)


def _is_backend_only_secret(key: str) -> bool:
    return key in _CHILD_ENV_DENY_EXACT or key.startswith(_CHILD_ENV_DENY_PREFIXES)


def _secret_env_ref_keys(job: dict[str, Any]) -> set[str]:
    """Every env-var NAME any secret ref in this job claims to supply.

    WHY: an unresolved ref must yield NO value — never whatever the worker
    process happens to already have under that name — so these names are
    scrubbed from the inherited copy before the resolved values are overlaid.
    """
    keys: set[str] = set()
    for ref in (job.get("metadata") or {}).get("secret_env") or []:
        if ref.get("key"):
            keys.add(str(ref["key"]))
    for ref in ((job.get("sink") or {}).get("secret_refs") or {}).values():
        if ref.get("key"):
            keys.add(str(ref["key"]))
    target = (job.get("spec") or {}).get("target") or {}
    for ref in (target.get("secret_refs") or {}).values():
        if ref.get("key"):
            keys.add(str(ref["key"]))
    return keys


def _child_environment(job: dict[str, Any]) -> dict[str, str]:
    """Build the SDK child's environment from an allowlist of worker names.

    The child starts from only the worker env names on _CHILD_ENV_ALLOW_EXACT
    or matching _CHILD_ENV_ALLOW_PREFIXES: runtime basics (PATH, locale, CA
    bundles, proxies) plus the provider and operator names agent-learning-kit
    reads on the hosted path. Every other worker name is dropped, and one info
    line records only how many names were dropped and kept, never a name or a
    value. Values the runner resolves itself (the sink secret, FI_BASE_URL,
    FI_RUN_TEST_ID, FI_TEST_EXECUTION_ID, the leased DID, and in
    run_hosted_sdk_job the voice and target secret refs and FI_RUN_ROOT) are
    overlaid after filtering, so they do not need to be on the allowlist.

    The simulator-speech Google names (GOOGLE_APPLICATION_CREDENTIALS,
    GOOGLE_CLOUD_PROJECT, GOOGLE_CLOUD_LOCATION, GOOGLE_GENAI_USE_VERTEXAI) are
    overlaid the same way, each only from its non-empty HOSTED_SIMULATOR_*
    worker name in _SIMULATOR_GOOGLE_ENV_OVERLAY, with a relative credentials
    path made absolute. The worker's own GOOGLE_* values are never used in
    their place, and the HOSTED_SIMULATOR_* names are not passed on. The
    worker's GOOGLE_APPLICATION_CREDENTIALS and GOOGLE_CLOUD_PROJECT are read
    only by _warn_if_simulator_google_shared, which logs once per process,
    by setting name only, when the child's credential is the worker's own.

    The allowlist covers what agent-learning-kit itself reads. A callable chat
    target is the operator's own module, imported inside the child; its
    environment needs are not covered here, and operators must not rely on it
    inheriting anything from the worker env.
    """
    # A secret_env ref that would read a denied name from the worker is
    # refused before anything is copied or resolved.
    _refuse_denied_secret_env_sources(job)
    sink_bindings = _sink_env_bindings(job)
    worker_env = dict(os.environ)
    env = {k: v for k, v in worker_env.items() if _is_child_env_allowed(k)}
    # Counts only: never log a name or a value from the worker env.
    logger.info(
        "hosted_runner_child_env_filtered",
        dropped=len(worker_env) - len(env),
        kept=len(env),
    )
    # Customer-provider API keys by exact name, derived from the profile table
    # used by the customer-key raise in _resolve_voice_secret_env. None of them
    # is on the allowlist, so this pop is a second guard: a job's own
    # provider key reaches the child only through the provider_credentials
    # overlay applied after _child_environment returns (run_hosted_sdk_job:
    # child_env.update(...)), which reads its own source, not this dict.
    # LiveKit's api_key_env is None, so it never joins this set; its system
    # runtime values reach the child only through the job's secret_env refs.
    for name in _customer_provider_env_keys():
        env.pop(name, None)
    if is_cloud_env(getattr(settings, "CLOUD_DEPLOYMENT", "") or ""):
        env.pop("VAPI_PUBLIC_API_KEY", None)
    # A job-declared secret ref (provider key, sink/target secret) must never
    # be satisfied by simply inheriting the worker's own value for that name —
    # pop it here so only a successful resolution (below, or the metadata
    # overlay in run_hosted_sdk_job) can put it back.
    for name in _secret_env_ref_keys(job):
        env.pop(name, None)
    sink = job.get("sink") or {}
    if sink.get("api_url"):
        env["FI_BASE_URL"] = str(sink["api_url"])
    if sink.get("run_test_id"):
        env["FI_RUN_TEST_ID"] = str(sink["run_test_id"])
    if sink.get("test_execution_id"):
        env["FI_TEST_EXECUTION_ID"] = str(sink["test_execution_id"])

    # Simulator-speech credential: set only from the dedicated worker names,
    # never from the worker's own GOOGLE_* values (dropped by the filter).
    # Those are read here only to warn (once) when both name the same
    # credential, Compose's default fallback; they are never copied.
    _warn_if_simulator_google_shared(worker_env)
    for source_name, child_name in _SIMULATOR_GOOGLE_ENV_OVERLAY:
        value = worker_env.get(source_name)
        if not value:
            continue
        if child_name == "GOOGLE_APPLICATION_CREDENTIALS":
            value = os.path.abspath(value)
        env[child_name] = value

    for source, dest in sink_bindings:
        value = worker_env.get(source)
        if not value:
            continue
        if source == "INTERNAL_API_SECRET" and dest == "FI_INTERNAL_SUBMIT_SECRET":
            exec_id = sink.get("test_execution_id")
            org_id = job.get("organization_id") or (job.get("metadata") or {}).get(
                "organization_id"
            )
            if not exec_id or not org_id:
                continue
            from simulate.authentication import mint_execution_submit_token

            value = mint_execution_submit_token(exec_id, org_id, secret=value)
        env[dest] = value

    # Target refs are checked here, before any child is spawned, but resolved
    # only by _resolve_target_secret_env (it reads the database, so it runs off
    # the event loop); an accepted ref's name was already removed above.
    _target_secret_refs(job)

    # The DID is allocated after the job is built, so it cannot ride the
    # normal metadata.secret_env path. The SDK's inbound originator reads this
    # exact env var when it asks Vapi to dial the leased simulator number.
    # Read from metadata (never voice.params — the SDK splats params as kwargs).
    inbound_did = (job.get("metadata") or {}).get("leased_did")
    env.pop("LIVEKIT_INBOUND_DID", None)
    if inbound_did:
        env["LIVEKIT_INBOUND_DID"] = str(inbound_did)
    return env


def _target_secret_refs(job: dict[str, Any]) -> list[dict[str, Any]]:
    """The job target's secret refs, refusing any not backed by
    provider_credentials.

    A target key is always the customer's own credential for their endpoint.
    A ref with any other manager (``env`` included) would resolve to a value
    from the worker process instead, so it is refused outright rather than
    skipped, and the worker environment is never read for it.
    """
    target = (job.get("spec") or {}).get("target") or {}
    refs = list((target.get("secret_refs") or {}).values())
    for ref in refs:
        manager = ref.get("manager")
        if manager != "provider_credentials":
            raise ApplicationError(
                f"target secret ref {ref.get('key')!r} uses manager "
                f"{manager!r}; target secrets resolve only via "
                "provider_credentials",
                type="target_secret_ref_refused",
                non_retryable=True,
            )
    return refs


def _refuse_denied_secret_env_sources(job: dict[str, Any]) -> None:
    """Refuse any ``metadata.secret_env`` ref that would read a denied name.

    A provider_credentials ref reads only its own credential row. Every other
    manager (env passthrough, setting, or one added later) reads the worker's
    own environment or settings, so a ref whose key, source or setting is a
    denied name or prefix would hand the child a backend-only value that
    _child_environment never inherits. A setting ref must also name a setting on
    _SECRET_ENV_SETTING_NAMES, because other settings (DATABASES, CACHES,
    CLICKHOUSE, ...) hold backend logins under names no denylist covers. Any
    other ref (manager "env", missing or unknown) is an env passthrough and
    must name a worker env var on _SECRET_ENV_PASSTHROUGH_NAMES, because the
    worker env holds cloud and store logins under names no denylist covers
    either. The whole list is checked before any ref resolves, and the named
    value is never read.
    """
    for ref in (job.get("metadata") or {}).get("secret_env") or []:
        if ref.get("manager") == "provider_credentials":
            continue
        for attr in ("key", "source", "setting"):
            name = ref.get(attr)
            if name and _is_backend_only_secret(str(name)):
                raise ApplicationError(
                    f"secret_env ref {attr} {str(name)!r} names a backend-only "
                    "value the child may not receive",
                    type="secret_env_source_refused",
                    non_retryable=True,
                )
        if ref.get("manager") == "setting":
            _refuse_unlisted_secret_env_setting(ref)
        else:
            _refuse_unlisted_secret_env_passthrough(ref)


# The backend emits no manager:"setting" secret_env refs. The only settings
# such a ref may read are the system LiveKit runtime credentials, which the job
# builder already passes to the child as env refs
# (simulate.services.hosted_runner._voice_livekit_runtime). Exact names only.
_SECRET_ENV_SETTING_NAMES = frozenset({"LIVEKIT_API_KEY", "LIVEKIT_API_SECRET"})

# The only worker env vars an env-passthrough secret_env ref may read: the
# system LiveKit runtime credentials the job builder emits as env refs
# (simulate.services.hosted_runner._voice_livekit_runtime). The same exact
# names as the setting allowlist. Customer provider keys are not listed; a ref
# for one is left to the customer-key rule in _resolve_voice_secret_env.
_SECRET_ENV_PASSTHROUGH_NAMES = _SECRET_ENV_SETTING_NAMES


def _refuse_unlisted_secret_env_setting(ref: dict[str, Any]) -> None:
    """Refuse a manager:"setting" ref whose setting is not on the allowlist.

    A ref for a customer provider key is left to the customer-key rule in
    _resolve_voice_secret_env, which refuses it before any setting is read.
    """
    if _is_customer_provider_env_key(str(ref.get("key") or "")):
        return
    name = ref.get("setting")
    if isinstance(name, str) and name in _SECRET_ENV_SETTING_NAMES:
        return
    label = repr(name) if isinstance(name, str) else type(name).__name__
    raise ApplicationError(
        f"secret_env ref setting {label} is not a setting the child may receive",
        type="secret_env_source_refused",
        non_retryable=True,
    )


def _refuse_unlisted_secret_env_passthrough(ref: dict[str, Any]) -> None:
    """Refuse an env-passthrough ref whose source is not on the allowlist.

    The name checked is the one the env-passthrough branch of
    _resolve_voice_secret_env reads: ``source``, or ``key`` when no source is
    given. A ref for a customer provider key is left to the customer-key rule
    there, which refuses it before any worker env var is read.
    """
    if _is_customer_provider_env_key(str(ref.get("key") or "")):
        return
    name = ref.get("source") or ref.get("key")
    if isinstance(name, str) and name in _SECRET_ENV_PASSTHROUGH_NAMES:
        return
    label = repr(name) if isinstance(name, str) else type(name).__name__
    raise ApplicationError(
        f"secret_env ref source {label} is not a worker env var the child may receive",
        type="secret_env_source_refused",
        non_retryable=True,
    )


async def _resolve_target_secret_env(job: dict[str, Any]) -> dict[str, str]:
    """Resolve the job target's provider_credentials refs into child env vars.

    Goes through ``_resolve_provider_credential``, so a missing credential row
    or an empty stored key fails the job instead of falling back to any value
    in the worker environment. Each row must also belong to the job's
    organization (``metadata.organization_id``); a job without one cannot be
    checked and is refused. The row's agent must still have the endpoint the
    target was built for (``spec.target.config.url``).
    """
    refs = _target_secret_refs(job)
    if not refs:
        return {}
    organization_id = str((job.get("metadata") or {}).get("organization_id") or "")
    if not organization_id:
        raise ApplicationError(
            "job has target secret refs but no metadata.organization_id, so "
            "the target credential's owner cannot be checked",
            type="target_credential_scope_refused",
            non_retryable=True,
        )
    target = (job.get("spec") or {}).get("target") or {}
    endpoint_url = str((target.get("config") or {}).get("url") or "")

    def _resolve() -> dict[str, str]:
        resolved: dict[str, str] = {}
        cache: dict[str, Any] = {}
        for ref in refs:
            key = ref.get("key")
            if not key:
                continue
            value = _resolve_provider_credential(
                ref, cache, organization_id=organization_id, endpoint_url=endpoint_url
            )
            if value:
                resolved[str(key)] = str(value)
        return resolved

    return await _run_db(_resolve)


def _sink_env_bindings(job: dict[str, Any]) -> list[tuple[str, str]]:
    """Validate all sink refs before reading any worker credential."""
    bindings = []
    for purpose, ref in ((job.get("sink") or {}).get("secret_refs") or {}).items():
        binding = _SINK_ENV_BY_PURPOSE.get(purpose)
        if (
            binding is None
            or not isinstance(ref, dict)
            or ref.get("manager") != "env"
            or ref.get("purpose") != purpose
            or ref.get("key") != binding[0]
        ):
            raise ApplicationError(
                "Each sink secret ref must name the env key for its purpose",
                type="sink_secret_ref_refused",
                non_retryable=True,
            )
        bindings.append(binding)
    return bindings


async def _resolve_voice_secret_env(job: dict[str, Any]) -> dict[str, str]:
    """Resolve a voice job's ``metadata.secret_env`` refs into child env vars.

    Provider secrets (Vapi/Retell/LiveKit keys) come from ``ProviderCredentials``
    (decrypted); LiveKit system creds fall back to the worker env. Returns the
    env-var → value map to overlay on the child environment.
    """
    secret_env = ((job.get("metadata") or {}).get("secret_env")) or []
    if not secret_env:
        return {}
    # Before any ref resolves, so no credential is decrypted for a job that
    # is then refused.
    _refuse_denied_secret_env_sources(job)

    def _resolve() -> dict[str, str]:
        close_old_connections()
        resolved: dict[str, str] = {}
        cache: dict[str, Any] = {}
        for ref in secret_env:
            key = ref.get("key")
            if not key:
                continue
            manager = ref.get("manager")
            # A customer-account provider key must never be sourced from
            # anything but provider_credentials — not a plain env
            # passthrough, not a "setting" ref, not any manager added later
            # (§10.1) — because any value found through another manager is
            # the WORKER's (platform's) own key, not this job's customer
            # credential. Checked here, up front, before the manager
            # dispatch below, so the rule is keyed on "this IS a customer
            # key" rather than living inside the env-passthrough `else`
            # branch, where a manager:"setting" ref (or any future manager)
            # would silently bypass it. Unlike the LiveKit system runtime
            # vars, which are the platform's key by design, so raise
            # unconditionally rather than only when unset.
            if (
                _is_customer_provider_env_key(str(key))
                and manager != "provider_credentials"
            ):
                source = str(ref.get("source") or ref.get("setting") or key)
                raise ApplicationError(
                    f"{key} for a customer job must resolve via "
                    f"provider_credentials, not any other manager "
                    f"(source={source})",
                    type="provider_credentials_missing",
                    non_retryable=True,
                )
            if manager == "provider_credentials":
                value = _resolve_provider_credential(ref, cache)
            elif manager == "setting":
                # _refuse_denied_secret_env_sources already limited the name
                # to _SECRET_ENV_SETTING_NAMES.
                setting_name = str(ref.get("setting", ""))
                setting_value = getattr(settings, setting_name, None)
                if setting_value is not None and not isinstance(setting_value, str):
                    raise ApplicationError(
                        f"setting {setting_name!r} for secret_env key {key!r} "
                        "is not a string",
                        type="secret_env_source_refused",
                        non_retryable=True,
                    )
                value = setting_value or os.environ.get(setting_name)
            else:  # env passthrough
                # _refuse_denied_secret_env_sources already limited the source
                # to _SECRET_ENV_PASSTHROUGH_NAMES.
                source = str(ref.get("source") or key)
                value = os.environ.get(source)
            if value:
                resolved[str(key)] = str(value)
        _refuse_missing_vapi_public_control_key(job, resolved, cache)
        return resolved

    return await _run_db(_resolve)


def _refuse_missing_vapi_public_control_key(
    job: dict[str, Any], resolved: dict[str, str], cache: dict[str, Any]
) -> None:
    """Cloud runs of an authenticated Vapi assistant require its saved public
    control key before spawn, even if an old payload omits its ref."""
    if not is_cloud_env(getattr(settings, "CLOUD_DEPLOYMENT", "") or ""):
        return
    refs = (job.get("metadata") or {}).get("secret_env") or []
    credential_ids = {
        ref.get("credential_id")
        for ref in refs
        if ref.get("key") == "VAPI_API_KEY"
        and ref.get("manager") == "provider_credentials"
    }
    requires_key = False
    for credential_id in credential_ids:
        credential = cache.get(credential_id)
        if credential is not None and credential.provider_type == "vapi":
            config = credential.config_json or {}
            plan = config.get("monitorPlan") if isinstance(config, dict) else None
            requires_key = requires_key or (
                isinstance(plan, dict)
                and plan.get("controlAuthenticationEnabled") is True
            )
            if (
                len(credential_ids) == 1
                and resolved.get("VAPI_PUBLIC_API_KEY")
                and any(
                    ref.get("key") == "VAPI_PUBLIC_API_KEY"
                    and ref.get("manager") == "provider_credentials"
                    and ref.get("credential_id") == credential_id
                    for ref in refs
                )
            ):
                return
    if not requires_key:
        return
    raise ApplicationError(
        "This Vapi assistant has authentication on. Save its Vapi public key on "
        "the agent's Vapi connection to test it here. No call was started.",
        type="vapi_public_control_key_required",
        non_retryable=True,
    )


def _resolve_provider_credential(
    ref: dict[str, Any],
    cache: dict[str, Any],
    *,
    organization_id: str | None = None,
    endpoint_url: str | None = None,
) -> str | None:
    """Decrypt one provider_credentials ref.

    With ``organization_id`` set (the target path), the row must belong to
    that organization before any secret is decrypted. With ``endpoint_url`` set
    (the chat target's URL), the row must still belong to that endpoint.
    """
    from simulate.models.agent_definition import ProviderCredentials

    credential_id = ref.get("credential_id")
    env_key = str(ref.get("key") or "")
    if not credential_id:
        return None
    credentials = cache.get(credential_id)
    if credentials is None:
        try:
            credentials = ProviderCredentials.objects.get(id=credential_id)
        except ProviderCredentials.DoesNotExist:
            # Never fall through to the worker's own env — a stale/deleted ref
            # would otherwise let the child dial on the platform's own key.
            raise ApplicationError(
                f"provider credential {credential_id} (for env {env_key}) "
                "does not exist",
                type="provider_credentials_missing",
                non_retryable=True,
            ) from None
        cache[credential_id] = credentials
    if organization_id is not None:
        _require_credential_organization(credentials, credential_id, organization_id)
    if endpoint_url is not None:
        _require_current_endpoint(credentials, endpoint_url)
    field = ref.get("field")
    if env_key == "VAPI_PUBLIC_API_KEY" or field == "public_api_key":
        # The public control key is saved in this customer's target config,
        # not the worker environment, private API key or LiveKit api_secret.
        if (
            env_key != "VAPI_PUBLIC_API_KEY"
            or field != "public_api_key"
            or credentials.provider_type != "vapi"
        ):
            raise ApplicationError(
                "Invalid Vapi public control credential reference",
                type="provider_credentials_missing",
                non_retryable=True,
            )
        config = credentials.config_json or {}
        plan = config.get("monitorPlan", {}) if isinstance(config, dict) else None
        authenticated = (
            plan.get("controlAuthenticationEnabled", False)
            if isinstance(plan, dict)
            else None
        )
        if type(authenticated) is not bool:
            raise ApplicationError(
                "Invalid Vapi control authentication configuration",
                type="provider_credentials_missing",
                non_retryable=True,
            )
        if not authenticated:
            return None
        # The key saved on the agent's Vapi connection is the row's encrypted
        # api_secret; a plaintext config_json key is a read fallback only.
        saved_key = credentials.get_api_secret()
        value = saved_key.strip() if isinstance(saved_key, str) else None
        if not value:
            public_key = config.get("public_api_key")
            value = public_key.strip() if isinstance(public_key, str) else None
        if not value:
            raise ApplicationError(
                "This Vapi assistant has authentication on. Save its Vapi public key "
                "on the agent's Vapi connection to test it here. No call was started.",
                type="vapi_public_control_key_required",
                non_retryable=True,
            )
    else:
        value = (
            credentials.get_api_secret()
            if field == "api_secret"
            else credentials.get_api_key()
        )
    if not value:
        raise ApplicationError(
            f"provider credential {credential_id} has no {field or 'api_key'} "
            f"(for env {env_key})",
            type="provider_credentials_missing",
            non_retryable=True,
        )
    return value


def _require_credential_organization(
    credentials: Any, credential_id: Any, organization_id: str
) -> None:
    """Refuse a credential row the job's organization does not own.

    The owner is the organization of the row's agent version and/or agent
    definition. A row with neither, or with any owner that differs, is
    refused. The message names only the credential id, not the owner.
    """
    owners: set[str] = set()
    version = credentials.agent_version
    if version is not None:
        owners.add(str(version.organization_id))
    definition = credentials.agent_definition
    if definition is not None:
        owners.add(str(definition.organization_id))
    if owners != {organization_id}:
        raise ApplicationError(
            f"provider credential {credential_id} does not belong to this "
            "job's organization",
            type="target_credential_scope_refused",
            non_retryable=True,
        )


def _require_current_endpoint(credentials: Any, endpoint_url: str) -> None:
    """Refuse a chat target key whose agent no longer has the job's endpoint.

    The job names the URL its target was built for. If the agent's endpoint
    moved since (another scheme, host or port), the stored key now belongs to
    the new endpoint and must not reach the old one. A key on a version pinned to
    its own endpoint belongs to that one. Checked before the key is read; the
    error names neither the key nor a URL.
    """
    from simulate.services.agent_definition import pinned_endpoint, same_endpoint

    endpoints: list[str | None] = []
    version = credentials.agent_version
    if version is not None:
        endpoints.append(
            pinned_endpoint(version) or version.agent_definition.websocket_url
        )
    if credentials.agent_definition is not None:
        endpoints.append(credentials.agent_definition.websocket_url)
    if not endpoints or not all(same_endpoint(endpoint_url, one) for one in endpoints):
        raise ApplicationError(
            "the chat target's endpoint changed after this run was built; "
            "start the run again",
            type="target_endpoint_changed",
            non_retryable=True,
        )


class _DidPoolExhaustedError(RuntimeError):
    """Raised when the DID lease pool has no free slot available right now."""


_DID_POOL_EXHAUSTED_CODES = frozenset(
    {
        "pool_exhausted",
        "did_pool_exhausted",
        "no_free_slot",
        "no_available_slot",
        "slots_exhausted",
        "capacity_exhausted",
    }
)
_DID_POOL_EXHAUSTED_PHRASES = (
    "pool exhausted",
    "pool_exhausted",
    "no free slot",
    "no available slot",
    "no free did",
    "no available did",
    "all slots",
    "capacity exhausted",
)


def _is_did_pool_exhausted(out: bytes) -> bool:
    """Whether a non-zero DID lease script exit indicates transient pool exhaustion."""
    text = out.decode("utf-8", "replace").strip()
    if not text:
        return False
    try:
        parsed = json.loads(text)
    except ValueError:
        parsed = None
    if isinstance(parsed, dict):
        for key in ("code", "error"):
            val = str(parsed.get(key) or "").strip().lower()
            if val in _DID_POOL_EXHAUSTED_CODES or any(
                p in val for p in _DID_POOL_EXHAUSTED_PHRASES
            ):
                return True
    lowered = text.lower()
    return any(phrase in lowered for phrase in _DID_POOL_EXHAUSTED_PHRASES)


def _env_nonneg_float(name: str, default: float) -> float:
    raw = os.getenv(name)
    if raw is None or not raw.strip():
        return default
    try:
        val = float(raw)
        return val if val >= 0 else default
    except ValueError:
        return default


_DEFAULT_TELEPHONY_PROVIDER = "twilio"
_TELEPHONY_PROVIDERS = frozenset({_DEFAULT_TELEPHONY_PROVIDER, "telnyx"})


def _job_telephony_provider(job: dict[str, Any]) -> str:
    """Carrier the job was built for (``metadata.telephony_provider``).

    Jobs built before carriers existed carry no value and keep ``twilio``. The
    builder validates the value; an unknown one here is refused, not guessed,
    because it selects the lease pool.
    """
    raw = (job.get("metadata") or {}).get("telephony_provider")
    value = str(raw).strip().lower() if raw is not None else ""
    if not value:
        return _DEFAULT_TELEPHONY_PROVIDER
    if value not in _TELEPHONY_PROVIDERS:
        raise ApplicationError(
            f"unsupported telephony provider: {value}",
            type="unsupported_telephony_provider",
            non_retryable=True,
        )
    return value


def _lease_provider_args(provider: Any) -> list[str]:
    """``--provider`` for the lease CLI (it goes before the subcommand). The
    default carrier omits it, so the default invocation is unchanged."""
    if provider and provider != _DEFAULT_TELEPHONY_PROVIDER:
        return ["--provider", str(provider)]
    return []


async def _acquire_did_slot_with_wait(
    job_id: str,
    run_seconds: int,
    *,
    originator: str | None,
    provider: str = _DEFAULT_TELEPHONY_PROVIDER,
    wait: bool = False,
) -> dict[str, Any] | None:
    """Acquire a DID slot, waiting with jittered backoff when an originator run
    (or a caller passing ``wait``) hits pool exhaustion."""
    # Pass the carrier only when it is not the default, so callers (and test
    # stubs) of the default path see the same call as before.
    carrier_kwargs: dict[str, Any] = (
        {"provider": provider}
        if provider and provider != _DEFAULT_TELEPHONY_PROVIDER
        else {}
    )
    if not originator and not wait:
        return await _acquire_did_slot(job_id, run_seconds, **carrier_kwargs)
    waiting_for = f"{originator} originator" if originator else f"{provider} carrier"

    max_wait = _env_nonneg_float("ALK_DID_POOL_WAIT_MAX_SECONDS", 120.0)
    poll_base = max(0.05, _env_nonneg_float("ALK_DID_POOL_POLL_BASE_SECONDS", 2.0))
    poll_max = max(poll_base, _env_nonneg_float("ALK_DID_POOL_POLL_MAX_SECONDS", 10.0))

    loop = asyncio.get_running_loop()
    deadline = loop.time() + max_wait
    delay = poll_base
    attempt = 0

    while True:
        attempt += 1
        try:
            try:
                return await _acquire_did_slot(
                    job_id, run_seconds, raise_on_exhausted=True, **carrier_kwargs
                )
            except TypeError:
                # Compatibility for unit tests monkeypatching _acquire_did_slot with 2 args.
                # The carrier is kept: a stub that cannot take it must fail,
                # not lease from the default pool.
                return await _acquire_did_slot(job_id, run_seconds, **carrier_kwargs)
        except _DidPoolExhaustedError as exc:
            remaining = deadline - loop.time()
            if remaining <= 0:
                raise ApplicationError(
                    "Outbound simulation could not lease a phone number (DID) for the "
                    f"{waiting_for} because all pool slots remained in use "
                    f"for {int(max_wait)}s; retry once an active call finishes",
                    type="did_pool_exhausted",
                    non_retryable=False,
                ) from exc
            activity.heartbeat(
                {
                    "phase": "waiting_for_did_slot",
                    "originator": str(originator),
                    "telephony_provider": provider,
                    "attempt": attempt,
                }
            )
            jitter = random.uniform(0.0, min(1.0, delay * 0.25))
            await asyncio.sleep(min(remaining, delay + jitter))
            delay = min(poll_max, delay * 2.0)


async def _acquire_did_slot(
    job_id: str,
    run_seconds: int,
    *,
    raise_on_exhausted: bool = False,
    provider: str = _DEFAULT_TELEPHONY_PROVIDER,
) -> dict[str, Any] | None:
    """Lease one DID slot from the livekit-infra inbound-simulator pool
    (tasks #115-119). Returns a normalized slot dict (``did``,
    ``dispatch_rule_name``, ``slot_id``) or None when no lease script is
    configured — the SDK then
    provisions a per-run dispatch rule itself (sip_inbound default).

    ``provider`` picks the carrier pool; the default carrier omits
    ``--provider`` so its invocation is unchanged.

    The lease helper is a separate repo/script; we shell out to it so the
    backend keeps no LiveKit-infra import. Failures degrade to None rather than
    aborting the run, allowing the SDK to provision its own inbound rule.
    """
    # Local import: a module-level one would run before simulate.temporal's
    # package __init__ finishes if this module were ever imported first.
    from simulate.temporal.constants import HOSTED_RUNNER_PARENT_SLACK_SECONDS

    script = os.getenv("ALK_SIM_SLOT_LEASE_SCRIPT")
    if not script:
        return None
    python = os.getenv("ALK_RUNNER_PYTHON", "python")
    try:
        proc = await asyncio.create_subprocess_exec(
            python,
            script,
            *_lease_provider_args(provider),
            "acquire",
            "--run-id",
            job_id,
            "--ttl",
            str(run_seconds + HOSTED_RUNNER_PARENT_SLACK_SECONDS),
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT,
            env=_did_lease_environment(),
        )
        out, _ = await proc.communicate()
        if proc.returncode != 0:
            if raise_on_exhausted and _is_did_pool_exhausted(out):
                raise _DidPoolExhaustedError(f"DID pool exhausted for {job_id}")
            activity.logger.warning(f"DID lease acquire failed for {job_id}: {out!r}")
            return None
        # The livekit-infra CLI emits indented JSON, not JSONL. Parsing only
        # its last line would see a bare ``}`` and silently disable leasing.
        slot = json.loads(out.decode("utf-8", "replace").strip())
        if not isinstance(slot, dict):
            return None
        # livekit-infra uses ``slot`` and ``phone_number``; keep the runner's
        # internal names stable for the job contract.
        if slot.get("slot") and not slot.get("slot_id"):
            slot["slot_id"] = slot["slot"]
        if slot.get("phone_number") and not slot.get("did"):
            slot["did"] = slot["phone_number"]
        # Ownership tag so the release call can arm the script's guard against
        # freeing a slot another run now holds.
        slot["run_id"] = job_id
        # Release must reach the same carrier pool; the default carrier is
        # left untagged so its slot dict is unchanged.
        if provider and provider != _DEFAULT_TELEPHONY_PROVIDER:
            slot["provider"] = provider
        return slot
    except _DidPoolExhaustedError:
        raise
    except Exception as exc:  # noqa: BLE001
        activity.logger.warning(f"DID lease acquire error for {job_id}: {exc}")
        return None


async def _release_did_slot(slot: dict[str, Any]) -> None:
    script = os.getenv("ALK_SIM_SLOT_LEASE_SCRIPT")
    slot_id = slot.get("slot_id") or slot.get("slot") or slot.get("did")
    if not script or not slot_id:
        return
    python = os.getenv("ALK_RUNNER_PYTHON", "python")
    argv = [
        python,
        script,
        *_lease_provider_args(slot.get("provider")),
        "release",
        "--slot",
        str(slot_id),
    ]
    run_id = slot.get("run_id")
    if run_id:
        argv.extend(["--run-id", str(run_id)])
    try:
        proc = await asyncio.create_subprocess_exec(
            *argv,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT,
            env=_did_lease_environment(),
        )
        out, _ = await proc.communicate()
        if proc.returncode != 0:
            code: Any = proc.returncode
            try:
                parsed = json.loads(out.decode("utf-8", "replace").strip())
                if isinstance(parsed, dict) and parsed.get("code"):
                    code = parsed["code"]
            except ValueError:
                pass
            # Never log the phone number — only our own slot id and the
            # script's own error code.
            activity.logger.warning(f"DID lease release failed for {slot_id}: {code}")
    except Exception as exc:  # noqa: BLE001
        activity.logger.warning(f"DID lease release error for {slot_id}: {exc}")


def _inject_did_slot(job: dict[str, Any], slot: dict[str, Any]) -> None:
    """Attach the leased slot to a sip_inbound job before the child runs.

    Only sip_inbound consumes a leased DID (the target dials the simulator's
    number, routed by the dispatch rule). sip_outbound dials the target's own
    number over the outbound trunk and needs no pool slot.
    """
    # "or {}" throughout, incl. transport — an explicit "transport": null (or
    # "agent_definition": null) must not raise AttributeError, matching the
    # activity's own guard a few lines up.
    transport = ((job.get("voice") or {}).get("agent_definition") or {}).get(
        "transport"
    ) or {}
    if transport.get("kind") != "sip_inbound":
        return
    rule = slot.get("dispatch_rule_name")
    if rule:
        transport["dispatch_rule_name"] = rule
    # A non-default carrier pins its pool trunk so the SDK checks the leased
    # rule belongs to it, instead of the worker's default inbound trunk. The
    # default carrier's job stays as it was.
    pool_trunk_id = slot.get("pool_trunk_id")
    if isinstance(pool_trunk_id, str):
        pool_trunk_id = pool_trunk_id.strip() or None
    if (
        pool_trunk_id
        and slot.get("provider")
        and slot.get("provider") != _DEFAULT_TELEPHONY_PROVIDER
    ):
        transport["sip_inbound_trunk_id"] = str(pool_trunk_id)
    did = slot.get("did")
    # Store the STRIPPED value, not just check it for blankness — an
    # unstripped DID (e.g. " +15557654321 ") would reach LIVEKIT_INBOUND_DID
    # and metadata.leased_did verbatim, the same class of bug room_name has.
    if isinstance(did, str):
        did = did.strip() or None
    if did:
        # metadata only — voice.params is splatted as kwargs by the SDK, which
        # has no inbound_did parameter and would raise TypeError. An explicit
        # "metadata": null must not raise either, so replace rather than rely
        # on setdefault (which only fires when the key is absent, not None).
        metadata = job.get("metadata")
        if not isinstance(metadata, dict):
            metadata = {}
            job["metadata"] = metadata
        metadata["leased_did"] = did

    # Pin the pool room only where the build guard and D12 budget already
    # cover it (a single case, or a multi-case run with an originator) —
    # reuse only where the guard and budget apply; any other multi-case job
    # keeps the templated runtime exactly as today.
    room_name = slot.get("room_name")
    # Store the STRIPPED value, not just check it — an unstripped pin (e.g.
    # " sim-slot-01 ") will not match the pool rule's destination downstream.
    if isinstance(room_name, str):
        room_name = room_name.strip() or None
    # "or {}" on scenario too — an explicit "scenario": null must not raise.
    scenario = (job.get("voice") or {}).get("scenario") or {}
    dataset = scenario.get("dataset") or []
    if room_name and (len(dataset) == 1 or transport.get("inbound_call_originator")):
        runtime = job.setdefault("voice", {}).setdefault("livekit_runtime", {})
        runtime["room_name"] = str(room_name)
        runtime["room_name_verbatim"] = True


def _parse_status_line(line: str) -> dict[str, Any] | None:
    try:
        parsed = json.loads(line)
    except ValueError:
        return None
    return parsed if isinstance(parsed, dict) and "phase" in parsed else None


def _without_url_secrets(job: dict[str, Any], text: Any) -> Any:
    """``text`` the child reported, without what the target's endpoint URL holds beyond
    its address. Unchanged when the URL holds nothing else."""
    from simulate.services.agent_definition import websocket_url_secrets
    from simulate.services.hosted_harness_diagnostics import redact_log_text

    target = (job.get("spec") or {}).get("target") or {}
    secrets = websocket_url_secrets((target.get("config") or {}).get("url"))
    if not secrets or not isinstance(text, str):
        return text
    return redact_log_text(text, secrets)


async def _terminate(proc: asyncio.subprocess.Process) -> None:
    if proc.returncode is None:
        try:
            proc.terminate()
        except ProcessLookupError:
            return
        try:
            await asyncio.wait_for(proc.wait(), timeout=5)
        except TimeoutError:
            try:
                proc.kill()
            except ProcessLookupError:
                return
            await proc.wait()
