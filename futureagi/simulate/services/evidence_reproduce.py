"""Private reproduce check runs for drafted evidence-import scenarios.

When an import specifies ``reproduce_trials > 0`` (3 trials for Error Feed
issues; 1 trial per variation for Failing cases), once no drafting job is
active and no cases are ``QUEUED``, this service builds an unnumbered private
``HarnessSuiteVersion`` (plus an unnumbered private ``HarnessEnvironmentVersion``
whenever any drafted case introduces ``new_sub_goals``), chunks the drafted
scenarios to respect ``HARNESS_MAX_EXECUTIONS_PER_RUN``, launches private check
runs on the org's normal credit rails, and settles per-case ``reproduction``
verdicts as each chunk finishes.
"""

from __future__ import annotations

import json
from collections import defaultdict
from datetime import timedelta
from typing import Any, Literal

import structlog
from django.conf import settings
from django.db import transaction
from django.db.models import BooleanField, Case, F, JSONField, Q, Value, When
from django.db.models.fields.json import KeyTransform
from django.utils import timezone

from simulate.models import (
    CallExecution,
    EvidenceImport,
    EvidenceImportCase,
    EvidenceReproduceRun,
    HarnessEnvironmentVersion,
    HarnessSuiteMember,
    HarnessSuiteVersion,
    HostedHarnessJob,
    HostedHarnessScenario,
    TestExecution,
)
from simulate.models.harness_versioning import (
    HashKind,
    VersionOrigin,
    VersionStatus,
)
from simulate.pydantic_schemas.evidence_import import CaseReproduction
from simulate.selectors.agent_fix import judged_sub_goals
from simulate.services.evidence_drafts import (
    CATALOGUE,
    PRODUCTION_DISABLED_STOP_REASON,
)
from simulate.services.harness_scenarios import pair_scenarios
from simulate.services.harness_usage import require_harness_call_usage
from simulate.services.harness_versioning import archives, drafts
from simulate.services.harness_versioning.versions import (
    add_members,
    suite_documents,
)
from simulate.services.hosted_harness import (
    HostedHarnessError,
    VersionPicks,
    create_selected_harness_run,
    current_run_receipts,
)
from simulate.services.hosted_harness_ingestion import (
    UNVERIFIED_KEY,
    graded_receipt,
    withheld_receipt_evaluations,
    withheld_sub_goals,
)
from simulate.services.run_results_v3 import build_evaluation_catalog
from simulate.services.run_results_v3_scoring import (
    HARNESS_NO_SCORE,
    HARNESS_PASSED,
    judge_stored_eval,
    live_eval_specs,
)
from simulate.temporal.client import (
    cancel_hosted_harness_gateway_workflow,
    start_evidence_reproduce_workflow,
    start_hosted_harness_gateway_workflow,
)
from simulate.utils.processing_outcomes import HARNESS_VERDICT_WITHHELD_KEY

logger = structlog.get_logger(__name__)

# Maximum scenarios in one private reproduce chunk before dividing by trials.
MAX_SCENARIOS_PER_CHUNK = 60
DEFAULT_MAX_CONCURRENT_CHUNKS = 2
REPRODUCE_TIMEOUT = timedelta(minutes=90)
STALE_PENDING_WINDOW = timedelta(minutes=2)
_TERMINAL_STATES = frozenset(
    {
        HostedHarnessJob.State.COMPLETED,
        HostedHarnessJob.State.FAILED,
        HostedHarnessJob.State.CANCELED,
    }
)
_EXECUTION_TERMINAL_STATES = frozenset(
    {
        TestExecution.ExecutionStatus.COMPLETED,
        TestExecution.ExecutionStatus.FAILED,
        TestExecution.ExecutionStatus.CANCELLED,
    }
)


def maybe_start_reproduce(
    evidence_import_id: str, *, recover_stale: bool = False
) -> bool:
    """Start private reproduction if ``evidence_import`` requested it, no
    drafting job is active and no cases are ``QUEUED``, production scenarios
    are still allowed, and at least one drafted case still needs reproduction.
    When ``recover_stale=True`` (used by the sweep), also recovers cases stuck
    in ``pending`` with no launched reproduce runs."""
    with transaction.atomic():
        locked = (
            EvidenceImport.no_workspace_objects.select_for_update(of=("self",))
            .filter(id=evidence_import_id, deleted=False)
            .first()
        )
        if (
            locked is None
            or locked.reproduce_trials <= 0
            or locked.drafting_job_id is not None
            or locked.drafting_stopped_reason == PRODUCTION_DISABLED_STOP_REASON
        ):
            return False
        from simulate.services.evidence_import import (
            require_import_production_scenarios_allowed,
        )

        try:
            require_import_production_scenarios_allowed(locked)
        except HostedHarnessError:
            return False
        if locked.cases.filter(status=EvidenceImportCase.Status.QUEUED).exists():
            return False
        now = timezone.now()
        drafted_qs = locked.cases.select_for_update(of=("self",)).filter(
            status=EvidenceImportCase.Status.DRAFTED,
        )
        drafted = [
            c
            for c in drafted_qs.filter(reproduction__isnull=True)
            if c.proposal_object_key and c.scenario_key
        ]
        stale_pending: list[EvidenceImportCase] = []
        if (
            recover_stale
            and not EvidenceReproduceRun.no_workspace_objects.filter(
                evidence_import=locked
            ).exists()
        ):
            cutoff = now - STALE_PENDING_WINDOW
            stale_pending = [
                c
                for c in drafted_qs.filter(
                    reproduction__status="pending",
                    updated_at__lte=cutoff,
                )
                if c.proposal_object_key and c.scenario_key
            ]
        if not drafted and not stale_pending:
            return False
        pending_payload = CaseReproduction(
            status="pending", trials=locked.reproduce_trials
        ).model_dump(mode="json")
        if drafted:
            for case in drafted:
                case.reproduction = pending_payload
                case.updated_at = now
            EvidenceImportCase.no_workspace_objects.bulk_update(
                drafted, ["reproduction", "updated_at"]
            )
        import_id = str(locked.id)
        transaction.on_commit(lambda: _start_workflow_safe(import_id))
    return True


def _start_workflow_safe(evidence_import_id: str) -> None:
    try:
        start_evidence_reproduce_workflow(evidence_import_id)
    except Exception:  # noqa: BLE001 - logged; caller can retrigger or inspect status
        logger.exception(
            "evidence_reproduce_workflow_start_failed",
            evidence_import=evidence_import_id,
        )


def _build_private_versions(
    environment: HostedHarnessJob,
    evidence_import: EvidenceImport,
    cases: list[EvidenceImportCase],
) -> tuple[HarnessEnvironmentVersion, HarnessSuiteVersion]:
    """Create private unnumbered suite (and environment when ``new_sub_goals``
    exist) versions so drafted cases can run without mutating the environment."""
    from simulate.services.evidence_import import _new_checks

    base_env = (
        drafts.fresh_draft(environment, "environment")
        or environment.environment_version
    )
    base_suite = drafts.fresh_draft(environment, "suite") or environment.suite_version
    if base_env is None or base_suite is None:
        raise HostedHarnessError(
            "reproduce_no_version",
            "Environment has no saved version to reproduce drafts against.",
            status_code=409,
        )
    env_files = dict(drafts.piece_files(environment, "environment", base_env))
    suite_files = dict(drafts.piece_files(environment, "suite", base_suite))
    base_docs = suite_documents(suite_files)
    new_docs: list[dict[str, Any]] = []
    for case in cases:
        files = archives.read_archive(archives.get_archive(case.proposal_object_key))
        suite_files.update(files)
        doc = json.loads(files[f"scenarios/{case.scenario_key}/scenario.json"])
        new_docs.append(
            {
                **doc,
                "scenario_key": case.scenario_key,
                "folder": f"scenarios/{case.scenario_key}",
            }
        )
    suite_files["scenarios.json"] = json.dumps(
        [*base_docs, *new_docs], indent=2
    ).encode()

    needs_private_env = False
    if any(case.new_sub_goals for case in cases):
        catalogue = json.loads(env_files[CATALOGUE])
        existing = catalogue.get("sub_goals") or []
        added = _new_checks(cases, existing)
        if added:
            catalogue["sub_goals"] = [*existing, *added]
            env_files[CATALOGUE] = json.dumps(catalogue, indent=2).encode()
            needs_private_env = True

    _split, prepared = drafts.prepare_sealed_tree(
        environment, archives.compose(env_files, suite_files)
    )
    archives.put_archive(prepared.suite_key, prepared.suite_body)
    if needs_private_env:
        archives.put_archive(prepared.environment_key, prepared.environment_body)

    with transaction.atomic():
        locked_env = HostedHarnessJob.no_workspace_objects.select_for_update().get(
            id=environment.id
        )
        locked_import = EvidenceImport.no_workspace_objects.select_for_update().get(
            id=evidence_import.id
        )
        existing_suite = locked_import.check_suite_version
        existing_env = locked_import.check_environment_version
        required_keys = {case.scenario_key for case in cases}
        existing_env_current = (
            existing_env is not None and existing_env.hash == prepared.environment_hash
        )
        if existing_suite is not None:
            existing_keys = set(
                HarnessSuiteMember.no_workspace_objects.filter(
                    suite_version_id=existing_suite.id,
                    scenario_key__in=required_keys,
                ).values_list("scenario_key", flat=True)
            )
            if required_keys.issubset(existing_keys) and (
                not needs_private_env or existing_env_current
            ):
                return (existing_env or base_env), existing_suite

        env_ver = base_env
        if needs_private_env:
            if existing_env_current and existing_env is not None:
                env_ver = existing_env
            else:
                env_ver = HarnessEnvironmentVersion.no_workspace_objects.create(
                    job=locked_env,
                    organization_id=locked_env.organization_id,
                    workspace_id=locked_env.workspace_id,
                    status=VersionStatus.ACTIVE,
                    origin=VersionOrigin.EVIDENCE_CHECK,
                    hash=prepared.environment_hash,
                    hash_kind=HashKind.TREE_V1,
                    parent=base_env,
                    agent_version_id=locked_env.agent_version_id,
                    evidence_import=locked_import,
                    created_by=locked_import.created_by,
                    summary=f"Private reproduce checks for import {locked_import.id}",
                    **prepared.environment_fields,
                )

        suite_ver = HarnessSuiteVersion.no_workspace_objects.create(
            job=locked_env,
            organization_id=locked_env.organization_id,
            workspace_id=locked_env.workspace_id,
            status=VersionStatus.ACTIVE,
            origin=VersionOrigin.EVIDENCE_CHECK,
            hash=prepared.suite_hash,
            hash_kind=HashKind.TREE_V1,
            parent=base_suite,
            authored_against=env_ver,
            evidence_import=locked_import,
            created_by=locked_import.created_by,
            summary=f"Private reproduce suite ({len(new_docs)} drafts) for import {locked_import.id}",
            scenario_count=len(prepared.scenarios),
            **prepared.suite_fields,
        )
        HarnessSuiteMember.no_workspace_objects.bulk_create(
            [
                HarnessSuiteMember(
                    suite_version=suite_ver,
                    scenario_id=member.scenario_id,
                    scenario_key=member.scenario_key,
                    number=member.number,
                    content=member.content,
                )
                for member in HarnessSuiteMember.no_workspace_objects.filter(
                    suite_version_id=base_suite.id
                )
            ]
        )
        paired = pair_scenarios(locked_env, new_docs, prune=False, exact=True)
        add_members(suite_ver, paired)
        # Keep private reproduce scenarios invisible on the environment's Scenarios tab.
        HostedHarnessScenario.no_workspace_objects.filter(
            id__in=[row.id for row, _doc in paired]
        ).update(deleted=True, deleted_at=timezone.now())

        locked_import.check_suite_version = suite_ver
        locked_import.check_environment_version = env_ver if needs_private_env else None
        locked_import.save(
            update_fields=[
                "check_suite_version",
                "check_environment_version",
                "updated_at",
            ]
        )
    return env_ver, suite_ver


def _dispatch_run(run: HostedHarnessJob) -> None:
    from simulate.services.hosted_harness_ingress import public_base_url

    retry = (run.payload or {}).get("retry") or {}
    start_hosted_harness_gateway_workflow(
        str(run.id),
        public_base_url(),
        int(retry.get("max_infrastructure_attempts", 3)),
        int(retry.get("initial_backoff_seconds", 10)),
        int(retry.get("max_backoff_seconds", 120)),
    )


def _chunk_size(trials: int) -> int:
    max_exec = int(getattr(settings, "HARNESS_MAX_EXECUTIONS_PER_RUN", 200))
    return max(1, min(MAX_SCENARIOS_PER_CHUNK, max_exec // max(1, trials)))


def _max_concurrent_chunks() -> int:
    raw = getattr(
        settings,
        "EVIDENCE_REPRODUCE_MAX_CONCURRENT_CHUNKS",
        DEFAULT_MAX_CONCURRENT_CHUNKS,
    )
    try:
        parsed = int(raw)
    except (TypeError, ValueError):
        return DEFAULT_MAX_CONCURRENT_CHUNKS
    return max(1, parsed)


def _is_case_unsettled(case: EvidenceImportCase) -> bool:
    return not isinstance(case.reproduction, dict) or case.reproduction.get(
        "status"
    ) in ("pending", "running")


def _chunk_has_unsettled(chunk_cases: list[EvidenceImportCase]) -> bool:
    return any(_is_case_unsettled(c) for c in chunk_cases)


def _is_chunk_active(repro_run: EvidenceReproduceRun) -> bool:
    run = repro_run.run
    if run.state not in _TERMINAL_STATES:
        return True
    return (
        run.test_execution_id is not None
        and run.test_execution is not None
        and run.test_execution.status not in _EXECUTION_TERMINAL_STATES
    )


def _mark_cases_failed(cases: list[EvidenceImportCase], trials: int) -> None:
    if not cases:
        return
    now = timezone.now()
    failed_payload = CaseReproduction(
        status="failed",
        trials=trials,
        completed_at=now.isoformat(),
    ).model_dump(mode="json")
    EvidenceImportCase.no_workspace_objects.filter(id__in=[c.id for c in cases]).update(
        reproduction=failed_payload, updated_at=now
    )


def _launch_reproduce_chunks(
    evidence_import: EvidenceImport,
    cases: list[EvidenceImportCase],
    existing_by_chunk: dict[int, EvidenceReproduceRun] | None = None,
    *,
    active_chunk_indices: set[int] | None = None,
    relaunch_from_run_id: dict[int, str] | None = None,
    canceled_relaunch_links: dict[int, EvidenceReproduceRun] | None = None,
    skip_dispatch_chunk_indices: set[int] | None = None,
) -> bool:
    """Build private versions and idempotently launch/dispatch chunked check
    runs for ``cases``, keeping at most ``_max_concurrent_chunks()`` active at
    once. Returns True if at least one chunk is active or launched, False if
    all remaining chunks failed before dispatch."""
    environment = evidence_import.environment
    trials = max(1, min(20, int(evidence_import.reproduce_trials or 1)))
    existing_by_chunk = existing_by_chunk or {}
    skipped_dispatch = skip_dispatch_chunk_indices or set()
    canceled_links = canceled_relaunch_links or {}
    per_chunk = _chunk_size(trials)
    cases_by_id = {str(c.id): c for c in cases}

    non_terminal_indices = {
        idx
        for idx, rr in existing_by_chunk.items()
        if idx not in skipped_dispatch and rr.run.state not in _TERMINAL_STATES
    }
    if active_chunk_indices is None:
        active_indices = non_terminal_indices | {
            idx
            for idx, rr in existing_by_chunk.items()
            if idx not in skipped_dispatch and _is_chunk_active(rr)
        }
    else:
        active_indices = non_terminal_indices | active_chunk_indices
    active_count = len(active_indices)
    open_slots = max(0, _max_concurrent_chunks() - active_count)

    non_terminal_case_ids: set[str] = {
        cid
        for idx, rr in existing_by_chunk.items()
        if idx not in skipped_dispatch
        and (rr.run.state not in _TERMINAL_STATES or _is_chunk_active(rr))
        for cid in (rr.case_ids or [])
    }
    covered_case_ids: set[str] = {
        cid for rr in existing_by_chunk.values() for cid in (rr.case_ids or [])
    } | {cid for rr in canceled_links.values() for cid in (rr.case_ids or [])}

    pending_chunks: list[tuple[int, list[EvidenceImportCase]]] = []
    # Relaunch each canceled link using its own unsettled case_ids (excluding
    # any cases already owned by another non-terminal link), never a positional
    # slice of the shifted eligible list.
    for idx, canceled_link in sorted(canceled_links.items()):
        link_targets = [
            cases_by_id[cid]
            for cid in (canceled_link.case_ids or [])
            if cid in cases_by_id
            and _is_case_unsettled(cases_by_id[cid])
            and cid not in non_terminal_case_ids
        ]
        if link_targets:
            pending_chunks.append((idx, link_targets))

    uncovered_unsettled = [
        c
        for c in cases
        if _is_case_unsettled(c)
        and str(c.id) not in covered_case_ids
        and str(c.id) not in non_terminal_case_ids
    ]
    used_indices = set(existing_by_chunk) | set(canceled_links)
    next_idx = 0
    for start in range(0, len(uncovered_unsettled), per_chunk):
        while next_idx in used_indices:
            next_idx += 1
        pending_chunks.append(
            (next_idx, uncovered_unsettled[start : start + per_chunk])
        )
        used_indices.add(next_idx)
        next_idx += 1

    chunks_to_launch = pending_chunks[:open_slots]
    unlaunched_cases = [case for _idx, chunk in pending_chunks for case in chunk]

    try:
        if chunks_to_launch:
            from simulate.services.harness_provider import _refuse_paused_run

            # Refuse paused platform telephony before building private versions or
            # deleting canceled relaunch links.
            _refuse_paused_run(environment)
            require_harness_call_usage(environment)
            env_ver, suite_ver = _build_private_versions(
                environment, evidence_import, cases
            )
            evidence_import.refresh_from_db(
                fields=["check_suite_version", "check_environment_version"]
            )
            picks = VersionPicks(
                environment_version_id=env_ver.id,
                suite_version_id=suite_ver.id,
            )
        else:
            picks = None
    except Exception as exc:  # noqa: BLE001 - fail closed into per-case failed badge
        logger.warning(
            "evidence_reproduce_launch_failed",
            evidence_import=str(evidence_import.id),
            error=str(exc),
        )
        _mark_cases_failed(unlaunched_cases, trials)
        return active_count > 0

    any_active = active_count > 0
    now = timezone.now()
    relaunch_prev = relaunch_from_run_id or {}
    for idx, existing_link in existing_by_chunk.items():
        if idx in skipped_dispatch:
            continue
        if existing_link.run.state == HostedHarnessJob.State.QUEUED:
            try:
                _dispatch_run(existing_link.run)
            except Exception as exc:  # noqa: BLE001 - next workflow tick retries
                logger.warning(
                    "evidence_reproduce_dispatch_retry_failed",
                    evidence_import=str(evidence_import.id),
                    chunk_index=idx,
                    run_id=str(existing_link.run_id),
                    error=str(exc),
                )

    for idx, target_cases in chunks_to_launch:
        prev_run_id = relaunch_prev.get(idx)
        idempotency_key = (
            f"evidence-repro:{evidence_import.id}:c{idx}:r{prev_run_id}"
            if prev_run_id
            else f"evidence-repro:{evidence_import.id}:c{idx}"
        )
        try:
            link_to_delete = canceled_links.get(idx)
            if link_to_delete is not None:
                link_to_delete.delete()
            run, created = create_selected_harness_run(
                environment,
                scenario_keys=[c.scenario_key for c in target_cases],
                trials=trials,
                idempotency_key=idempotency_key,
                picks=picks,
                for_agent_fix=True,
                reproduce_import=evidence_import,
                reproduce_chunk_index=idx,
                reproduce_case_ids=[str(c.id) for c in target_cases],
            )
            if run.state not in _TERMINAL_STATES:
                any_active = True
            if created or run.state == HostedHarnessJob.State.QUEUED:
                _dispatch_run(run)
            running_payload = CaseReproduction(
                status="running", trials=trials, run_id=str(run.id)
            ).model_dump(mode="json")
            EvidenceImportCase.no_workspace_objects.filter(
                id__in=[c.id for c in target_cases]
            ).update(reproduction=running_payload, updated_at=now)
            any_active = True
        except Exception as exc:  # noqa: BLE001 - isolate failure to this chunk
            logger.warning(
                "evidence_reproduce_chunk_failed",
                evidence_import=str(evidence_import.id),
                chunk_index=idx,
                error=str(exc),
            )
            _mark_cases_failed(target_cases, trials)

    return any_active


def _settle_chunk(
    repro_run: EvidenceReproduceRun,
    cases_by_id: dict[str, EvidenceImportCase],
    trials: int,
) -> None:
    """Compute and store per-case ``CaseReproduction`` verdicts for a terminal
    chunk run from both sub-goal receipts and required platform evals."""
    run = repro_run.run
    chunk_cases = [
        cases_by_id[cid] for cid in (repro_run.case_ids or []) if cid in cases_by_id
    ]
    if not chunk_cases:
        return
    withheld_q = Q(
        **{
            f"execution__call_execution__call_metadata__{HARNESS_VERDICT_WITHHELD_KEY}": True
        }
    ) | Q(
        execution__isnull=True,
        **{
            f"scenario__call_execution__call_metadata__{HARNESS_VERDICT_WITHHELD_KEY}": True
        },
    )
    receipts = list(
        current_run_receipts(run)
        .annotate(
            _withheld=Case(
                When(withheld_q, then=Value(True)),
                default=Value(False),
                output_field=BooleanField(),
            ),
            _unverified=Case(
                When(
                    execution__isnull=False,
                    then=KeyTransform(
                        UNVERIFIED_KEY, F("execution__call_execution__call_metadata")
                    ),
                ),
                default=KeyTransform(
                    UNVERIFIED_KEY, F("scenario__call_execution__call_metadata")
                ),
                output_field=JSONField(),
            ),
        )
        .values(
            "scenario__scenario_key",
            "execution__source_scenario__scenario_key",
            "body",
            "status",
            "execution__call_execution_id",
            "scenario__call_execution_id",
            "_withheld",
            "_unverified",
        )
    )
    by_key: dict[str, list[dict[str, Any]]] = defaultdict(list)
    call_ids = []
    for row in receipts:
        key = (
            row["execution__source_scenario__scenario_key"]
            or row["scenario__scenario_key"]
            or ""
        )
        call_id = (
            row["execution__call_execution_id"] or row["scenario__call_execution_id"]
        )
        normalized = {
            "body": row["body"] if isinstance(row["body"], dict) else {},
            "status": row["status"],
            "call_execution_id": call_id,
            "withheld": bool(row["_withheld"]),
            "unverified": (
                row["_unverified"] if isinstance(row["_unverified"], list) else None
            ),
        }
        if key:
            by_key[key].append(normalized)
        if call_id:
            call_ids.append(call_id)

    # Also check required platform evals configured on the environment's run_test.
    failed_eval_calls: set[str] = set()
    if run.test_execution_id and call_ids:
        execution = run.test_execution
        if execution is not None:
            live_evals = live_eval_specs(execution.run_test_id)
            configs, _ = build_evaluation_catalog(execution, live_evals=live_evals)
            required_ids = live_evals.required_ids()
            required = [
                (c["id"], live_evals[c["id"]])
                for c in configs
                if c["id"] in required_ids
            ]
            if required:
                for call in CallExecution.no_workspace_objects.filter(
                    id__in=call_ids
                ).only("id", "eval_outputs"):
                    outputs = call.eval_outputs or {}
                    for eval_id, live in required:
                        entry = outputs.get(eval_id)
                        if (
                            isinstance(entry, dict)
                            and judge_stored_eval(entry, live.spec).outcome == "failed"
                        ):
                            failed_eval_calls.add(str(call.id))
                            break

    now = timezone.now()
    now_iso = now.isoformat()
    updated: list[EvidenceImportCase] = []
    for case in chunk_cases:
        rows = by_key.get(case.scenario_key, [])
        passed = failed = errored = 0
        for receipt in rows:
            body = dict(receipt["body"])
            raw_status = receipt["status"]
            if raw_status is not None and "status" not in body:
                body["status"] = raw_status
            if receipt["withheld"]:
                if isinstance(body.get("sub_goals"), list):
                    body["sub_goals"] = withheld_sub_goals(body["sub_goals"])
                if isinstance(body.get("evaluations"), list):
                    body["evaluations"] = withheld_receipt_evaluations(
                        body["evaluations"]
                    )
            if receipt["unverified"]:
                body = graded_receipt(body, receipt["unverified"])
            judged = judged_sub_goals(body)
            receipt_call_id = (
                str(receipt["call_execution_id"])
                if receipt["call_execution_id"]
                else ""
            )
            effective_status = (
                body.get("status") if receipt["unverified"] else raw_status
            )
            is_withheld_pass = (
                receipt["withheld"]
                and str(raw_status or "").strip().lower() in HARNESS_PASSED
            )
            is_unverified_no_score = (
                bool(receipt["unverified"])
                and str(effective_status or "").strip().lower() in HARNESS_NO_SCORE
            )
            if (
                False in judged.values()
                or receipt_call_id in failed_eval_calls
                or effective_status == "failed"
            ):
                failed += 1
            elif is_withheld_pass or is_unverified_no_score:
                continue
            elif effective_status == "passed":
                passed += 1
            else:
                errored += 1
        verdict: Literal["reproduced", "not_reproduced", "inconclusive", "failed"]
        if failed >= 1:
            verdict = "reproduced"
        elif passed >= 1:
            verdict = "not_reproduced"
        elif errored >= 1 or run.state != HostedHarnessJob.State.COMPLETED:
            verdict = "failed"
        else:
            verdict = "inconclusive"
        case.reproduction = CaseReproduction(
            status=verdict,
            trials=trials,
            passed=passed,
            failed=failed,
            errored=errored,
            run_id=str(run.id),
            completed_at=now_iso,
        ).model_dump(mode="json")
        case.updated_at = now
        updated.append(case)
    if updated:
        EvidenceImportCase.no_workspace_objects.bulk_update(
            updated, ["reproduction", "updated_at"]
        )


def _cancel_run_safe(run_id: str) -> None:
    try:
        cancel_hosted_harness_gateway_workflow(run_id)
    except Exception:  # noqa: BLE001 - best-effort cancellation on timeout
        logger.warning("evidence_reproduce_cancel_failed", run_id=run_id)


def _cancel_active_reproduce_runs(evidence_import_id: str) -> None:
    """Cancel any non-terminal reproduce runs for an import that no longer needs them."""
    runs = EvidenceReproduceRun.no_workspace_objects.filter(
        evidence_import__id=evidence_import_id
    ).select_related("run")
    for repro_run in runs:
        if repro_run.run.state not in _TERMINAL_STATES:
            _cancel_run_safe(str(repro_run.run_id))


def advance_reproduce(evidence_import_id: str) -> bool:
    """One Temporal activity tick for ``EvidenceReproduceWorkflow``.
    Returns True when all chunks are settled or timed out."""
    evidence_import = (
        EvidenceImport.no_workspace_objects.filter(id=evidence_import_id, deleted=False)
        .select_related(
            "environment",
            "environment__environment_version",
            "environment__suite_version",
            "check_suite_version",
            "check_environment_version",
            "created_by",
        )
        .first()
    )
    if evidence_import is None or evidence_import.reproduce_trials <= 0:
        _cancel_active_reproduce_runs(evidence_import_id)
        return True

    cases = list(
        EvidenceImportCase.no_workspace_objects.filter(
            evidence_import=evidence_import,
            status=EvidenceImportCase.Status.DRAFTED,
        ).order_by("position", "variant")
    )
    eligible = [c for c in cases if c.proposal_object_key and c.scenario_key]
    if not eligible:
        _cancel_active_reproduce_runs(evidence_import_id)
        return True

    existing_runs = list(
        EvidenceReproduceRun.no_workspace_objects.filter(
            evidence_import=evidence_import
        )
        .select_related("run", "run__test_execution")
        .order_by("chunk_index")
    )
    trials = max(1, int(evidence_import.reproduce_trials or 1))
    existing_by_chunk = {rr.chunk_index: rr for rr in existing_runs}
    cases_by_id = {str(c.id): c for c in eligible}
    now = timezone.now()
    still_running = False
    active_chunk_indices: set[int] = set()
    cancelled_chunk_indices: set[int] = set()
    relaunch_from_run_id: dict[int, str] = {}
    canceled_relaunch_links: dict[int, EvidenceReproduceRun] = {}

    for repro_run in existing_runs:
        run = repro_run.run
        chunk_cases = [
            cases_by_id[cid] for cid in (repro_run.case_ids or []) if cid in cases_by_id
        ]
        unsettled = [c for c in chunk_cases if _is_case_unsettled(c)]
        if not unsettled:
            if run.state not in _TERMINAL_STATES:
                if not chunk_cases:
                    _cancel_run_safe(str(run.id))
                    cancelled_chunk_indices.add(repro_run.chunk_index)
                else:
                    active_chunk_indices.add(repro_run.chunk_index)
            continue
        if run.state == HostedHarnessJob.State.CANCELED:
            restored = [c for c in unsettled if c.reproduction is None]
            if restored:
                # Settle any sibling cases still running/pending on the canceled run
                # so only cases restored to reproduction=None relaunch.
                non_restored_by_id = {
                    str(c.id): c for c in unsettled if c.reproduction is not None
                }
                if non_restored_by_id:
                    _settle_chunk(repro_run, non_restored_by_id, trials)
                # Restored DRAFTED cases (e.g. after unreject_cases) relaunch with a
                # fresh idempotency key instead of settling as failed or replaying
                # the canceled run. Defer deleting the link until the chunk acquires
                # a launch slot so deferred ticks preserve relaunch_from_run_id.
                relaunch_from_run_id[repro_run.chunk_index] = str(run.id)
                canceled_relaunch_links[repro_run.chunk_index] = repro_run
                existing_by_chunk.pop(repro_run.chunk_index, None)
                cancelled_chunk_indices.add(repro_run.chunk_index)
                continue
        timed_out = now - repro_run.created_at > REPRODUCE_TIMEOUT
        evals_done = (
            run.test_execution_id is None
            or run.test_execution is None
            or run.test_execution.status in _EXECUTION_TERMINAL_STATES
        )
        if run.state in _TERMINAL_STATES and (evals_done or timed_out):
            _settle_chunk(repro_run, cases_by_id, trials)
        elif timed_out:
            _cancel_run_safe(str(run.id))
            timed_out_payload = CaseReproduction(
                status="inconclusive",
                trials=trials,
                run_id=str(run.id),
                completed_at=now.isoformat(),
            ).model_dump(mode="json")
            EvidenceImportCase.no_workspace_objects.filter(
                id__in=[c.id for c in unsettled]
            ).update(reproduction=timed_out_payload, updated_at=now)
            for c in unsettled:
                c.reproduction = timed_out_payload
        else:
            still_running = True
            active_chunk_indices.add(repro_run.chunk_index)

    non_terminal_case_ids: set[str] = {
        cid
        for idx, rr in existing_by_chunk.items()
        if idx not in cancelled_chunk_indices
        and (rr.run.state not in _TERMINAL_STATES or _is_chunk_active(rr))
        for cid in (rr.case_ids or [])
    }
    has_canceled_relaunch = any(
        any(
            cid in cases_by_id
            and _is_case_unsettled(cases_by_id[cid])
            and cid not in non_terminal_case_ids
            for cid in (rr.case_ids or [])
        )
        for rr in canceled_relaunch_links.values()
    )
    covered_case_ids: set[str] = {
        cid for rr in existing_runs for cid in (rr.case_ids or [])
    }
    has_unlaunched = has_canceled_relaunch or any(
        _is_case_unsettled(c)
        and str(c.id) not in covered_case_ids
        and str(c.id) not in non_terminal_case_ids
        for c in eligible
    )
    has_undispatched = any(
        rr.run.state == HostedHarnessJob.State.QUEUED
        and rr.chunk_index not in cancelled_chunk_indices
        and any(cid in cases_by_id for cid in (rr.case_ids or []))
        for rr in existing_runs
    )
    if not existing_runs or has_unlaunched or has_undispatched:
        any_active = _launch_reproduce_chunks(
            evidence_import,
            eligible,
            existing_by_chunk,
            active_chunk_indices=active_chunk_indices,
            relaunch_from_run_id=relaunch_from_run_id,
            canceled_relaunch_links=canceled_relaunch_links,
            skip_dispatch_chunk_indices=cancelled_chunk_indices,
        )
        if any_active:
            return False

    return not still_running
