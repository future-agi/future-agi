"""Stand in for the builder and the runner behind an evidence import's Run Epoch.

``e2e/lib/simulate-seed.ts`` copies this file into the stack's backend container and
runs it there. The stack starts no builder sandbox, and the Standalone stack no
simulation runner, so these operations do what each would report, through the
platform's own services. The operation is chosen by ``SEED_OPERATION``:

``land_batch``
    The builder finished the import's drafting batch and saved one scenario per case:
    the turn's end is recorded as the runtime records it, the save goes through
    ``evidence_drafts.land`` (the landing a finished turn's checkpoint reaches), and the
    batch is settled (``forget``, by its activity or as the sweep does), which starts
    the next batch unless drafting was stopped. The sandbox start's placeholder claim
    is aged to its deadline on each pass: the stack's starter never returns a sandbox.
``end_baseline``
    The runner never takes the epoch's baseline run: it fails as a run that could not
    be scheduled (``fail_unscheduled_run``), and ``advance_issue_job`` ends the job, as
    the job's workflow does on its next tick. Standalone only: on Distributed the
    runner serves the job's workflow and ends it itself.
``baseline``
    Read only: the import's newest epoch's baseline run, the scenarios it was frozen
    with, and its dispatch, the gateway workflow ``dispatch_run`` starts in Temporal
    (``hosted-harness-<run id>``), which the e2e probe cannot read.

Prints one JSON line, then exits without interpreter shutdown (see the bottom).
"""

import json
import os
import sys
import time
import uuid


def land_batch(evidence_import):
    from django.db import DatabaseError
    from django.utils import timezone

    from simulate.models import (
        EvidenceImport,
        EvidenceImportCase,
        HostedHarnessConversationEvent,
        HostedHarnessConversationLease,
        HostedHarnessConversationMessage,
    )
    from simulate.services import evidence_drafts
    from simulate.services.harness_versioning import archives, drafts
    from simulate.services.hosted_harness import HostedHarnessError

    job_id = evidence_import.drafting_job_id
    if job_id is None:
        raise RuntimeError("the import has no batch drafting")
    command = HostedHarnessConversationMessage.no_workspace_objects.get(
        conversation__job_id=job_id,
        role="user",
        payload___origin=evidence_drafts.ORIGIN,
    )
    conversation = command.conversation
    environment = evidence_import.environment
    cases = list(
        EvidenceImportCase.objects.filter(
            id__in=command.payload["_case_ids"],
            status=EvidenceImportCase.Status.QUEUED,
        ).order_by("position", "variant")
    )
    # The builder's save: the environment as it is, plus a scenario under each case's key.
    sides = drafts.edit_sides(environment)
    tree = {**sides["suite"], **sides["environment"]}
    index = json.loads(tree["scenarios.json"])
    # Each scenario grades the environment's own sub-goals, as a builder's draft must.
    graded = [one["name"] for one in json.loads(tree["sub_goals.json"])["sub_goals"]]
    for case in cases:
        # The builder names a new scenario by the key it is told, and its folder too.
        key = evidence_drafts.scenario_key_for(case)
        document = {
            "name": key,
            "scenario_key": key,
            "persona": {"name": f"caller of {key}"},
            "instruction": "ask where the parcel is",
            "solution": [{"tool": "lookup_order", "arguments": {}}],
            "sub_goals": graded,
            "max_turns": 6,
        }
        index.append(document)
        tree[f"scenarios/{key}/scenario.json"] = json.dumps(document).encode()
        tree[f"scenarios/{key}/ready.py"] = b"def ready(world):\n    return True\n"
    tree["scenarios.json"] = json.dumps(index).encode()
    # The turn's end, as the runtime's events ingest stores it.
    HostedHarnessConversationMessage.no_workspace_objects.filter(id=command.id).update(
        state=HostedHarnessConversationMessage.State.COMPLETED
    )
    HostedHarnessConversationEvent.no_workspace_objects.create(
        event_id=f"evt-{uuid.uuid4()}",
        conversation=conversation,
        sequence=conversation.event_acked_through + 1,
        kind="turn_completed",
        payload={"command_message_id": str(command.id), "outcome": "success"},
        digest="sha256:" + "0" * 64,
        emitted_at=timezone.now(),
    )
    evidence_drafts.land(environment, conversation, archives.pack_archive(tree), command)
    # The landing schedules the forget activity, which settles the batch. On these stacks
    # the turn's sandbox start never returns a sandbox (no stack runs the builder's guest;
    # on Distributed the seeded source is refused before any fetch). Until a start ends, its
    # placeholder claim stays live, and forget waits a live claim out until its deadline.
    # Time is planted, not waited out: each pass ages the claim to now, then settles the
    # batch as the sweep does (forget), unless the activity already did.
    for _ in range(150):
        HostedHarnessConversationLease._base_manager.filter(
            conversation=conversation, provider_ref__startswith="pending:"
        ).update(expires_at=timezone.now())
        if not EvidenceImport._base_manager.filter(
            id=evidence_import.id, drafting_job_id=job_id
        ).exists():
            break
        try:
            evidence_drafts.forget(str(evidence_import.id), str(job_id))
        except (HostedHarnessError, DatabaseError):
            # A start that renewed its claim since, or the activity's own forget
            # running at the same time: the next pass settles it.
            time.sleep(1)
    else:
        raise RuntimeError("the batch did not settle in 150 passes")
    drafted = EvidenceImportCase.objects.filter(
        id__in=[case.id for case in cases], status=EvidenceImportCase.Status.DRAFTED
    )
    return {"drafted": sorted(str(one) for one in drafted.values_list("id", flat=True))}


def end_baseline(evidence_import):
    from simulate.models import AgentFixIssueJob, HostedHarnessJob
    from simulate.services.agent_fix_issue import advance_issue_job
    from simulate.services.hosted_harness import fail_unscheduled_run

    job = (
        AgentFixIssueJob.no_workspace_objects.filter(evidence_import=evidence_import)
        .order_by("-created_at")
        .first()
    )
    if job is None or job.baseline_run_id is None:
        raise RuntimeError("the import has no epoch measuring its baseline")
    run = HostedHarnessJob.no_workspace_objects.get(id=job.baseline_run_id)
    fail_unscheduled_run(run)
    advance_issue_job(str(job.id))
    job.refresh_from_db()
    run.refresh_from_db()
    if not job.ending:
        # The stand-in's whole job: a run left unfailed, or a job not ended, is a
        # failure here, not a result for the flow to trip over later.
        raise RuntimeError(f"the job did not end (baseline {run.state})")
    return {"jobId": str(job.id), "baseline": run.state, "ending": job.ending}


def baseline(evidence_import):
    from asgiref.sync import async_to_sync

    from simulate.models import AgentFixIssueJob, HostedHarnessJob
    from tfc.temporal.common.client import get_client

    job = (
        AgentFixIssueJob.no_workspace_objects.filter(evidence_import=evidence_import)
        .order_by("-created_at")
        .first()
    )
    if job is None or job.baseline_run_id is None:
        raise RuntimeError("the import has no epoch with a baseline run")
    run = HostedHarnessJob.no_workspace_objects.get(id=job.baseline_run_id)
    workflow_id = f"hosted-harness-{run.id}"

    async def describe():
        client = await get_client()
        found = await client.get_workflow_handle(workflow_id).describe()
        return found.status.name if found.status is not None else None

    try:
        status = async_to_sync(describe)()
    except Exception as exc:  # noqa: BLE001 - reported, not raised: the flow asserts it
        status = f"not found: {type(exc).__name__}"
    metadata = (run.payload or {}).get("metadata") or {}
    return {
        "jobId": str(job.id),
        "runId": str(run.id),
        "testExecutionId": str(run.test_execution_id) if run.test_execution_id else None,
        "state": run.state,
        "failure": (run.failure or {}).get("code"),
        "selected": metadata.get("selected_scenario_keys"),
        "workflow": {"id": workflow_id, "status": status},
    }


def main():
    os.environ.setdefault("DJANGO_SETTINGS_MODULE", "tfc.settings.settings")
    import django

    django.setup()
    from simulate.models import EvidenceImport

    evidence_import = EvidenceImport.no_workspace_objects.select_related(
        "environment"
    ).get(id=os.environ["SEED_IMPORT_ID"])
    operation = os.environ["SEED_OPERATION"]
    if operation == "land_batch":
        seeded = land_batch(evidence_import)
    elif operation == "end_baseline":
        seeded = end_baseline(evidence_import)
    elif operation == "baseline":
        seeded = baseline(evidence_import)
    else:
        raise ValueError(f"unknown SEED_OPERATION {operation!r}")
    sys.stdout.write(json.dumps(seeded) + "\n")


if __name__ == "__main__":
    # Exit at once after the result is out, never through interpreter shutdown.
    # Django setup and these operations leave gRPC's native threads running (the
    # crash's loaded-extension list names grpc._cython.cygrpc, whose background
    # polling threads call into Python), and one of them doing so while the
    # interpreter finalizes aborts the process ("PyGILState_Release: thread state
    # ... must be current when releasing", SIM-E2E-054 on Standalone), failing the
    # docker exec after the result was printed. Every write above is committed already (autocommit, and each
    # on_commit callback ran with it), so nothing is left for shutdown to do.
    # stdout is a pipe under docker exec: flush before os._exit, which skips it.
    import traceback

    try:
        main()
    except BaseException:  # noqa: BLE001 - reported, then a failing exit status
        traceback.print_exc()
        sys.stdout.flush()
        sys.stderr.flush()
        os._exit(1)
    sys.stdout.flush()
    sys.stderr.flush()
    os._exit(0)
