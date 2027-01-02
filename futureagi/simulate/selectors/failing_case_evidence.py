"""Reads for "From failing cases" in the Add scenarios drawer and the
extended ``RunReliabilityV3View`` failure-context enrichment.

Lists completed runs of an environment with failing or flaky cases and enriches
each failing/flaky reliability row with batched failure reasons, failed checks
(sub-goals + required platform evals), a transcript quote, and whether
variations for that (run, scenario) were already added or drafted.
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Mapping
from typing import Any
from uuid import UUID

from simulate.models import (
    CallExecution,
    CallTranscript,
    EvidenceImport,
    EvidenceImportCase,
    HostedHarnessJob,
    HostedHarnessScenario,
    TestExecution,
)
from simulate.selectors.agent_fix import judged_sub_goals
from simulate.selectors.runs import user_environment_runs
from simulate.services.evidence_import import _gone_from_suite, _stale_drafts
from simulate.services.harness_environment import run_summaries
from simulate.services.hosted_harness_ingestion import graded_call_receipt
from simulate.services.run_results_v3 import build_evaluation_catalog
from simulate.services.run_results_v3_queries import build_run_reliability
from simulate.services.run_results_v3_scoring import (
    judge_stored_eval,
    live_eval_specs,
)
from tracer.selectors.observe_evidence import SourceEvidence, Turn

MAX_QUOTE_CHARS = 240
_OPEN_REVIEW_STATUSES = (
    EvidenceImportCase.Status.PENDING,
    EvidenceImportCase.Status.QUEUED,
    EvidenceImportCase.Status.DRAFTED,
)


def failing_case_source_id(execution_id: UUID | str, scenario_key: str) -> str:
    """Canonical ``EvidenceImportCase.source_id`` for one failing case of a run."""
    return f"{execution_id}:{scenario_key}"


def _already_imported_cases(
    environment: HostedHarnessJob | None,
    execution_id: UUID,
    scenario_keys: list[str],
) -> dict[str, str]:
    """Return ``{scenario_key: 'added' | 'drafted'}`` for cases already imported
    from ``execution_id`` into ``environment``."""
    if environment is None or not scenario_keys:
        return {}
    rows = (
        EvidenceImportCase.no_workspace_objects.filter(
            evidence_import__environment=environment,
            evidence_import__deleted=False,
            evidence_import__source_kind=EvidenceImport.SourceKind.FAILING_CASE,
            source_run_id=execution_id,
            source_scenario_key__in=scenario_keys,
            status__in=(
                EvidenceImportCase.Status.ADDED,
                *_OPEN_REVIEW_STATUSES,
            ),
            duplicate_of__isnull=True,
        )
        .exclude(_stale_drafts(environment))
        .exclude(_gone_from_suite(environment))
        .values_list("source_scenario_key", "status")
    )
    states: dict[str, str] = {}
    for key, st in rows:
        if st == EvidenceImportCase.Status.ADDED:
            states[key] = "added"
        elif states.get(key) != "added":
            states[key] = "drafted"
    return states


def _row_call_ids(row: Mapping[str, Any]) -> list[str]:
    """Call IDs for a reliability row, reading ``trials`` (or legacy ``call_ids``)."""
    if row.get("call_ids"):
        return [str(cid) for cid in row["call_ids"] if cid]
    return [
        str(trial["call_execution_id"])
        for trial in (row.get("trials") or ())
        if isinstance(trial, Mapping) and trial.get("call_execution_id")
    ]


def _failing_trial_context(
    execution: TestExecution, rows: list[dict[str, Any]]
) -> dict[str, dict[str, Any]]:
    """Batch-fetch failure reasons, failed checks, and one transcript quote per
    failing/flaky reliability row in two queries (calls + transcripts)."""
    all_call_ids: list[str] = []
    for row in rows:
        all_call_ids.extend(_row_call_ids(row))
    if not all_call_ids:
        return {}

    calls_by_id = {
        str(call.id): call
        for call in CallExecution.no_workspace_objects.filter(
            id__in=all_call_ids, test_execution=execution
        ).only("id", "status", "call_metadata", "eval_outputs")
    }
    live_evals = live_eval_specs(execution.run_test_id)
    configs, _ = build_evaluation_catalog(execution, live_evals=live_evals)
    required_ids = live_evals.required_ids()
    required_configs = [
        (c["id"], c["name"], live)
        for c in configs
        if c["id"] in required_ids and (live := live_evals.get(c["id"])) is not None
    ]

    # Pick one failing call per scenario so transcript read stays bounded.
    chosen_call_for_scenario: dict[str, CallExecution] = {}
    failed_checks_by_scenario: dict[str, list[dict[str, str]]] = {}

    for row in rows:
        key = row["scenario_key"]
        checks: list[dict[str, str]] = []
        seen_names: set[str] = set()
        picked: CallExecution | None = None
        row_cids = _row_call_ids(row)
        for cid in row_cids:
            call = calls_by_id.get(cid)
            if call is None:
                continue
            meta = call.call_metadata or {}
            receipt = graded_call_receipt(meta)
            receipt = receipt if isinstance(receipt, dict) else {}
            sub_goals_raw = receipt.get("sub_goals") or []
            reasons_by_name = {
                str(sg.get("name")): str(sg.get("reason") or "")
                for sg in sub_goals_raw
                if isinstance(sg, dict) and sg.get("name")
            }
            judged = judged_sub_goals(receipt) if isinstance(receipt, dict) else {}
            trial_failed = False
            for name, passed in judged.items():
                if passed is False:
                    trial_failed = True
                    if name not in seen_names:
                        seen_names.add(name)
                        checks.append(
                            {
                                "name": name,
                                "kind": "sub_goal",
                                "reason": reasons_by_name.get(name, "")[:240],
                            }
                        )
            eval_outputs = call.eval_outputs or {}
            for eval_id, eval_name, live in required_configs:
                entry = eval_outputs.get(eval_id)
                if not isinstance(entry, dict):
                    continue
                if judge_stored_eval(entry, live.spec).outcome == "failed":
                    trial_failed = True
                    if eval_name not in seen_names:
                        seen_names.add(eval_name)
                        checks.append(
                            {
                                "name": eval_name,
                                "kind": "evaluation",
                                "reason": str(entry.get("reason") or "")[:240],
                            }
                        )
            if (trial_failed or receipt.get("status") == "failed") and picked is None:
                picked = call
        if picked is None and row_cids:
            picked = calls_by_id.get(row_cids[0])
        if picked is not None:
            chosen_call_for_scenario[key] = picked
        failed_checks_by_scenario[key] = checks

    # Single query for transcripts of the chosen failing calls.
    chosen_ids = [c.id for c in chosen_call_for_scenario.values()]
    turns_by_call: dict[UUID, list[CallTranscript]] = defaultdict(list)
    if chosen_ids:
        for seg in CallTranscript.no_workspace_objects.filter(
            call_execution_id__in=chosen_ids,
            speaker_role__in=(
                CallTranscript.SpeakerRole.USER,
                CallTranscript.SpeakerRole.ASSISTANT,
            ),
        ).order_by("call_execution_id", "start_time_ms"):
            turns_by_call[seg.call_execution_id].append(seg)

    context: dict[str, dict[str, Any]] = {}
    for row in rows:
        key = row["scenario_key"]
        checks = failed_checks_by_scenario.get(key, [])
        picked = chosen_call_for_scenario.get(key)
        quote = ""
        quote_role = ""
        quote_turn: int | None = None
        if picked is not None:
            segs = turns_by_call.get(picked.id, [])
            # Prefer the last assistant turn (where failures most often occur), else last user turn.
            for idx in range(len(segs) - 1, -1, -1):
                if (
                    segs[idx].speaker_role == CallTranscript.SpeakerRole.ASSISTANT
                    and (segs[idx].content or "").strip()
                ):
                    quote = (segs[idx].content or "").strip()[:MAX_QUOTE_CHARS]
                    quote_role = "agent"
                    quote_turn = idx + 1
                    break
            if not quote and segs:
                last = segs[-1]
                quote = (last.content or "").strip()[:MAX_QUOTE_CHARS]
                quote_role = (
                    "agent"
                    if last.speaker_role == CallTranscript.SpeakerRole.ASSISTANT
                    else "user"
                )
                quote_turn = len(segs)
        primary = checks[0] if checks else None
        context[key] = {
            "failed_checks": checks,
            "primary_failure_name": primary["name"] if primary else "",
            "primary_failure_reason": primary["reason"] if primary else "",
            "quote": quote,
            "quote_role": quote_role,
            "quote_turn": quote_turn,
            "sample_call_id": str(picked.id) if picked is not None else None,
        }
    return context


def enrich_reliability_rows(
    execution: TestExecution,
    reliability: dict[str, Any],
    *,
    failing_only: bool = False,
    include_failure_context: bool = False,
    environment: HostedHarnessJob | None = None,
) -> dict[str, Any]:
    """Optionally filter ``build_run_reliability`` to failing/flaky rows and
    attach batched failure context + already-added status."""
    rows = list(reliability.get("rows") or [])
    if failing_only:
        rows = [r for r in rows if r.get("verdict") in ("failed", "flaky")]
    if include_failure_context:
        if environment is None:
            env_job = (
                HostedHarnessJob.no_workspace_objects.filter(
                    test_execution=execution, deleted=False
                )
                .select_related("environment")
                .first()
            )
            environment = (env_job.environment or env_job) if env_job else None
        ctx = _failing_trial_context(execution, rows)
        scenario_keys = [r["scenario_key"] for r in rows]
        imported = _already_imported_cases(environment, execution.id, scenario_keys)
        scenario_names: dict[str, str] = {}
        if environment is not None and scenario_keys:
            scenario_names = {
                s_key: s_name
                for s_key, s_name in HostedHarnessScenario.no_workspace_objects.filter(
                    job=environment,
                    scenario_key__in=scenario_keys,
                ).values_list("scenario_key", "name")
                if s_name
            }
        enriched = []
        for row in rows:
            key = row["scenario_key"]
            state = imported.get(key)
            current_name = row.get("scenario") or ""
            resolved_name = (
                scenario_names.get(key, current_name)
                if not current_name or current_name == key
                else current_name
            )
            enriched.append(
                {
                    **row,
                    "scenario": resolved_name,
                    "failure_context": ctx.get(
                        key,
                        {
                            "failed_checks": [],
                            "primary_failure_name": "",
                            "primary_failure_reason": "",
                            "quote": "",
                            "quote_role": "",
                            "quote_turn": None,
                            "sample_call_id": None,
                        },
                    ),
                    "already_added": state == "added",
                    "already_drafted": state == "drafted",
                }
            )
        rows = enriched
    return {**reliability, "rows": rows}


def failing_case_runs(
    environment: HostedHarnessJob, *, limit: int = 20
) -> list[dict[str, Any]]:
    """Recent completed runs of ``environment`` with summary counts, newest first,
    for the "From failing cases" run picker."""
    jobs = list(
        user_environment_runs(environment)
        .filter(
            deleted=False,
            test_execution__isnull=False,
            state=HostedHarnessJob.State.COMPLETED,
        )
        .select_related("test_execution__agent_version", "test_execution__run_test")
        .order_by("-created_at")[:limit]
    )
    executions = [job.test_execution for job in jobs if job.test_execution is not None]
    summaries = run_summaries(executions)
    # Count distinct scenarios with >=1 failed trial across these runs in one
    # query so flaky runs and runs without receipt backfills match the picker.
    failed_scenarios_by_exec: dict[UUID, set[str]] = defaultdict(set)
    if executions:
        for exec_id, scenario_id, meta in CallExecution.no_workspace_objects.filter(
            test_execution_id__in=[e.id for e in executions],
            call_metadata__harness_outcome_status="failed",
        ).values_list("test_execution_id", "scenario_id", "call_metadata"):
            meta_dict = meta if isinstance(meta, dict) else {}
            key = str(meta_dict.get("harness_scenario_key") or scenario_id or "")
            if key:
                failed_scenarios_by_exec[exec_id].add(key)
    items = []
    for execution in executions:
        summary = summaries.get(execution.id)
        if not summary:
            continue
        outcome_failed = max(
            int(summary.get("outcome_failed") or 0),
            len(failed_scenarios_by_exec.get(execution.id, set())),
        )
        items.append(
            {
                "test_execution_id": str(execution.id),
                "run_test_id": str(execution.run_test_id),
                "run_number": summary.get("run_number"),
                "status": summary.get("status"),
                "agent_version": summary.get("agent_version"),
                "trials": execution.trials or 1,
                "total_scenarios": execution.total_scenarios or 0,
                "outcome_passed": summary.get("outcome_passed") or 0,
                "outcome_failed": outcome_failed,
                "pass_rate": summary.get("pass_rate"),
                "started_at": summary.get("started_at"),
                "completed_at": summary.get("completed_at"),
            }
        )
    return items


def failing_cases_picker(
    environment: HostedHarnessJob,
    *,
    run_id: UUID | None = None,
    limit: int = 20,
) -> dict[str, Any]:
    """Completed runs of ``environment`` plus the failing/flaky cases of
    ``run_id`` (or the newest completed run with failures, falling back to the
    newest completed run)."""
    runs = failing_case_runs(environment, limit=limit)
    if not runs:
        return {"runs": [], "selected_run_id": None, "cases": []}

    selected_id = str(run_id) if run_id is not None else None
    if selected_id is None or not any(
        r["test_execution_id"] == selected_id for r in runs
    ):
        with_failures = next(
            (r["test_execution_id"] for r in runs if (r["outcome_failed"] or 0) > 0),
            None,
        )
        selected_id = with_failures or runs[0]["test_execution_id"]

    execution = (
        TestExecution.no_workspace_objects.filter(id=selected_id)
        .select_related("run_test", "agent_version")
        .first()
    )
    if execution is None:
        return {"runs": runs, "selected_run_id": selected_id, "cases": []}

    reliability = build_run_reliability(execution)
    enriched = enrich_reliability_rows(
        execution,
        reliability,
        failing_only=True,
        include_failure_context=True,
        environment=environment,
    )
    failing_rows = [{**row, "call_ids": _row_call_ids(row)} for row in enriched["rows"]]
    for run_item in runs:
        if run_item["test_execution_id"] == selected_id:
            run_item["outcome_failed"] = len(failing_rows)
            break
    return {
        "runs": runs,
        "selected_run_id": selected_id,
        "cases": failing_rows,
    }


def failing_case_evidence(
    cases: list[EvidenceImportCase],
    *,
    failing_only: bool = False,
) -> dict[str, SourceEvidence]:
    """Read failing-run transcripts and failure context for failing-case import
    cases so the builder prompt, bundle view, and redaction work uniformly."""
    by_run: dict[UUID, list[EvidenceImportCase]] = defaultdict(list)
    for case in cases:
        if case.source_run_id and case.source_scenario_key:
            by_run[case.source_run_id].append(case)
    if not by_run:
        return {}

    executions = {
        ex.id: ex
        for ex in TestExecution.no_workspace_objects.filter(
            id__in=list(by_run)
        ).select_related("run_test")
    }
    found: dict[str, SourceEvidence] = {}
    for run_id, run_cases in by_run.items():
        execution = executions.get(run_id)
        if execution is None:
            continue
        reliability = build_run_reliability(execution)
        wanted = {c.source_scenario_key for c in run_cases}
        rows = [
            r
            for r in reliability.get("rows") or []
            if r.get("scenario_key") in wanted
            and (not failing_only or r.get("verdict") in ("failed", "flaky"))
        ]
        if not rows:
            continue
        ctx_by_key = _failing_trial_context(execution, rows)
        sample_ids = [
            ctx["sample_call_id"]
            for ctx in ctx_by_key.values()
            if ctx.get("sample_call_id")
        ]
        turns_by_call: dict[str, list[CallTranscript]] = defaultdict(list)
        if sample_ids:
            for seg in CallTranscript.no_workspace_objects.filter(
                call_execution_id__in=sample_ids,
                speaker_role__in=(
                    CallTranscript.SpeakerRole.USER,
                    CallTranscript.SpeakerRole.ASSISTANT,
                ),
            ).order_by("call_execution_id", "start_time_ms"):
                turns_by_call[str(seg.call_execution_id)].append(seg)
        calls_by_id = {
            str(c.id): c
            for c in CallExecution.no_workspace_objects.filter(id__in=sample_ids).only(
                "id", "started_at", "completed_at"
            )
        }
        row_by_key = {r["scenario_key"]: r for r in rows}
        for case in run_cases:
            key = case.source_scenario_key
            row = row_by_key.get(key)
            ctx = ctx_by_key.get(key)
            if row is None or ctx is None:
                continue
            call_id = ctx.get("sample_call_id")
            call = calls_by_id.get(call_id) if call_id else None
            segs = turns_by_call.get(call_id, []) if call_id else []
            turns = tuple(
                Turn(
                    role=(
                        "agent"
                        if seg.speaker_role == CallTranscript.SpeakerRole.ASSISTANT
                        else "user"
                    ),
                    text=(seg.content or "").strip()[:2000],
                    truncated=len((seg.content or "").strip()) > 2000,
                    trace_id="",
                    at=None,
                )
                for seg in segs
                if (seg.content or "").strip()
            )
            failed_names = [
                f"{chk['name']}: {chk['reason']}" if chk.get("reason") else chk["name"]
                for chk in ctx.get("failed_checks") or []
            ]
            expected_summary = (
                f"Parent scenario `{key}` ({row.get('verdict', 'failed')}: "
                f"{row.get('failed', 0)}/{row.get('evaluated', 0)} trials failed). "
                + (
                    "Failed checks: " + "; ".join(failed_names)
                    if failed_names
                    else "Failed on the current agent version."
                )
            )
            found[case.source_id] = SourceEvidence(
                source_id=case.source_id,
                trace_ids=(),
                started_at=call.started_at if call else execution.started_at,
                ended_at=call.completed_at if call else execution.completed_at,
                turns=turns,
                turns_truncated=False,
                turns_omitted=0,
                transcript_unreadable=False,
                tool_calls=(),
                tool_calls_truncated=False,
                labels=(),
                expected=expected_summary,
            )
    return found
