"""Reads for an outside attempt: a fix a person's own coding agent submits, which an Epoch
verifies. The brief the coding agent fixes from, the request an attempt runs on, the
attempt's verdict, and an Epoch read with no held-back case named in it.

An attempt holds back only the cases its caller cannot read (readable_cases): with a
coding agent's key, every case its environment does not show it; with any other credential,
none, and the brief and the verdict say so. Nothing these reads give a coding agent names a
held-back case, and Future AGI runs every candidate and computes its verdict."""

import math
from collections.abc import Callable, Iterable, Mapping
from decimal import Decimal
from hashlib import sha256
from typing import Any
from uuid import UUID

from django.db.models import QuerySet
from pydantic import ValidationError

from simulate.models import (
    AgentFixRun,
    CallExecution,
    HostedHarnessExecution,
    HostedHarnessJob,
    TestExecution,
)
from simulate.pydantic_schemas.agent_fix import (
    BUDGET_CREDITS_MAX,
    OUTSIDE_ATTEMPTS_MAX,
    SCENARIOS_MAX,
    AttemptTier,
    AttemptVerdict,
    CheckRecord,
    CodingAgentBrief,
    CodingAgentReader,
    CodingAgentTarget,
    Ending,
    FixRequest,
    FixStep,
    LaunchBlocked,
    LaunchOptions,
    LaunchScenario,
    OutsideAttempts,
    OutsideCandidate,
)
from simulate.selectors.agent_fix import (
    FINISHED_RUN_STATES,
    base_commit,
    default_max_minutes,
    fix_step,
    launch_options,
    measured_automatically,
    models_called,
    outside_attempt_hold_usd,
    scenario_results,
    source_failures,
    source_run_usage,
    verdict_tiers,
)
from simulate.selectors.evidence_import import evidence_origins
from simulate.services.agent_fix_agents import agent_kind
from simulate.services.agent_fix_engine import (
    MAX_PATCH_BYTES,
    archive_files,
    run_source_archive,
)
from simulate.services.agent_fix_runs import split_held_back
from simulate.services.harness_verify import require_held_back
from simulate.services.hosted_harness import HostedHarnessError

HELD_BACK_RULE = (
    "Do not read held-back cases or any held-back field of an Epoch. Future AGI checks"
    " your fix on cases you were not given."
)
# An attempt holds none back for a caller that can read every case, and when no failing
# case is one its coding agent's key cannot read.
NONE_HELD_BACK = (
    "This run holds no case back. Future AGI checks your fix on the failing cases above"
    " and on the cases that pass today."
)
# The tiers whose detail a coding agent may read, as the engine tells its own proposer
# (verdict-service.mjs feedbackFor): the others are named, never shown, because the
# held-back, must-pass and repeats checks run on cases it was not given.
FEEDBACK_TIERS = frozenset({"static", "target"})
REASON_CHARS = 300
# The default budget's room over the worst-case hold: a check run holds its actual cost
# once that is more than the estimate.
BUDGET_HEADROOM = Decimal("1.25")


def outside_attempts(source_run: HostedHarnessJob) -> QuerySet[AgentFixRun]:
    """The outside attempts on a run, oldest first. An engine's own fix has no number."""
    return AgentFixRun.no_workspace_objects.filter(
        source_run=source_run, request__outside_candidate__number__isnull=False
    ).order_by("created_at")


def counts_as_attempt(fix_run: AgentFixRun) -> bool:
    """Whether an outside attempt uses one of its run's attempts: its change got a verdict,
    or it is still being checked. One that ended before any verdict on its change told its
    coding agent nothing, so it does not count, and its tree may be sent again. A static
    refusal ends with no improvement: that is the static check's verdict, so it counts.
    Reads the attempt's candidates, which an Epoch read prefetches."""
    return fix_run.state not in AgentFixRun.UNCHECKED_ENDINGS or any(
        candidate.verdict is not None for candidate in fix_run.candidates.all()
    )


def used_attempts(source_run: HostedHarnessJob) -> list[AgentFixRun]:
    """The outside attempts on a run that use one of its attempts (counts_as_attempt),
    oldest first."""
    return [
        attempt
        for attempt in outside_attempts(source_run).prefetch_related("candidates")
        if counts_as_attempt(attempt)
    ]


def attempts_used(attempts: int) -> HostedHarnessError | None:
    """The refusal once a run has had all its outside attempts; None before."""
    if attempts < OUTSIDE_ATTEMPTS_MAX:
        return None
    return HostedHarnessError(
        "fix_attempts_used",
        f"This run has had its {OUTSIDE_ATTEMPTS_MAX} attempts. Run the environment"
        " again, then fix the new run.",
        status_code=409,
    )


Readable = Callable[[str], bool]


def readable_cases(
    source_run: HostedHarnessJob, *, reader: CodingAgentReader | None
) -> Readable | None:
    """Whether the caller of an outside attempt's routes can read a case of the run, or
    ``None`` when it reads every case. An attempt holds back only the others, or its
    verdict would claim a check on cases its coding agent read.

    - A coding agent's key reads only the cases of its environment's default suite that
      are not held back from it (selectors/held_back.py): the set's ``seen_keys``.
    - An MCP sign-in granted only a coding agent's tools reads every case but the run's
      held-back ones (run_held_back), which its reads hide. It holds back only the split
      of the run's failing cases: it could read another Epoch's held-back cases before
      that Epoch held them back.
    - Any other caller can read every call of the run."""
    if reader == "coding_agent_key":
        environment = source_run.environment
        if environment is None:
            raise HostedHarnessError(
                "fix_source_not_a_run", "Epoch starts from a run", status_code=422
            )
        seen = frozenset(require_held_back(environment).seen_keys)
        return seen.__contains__
    if reader == "coding_agent_mcp":
        seed = str(source_run.id)
        split = frozenset(
            split_held_back(seed, _failing_cases(scenario_results(source_run), seed))
        )
        return lambda key: key not in split
    return None


def _held_from(scope: FixRequest, readable: Readable | None) -> FixRequest:
    """``scope`` holding back its targets its caller cannot read (``readable``), and
    protecting none of the other cases it cannot read. Refused when every target is
    held back, as the coding agent would have nothing to fix."""
    if readable is None:
        return scope.model_copy(update={"held_back_scenario_keys": []})
    held = [key for key in scope.target_scenario_keys if not readable(key)]
    if len(held) == len(scope.target_scenario_keys):
        raise HostedHarnessError(
            "fix_targets_held_back",
            "Every failing case of this run is held back from your coding agent, so it"
            " has nothing to fix. Run the environment again, then fix the new run.",
            status_code=422,
        )
    return scope.model_copy(
        update={
            "held_back_scenario_keys": held,
            "protected_scenario_keys": [
                key for key in scope.protected_scenario_keys if readable(key)
            ],
        }
    )


def _attempt_scope(
    source_run: HostedHarnessJob,
    previous: AgentFixRun | None,
    readable: Readable | None,
) -> FixRequest:
    """The cases an outside attempt is checked on. A later attempt keeps the targets and
    protected cases of the one before it, so it reads that one's baseline again. The first
    takes the run's failing cases as targets and its passing ones as protected,
    SCENARIOS_MAX of each at most. Each attempt holds back the targets its caller cannot
    read (readable_cases, _held_from), so a caller that can read every case gets none
    held back. Its budget is sized by outside_attempt_request."""
    if previous is not None:
        return _held_from(FixRequest.model_validate(previous.request), readable)
    environment = source_run.environment
    if environment is None:
        raise HostedHarnessError(
            "fix_source_not_a_run", "Epoch starts from a run", status_code=422
        )
    seed = str(source_run.id)
    ran = scenario_results(source_run)
    by_scenario = _failing_cases(ran, seed)
    if not by_scenario:
        raise HostedHarnessError(
            "fix_targets_passed",
            "Nothing failed in this run, so there is nothing to fix. Pick a run with"
            " failing cases.",
            status_code=422,
        )
    usage = source_run_usage(source_run)
    seen = models_called(usage)
    targets = list(by_scenario)
    try:
        scope = FixRequest(
            target_scenario_keys=targets,
            protected_scenario_keys=_capped(
                [
                    one.key
                    for one in ran
                    if one.passed and (readable is None or readable(one.key))
                ],
                seed,
            ),
            failing_sub_goals=list(
                dict.fromkeys(name for names in by_scenario.values() for name in names)
            ),
            # The coding agent edits the agent's own files, so every part is open to it.
            surfaces=sorted(agent_kind(environment).surfaces),
            budget_usd=BUDGET_CREDITS_MAX / 100,
            max_minutes=default_max_minutes(len(ran)),
            evidence=evidence_origins(environment, targets),
            allowed_models=seen,
            observes_models=bool(seen),
            meters_agent_cost=bool(usage),
            measured_automatically=bool(usage) and measured_automatically(source_run),
        )
    except ValidationError as exc:
        raise _scope_refused() from exc
    return _held_from(scope, readable)


def _failing_cases(ran: list[LaunchScenario], seed: str) -> dict[str, list[str]]:
    """The failing cases an outside attempt on a run targets, with the sub-goals each
    failed: SCENARIOS_MAX at most, picked by _capped. Its split holds back from these."""
    failing = set(_capped([one.key for one in ran if one.failing_sub_goals], seed))
    return {one.key: one.failing_sub_goals for one in ran if one.key in failing}


def run_held_back(source_run: HostedHarnessJob, ran: list[LaunchScenario]) -> set[str]:
    """Every case an Epoch on a run holds back, or might: the split of the run's failing
    cases ``ran`` (its scenario_results), and the held-back cases of each Epoch and outside
    attempt on it already, whoever started it. While the run is still going,
    every failing case: the split changes as more cases fail."""
    if source_run.state not in FINISHED_RUN_STATES:
        return {one.key for one in ran if one.failing_sub_goals}
    seed = str(source_run.id)
    held = set(split_held_back(seed, _failing_cases(ran, seed)))
    for request in AgentFixRun.no_workspace_objects.filter(
        source_run=source_run
    ).values_list("request", flat=True):
        held.update((request or {}).get("held_back_scenario_keys") or [])
    return held


def held_back_calls(execution: TestExecution) -> frozenset[UUID]:
    """The calls of a run's test execution on its held-back cases (run_held_back), and
    any call of the run that names no case: a read that hides held-back cases leaves
    them all out. None for an execution that is not a run of an environment."""
    run = HostedHarnessJob.no_workspace_objects.filter(test_execution=execution).first()
    if run is None or run.environment_id is None:
        return frozenset()
    held = run_held_back(run, scenario_results(run))
    cases = dict(
        HostedHarnessExecution.no_workspace_objects.filter(
            job=run, call_execution__isnull=False
        ).values_list("call_execution_id", "source_scenario__scenario_key")
    )
    return frozenset(
        call
        for call in CallExecution.no_workspace_objects.filter(
            test_execution=execution
        ).values_list("id", flat=True)
        if cases.get(call) is None or cases[call] in held
    )


def hidden_launch_options(options: LaunchOptions, held_back: set[str]) -> LaunchOptions:
    """A run's launch options with no held-back case (run_held_back) in them: the read every
    caller but a person's signed-in session gets. A held-back case is a failing one, so
    with it go its failed sub-goals, its place in the suggested targets, and the list of
    the cases an Epoch would hold back (empty, as on a hidden Epoch read)."""
    return options.model_copy(
        update={
            "held_back_scenario_keys": (
                None if options.held_back_scenario_keys is None else []
            ),
            "scenarios": [one for one in options.scenarios if one.key not in held_back],
            "suggested": options.suggested.model_copy(
                update={
                    "target_scenario_keys": [
                        key
                        for key in options.suggested.target_scenario_keys
                        if key not in held_back
                    ]
                }
            ),
        }
    )


def _capped(keys: list[str], seed: str) -> list[str]:
    """At most SCENARIOS_MAX of ``keys``, in the run's order: with more, the ones a stable
    hash of the run and the key picks, so every attempt on the run picks the same."""
    if len(keys) <= SCENARIOS_MAX:
        return keys
    ranked = sorted(
        keys, key=lambda key: sha256(f"{seed}:cap:{key}".encode()).hexdigest()
    )
    picked = set(ranked[:SCENARIOS_MAX])
    return [key for key in keys if key in picked]


def _scope_refused() -> HostedHarnessError:
    return HostedHarnessError(
        "fix_attempt_scope_invalid",
        "This run has more cases or models than an attempt can check. Run the"
        " environment on fewer scenarios, then fix the new run.",
        status_code=422,
    )


def outside_attempt_request(
    source_run: HostedHarnessJob,
    previous: AgentFixRun | None,
    *,
    number: int,
    summary: str,
    locked_paths: list[str] | None,
    budget_credits: int | None,
    reader: CodingAgentReader | None,
) -> FixRequest:
    """The request of the next outside attempt on a run, sent by ``reader`` (None for a
    caller that reads every case). Its locked paths are the previous attempt's and
    ``locked_paths``: an attempt may lock more, never unlock. Its budget is
    attempt_budget_credits."""
    scope = _attempt_scope(
        source_run,
        previous,
        readable_cases(source_run, reader=reader),
    )
    budget_credits = attempt_budget_credits(source_run, scope, previous, budget_credits)
    try:
        return FixRequest.model_validate(
            {
                **scope.model_dump(mode="json"),
                "locked_paths": list(
                    dict.fromkeys([*scope.locked_paths, *(locked_paths or [])])
                ),
                "budget_usd": budget_credits / 100,
                "outside_candidate": OutsideCandidate(
                    summary=summary, number=number, reader=reader
                ).model_dump(mode="json"),
            }
        )
    except ValidationError as exc:
        raise _scope_refused() from exc


def attempt_budget_credits(
    source_run: HostedHarnessJob,
    scope: FixRequest,
    previous: AgentFixRun | None,
    given: int | None = None,
) -> int:
    """An attempt's limit in credits. Left out, its worst-case hold with BUDGET_HEADROOM
    on top, since a check run holds its actual cost once that is more than the estimate,
    up to what an Epoch may use. Given, at least the hold, or the attempt's own check runs
    would be refused. An attempt whose hold is more than an Epoch may use is refused,
    never cut short."""
    hold = max(
        1, math.ceil(outside_attempt_hold_usd(source_run, scope, previous) * 100)
    )
    if hold > BUDGET_CREDITS_MAX:
        raise HostedHarnessError(
            "fix_attempt_too_large",
            f"An attempt on this run could need {hold:,} credits, more than the"
            f" {BUDGET_CREDITS_MAX:,} an Epoch may use. Run the environment on fewer"
            " scenarios, then fix the new run.",
            status_code=422,
        )
    credits = (
        min(BUDGET_CREDITS_MAX, math.ceil(hold * BUDGET_HEADROOM))
        if given is None
        else given
    )
    if credits < hold:
        raise HostedHarnessError(
            "fix_budget_below_hold",
            f"This attempt's check runs can hold up to {hold:,} credits. Give a budget"
            " of at least that, or leave it out to use the default.",
            status_code=422,
        )
    return credits


def coding_agent_brief(
    source_run: HostedHarnessJob, *, reader: CodingAgentReader | None
) -> CodingAgentBrief:
    """What a person's own coding agent reads to fix a finished run, as ``reader`` (None
    for a caller that reads every case): its failing cases (never a held-back one), the
    agent's files, the rules, and how to submit. A run still going names no case: its
    failing cases change as more fail, and launch refuses it."""
    options = launch_options(source_run)
    attempts = list(outside_attempts(source_run))
    used = len(used_attempts(source_run))
    previous = attempts[-1] if attempts else None
    blocked = options.blocked
    request, files = None, []
    try:
        if source_run.state in FINISHED_RUN_STATES:
            request = _attempt_scope(
                source_run,
                previous,
                readable_cases(source_run, reader=reader),
            )
            attempt_budget_credits(source_run, request, previous)
        files = sorted(archive_files(run_source_archive(source_run)))
    except HostedHarnessError as exc:
        blocked = blocked or LaunchBlocked(code=exc.code, message=exc.message)
    if blocked is None and (refused := attempts_used(used)):
        blocked = LaunchBlocked(code=refused.code, message=refused.message)
    held_back = set(request.held_back_scenario_keys) if request else set()
    scenarios = {one.key: one for one in options.scenarios}
    targets = [
        CodingAgentTarget(
            key=key,
            name=scenarios[key].name if key in scenarios else key,
            failing_sub_goals=scenarios[key].failing_sub_goals
            if key in scenarios
            else [],
        )
        for key in (request.target_scenario_keys if request else [])
        if key not in held_back
    ]
    failures = source_failures(source_run, request) if request else []
    commit = base_commit(source_run)
    return CodingAgentBrief(
        source_run=options.source_run,
        environment=options.environment,
        agent=options.agent,
        base_commit=commit,
        files=files,
        targets=targets,
        protected_scenario_keys=request.protected_scenario_keys if request else [],
        locked_paths=request.locked_paths if request else [],
        failures=failures,
        attempts=OutsideAttempts(used=used, max=OUTSIDE_ATTEMPTS_MAX),
        blocked=blocked,
        instructions=_instructions(
            source_run_id=options.source_run.id,
            environment=options.environment.name,
            targets=targets,
            failures=failures,
            commit=commit,
            used=used,
            locked=request.locked_paths if request else [],
            held_back=bool(held_back) if request else None,
            reader=reader,
        ),
    )


def _instructions(
    *,
    source_run_id: str,
    environment: str,
    targets: list[CodingAgentTarget],
    failures: list[CheckRecord],
    commit: str,
    used: int,
    locked: list[str],
    held_back: bool | None,
    reader: CodingAgentReader | None,
) -> str:
    """The brief as the prompt a coding agent follows, in markdown. It promises a check
    on cases the coding agent was not given only when the attempt holds some back, and
    says nothing of them when the brief has no attempt scope (``held_back`` is None). A
    coding agent signed in through MCP submits with MCP tools, never the CLI."""
    mcp = reader == "coding_agent_mcp"
    reasons = {
        record.scenario_key: {
            name: record.reasons.get(name, "")[:REASON_CHARS]
            for name, held in record.sub_goals.items()
            if held is False
        }
        for record in failures
    }
    lines = [
        f"# Fix the failed run on {environment}",
        "",
        "Future AGI ran your agent on its test cases, and the cases below failed. Change"
        " the agent so that they pass, and keep the cases that pass today passing. Future"
        " AGI then checks your change as an Epoch and gives a verdict.",
        "",
        "## What failed",
        "",
    ]
    for target in targets:
        lines.append(
            f"- **{target.name}** (`{target.key}`): did not meet"
            f" {', '.join(target.failing_sub_goals)}."
        )
        lines.extend(
            f"  - {name}: {why}"
            for name, why in reasons.get(target.key, {}).items()
            if why
        )
    lines += [
        "",
        "Each failed conversation is in the brief's `failures`."
        + (
            ""
            if mcp
            else f" To read them, run `fagi epoch brief --run {source_run_id} --json`."
        ),
        "",
        "## Rules for your change",
        "",
        "- Change the agent's files that the brief lists in `files`. You can add new"
        + (
            " files. Send each file you change or add in full, and name each file you"
            " delete. Send the exact files you tested."
            if mcp
            else " files. A file you leave out of the tree is deleted."
        ),
        "- Do not change or delete a locked file. Future AGI refuses an attempt that does."
        + (
            f" Earlier attempts on this run locked: {', '.join(f'`{one}`' for one in locked)}."
            if locked
            else ""
        ),
        f"- Keep the change under {MAX_PATCH_BYTES // (1024 * 1024)} MB as a patch.",
    ]
    if commit:
        lines.append(f"- Start from commit `{commit}`. This is the commit the run ran.")
    elif mcp:
        lines.append(
            "- Change text files only. A binary file needs `fagi epoch submit` instead."
        )
    else:
        lines.append(
            "- Work in a git working tree of the agent's files, and submit from it."
            " `fagi epoch submit` sends the files git tracks, and new files git would"
            " track."
        )
    left = max(0, OUTSIDE_ATTEMPTS_MAX - used)
    attempts = (
        f"A run takes at most {OUTSIDE_ATTEMPTS_MAX} attempts. This run has {left} left."
        " Each attempt runs the agent on the run's cases and uses credits. A verdict can"
        " take tens of minutes."
    )
    if mcp:
        lines += [
            "",
            "## Submit your fix",
            "",
            f"Call `submit_epoch_attempt` with `source_run_id` `{source_run_id}`, a"
            " `summary` of what you changed and why, each changed or new file in `files`"
            " (its path and full content) and each deleted path in `deleted_paths`. Then"
            " call `get_epoch_attempt_verdict` with the attempt's ID until it ends. Its"
            " `changed_files` counts each file's lines: compare them with"
            " `git diff --numstat` on what you tested.",
            "",
            attempts,
            "",
        ]
    else:
        lines += [
            "",
            "## Submit your fix",
            "",
            "```sh",
            f'fagi epoch submit --run {source_run_id} --summary "<what you changed and why>"',
            "fagi epoch verdict <attempt-id> --wait",
            "```",
            "",
            attempts,
            "",
            "The command is `fagi`. To install it, run `npm install -g @future-agi/cli`.",
            "",
        ]
    if held_back is not None:
        lines += [
            "## Held-back cases",
            "",
            HELD_BACK_RULE if held_back else NONE_HELD_BACK,
            "",
        ]
    return "\n".join(lines)


def attempt_verdict(fix_run: AgentFixRun) -> AttemptVerdict:
    """An outside attempt's verdict as its coding agent reads it: the held-back, must-pass
    and repeats tiers by status only, and no must-pass check on a held-back case."""
    request = FixRequest.model_validate(fix_run.request)
    if request.outside_candidate is None:
        raise HostedHarnessError("not_found", "Not found", status_code=404)
    held_back = set(request.held_back_scenario_keys)
    candidate = next(iter(fix_run.candidates.all()), None)
    verdict = (candidate.verdict if candidate else None) or {}
    report = fix_run.report or {}
    step = fix_step(fix_run)
    summary = shown_summary(
        report,
        outside=True,
        candidates=int(candidate is not None),
        failure=fix_run.failure,
    )
    tiers = [
        AttemptTier.model_validate(hidden_tier(tier.model_dump()))
        for tier in (verdict_tiers(candidate) if candidate else [])
    ]
    if static_refused(report, outside=True, candidates=int(candidate is not None)):
        tiers = [AttemptTier(name="static", status="failed", detail=summary)]
    return AttemptVerdict(
        id=str(fix_run.id),
        number=request.outside_candidate.number,
        state=fix_run.state,
        step=FixStep(step) if step else None,
        ending=report.get("ending"),
        failure=LaunchBlocked.model_validate(fix_run.failure)
        if fix_run.failure
        else None,
        summary=summary,
        tiers=tiers,
        counted=counts_as_attempt(fix_run),
        must_pass_regressions=hidden_checks(
            verdict.get("must_pass_regressions") or [], held_back
        ),
        patch_available=candidate is not None,
        pull_request_url=candidate.pull_request_url if candidate else "",
        changed_files=request.outside_candidate.changed_files,
    )


def static_refused(
    report: Mapping[str, Any], *, outside: bool, candidates: int
) -> bool:
    """Whether the static check refused an outside attempt's change. The engine sends no
    static result for it: a verify run's only candidate is uploaded once its static check
    passes, and a failed upload fails the run. So a verify run that ended with no
    improvement and uploaded no candidate is the static check's refusal, and no other."""
    return outside and candidates == 0 and report.get("ending") == Ending.NO_IMPROVEMENT


def shown_summary(
    report: Mapping[str, Any],
    *,
    outside: bool,
    candidates: int,
    failure: Mapping[str, Any] | None,
) -> str:
    """The engine's closing summary, for a reader not given the held-back cases. It joins
    every failed tier's detail, held-back ids and rates included, and a failed engine's
    is its own error text. So it is served only for a static refusal (static_refused).
    Any other ending reads as the platform's words for its failure
    (agent_fix_engine._ending_failure), or blank."""
    if static_refused(report, outside=outside, candidates=candidates):
        return str(report.get("summary") or "")
    return str((failure or {}).get("message") or "")


def hidden_checks(checks: Iterable[str], held_back: set[str]) -> list[str]:
    """Must-pass checks ("scenario key: check") without those on a held-back case."""
    return [
        check
        for check in checks
        if not any(check.startswith(f"{key}: ") for key in held_back)
    ]


def hidden_tier(tier: Mapping[str, Any]) -> dict[str, Any]:
    """A verdict tier, its detail and its parts' details kept only for FEEDBACK_TIERS."""
    if tier["name"] in FEEDBACK_TIERS:
        return dict(tier)
    hidden = {**tier, "detail": ""}
    if "parts" in tier:
        hidden["parts"] = [{**part, "detail": ""} for part in tier["parts"]]
    return hidden


def hidden_verdict(verdict: Mapping[str, Any], held_back: set[str]) -> dict[str, Any]:
    """A candidate's verdict with no held-back case named in it. The reason joins tier
    details, so it is rebuilt from the tiers left; the held-back pass rate is a result
    on held-back cases, and they come back as a tier status only."""
    tiers = [hidden_tier(tier) for tier in verdict.get("tiers") or []]
    failed = [
        f"{tier['name']}: {tier['detail']}"
        if tier["name"] in FEEDBACK_TIERS
        else f"{tier['name']}: failed"
        for tier in tiers
        if tier["status"] == "failed"
    ]
    accepted = "passed every tier" if verdict.get("accepted") else "not accepted"
    return {
        **verdict,
        "reason": "; ".join(failed) or accepted,
        "held_back_pass_rate": None,
        "must_pass_regressions": hidden_checks(
            verdict.get("must_pass_regressions") or [], held_back
        ),
        "must_pass_within_noise": hidden_checks(
            verdict.get("must_pass_within_noise") or [], held_back
        ),
        "tiers": tiers,
    }


def hidden_epoch(data: Mapping[str, Any], held_back: set[str]) -> dict[str, Any]:
    """An Epoch's read (AgentFixRunSerializer) with no held-back case named in it, every
    field kept: the read every caller but a person's signed-in session gets."""
    request = data["request"]
    report = data.get("report")
    # The detail read's names by key (AgentFixRunDetailSerializer); a list has none. A
    # variation is held back with the case it varies.
    parents = request["variation_parents"]
    names = (
        {
            "scenario_names": {
                key: name
                for key, name in data["scenario_names"].items()
                if key not in held_back and parents.get(key) not in held_back
            }
        }
        if "scenario_names" in data
        else {}
    )
    runs = (
        {"check_runs": _unlinked(data["check_runs"], held_back)}
        if "check_runs" in data
        else {}
    )
    return {
        **data,
        **names,
        **runs,
        "request": {
            **request,
            "target_scenario_keys": [
                key for key in request["target_scenario_keys"] if key not in held_back
            ],
            "held_back_scenario_keys": [],
            # The sub-goals that failed on every target, held-back ones included: one
            # only a held-back case failed would show what it tests.
            "failing_sub_goals": [] if held_back else request["failing_sub_goals"],
            # A variation is held back with the case it varies.
            "variation_parents": {
                key: parent
                for key, parent in request["variation_parents"].items()
                if key not in held_back and parent not in held_back
            },
        },
        "report": {
            **report,
            "summary": shown_summary(
                report,
                outside=request.get("outside_candidate") is not None,
                candidates=len(data["candidates"]),
                failure=data.get("failure"),
            ),
        }
        if report
        else None,
        "candidates": [
            {
                **candidate,
                "verdict": hidden_verdict(candidate["verdict"], held_back)
                if candidate["verdict"]
                else None,
                "override": _hidden_override(candidate["override"], held_back),
                "check_runs": _unlinked(candidate["check_runs"], held_back),
            }
            for candidate in data["candidates"]
        ],
    }


def _unlinked(
    runs: list[Mapping[str, Any]], held_back: set[str]
) -> list[Mapping[str, Any]]:
    """An Epoch's check runs, with no way to their results when it holds a case back: a
    run that checked one leads to that case's calls, and the read can't tell which did."""
    if not held_back:
        return list(runs)
    return [{**run, "run_id": None, "test_execution_id": None} for run in runs]


def _hidden_override(
    override: Mapping[str, Any], held_back: set[str]
) -> dict[str, Any]:
    """A refused candidate's override, its held-back regressions left out. With only those
    left out it reads as not allowed: what it would ship over is not shown."""
    regressions = hidden_checks(override["regressions"], held_back)
    return {
        **override,
        "allowed": bool(override["allowed"] and regressions),
        "regressions": regressions,
    }
