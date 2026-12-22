from __future__ import annotations

from argparse import ArgumentParser
from collections import Counter
from typing import Any, Literal

from django.core.management.base import BaseCommand, CommandError
from django.db import transaction
from django.db.models import F, Q

from simulate.models import (
    CallExecutionSnapshot,
    HostedHarnessAttempt,
    HostedHarnessJob,
)
from simulate.services.hosted_harness import (
    HOSTED_JOB_SCHEMA_VERSION,
    revoke_prior_attempt_credentials,
)

_WAITING = (HostedHarnessJob.State.RECEIVED, HostedHarnessJob.State.QUEUED)
_ENDED = (HostedHarnessJob.State.FAILED, HostedHarnessJob.State.CANCELED)
_LIVE = (
    HostedHarnessJob.State.PROVISIONING,
    HostedHarnessJob.State.RUNNING,
    HostedHarnessJob.State.FINALIZING,
    HostedHarnessJob.State.CLEANING_UP,
    HostedHarnessJob.State.RETRY_WAIT,
)


def _rule(job: HostedHarnessJob) -> Literal["R1", "R2", "R3"] | None:
    number = job.current_attempt_number
    if number < 1:
        return None
    if job.state in _WAITING:
        return "R1"
    if job.state not in _ENDED or not isinstance(job.payload, dict):
        return None
    metadata = job.payload.get("metadata")
    if not isinstance(metadata, dict):
        return None
    marker = metadata.get("attempt_cycle_start")
    if type(marker) is not int or marker != number + 1:
        return None

    design = metadata.get("design")
    if isinstance(design, dict) and design.get("resume_from") == str(job.pk):
        return "R2"
    minted = (
        HostedHarnessAttempt.no_workspace_objects.using("default")
        .filter(job=job, attempt_number=number)
        .values_list("created_at", flat=True)
        .first()
    )
    calls = Q(call_execution__hosted_harness_execution__job=job)
    if job.test_execution_id is not None:
        calls |= Q(call_execution__test_execution_id=job.test_execution_id)
    if minted is not None and (
        CallExecutionSnapshot.no_workspace_objects.using("default")
        .filter(
            calls,
            rerun_type=CallExecutionSnapshot.RerunType.CALL_AND_EVAL,
            snapshot_timestamp__gt=minted,
        )
        .exists()
    ):
        return "R2"
    return "R3"


class Command(BaseCommand):
    help = "Review hosted reruns and optionally close their earlier attempts."

    def add_arguments(self, parser: ArgumentParser) -> None:
        parser.add_argument("--apply", action="store_true", help="Apply the changes.")

    def handle(self, *args: Any, **options: Any) -> None:
        apply = options["apply"]
        jobs = HostedHarnessJob.no_workspace_objects.using("default")
        candidates = jobs.filter(
            schema_version=HOSTED_JOB_SCHEMA_VERSION,
            state__in=(*_WAITING, *_ENDED),
            current_attempt_number__gte=1,
        )
        counts: Counter[str] = Counter()
        self.stdout.write("APPLY" if apply else "DRY RUN")
        for pk in candidates.order_by("pk").values_list("pk", flat=True).iterator():
            with transaction.atomic():
                job = candidates.select_for_update().filter(pk=pk).first()
                if job is None:
                    continue
                rule = _rule(job)
                if rule is None:
                    continue
                counts[rule] += 1
                number = job.current_attempt_number
                if job.credentials_revoked_through < number:
                    counts["changes"] += 1
                    if apply:
                        revoke_prior_attempt_credentials(job)
            if rule == "R3":
                self.stdout.write(f"R3 job={pk} attempt={number}")
        self.stdout.write(
            f"R1={counts['R1']} R2={counts['R2']} R3={counts['R3']} "
            f"{'changed' if apply else 'would_change'}={counts['changes']}"
        )
        registered = jobs.filter(current_attempt_number__gte=1)
        live_closed = registered.filter(
            state__in=_LIVE,
            credentials_revoked_through__gte=F("current_attempt_number"),
        ).count()
        waiting_open = registered.filter(
            state__in=_WAITING,
            credentials_revoked_through__lt=F("current_attempt_number"),
        ).count()
        self.stdout.write(f"live_closed={live_closed} waiting_open={waiting_open}")
        if apply and (live_closed or waiting_open):
            raise CommandError("Review the hosted rerun audit counts.")
