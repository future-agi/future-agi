"""The run report of a composition's run (`api_contracts/harness/environment-releases.md` §7.7).

The manifest and releases are frozen. Each sealed trial is scored like its call in run results.
"""

from __future__ import annotations

from typing import Any

from simulate.models import (
    HarnessEnvironmentRelease,
    HarnessRunManifest,
    HarnessSuiteRelease,
    HostedHarnessJob,
)
from simulate.services.harness_releases import _error, _visible, held_composition
from simulate.services.hosted_harness import current_run_receipts
from simulate.services.run_reliability_v3 import scenario_result
from simulate.services.run_results_v3_queries import run_calls_queryset

MANIFEST_FIELDS = (
    "digest",
    "environment",
    "suite",
    "binding",
    "binding_proof",
    "agent",
    "selection",
    "simulator",
    "scorer",
    "runtime",
)
# Contract §5, the same rule as `fi.alk.harness.releases.compare`.
COMPARABLE_FIELDS = ("environment", "suite", "simulator", "scorer", "runtime")
ENVIRONMENT_FAULT = "errored"
_CONCLUSIVE_OUTCOMES = frozenset({"passed", "failed"})


def run_manifest(run: HostedHarnessJob) -> dict[str, Any] | None:
    row = HarnessRunManifest.no_workspace_objects.filter(job=run).first()
    return row.document if row is not None else None


def differing_fields(first: dict[str, Any], second: dict[str, Any]) -> list[str]:
    differing = [
        field for field in COMPARABLE_FIELDS if first.get(field) != second.get(field)
    ]
    first_selection = first.get("selection") or {}
    second_selection = second.get("selection") or {}
    for field in ("scenario_keys", "trials"):
        if first_selection.get(field) != second_selection.get(field):
            differing.append(f"selection.{field}")
    return differing


def _rate(numerator: int, denominator: int) -> float | None:
    return numerator / denominator if denominator else None


def _root(suite: HarnessSuiteRelease) -> HarnessSuiteRelease:
    while suite.parent_id and (parent := suite.parent) is not None:
        suite = parent
    return suite


def _coverage(
    organization, composition: dict[str, Any], suite: HarnessSuiteRelease
) -> dict[str, Any]:
    keys = [entry["key"] for entry in suite.manifest["scenarios"]]
    unscorable = [
        entry["scenario_key"]
        for entry in (composition.get("alignment") or {}).get("unscorable") or []
    ]
    chain = composition["environment"]
    extension = (
        _visible(HarnessEnvironmentRelease, organization, chain[-1]["digest"])
        if len(chain) > 1
        else None
    )
    return {
        "runnable": sum(1 for key in keys if key not in unscorable),
        "suite_scenarios": len(keys),
        "base_scenarios": len(_root(suite).manifest["scenarios"]),
        "unscorable": unscorable,
        "extension_tools": (
            [tool["name"] for tool in extension.tools] if extension else []
        ),
    }


def _scenario(
    key: str,
    entry: dict[str, Any],
    persona: dict[str, Any],
    statuses: dict[int, str],
    trials: int,
) -> dict[str, Any]:
    from simulate.services.harness_releases import scenario_folder

    outcomes = [statuses.get(index) for index in range(1, trials + 1)]
    passed = outcomes.count("passed")
    failed = outcomes.count("failed")
    name = (
        str(entry.get("name") or "").strip()
        or scenario_folder(entry).rsplit("/", 1)[-1]
    )
    return {
        "scenario_key": key,
        "name": name,
        "use_case": persona.get("scenario_name") or "",
        "origin": entry["origin"],
        "trials": outcomes,
        "pass_1": _rate(passed, passed + failed),
        "passed_all": scenario_result(outcomes) == "passed",
        "_passed": passed,
        "_failed": failed,
        "_eligible_k": bool(outcomes)
        and all(outcome in _CONCLUSIVE_OUTCOMES for outcome in outcomes),
    }


def _summary(scenarios: list[dict[str, Any]]) -> dict[str, Any]:
    passed = sum(one["_passed"] for one in scenarios)
    failed = sum(one["_failed"] for one in scenarios)
    eligible = [one for one in scenarios if one["_eligible_k"]]
    return {
        "scenarios": len(scenarios),
        "pass_1": _rate(passed, passed + failed),
        "pass_k": _rate(sum(one["passed_all"] for one in eligible), len(eligible)),
        "pass_k_excluded": len(scenarios) - len(eligible),
    }


def run_report(
    environment: HostedHarnessJob,
    run: HostedHarnessJob,
    manifest: dict[str, Any],
    *,
    baseline_run_id: str | None = None,
    baseline_manifest: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """The report of `run`, a run of the composition `environment` frozen as `manifest`.

    A trial without a receipt yet is `null`: it is neither passed nor failed, so it stays out of
    `pass_1`, and its scenario is excluded from `pass_k` until every trial has a conclusive
    outcome (`passed` or `failed`).

    Read from what the run froze, never the composition's current state: a later chat edit gives
    the composition another suite, which must not change an earlier run's scenarios or coverage.
    """
    # The composition as it stood when this run was submitted, copied onto the run job.
    composition = held_composition(run)
    suite = _visible(
        HarnessSuiteRelease, environment.organization, manifest["suite"]["digest"]
    )
    if suite is None:
        raise _error(
            "release_not_found", "the run's suite release no longer exists", 404
        )
    by_key = {entry["key"]: entry for entry in suite.manifest["scenarios"]}
    personas = {persona["scenario_key"]: persona for persona in suite.personas}
    trials = manifest["selection"]["trials"]
    statuses: dict[str, dict[int, str]] = {}
    benchmark_trial_rows: list[dict[str, Any]] = []
    if run.test_execution is not None:
        # result_outcome is a query annotation, not a CallExecution model field.
        trials_with_receipts = (
            run_calls_queryset(run.test_execution)  # type: ignore[misc]
            .filter(
                hosted_harness_execution__receipt__job=run,
                hosted_harness_execution__receipt__deleted=False,
                # Only receipts that still represent results; a rerun's
                # replaced attempts are history, not current outcomes.
                hosted_harness_execution__receipt__in=current_run_receipts(run),
            )
            .values_list(
                "hosted_harness_execution__source_scenario__scenario_key",
                "hosted_harness_execution__trial_index",
                "hosted_harness_execution__receipt__status",
                "result_outcome",
                "call_metadata",
                "hosted_harness_execution__receipt__body",
            )
        )
        for (
            key,
            trial_index,
            sealed,
            outcome,
            call_metadata,
            receipt_body,
        ) in trials_with_receipts:
            if sealed == "skipped":
                classification = sealed
            elif outcome in {"passed", "failed"}:
                classification = outcome
            elif sealed == ENVIRONMENT_FAULT:
                classification = sealed
            else:
                classification = "no_score"
            statuses.setdefault(key, {})[trial_index] = classification
            benchmark_trial_rows.append(
                {
                    "scenario_key": key,
                    "trial_index": trial_index,
                    "call_metadata": call_metadata or {},
                    "receipt_body": receipt_body or {},
                }
            )
    scenarios = [
        _scenario(key, by_key[key], personas[key], statuses.get(key, {}), trials)
        for key in manifest["selection"]["scenario_keys"]
    ]
    use_cases: dict[str, list[dict[str, Any]]] = {}
    for one in scenarios:
        use_cases.setdefault(one["use_case"], []).append(one)
    comparability = None
    if baseline_run_id is not None and baseline_manifest is not None:
        differing = differing_fields(manifest, baseline_manifest)
        comparability = {
            "baseline_run_id": baseline_run_id,
            "baseline_trials": baseline_manifest["selection"]["trials"],
            "comparable": not differing,
            "differing": differing,
        }
    from simulate.services.agent_definition import mask_websocket_url
    from simulate.services.connected_agent_config import is_http_url
    from simulate.services.public_benchmarks import (
        compute_run_official_benchmark_score,
    )

    # Only a tool-routed run's manifest has a binding proof.
    shown = {field: manifest[field] for field in MANIFEST_FIELDS if field in manifest}
    agent = shown.get("agent")
    if isinstance(agent, dict) and is_http_url(agent.get("provider_target_id")):
        # An HTTP chat agent's target is its endpoint URL, shown as its agent page does.
        shown["agent"] = {
            **agent,
            "provider_target_id": mask_websocket_url(agent["provider_target_id"]),
        }
    return {
        "run_mode": composition["binding"]["mode"],
        "manifest": shown,
        "comparability": comparability,
        "coverage": _coverage(environment.organization, composition, suite),
        "use_cases": [
            {"use_case": use_case, "trials": trials, **_summary(members)}
            for use_case, members in use_cases.items()
        ],
        "scenarios": [
            {key: value for key, value in one.items() if not key.startswith("_")}
            for one in scenarios
        ],
        "environment_faults": sum(
            one["trials"].count(ENVIRONMENT_FAULT) for one in scenarios
        ),
        "official_benchmark_score": compute_run_official_benchmark_score(
            environment,
            run,
            benchmark_trial_rows,
            selected_keys=manifest["selection"]["scenario_keys"],
        ),
    }
