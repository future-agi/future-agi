"""Management command to terminalize stranded PENDING/PROCESSING Evaluation rows.

Defaults to dry-run mode (reports counts without writing). Pass ``--apply`` to
mark confirmed-stranded rows FAILED in bounded PK-cursor batches after verifying
each row has no live Temporal workflow execution.
"""

from __future__ import annotations

from datetime import timedelta

from django.core.management.base import BaseCommand
from django.utils import timezone

from model_hub.models.evaluation import Evaluation, StatusChoices
from sdk.utils.evaluation_workflow_state import ABSENT, workflow_state

DEFAULT_OLDER_THAN_SECONDS = 3600
DEFAULT_BATCH_SIZE = 200
STRANDED_EVALUATION_ERROR = (
    "Evaluation workflow was not running after timeout; marked failed by healer."
)


def heal_stranded_evaluations(
    *,
    older_than_seconds: int = DEFAULT_OLDER_THAN_SECONDS,
    batch_size: int = DEFAULT_BATCH_SIZE,
    apply: bool = False,
    cursor_id: str | None = None,
    state_lookup=None,
) -> dict[str, int]:
    """Scan PENDING/PROCESSING evaluations older than ``older_than_seconds``.

    Checks Temporal workflow liveness via ``state_lookup`` (defaults to
    ``sdk.utils.evaluation_workflow_state.workflow_state``). Only rows whose
    workflow state is confirmed ``ABSENT`` are eligible; rows whose workflow is
    live or indeterminate are never modified.
    """
    lookup = state_lookup or workflow_state
    cutoff = timezone.now() - timedelta(seconds=max(1, int(older_than_seconds)))
    active_statuses = (
        StatusChoices.PENDING.value,
        StatusChoices.PROCESSING.value,
    )

    scanned = 0
    stranded = 0
    healed = 0
    skipped_live = 0
    last_cursor = cursor_id
    state_cache: dict[str, str] = {}

    while True:
        qs = Evaluation.no_workspace_objects.filter(
            status__in=active_statuses,
            created_at__lt=cutoff,
        ).order_by("id")
        if last_cursor is not None:
            qs = qs.filter(id__gt=last_cursor)
        batch = list(qs.values("id", "organization_id")[: max(1, int(batch_size))])
        if not batch:
            break

        to_heal_by_org: dict[str, list[str]] = {}
        for row in batch:
            scanned += 1
            eval_id = str(row["id"])
            last_cursor = eval_id
            wf_state = state_cache.get(eval_id)
            if wf_state is None:
                wf_state = lookup(eval_id)
                state_cache[eval_id] = wf_state
            if wf_state != ABSENT:
                skipped_live += 1
                continue
            stranded += 1
            to_heal_by_org.setdefault(str(row["organization_id"]), []).append(eval_id)

        if apply and to_heal_by_org:
            now = timezone.now()
            for org_id, eval_ids in to_heal_by_org.items():
                updated = Evaluation.no_workspace_objects.filter(
                    id__in=eval_ids,
                    organization_id=org_id,
                    status__in=active_statuses,
                ).update(
                    status=StatusChoices.FAILED.value,
                    error_message=STRANDED_EVALUATION_ERROR,
                    updated_at=now,
                )
                healed += updated

    return {
        "scanned": scanned,
        "stranded": stranded,
        "healed": healed,
        "skipped_live": skipped_live,
    }


class Command(BaseCommand):
    help = (
        "Mark stranded PENDING/PROCESSING Evaluation rows FAILED when no live "
        "Temporal workflow exists (dry-run by default)."
    )

    def add_arguments(self, parser):
        parser.add_argument(
            "--apply",
            action="store_true",
            default=False,
            help="Write FAILED updates (default is dry-run).",
        )
        parser.add_argument(
            "--older-than-seconds",
            type=int,
            default=DEFAULT_OLDER_THAN_SECONDS,
            help="Minimum row age in seconds before checking Temporal liveness.",
        )
        parser.add_argument(
            "--batch-size",
            type=int,
            default=DEFAULT_BATCH_SIZE,
            help="Maximum rows processed per cursor batch.",
        )
        parser.add_argument(
            "--cursor-id",
            type=str,
            default=None,
            help="Optional Evaluation UUID cursor to resume scanning after.",
        )

    def handle(self, *args, **options):
        summary = heal_stranded_evaluations(
            older_than_seconds=options["older_than_seconds"],
            batch_size=options["batch_size"],
            apply=options["apply"],
            cursor_id=options["cursor_id"],
        )
        mode = "APPLY" if options["apply"] else "DRY-RUN"
        self.stdout.write(
            f"[{mode}] scanned={summary['scanned']} stranded={summary['stranded']} "
            f"healed={summary['healed']} skipped_live={summary['skipped_live']}"
        )
