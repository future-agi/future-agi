"""What a run of the picked versions should be warned about, read without writing.

Warnings never block a run. They come in a fixed order: the suite, the agent, then the
bundle. A failed cache row reads as failed rather than as a miss: the run that meets it
prepares it again. Cache warnings concern only a run that prepares its bundle; one of the
defaults without a cached bundle runs as before.
"""

from __future__ import annotations

from collections.abc import Collection
from typing import Any

import structlog

from simulate.models import (
    HarnessAgentVersionRuntime,
    HarnessAssembledBundle,
    HarnessLockedVersion,
    HarnessSuiteValidation,
    HostedHarnessJob,
)
from simulate.services.harness_scenario_lifecycle import (
    lifecycle_counts,
    runnable,
    scenario_lifecycle,
)
from simulate.services.harness_versioning.assembly import bundle_key, certify_enabled
from simulate.services.harness_versioning.locked_versions import select_split
from simulate.services.harness_versioning.pair_exclusions import (
    exclusion_warning,
    pair_exclusions,
    refuse_excluded_scenarios,
)
from simulate.services.harness_versioning.read import (
    _agent_label,
    _label,
    _message_label,
    locked_version_ref,
    version_refs,
)
from simulate.services.harness_versioning.review_items import saved_changes
from simulate.services.harness_versioning.versions import versioning_enabled
from simulate.services.hosted_harness import (
    HostedHarnessError,
    ResolvedPins,
    VersionPicks,
    job_pins,
    refuse_unpaired_pins,
    resolve_run_pins,
)

logger = structlog.get_logger(__name__)

_NO_VERSIONS = {
    "agent": None,
    "environment": None,
    "suite": None,
    "split": None,
    "locked_version": None,
}


def _warning(
    code: str, message: str, piece: str | None, scenario_keys: list[str] | None = None
) -> dict[str, Any]:
    warning: dict[str, Any] = {"code": code, "message": message, "piece": piece}
    if scenario_keys is not None:
        warning["scenario_keys"] = scenario_keys
    return warning


def _prepares(pins: ResolvedPins) -> bool:
    """Whether a run of ``pins`` prepares its bundle rather than replaying it."""
    return (
        pins.runtime is not None
        and not pins.cached
        and (not pins.defaults or pins.unsealed)
        and certify_enabled()
    )


def _assembles(pins: ResolvedPins) -> bool:
    """Whether a run of ``pins`` replays or prepares a bundle at all."""
    return bool(pins.cached) or _prepares(pins)


def _cache_state(environment: HostedHarnessJob, pins: ResolvedPins) -> str | None:
    if pins.runtime is None:
        return None
    return (
        HarnessAssembledBundle._base_manager.filter(
            job_id=environment.id,
            assembly_key=pins.assembly_key
            or bundle_key(pins.runtime, pins.environment_version, pins.suite_version),
        )
        .values_list("state", flat=True)
        .first()
    )


def _names(names: list[str]) -> str:
    return ", ".join(names)


def _needs_revalidation(environment_version: Any, suite_version: Any) -> list[str]:
    """The suite's scenarios a saved, graded change touched (on the environment version or the suite version) that no
    validation reached on this pair since. A case validated again and held by its own checks says so on its own
    reason; it is not asked to be proved again."""
    from simulate.models import HarnessSuiteMember

    reviewed = [
        one
        for version in (environment_version, suite_version)
        for one in saved_changes(getattr(version, "documents", None))
    ]
    touched = {
        key
        for one in reviewed
        if one["decision"] == "accepted" and one["graded"]
        for key in one["revalidate"]
    }
    # The member keys a Save resolved while its suite was known: a key survives a later rename, a folder name does not.
    stored = {
        key
        for one in reviewed
        if one["decision"] == "accepted" and one["graded"]
        for key in one.get("revalidate_keys", [])
    }
    if not touched and not stored:
        return []
    members = list(
        HarnessSuiteMember.no_workspace_objects.filter(
            suite_version=suite_version
        ).values_list("scenario_key", "content")
    )
    proofs = (
        HarnessSuiteValidation.no_workspace_objects.filter(
            suite_version=suite_version, environment_version=environment_version
        )
        .values_list("proofs", flat=True)
        .first()
    ) or {}
    from simulate.services.harness_starting_records import scenario_token
    from simulate.services.harness_versioning.review_saved import touched_members

    # A change names a scenario by its folder, the suite by its key: a member is touched when its key, name or folder
    # is, so a renamed or suffixed-key scenario (`late-refund-2` in folder `late_refund`) is listed too.
    tokens = {scenario_token(key) for key in touched}
    kept = {scenario_token(key) for key in stored}
    reached = touched_members(tokens, members) | {
        key for key, _ in members if scenario_token(key) in kept
    }
    return sorted(
        key
        for key in reached
        if not any(
            _reached(proof) and scenario_token(name) == scenario_token(key)
            for name, proof in proofs.items()
        )
    )


def _reached(proof: object) -> bool:
    """Whether a validation reached the case, whatever it found."""
    return (
        isinstance(proof, dict)
        and proof.get("blocked_reason") != "validation_incomplete"
    )


def _not_measured_warnings(
    environment_version: Any, suite_version: Any, keys: list[str], agent_version_id: Any
) -> list[dict[str, Any]]:
    """The checks of the cases that run which the run will read Not measured: those their proof never verified, as the
    run's grading reads them (`never_verified`), with the tools the proof could only assume."""
    from simulate.services.hosted_harness_ingestion import (
        calls_seen,
        case_proofs_for_versions,
        unverified_pair,
    )

    entries = case_proofs_for_versions(
        suite_version.id,
        environment_version.id,
        keys,
        agent_version_id=agent_version_id,
    )
    by_readiness, by_captured = unverified_pair(
        entries, calls_seen(suite_version.id, environment_version.id, entries)
    )
    affected = list(by_readiness)
    checks: set[str] = set()
    # Read Not measured only on a call that captures no tool calls (the run's grading reads each call's own).
    calls_only: set[str] = set()
    tools: set[str] = set()
    for key, unverified in by_readiness.items():
        checks.update(unverified)
        calls_only.update(set(unverified) - set(by_captured.get(key) or ()))
        tools.update(str(one) for one in entries[key].get("assumed") or [])
    if not affected:
        return []
    count = len(affected)
    why = (
        f"validation couldn't run {_names(sorted(tools))}, so these checks were never confirmed."
        " To score them, serve those tools over HTTP or MCP, or back them with the environment's records"
        if tools
        else "validation couldn't confirm them before the run"
    )
    # A check that reads the calls alone is scored on a call that captures some, so it is not promised unmeasured.
    always = sorted(checks - calls_only)
    message = (
        f"{_names(always or sorted(calls_only))} {'will' if always else 'may'} read Not measured in {count}"
        f" scenario{'s' if count != 1 else ''}: {why}."
    )
    if always and calls_only:
        message += (
            f" {_names(sorted(calls_only))} may read Not measured too, unless the call captures the agent's"
            " tool calls."
        )
    elif calls_only:
        message += " A call that captures the agent's tool calls scores them."
    return [_warning("checks_not_measured", message, "suite", scenario_keys=affected)]


def _credential_warnings(runtime: HarnessAgentVersionRuntime) -> list[dict[str, Any]]:
    """What the pinned agent version's credentials lack, by name; no value is read
    except to learn whether its set can be decrypted at all."""
    from simulate.serializers.harness_job import CONNECTOR_ALIASES
    from simulate.services.harness_agent_versions import (
        credential_set_readable,
        own_credential_set,
        version_credential_names,
    )

    warnings = []
    names = set(version_credential_names(runtime))
    required = runtime.required_variable_names
    if required is not None:
        missing = sorted({str(name) for name in required} - names)
        if missing:
            warnings.append(
                _warning(
                    "variable_missing",
                    f"This agent version has no value for {_names(missing)}",
                    "agent",
                )
            )
    if not own_credential_set(runtime):
        return warnings
    agent_payload = runtime.agent_payload or {}
    config = agent_payload.get("config") or {}
    held = set(names)
    if str(config.get("livekit_url") or config.get("LIVEKIT_URL") or "").strip():
        held.add("LIVEKIT_URL")
    connector = str(agent_payload.get("connector") or "")
    unavailable = [
        alias for alias in CONNECTOR_ALIASES.get(connector, ()) if alias not in held
    ]
    if unavailable:
        warnings.append(
            _warning(
                "provider_key_unavailable",
                f"This agent version has no {_names(unavailable)} for {connector}",
                "agent",
            )
        )
    if not credential_set_readable(runtime):
        warnings.append(
            _warning(
                "credential_unavailable",
                "This agent version's credentials can't be read; save them again",
                "agent",
            )
        )
    return warnings


def _nudge_warnings(
    environment: HostedHarnessJob, agent_version: Any, environment_version: Any
) -> list[dict[str, Any]]:
    """An unanswered or skipped update of this agent for the picked environment."""
    from simulate.services.harness_versioning.nudges import open_nudge_for_run

    nudge = open_nudge_for_run(environment.id, agent_version.id, environment_version.id)
    if nudge is None:
        return []
    label = _message_label(
        _agent_label(agent_version.version_name, agent_version.version_number)
    )
    environment_label = _message_label(_label(environment_version.version_number))
    message = (
        f"Agent {label} has an update for environment {environment_label} that"
        " hasn't been answered"
        if nudge.state == "pending"
        else f"The update for agent {label} was skipped; environment"
        f" {environment_label} wasn't rebuilt for it"
    )
    return [_warning("nudge_open", message, "agent")]


def run_warnings(
    environment: HostedHarnessJob,
    pins: ResolvedPins | None,
    *,
    failed_before: bool = False,
    hidden: Collection[str] = (),
) -> list[dict[str, Any]]:
    """Each ``{code, message, piece}`` a run of ``pins`` should show before it starts.

    ``failed_before`` reads the cache row as failed: a created run reset it.
    ``hidden`` scenarios are omitted from suite counts and revalidation warnings.
    """
    if pins is None:
        return []
    environment_version, suite_version = pins.environment_version, pins.suite_version
    environment_label = _message_label(_label(environment_version.version_number))
    warnings = []
    suite_label = _message_label(_label(suite_version.version_number))
    hidden_keys = frozenset(hidden)
    # As the scenario lifecycle reads the pair, so a legacy case kept as written counts as one.
    lifecycle = scenario_lifecycle(
        environment,
        suite_version=suite_version,
        environment_version=environment_version,
    )
    if hidden_keys:
        lifecycle = {
            key: view for key, view in lifecycle.items() if key not in hidden_keys
        }
    if lifecycle or not hidden_keys:
        counts = lifecycle_counts(lifecycle.values())
        if not counts["proved"] and not counts["kept_as_written"]:
            warnings.append(
                _warning(
                    "suite_unproved",
                    f"Suite {suite_label} hasn't been proved"
                    f" against environment {environment_label}",
                    "suite",
                )
            )
        elif counts["kept_as_written"] or counts["not_proved"]:
            # Validated, not every case proved: say how cases stand, not "not proved".
            warnings.append(
                _warning(
                    "suite_partly_proved",
                    f"Suite {suite_label} on environment {environment_label}:"
                    f" {counts['proved']} proved,"
                    f" {counts['kept_as_written']} kept as written,"
                    f" {counts['not_proved']} not proved",
                    "suite",
                )
            )
    unproved = _needs_revalidation(environment_version, suite_version)
    if hidden_keys:
        unproved = [key for key in unproved if key not in hidden_keys]
    if unproved:
        shown = unproved[:5] + (
            [f"{len(unproved) - 5} more"] if len(unproved) > 5 else []
        )
        warnings.append(
            _warning(
                "scenarios_need_revalidation",
                f"Saved changes to environment {environment_label} or its suite changed"
                f" what {len(unproved)}"
                f" scenario{'s' if len(unproved) != 1 else ''} are graded on;"
                f" prove {_names(shown)} again",
                "suite",
                scenario_keys=unproved,
            )
        )
    agent_version = pins.agent_version
    exclusions = pair_exclusions(environment, pins=pins)
    if (excluded_warn := exclusion_warning(exclusions, hidden=hidden_keys)) is not None:
        warnings.append(excluded_warn)
    warnings.extend(
        _not_measured_warnings(
            environment_version,
            suite_version,
            [
                key
                for key, view in lifecycle.items()
                if runnable(view) and key not in exclusions
            ],
            agent_version.id if agent_version is not None else None,
        )
    )
    built_with = environment_version.agent_version_id
    if agent_version is not None and built_with and agent_version.id != built_with:
        label = _message_label(
            _agent_label(agent_version.version_name, agent_version.version_number)
        )
        warnings.append(
            _warning(
                "agent_differs",
                f"Agent {label} differs from the agent that environment"
                f" {environment_label} was built with",
                "agent",
            )
        )
    if agent_version is not None and pins.runtime is not None:
        warnings.extend(_credential_warnings(pins.runtime))
    # TODO: source_unavailable (piece agent) once a GitHub commit can be checked
    # cheaply; today only a sandbox clone resolves one.
    if agent_version is not None and built_with != agent_version.id:
        warnings.extend(
            _nudge_warnings(environment, agent_version, environment_version)
        )
    if not _prepares(pins):
        return warnings
    if failed_before or (
        _cache_state(environment, pins) == HarnessAssembledBundle.State.FAILED
    ):
        warnings.append(
            _warning(
                "bundle_cache_failed",
                "The last preparation of this combination failed and will be retried",
                None,
            )
        )
    else:
        warnings.append(
            _warning(
                "bundle_cache_miss",
                "The first run of this combination prepares it, which takes several"
                " minutes",
                None,
            )
        )
    return warnings


def _release_default_versions(
    environment: HostedHarnessJob,
    job: HostedHarnessJob | None = None,
) -> dict[str, Any] | None:
    """The release-default agent, environment and suite versions a prebuilt
    environment runs when its runs are release-bound rather than version-pinned.

    Reads the launch-time snapshot from ``job.payload['metadata']['release_versions']``
    when present so prebuilt runs never populate pinned FK columns that
    version-pinned selectors (agent_fix, harness_scenario_runs) branch on.
    """
    from simulate.services.harness_releases import composition_of
    from simulate.services.harness_versioning.versions import default_pair
    from simulate.services.hosted_harness import unpinned_agent_version

    if not versioning_enabled() or composition_of(environment) is None:
        return None
    if job is not None:
        snap = ((job.payload or {}).get("metadata") or {}).get("release_versions")
        if isinstance(snap, dict) and (
            snap.get("environment") is not None or snap.get("suite") is not None
        ):
            return {
                "agent": snap.get("agent"),
                "environment": snap.get("environment"),
                "suite": snap.get("suite"),
            }
    pair = default_pair(environment)
    if pair is None:
        return None
    return version_refs(
        unpinned_agent_version(environment), pair.environment, pair.suite
    )


def _versions(
    pins: ResolvedPins | None,
    split: str | None = None,
    locked_version: HarnessLockedVersion | None = None,
    *,
    environment: HostedHarnessJob | None = None,
    job: HostedHarnessJob | None = None,
) -> dict[str, Any]:
    """The run's versions, with the split it runs and the locked version it records.
    A run without pins (one of an environment started from a prebuilt one) reports
    its release-default versions when not split-locked, and still records its split
    and lock."""
    recorded = {
        "split": split,
        "locked_version": (
            locked_version_ref(
                locked_version.id, locked_version.label, locked_version.unlocked_at
            )
            if locked_version is not None
            else None
        ),
    }
    if pins is None:
        if locked_version is None and environment is not None:
            release_versions = _release_default_versions(environment, job=job)
            if release_versions is not None:
                return {**release_versions, **recorded}
        return {**_NO_VERSIONS, **recorded}
    return {
        **version_refs(
            pins.agent_version, pins.environment_version, pins.suite_version
        ),
        **recorded,
    }


def _readiness_blocked(
    environment: HostedHarnessJob,
    pins: ResolvedPins | None,
    *,
    scenario_keys: list[str] | None,
    hidden: tuple[str, ...],
) -> int:
    """How many selected scenarios readiness blocks when every selected case would be
    refused with 409 all_cases_blocked (0 otherwise)."""
    if pins is None:
        return 0
    from simulate.services.harness_readiness import Pairing, select_for_run
    from simulate.services.harness_scenario_needs import case_needs

    keys = scenario_keys
    if keys is None:
        if pins.environment_version is None or pins.suite_version is None:
            return 0
        keys = list(
            dict.fromkeys(
                one.key
                for one in case_needs(
                    environment_version=pins.environment_version,
                    suite_version=pins.suite_version,
                )
            )
        )
    selected = [key for key in keys if key not in hidden]
    if not selected:
        return 0
    pairing = Pairing(
        environment=environment,
        agent_version=pins.agent_version,
        environment_version=pins.environment_version,
        suite_version=pins.suite_version,
        runtime=pins.runtime,
    )
    try:
        plan = select_for_run(pairing, keys=selected, trials=1)
    except HostedHarnessError:
        logger.warning(
            "run_plan_readiness_preview_failed",
            environment_id=str(environment.id),
            exc_info=True,
        )
        return 0
    if (
        plan.held
        and all(key in plan.held for key in selected)
        and plan.view.get("next") is None
    ):
        return len(selected)
    return 0


def preview_run(
    environment: HostedHarnessJob,
    picks: VersionPicks | None = None,
    *,
    scenario_keys: list[str] | None = None,
    hidden: tuple[str, ...] = (),
    split: str | None = None,
    trials: int = 1,
) -> dict[str, Any]:
    """The versions a run of ``picks`` would use, its warnings, whether its bundle
    is cached (``None`` when the run is not assembled), ``run_verdict`` for
    ``scenario_keys``, run-plan additions (``conversations``, ``readiness_lines``,
    ``blockers``), and the history-based credit estimate; without versioning only the
    verdict, additions, and estimate are filled. A ``split`` the run could not take is
    refused as the run would refuse it; one it could take names the scenarios it would
    run."""
    from simulate.selectors.harness_run_plan import build_run_plan_additions
    from simulate.selectors.run_cost import _unavailable_estimate, estimate_run
    from simulate.services.harness_releases import composition_of, unscorable_scenarios
    from simulate.services.harness_tool_reach import (
        _version_documents,
        _version_scenarios,
        run_verdict,
    )
    from simulate.services.harness_versioning.diffs import scenario_key
    from simulate.services.hosted_harness import (
        _resolve_scenario_modality,
        all_run_keys,
    )

    pins = resolve_run_pins(environment, picks=picks)
    # The run would be refused, so the preview is too.
    refuse_unpaired_pins(environment, pins)
    exclusions = pair_exclusions(environment, pins=pins)
    locked_version = None
    if split is not None:
        selection = select_split(environment, pins, split, scenario_keys)
        locked_version = selection.locked_version
        scenario_keys = selection.scenario_keys
    elif scenario_keys is not None:
        refuse_excluded_scenarios(scenario_keys, exclusions, ignore=hidden)
    composition_selection: dict[str, Any] | None = None
    if (composition := composition_of(environment)) is not None:
        # Ready releases don't use authored readiness. Their binding proof is the
        # authority used by run admission, including for an explicitly ticked subset.
        requested = [
            key
            for key in (
                scenario_keys
                if scenario_keys is not None
                else all_run_keys(environment, picks=picks, hidden=hidden)
            )
            if key not in hidden
        ]
        unscorable = unscorable_scenarios(composition)
        held = [key for key in requested if key in unscorable]
        scenario_keys = [key for key in requested if key not in unscorable]
        code = "scenario_unscorable"
        composition_selection = {
            "requested": len(requested),
            "running": len(scenario_keys),
            "held_back": {
                "count": len(held),
                "keys": held,
                "truncated": False,
                "names": {},
                "by": {code: len(held)} if held else {},
                "by_key": dict.fromkeys(held, code),
                "reason_by_key": {key: unscorable[key] for key in held},
            },
            "reasons": {code: "Cannot be scored with this agent"} if held else {},
        }
    verdict: dict[str, Any] = dict(
        run_verdict(environment, pins, scenario_keys=scenario_keys, hidden=hidden)
    )
    if composition_selection is not None:
        verdict["held_back"] += composition_selection["held_back"]["count"]
        if not scenario_keys and composition_selection["requested"]:
            verdict["runnable"] = False
            verdict["blocked_code"] = "all_cases_blocked"
    if verdict["runnable"]:
        blocked_count = _readiness_blocked(
            environment, pins, scenario_keys=scenario_keys, hidden=hidden
        )
        if blocked_count > 0:
            verdict["runnable"] = False
            verdict["blocked_code"] = "all_cases_blocked"
            verdict["held_back"] = blocked_count
    warnings = list(run_warnings(environment, pins, hidden=hidden))
    from simulate.services.hosted_harness_ingress import (
        hosted_runner_preflight_blockers,
    )

    runner_blockers = hosted_runner_preflight_blockers()
    for blocker in runner_blockers:
        warnings.append(
            {
                "code": blocker["code"],
                "message": blocker["message"],
                "piece": None,
                "details": {"docs_path": blocker["docs_path"]},
            }
        )
    if runner_blockers and verdict["runnable"]:
        verdict["runnable"] = False
        verdict["blocked_code"] = "all_cases_blocked"
    additions = build_run_plan_additions(
        environment,
        pins,
        verdict=verdict,
        scenario_keys=scenario_keys,
        hidden=hidden,
        trials=trials,
    )
    if scenario_keys is not None:
        selected_count = len([key for key in scenario_keys if key not in hidden])
    else:
        omitted = set(hidden) | set(exclusions)
        doc_scenarios = _version_scenarios(
            environment, _version_documents(environment, pins)
        )
        if doc_scenarios:
            selected_count = len(
                [
                    key
                    for one in doc_scenarios
                    if (key := scenario_key(one)) and key not in omitted
                ]
            )
        else:
            selected_count = environment.scenario_registrations.exclude(
                scenario_key__in=omitted
            ).count()
    voice = _resolve_scenario_modality(environment, {}) == "voice"
    try:
        cost = estimate_run(
            environment, calls=max(0, selected_count) * max(1, int(trials)), voice=voice
        )
    except Exception:
        logger.exception(
            "run_preview_cost_estimate_failed", environment_id=str(environment.id)
        )
        cost = _unavailable_estimate("no_history", max_allowed=None)
    return {
        "versions": _versions(pins, split, locked_version, environment=environment),
        "warnings": warnings,
        "bundle_cached": (
            pins.cached if pins is not None and _assembles(pins) else None
        ),
        **verdict,
        **additions,
        **(
            {"scenario_keys": scenario_keys}
            if split is not None or composition_selection is not None
            else {}
        ),
        **(
            {"selection": composition_selection}
            if composition_selection is not None
            else {}
        ),
        "cost": cost,
    }


def created_run(
    environment: HostedHarnessJob,
    job: HostedHarnessJob,
    *,
    hidden: Collection[str] = (),
) -> dict[str, Any]:
    """The versions a created run is pinned to and its warnings, as its 202 shows them."""
    if not versioning_enabled():
        return {"versions": dict(_NO_VERSIONS), "warnings": []}
    pins = job_pins(environment, job)
    assembly = ((job.payload or {}).get("metadata") or {}).get("assembly") or {}
    return {
        "versions": _versions(
            pins, job.split, job.locked_version, environment=environment, job=job
        ),
        "warnings": run_warnings(
            environment,
            pins,
            failed_before=bool(assembly.get("failed_before")),
            hidden=hidden,
        ),
    }
