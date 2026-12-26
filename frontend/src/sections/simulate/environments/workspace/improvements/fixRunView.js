import {
  FIX_LIVE_STATES,
  OUR_FAILURES,
} from "src/api/simulate-environments/fixRuns";
import {
  RUN_AGAIN,
  attemptNextStep,
  failedOnOurSide,
  isOutsideAttempt,
  usedTheRunsLastAttempt,
} from "src/api/simulate-environments/codingAgent";
import {
  isVerifyChange,
  verifyTitle,
} from "src/api/simulate-environments/verifyChange";
import {
  formatRunCredits,
  formatRunCreditsWithUnit,
} from "src/api/simulate-environments/runCost";

import { paths } from "src/routes/paths";

import { mustPassScenarioKeys } from "./scenarioOutcomes";

// What the fix page says about a fix, derived from one contract read
// (GET /simulate/api/agent-fix-runs/{id}/). Only simple differences are
// computed here; every number comes from the platform or the engine.

export const STATE_LABEL = {
  queued: "Queued",
  running: "Running",
  stopping: "Stopping",
  ready: "Ready for review",
  no_improvement: "No safe improvement",
  not_reproduced: "Could not reproduce",
  out_of_budget: "Stopped at budget",
  out_of_time: "Stopped at time limit",
  stopped: "Stopped",
  failed: "Failed",
  too_few_cases: "Too few failing scenarios",
};

// Where an epoch's page was opened from, as the opener's link states it
// (`state={{ back }}` or `state={{ backTo }}`): the workspace Epochs page,
// with the filters its URL holds. An epoch opened from an environment's tab, or
// from a typed URL, carries none, and goes back to the environment's tab.
export function epochsBackHref(state) {
  const raw = state?.back ?? state?.backTo;
  let href = null;
  if (typeof raw === "string") {
    href = raw;
  } else if (raw && typeof raw === "object") {
    if (typeof raw.to === "string") href = raw.to;
    else if (typeof raw.pathname === "string")
      href = `${raw.pathname}${typeof raw.search === "string" ? raw.search : ""}`;
  }
  if (typeof href !== "string") return null;
  return href.startsWith("/") &&
    !href.startsWith("//") &&
    !/[\\\r\n]/.test(href)
    ? href
    : null;
}

export const isRecheck = (fix) =>
  Boolean(fix?.request?.recheck?.source_fix_run_id);

export function formatTimeRemaining(seconds) {
  if (seconds == null || !Number.isFinite(seconds) || seconds < 0) return null;
  if (seconds < 60) return "Under a minute left";
  const mins = Math.max(1, Math.round(seconds / 60));
  return `About ${formatMinutes(mins)} left`;
}

export function formatWaitTime(seconds) {
  if (seconds == null || !Number.isFinite(seconds) || seconds < 0) return null;
  if (seconds < 60) return "Est. <1 min wait";
  const mins = Math.max(1, Math.round(seconds / 60));
  return `Est. ~${formatMinutes(mins)} wait`;
}

export function queueBanner(fix) {
  if (fix?.state !== "queued") return null;
  const queue = fix.queue || null;
  const headline =
    queue?.position === 1
      ? "Next in line"
      : queue?.position
        ? `Queued · #${queue.position} in line`
        : "Queued";
  const subline =
    queue?.reason === "org_limit"
      ? "Waiting for one of your running epochs to finish."
      : "Waiting for platform capacity. Your epoch starts automatically when a slot opens.";
  const wait = formatWaitTime(queue?.estimated_wait_seconds);
  return { headline, subline, wait };
}

export const dispositionLabel = (fix) => {
  if (fix?.closed_as === "superseded") return "Superseded";
  if (fix?.closed_as === "dismissed") return "Dismissed";
  return null;
};

export const ALL_STATUSES = "all";
const LIVE_STATES = [...FIX_LIVE_STATES];
// The status filter the design's Epochs list has (ImprovementSourcesList), on an
// environment's Epochs tab and the Epochs page: queued, running and stopping
// read as one Running. Each option names the states the list asks the server for.
export const STATUS_OPTIONS = [
  { value: ALL_STATUSES, label: "All statuses", states: [] },
  { value: "live", label: "Running", states: LIVE_STATES },
  ...Object.entries(STATE_LABEL)
    .filter(([state]) => !LIVE_STATES.includes(state))
    .map(([value, label]) => ({ value, label, states: [value] })),
];

export const OUTCOME_LABEL = {
  winner: "Winner",
  finalist: "Passed, not picked",
  rejected: "Rejected",
  pending: "Running",
};

// A trial that passed its screens has only lost once the fix has finished,
// and one still pending when the fix ended had its check runs cancelled.
export const outcomeLabel = (outcome, fixLive) => {
  if (outcome === "finalist" && fixLive) return "Finalist";
  if (outcome === "pending" && !fixLive) return "Did not run";
  return OUTCOME_LABEL[outcome] || outcome;
};

const SURFACE_LABEL = {
  prompt: "Instructions",
  tools: "Tools",
  settings: "Settings",
  code: "Code",
};

const MUST_PASS_RULE =
  "A case that passed every time before must not drop beyond normal noise. A case that fails every run is run again to confirm before it counts.";

// The stages a running epoch goes through, as the design names them, one name
// each on the epoch page and the issue page: never the engine's own stage name.
// Only a fix whose run had too few failing cases has the first one.
export const STAGE_LABEL = {
  variations: "Writing variations",
  reproduce: "Reproducing",
  diagnose: "Diagnosing",
  search: "Proposing",
  verify: "Checking",
};
const stage = (id) => ({ id, label: STAGE_LABEL[id] });
const VARIATIONS_STAGE = stage("variations");
const STAGES = ["reproduce", "diagnose", "search", "verify"].map(stage);

// An attempt from a person's own coding agent only checks the change it was given:
// it never diagnoses or proposes. Its stages come from the same step, in its words.
export const ATTEMPT_STAGE_LABEL = {
  reproduce: "Measuring",
  search: "Checking the change",
  verify: "Checking held-back",
};
// A run with too few failing cases holds none back: the last stage checks only
// the must-pass cases.
const heldBackAny = (fix) => !!fix.request?.held_back_scenario_keys?.length;
const attemptStageLabels = (fix) =>
  heldBackAny(fix)
    ? ATTEMPT_STAGE_LABEL
    : { ...ATTEMPT_STAGE_LABEL, verify: "Checking must-pass" };
const attemptStages = (fix) => {
  const labels = attemptStageLabels(fix);
  return ["reproduce", "search", "verify"].map((id) => ({
    id,
    label: labels[id],
  }));
};

export const VERIFY_STAGE_LABEL = {
  reproduce: "Measuring baseline",
  search: "Checking version",
  verify: "Checking held-back",
};
const verifyStageLabels = (fix) =>
  heldBackAny(fix)
    ? VERIFY_STAGE_LABEL
    : { ...VERIFY_STAGE_LABEL, verify: "Checking must-pass" };
const verifyStages = (fix) => {
  const labels = verifyStageLabels(fix);
  return ["reproduce", "search", "verify"].map((id) => ({
    id,
    label: labels[id],
  }));
};

const RECHECK_STAGE_LABEL = {
  reproduce: "Preparing change",
  search: "Measuring current version",
  verify: "Checking change",
};
const recheckStages = (fix) => {
  const reused = Boolean(fix?.request?.recheck?.reused_baseline_run_id);
  const ids = reused
    ? ["reproduce", "verify"]
    : ["reproduce", "search", "verify"];
  return ids.map((id) => ({ id, label: RECHECK_STAGE_LABEL[id] }));
};

// The engine has no diagnose step: it diagnoses as its search starts, and names
// that stage Diagnose. A search reads as diagnosing only while the engine says
// so and nothing it found has arrived, so one that skipped its diagnosis reads
// as the search. The issue job's summary of an epoch carries no stage, so it
// reads as the search. An attempt or verify run never diagnoses.
export function stageOf(fix) {
  if (isRecheck(fix)) {
    if (fix.stage === "recheck_prepare") return "reproduce";
    if (
      !fix.request?.recheck?.reused_baseline_run_id &&
      !(fix.candidates || []).some((c) => (c.check_runs || []).length > 0)
    ) {
      const hasDoneBase = (fix.check_runs || []).some(
        (r) => r.label === "recheck-baseline" && r.state === "completed",
      );
      if (!hasDoneBase) return "search";
    }
    return "verify";
  }
  if (
    fix.step !== "search" ||
    fix.summary ||
    isOutsideAttempt(fix) ||
    isVerifyChange(fix)
  )
    return fix.step;
  const diagnosing =
    /^Diagnose/.test(fix.stage || "") &&
    !fix.diagnosis &&
    !(fix.candidates || []).length;
  return diagnosing ? "diagnose" : "search";
}

// The stage a running epoch is in, beside its status.
export const stageLabel = (fix) =>
  (isRecheck(fix)
    ? RECHECK_STAGE_LABEL
    : isVerifyChange(fix)
      ? verifyStageLabels(fix)
      : isOutsideAttempt(fix)
        ? attemptStageLabels(fix)
        : STAGE_LABEL)[stageOf(fix)] || null;

export const pct = (x) => Math.round(x * 100);
export const pts = (rate) => Math.round((rate[1] - rate[0]) * 100);
// A rate pools every repeat, so it is not a count of scenarios: the Scenarios tab has those.
const rateChange = ([before, after]) => `${pct(before)}% → ${pct(after)}%`;

export const formatCredits = (n) => formatRunCreditsWithUnit(n ?? 0);

export function formatMinutes(total) {
  const h = Math.floor(total / 60);
  const m = total % 60;
  if (!h) return `${m} min`;
  return m ? `${h} h ${m} min` : `${h} h`;
}

// A fix's winner is graded by the platform's evals after the fix ends, and ships only
// once they finish. When they could not, the verdict's caveats say so, as the PR does.
export function gradingNote(fix) {
  if (fix.eval_grading === "pending")
    return "Platform evals are still scoring this candidate. You can ship it once they finish.";
  return null;
}

export const fixName = (fix) => {
  if (isVerifyChange(fix)) return verifyTitle(fix);
  return fix.number == null ? "Epoch" : `Epoch ${fix.number}`;
};

const isPositiveInt = (value) =>
  typeof value === "number" && Number.isInteger(value) && value >= 1;

/**
 * Sequential 1-based display number for a candidate, preferring server ``display_number``.
 * @param {{ id?: string, attempt?: number, display_number?: number } | null | undefined} candidate
 * @param {readonly { id?: string, attempt?: number, display_number?: number }[] | null | undefined} [allCandidates]
 * @returns {number | undefined}
 */
export function candidateNumber(candidate, allCandidates) {
  if (!candidate) return undefined;
  if (isPositiveInt(candidate.display_number)) return candidate.display_number;
  if (Array.isArray(allCandidates) && allCandidates.length > 0) {
    const ordered = [...allCandidates].sort(
      (a, b) => (a?.attempt ?? 0) - (b?.attempt ?? 0),
    );
    const index = ordered.findIndex(
      (one) =>
        one === candidate ||
        (candidate.id != null && one?.id != null
          ? one.id === candidate.id
          : candidate.attempt != null && one?.attempt === candidate.attempt),
    );
    if (index >= 0) return index + 1;
  }
  return candidate.attempt;
}

// Primary ship CTA label: names the winning candidate, or falls back to "Ship winner".
export const shipLabel = (fix) => {
  const num = candidateNumber(winnerOf(fix), fix.candidates);
  return num != null ? `Ship Candidate ${num}` : "Ship winner";
};

export function identityLine(fix) {
  const agent = [`agent v${fix.agent.version_number}`, fix.agent.ref]
    .filter(Boolean)
    .join(" · ");
  const version = fix.environment?.version;
  // The environment's name is the header's breadcrumb, so it is not said twice.
  return version == null ? agent : `${agent} × environment v${version}`;
}

// Where an epoch came from, in words: its Error Feed issue by title, or the run it
// started from. `kind` says what to link; a deleted one has nothing to link.
export function originOf(fix) {
  if (isRecheck(fix)) {
    const spec = fix.request.recheck;
    const label =
      spec.source_fix_run_number != null
        ? `Re-check of Epoch ${spec.source_fix_run_number}`
        : "Re-check of earlier epoch";
    return { kind: "epoch", epochId: spec.source_fix_run_id, label };
  }
  if (isVerifyChange(fix)) {
    const baselineNum = fix.baseline_run?.number ?? fix.source_run_number;
    if (!fix.source_run_id) return { kind: null, label: "Baseline deleted" };
    return {
      kind: "run",
      label:
        baselineNum == null
          ? "Compared with baseline run"
          : `Compared with Run ${baselineNum}`,
    };
  }
  if (fix.from_issue) {
    if (!fix.issue) return { kind: null, label: "From a deleted issue" };
    // An issue can have no title yet: it still links.
    const title = (fix.issue.title || "").trim();
    return {
      kind: "issue",
      label: title ? `From issue: ${title}` : "From an issue",
    };
  }
  if (!fix.source_run_id) return { kind: null, label: "From a deleted run" };
  return {
    kind: "run",
    label:
      fix.source_run_number == null
        ? "From its run"
        : `From run: Run ${fix.source_run_number}`,
  };
}

export const winnerOf = (fix) =>
  [...(fix.candidates || [])].reverse().find((c) => c.outcome === "winner");

export const finalistOf = (fix) =>
  [...(fix.candidates || [])].reverse().find((c) => c.outcome === "finalist");

// A non-outside Epoch is ready to ship once it finished with a proven winner,
// even if a later resumed segment ended stopped, failed, or with no_improvement.
// Outside attempts ship only when ready.
export const isReadyToShip = (fix) =>
  Boolean(winnerOf(fix)) &&
  !FIX_LIVE_STATES.has(fix.state) &&
  (fix.state === "ready" || !isOutsideAttempt(fix));

export const displayState = (fix) =>
  fix.state === "out_of_budget" || fix.state === "out_of_time"
    ? fix.state
    : isReadyToShip(fix)
      ? "ready"
      : fix.state;

// Trials only their must-pass check refused, which may ship on the user's reason.
export const overridableOf = (fix) =>
  (fix.candidates || []).filter((c) => c.override?.allowed);

export const isShipped = (fix, candidate) =>
  !!candidate &&
  candidate.agent_version_id === fix.environment?.default_agent_version_id;

export const isStaleForShip = (fix) => {
  const winner = winnerOf(fix);
  return Boolean(
    fix?.agent_moved_on &&
      isReadyToShip(fix) &&
      !fix.closed_as &&
      winner &&
      !winner.pull_request_url &&
      !isShipped(fix, winner),
  );
};

const triedText = (fix) => {
  const n = (fix.candidates || []).length;
  return `${n} ${n === 1 ? "candidate" : "candidates"}`;
};

// When an ending came: after how many candidates, or before the first one.
const whenEnded = (fix) =>
  (fix.candidates || []).length
    ? `after ${triedText(fix)}`
    : "before any candidate ran";

const sentence = (text) =>
  text
    ? `${text.charAt(0).toUpperCase()}${text.slice(1).replace(/\.?$/, ".")}`
    : "";

// How an attempt from a person's own coding agent ended, in attempt words: the next
// step is always the coding agent's, never Run Epoch or a retry. After the run's
// last counted attempt, that step is a new run.
function attemptEndingText(fix) {
  const code = fix.failure?.code;
  const number = fix.request?.outside_candidate?.number;
  const last = usedTheRunsLastAttempt(number, fix.counted);
  const submitAgain = attemptNextStep({
    state: fix.state,
    code,
    number,
    counted: fix.counted,
    budgetCredits: fix.request?.budget_credits,
  });
  switch (fix.state) {
    case "no_improvement":
      return `Your coding agent's change did not pass every check, so nothing changed. The checks above say which. ${last ? RUN_AGAIN : "Fix the change, then submit it again with fagi epoch submit."}`;
    case "not_reproduced":
      return "The run's failing cases did not fail often enough on the current version to check a fix. Nothing changed.";
    case "out_of_budget":
      return `This attempt reached its budget. Nothing changed. ${submitAgain}`;
    case "out_of_time":
      return `This attempt ran out of its time limit. Nothing changed. ${submitAgain}`;
    case "stopped":
      return "You stopped this attempt. Nothing changed.";
    case "failed":
      if (code === "fix_deadline")
        return `This attempt ran out of its time limit. Nothing changed. ${submitAgain}`;
      if (failedOnOurSide(code))
        return `This attempt stopped because of a problem on our side, not your change. Nothing changed. ${submitAgain}`;
      return `This attempt stopped on something only you can change: ${sentence(fix.failure.message)}`;
    default:
      return null;
  }
}

function verifyEndingText(fix) {
  const code = fix.failure?.code;
  switch (fix.state) {
    case "no_improvement":
      return "This version did not pass every check against the baseline, so nothing changed. See Candidates and Scenarios below for each check.";
    case "not_reproduced":
      return "The baseline's failing cases did not reproduce often enough to compare this version. Nothing changed.";
    case "stopped":
      return "You stopped this verification. Nothing changed.";
    case "failed":
      if (failedOnOurSide(code))
        return "This verification stopped because of a problem on our side, not your version. Nothing changed.";
      return `This verification stopped: ${sentence(fix.failure?.message || "")}`;
    default:
      return null;
  }
}

// Why a fix that shipped nothing ended, and what the user can do next.
export function endingText(fix) {
  if (isVerifyChange(fix)) return verifyEndingText(fix);
  if (isOutsideAttempt(fix)) return attemptEndingText(fix);
  const code = fix.failure?.code;
  if (fix.state === "not_reproduced")
    return "The chosen scenarios did not fail often enough on the current version to fix. Check that they still show the failure, then run a new epoch.";
  if (fix.state === "out_of_budget" || fix.state === "out_of_time") {
    const isTime = fix.state === "out_of_time";
    const stopped = fix.report?.stopped_at_budget;
    const progress = stopped
      ? `after trying ${stopped.tried} of ${stopped.of} candidates`
      : whenEnded(fix);
    const reason = isTime ? "at the time limit" : "at the budget";
    const ranOut = isTime ? "time limit ran out" : "budget ran out";
    const continuableAction = isTime
      ? "Extend the time limit"
      : "Raise the budget";
    const newEpochAction = isTime
      ? "Run a new epoch with a longer time limit"
      : "Run a new epoch with a larger budget";
    const finalist = finalistOf(fix);
    if (finalist) {
      return `Stopped ${reason} ${progress}. Candidate ${candidateNumber(finalist, fix.candidates)} passed its screens, but was not verified on held-back and must-pass scenarios before the ${ranOut}. ${fix.continuable ? `${continuableAction} to finish checking it.` : `${newEpochAction} to verify it.`}`;
    }
    if (fix.continuable) {
      return `Stopped ${reason} ${progress}. Nothing changed. ${continuableAction} to continue this epoch, or run a new epoch.`;
    }
    return `Stopped ${reason} ${progress}. Nothing changed. ${newEpochAction}.`;
  }
  if (fix.state === "stopped")
    return `You stopped this epoch ${whenEnded(fix)}. Nothing changed.`;
  if (fix.state === "too_few_cases") {
    if (ranVariations(fix)) {
      return fix.failure?.message
        ? sentence(fix.failure.message)
        : "The epoch wrote variations and still found too few failing scenarios to fix. Add more failing scenarios to the environment or run again.";
    }
    return "The run had too few failing scenarios to fix. Pick more failing scenarios, or let the epoch write variations of them.";
  }
  if (fix.state !== "failed") return null;
  if (code === "fix_patch_conflict") {
    const files = fix.failure?.conflicting_files || [];
    const suffix = files.length ? ` (${files.slice(0, 5).join(", ")})` : "";
    return `The saved change conflicts with the current agent version${suffix} and cannot apply cleanly. Start a new epoch from the current version.`;
  }
  if (code === "fix_deadline")
    return `This epoch ran out of its time limit ${whenEnded(fix)}. Nothing changed. Run a new epoch with a longer time limit.`;
  // A failed epoch can be retried once; after that, the next one starts from the run. A
  // retry takes it once it started: one that never started leaves it, and offers it too.
  // When the ending card carries the "Run Epoch again" button, drop the Debug failures clause.
  const hasAction = Boolean(fix.issue || fix.source_run_id);
  const next = hasAction
    ? ""
    : ". Run a new epoch from the run's Debug failures";
  let again = `It was retried once already${next}`;
  if (fix.retryable) again = "Retry it";
  else if (fix.retried_from_id && fix.started_at)
    again = `This epoch was the retry${next}`;
  if (code === "fix_queue_timeout")
    return `Too many epochs were running, so this one could not start. Nothing changed. ${again}${fix.retryable ? " in a few minutes" : ""}.`;
  if (!code || OUR_FAILURES.has(code))
    return `This epoch stopped because of a problem on our side, not your agent. Nothing changed. ${again}.`;
  // The engine writes a user-owned failure for the user: what to change, then start again.
  return `This epoch stopped on something only you can change: ${sentence(fix.failure.message)}`;
}

export function headline(fix) {
  const winner = winnerOf(fix);
  if (isReadyToShip(fix) && fix.plan) {
    // The server's words, as the pull request says them.
    return winner.wording?.headline || null;
  }
  if (
    fix.state === "no_improvement" &&
    (isOutsideAttempt(fix) || isVerifyChange(fix))
  ) {
    return endingText(fix);
  }
  if (fix.state === "no_improvement") {
    return (
      noSafeHeadline(fix) ||
      "No safe improvement: no candidate passed every check. Nothing changed."
    );
  }
  return endingText(fix);
}

const rateCard = (id, label, rate, note) => ({
  id,
  label,
  from: pct(rate[0]),
  to: pct(rate[1]),
  delta: pts(rate),
  note,
});

// The strip's cards: the pass rate on the tests it never saw and on the tests
// it practised on, live version to proposed, then whether it works on new cases.
export function verdictCards(fix) {
  const winner = winnerOf(fix);
  if (!winner) return [];
  const { target_pass_rate: target, held_back_pass_rate: held } =
    winner.verdict;
  const verify = isVerifyChange(fix);
  const targetCard = rateCard(
    "target",
    "Tests it practised on",
    target,
    // The label says it; only a version check needs a word on what it ran on.
    verify ? "the baseline's failing tests" : undefined,
  );
  if (!held) return [targetCard];
  const heldCard = rateCard(
    "held",
    "Tests it never saw",
    held,
    verify ? "unseen tests on this version" : undefined,
  );
  const newCases = worksOnNewCases(fix);
  if (!newCases) return [heldCard, targetCard];
  return [
    heldCard,
    targetCard,
    { id: "new-cases", label: "Works on new cases?", ...newCases },
  ];
}

// Practised minus never saw, on the proposed version: "Works on new cases?"
// answered Yes unless the practised tests did better, with the gap in words.
// A version check, or nothing held back, has no answer.
export function worksOnNewCases(fix) {
  const winner = winnerOf(fix);
  if (!winner || isVerifyChange(fix)) return null;
  const { target_pass_rate: target, held_back_pass_rate: held } =
    winner.verdict;
  if (!target || !held) return null;
  const gap = pct(target[1]) - pct(held[1]);
  if (gap > 0)
    return {
      value: "No",
      ok: false,
      note: `Practised tests did ${gap} pts better: it may not work on new cases.`,
    };
  return {
    value: "Yes",
    ok: true,
    note: gap
      ? `Unseen tests did ${-gap} pts better than practised ones.`
      : "Unseen and practised tests did the same.",
  };
}

// A check that ran but could not measure reads skipped: “Couldn't measure”. After a
// failed check, the ones left read skipped too, as not run.
export function checksSummary(tiers = []) {
  const counted = tiers.filter((t) => t.status !== "skipped");
  const passed = counted.filter((t) => t.status === "passed").length;
  const line = `${passed} of ${counted.length} passed`;
  const unmeasured = tiers.length - counted.length;
  if (!unmeasured || counted.some((t) => t.status === "failed")) return line;
  return `${line} · ${unmeasured} unknown`;
}

export const checksLine = (tiers = []) => `Checks · ${checksSummary(tiers)}`;

const CHECK_LABELS = {
  static: "Change is valid",
  target: "Tests it practised on",
  "held-back": "Tests it never saw",
  "must-pass": "Must-pass scenarios",
  repeats: "Holds over repeats",
  ceilings: "Latency and cost",
};

// A check's name as the page says it; the engine's ids are never shown. The model
// lock reads as approved models once the fix allows more than one.
export function checkLabel(name, request) {
  if (name === "model-lock") {
    return (request?.allowed_models?.length ?? 0) > 1
      ? "Approved models"
      : "Model unchanged";
  }
  if (CHECK_LABELS[name]) return CHECK_LABELS[name];
  const words = String(name).replace(/[-_]+/g, " ");
  return words.charAt(0).toUpperCase() + words.slice(1);
}

const PART_LABELS = {
  "reply latency": "Latency",
  "agent cost": "Cost per run",
};
const UNKNOWN_PARTS = {
  "reply latency": "Latency unknown",
  "agent cost": "Cost unknown",
};
export const UNTRACED_COST =
  "this agent's model calls weren't measured. Epoch measures calls made through the OpenAI or Anthropic Python SDK on its own. For other agents, add traceAI tracing.";

// "3 of 12 finalist conversations …" in the engine's reason: the count the line keeps.
const conversationsOf = (text, cause) => {
  const found = new RegExp(
    `(\\d+) of (\\d+) finalist conversations ${cause}`,
  ).exec(text);
  return found
    ? `${found[1]} of ${found[2]} conversations`
    : "Some conversations";
};

// Why a cost or reply time is unknown, from what the engine found, and what would make it known.
function unknownWhy(part, request) {
  const text = part.detail || "";
  if (part.name === "reply latency")
    return "the conversations recorded no reply times. Run again; if it repeats, check that the agent replies within the turn.";
  if (!request?.meters_agent_cost) return UNTRACED_COST;
  if (/sandbox could not measure/.test(text))
    return `${conversationsOf(text, "have a model call the sandbox")} made a model call that couldn't be measured, such as a call through another SDK or a direct HTTP request. Route that call through the OpenAI or Anthropic SDK, or add traceAI tracing.`;
  if (/baseline not measured|not verified against the baseline/.test(text))
    return "the current version's cost wasn't measured, so there is nothing to compare it with. Run the environment again to measure it.";
  if (/with no cost/.test(text))
    return "a model the agent called has no price. Add a price for it to measure cost.";
  return `${conversationsOf(text, "exported no model call")} returned no model-call record. Run again to measure them.`;
}

// A ceiling's medians, as the verdict was decided on them: the candidate's against the
// current version's, and what the margin and the launch limit allowed.
const CEILING_FORMAT = {
  "reply latency": (n) => `${n.toFixed(2)} s`,
  "agent cost": (n) => `$${Number(n.toFixed(5))}`,
};

function ceilingNumbers(name, numbers) {
  const format = CEILING_FORMAT[name];
  if (!format || numbers?.candidate == null) return "";
  const said = [format(numbers.candidate)];
  if (numbers.baseline != null)
    said.push(`against ${format(numbers.baseline)} on the current version`);
  const bounds = [
    numbers.allowed != null && `allowed up to ${format(numbers.allowed)}`,
    numbers.limit != null && `limit ${format(numbers.limit)}`,
  ].filter(Boolean);
  return `${said.join(" ")}${bounds.length ? `, ${bounds.join(", ")}` : ""}`;
}

// A ceiling's verdict in words: within, over, or unknown with why, with the numbers it was
// decided on. The fix never fails on an unknown number. The engine's own text names the
// cause only for a candidate it failed.
function partDetail(part, request, numbers) {
  const measured = ceilingNumbers(part.name, numbers);
  if (part.status === "passed")
    return measured ? `Within the limit: ${measured}.` : "Within the limit.";
  if (part.status === "failed") {
    if (/^the change removes|^called /.test(part.detail || ""))
      return sentence(part.detail);
    return measured ? `Over the limit: ${measured}.` : "Over the limit.";
  }
  return unknownWhy(part, request);
}

const PART_NUMBERS = { "reply latency": "latency", "agent cost": "cost" };

const CEILING_CARDS = [
  { id: "cost", part: "agent cost", label: "Cost per run" },
  { id: "latency", part: "reply latency", label: "Latency" },
];

const CEILING_VALUE = {
  passed: "Within the limit",
  failed: "Over the limit",
};

const signedPct = (n) => `${n > 0 ? "+" : n < 0 ? "−" : "±"}${Math.abs(n)}%`;

// The winner's cost and reply time against the current version's, from the
// numbers its ceilings check was decided on. A read without that check, or
// without the part, has no card; a part it could not measure says why.
export function ceilingCards(fix) {
  const tier = (winnerOf(fix)?.verdict?.tiers || []).find(
    (t) => t.name === "ceilings",
  );
  if (!tier) return [];
  return CEILING_CARDS.flatMap(({ id, part: name, label }) => {
    const part = (tier.parts || []).find((p) => p.name === name);
    if (!part) return [];
    const numbers = tier[PART_NUMBERS[name]];
    if (part.status === "skipped") {
      return [
        {
          id,
          label,
          value: "Not measured",
          note: sentence(unknownWhy(part, fix.request)),
        },
      ];
    }
    if (numbers?.candidate == null || !numbers?.baseline) {
      // Only a part that passed is within the limit; one not decided yet says so.
      const value = CEILING_VALUE[part.status];
      return [
        {
          id,
          label,
          value: value || "Not checked yet",
          note: value
            ? "against the current version"
            : "the check has not run on this candidate",
        },
      ];
    }
    const format = CEILING_FORMAT[name];
    const change = Math.round(
      ((numbers.candidate - numbers.baseline) / numbers.baseline) * 100,
    );
    return [
      {
        id,
        label,
        value: signedPct(change),
        note: `${format(numbers.candidate)} against ${format(numbers.baseline)} on the current version`,
      },
    ];
  });
}

function describePart(part, request, tier) {
  const label = PART_LABELS[part.name] || part.name;
  if (part.status !== "skipped")
    return {
      ...part,
      label,
      detail: partDetail(part, request, tier?.[PART_NUMBERS[part.name]]),
    };
  return {
    ...part,
    label,
    unknown: UNKNOWN_PARTS[part.name] || "Unknown",
    detail: sentence(unknownWhy(part, request)),
  };
}

const rateLine = (rate, gain, tail = "") =>
  rate
    ? `${rateChange(rate)}${tail}, ${gain ? "a clear gain" : "not a clear gain"}.`
    : gain
      ? `A clear gain${tail}.`
      : `Not a clear gain${tail}.`;

// One tier's result in plain words, from the verdict's own numbers. The engine's detail
// (its statistics) is never shown. The must-pass line is the server's (`wording`).
function tierLine(tier, verdict, wording, request) {
  const passed = tier.status === "passed";
  if (tier.status === "pending")
    return "Runs only if this candidate is picked.";
  switch (tier.name) {
    case "static":
      return passed
        ? "Applies cleanly and edits only allowed files."
        : "The change did not apply, was too large, or edited a locked file.";
    case "target":
      return rateLine(verdict?.target_pass_rate, passed);
    case "held-back":
      return rateLine(
        verdict?.held_back_pass_rate,
        passed,
        request?.outside_candidate
          ? " on scenarios your coding agent wasn't given"
          : " on scenarios the epoch never saw",
      );
    case "must-pass":
      return wording?.must_pass || "";
    case "repeats":
      return passed
        ? "Held up over the repeat runs."
        : "Did not hold up over the repeat runs.";
    case "ceilings":
      if (passed) return "Within the latency and cost limits.";
      return tier.status === "failed" ? "Over a limit." : "";
    case "model-lock":
      if (passed) {
        const models = request?.allowed_models || [];
        return models.length
          ? `Called only ${models.join(", ")}.`
          : "Called only allowed models.";
      }
      if (tier.status === "failed") {
        if (/removes the agent's tracing/.test(tier.detail || ""))
          return "The change removes the agent's tracing, so its model calls can't be checked.";
        if (/names the model|changes the model/.test(tier.detail || ""))
          return "The change names a different model.";
        return "Called a model outside the approved list.";
      }
      return request?.observes_models
        ? "Some conversations sent no traces. The change names no new model."
        : "This agent sends no traces. The change names no new model.";
    default:
      return passed ? "Passed." : "Did not pass.";
  }
}

// Each check with its label, and `notRun` with the check that stopped it when it was
// skipped because an earlier one failed. The verdict marks both kinds of skip the same
// way, so the order tells them apart, as in checksLine.
export function describeChecks(
  tiers = [],
  request = null,
  verdict = null,
  wording = null,
) {
  const failed = tiers.findIndex((t) => t.status === "failed");
  return tiers.map((t, i) => {
    // The engine marks a tier it skipped after a failure; one after a failed must-pass still ran
    // (a final check runs every tier), so a skip there is unknown, not "not run". Only a skip
    // with no detail at all falls back to the order; one with any other detail is unknown.
    const marked = /^not run/.test(t.detail || "");
    const notRun =
      t.status === "skipped" &&
      failed >= 0 &&
      i > failed &&
      (marked || !t.detail);
    return {
      ...t,
      label: checkLabel(t.name, request),
      detail: notRun ? "" : tierLine(t, verdict, wording, request),
      ...(t.status === "skipped" && !notRun && { unknown: "Unknown" }),
      notRun,
      ...(notRun && {
        notRunBecause: checkLabel(tiers[failed].name, request),
      }),
      ...(t.parts && {
        parts: t.parts.map((p) => describePart(p, request, t)),
      }),
    };
  });
}

// A verdict from before the checks were recorded, in words: its target numbers, never its reason.
export const oldVerdictLine = (verdict) =>
  verdict?.target_pass_rate
    ? `Rejected. Tests it practised on ${rateChange(verdict.target_pass_rate)}.`
    : "Rejected.";

// A rejected trial's checks with the one that rejected it first.
export function rejectionChecks(
  tiers = [],
  request = null,
  verdict = null,
  wording = null,
) {
  const described = describeChecks(tiers, request, verdict, wording);
  const rejecting = described.findIndex((t) => t.status === "failed");
  if (rejecting < 0) return described;
  return [described[rejecting], ...described.filter((_, i) => i !== rejecting)];
}

// What stopped the trials, by the check that rejected them, for the no-safe headline:
// `did` follows "both trials"; `missed` follows "neither trial" and `one` the only trial.
const NO_SAFE_WHY = {
  static: { did: "failed the static checks" },
  target: {
    missed: "improved the target scenarios",
    one: "didn't improve the target scenarios",
  },
  "held-back": {
    did: "improved the target scenarios but not the held-back scenarios",
  },
  "must-pass": { did: "broke a must-pass scenario" },
  repeats: {
    missed: "held up over repeat runs",
    one: "didn't hold up over repeat runs",
  },
  // The same words as the candidates' group heading.
  ceilings: { did: "went over the reply-time or cost limit" },
  "model-lock": { did: "didn't keep to the approved models" },
};

const whyClause = (name, count, request) => {
  const why = NO_SAFE_WHY[name] || {
    did: `failed the ${checkLabel(name, request).toLowerCase()} check`,
  };
  if (why.did) {
    const who =
      count === 1
        ? "the only candidate"
        : count === 2
          ? "both candidates"
          : `all ${count} candidates`;
    return `${who} ${why.did}`;
  }
  if (count === 1) return `the only candidate ${why.one}`;
  return `${count === 2 ? "neither candidate" : "no candidate"} ${why.missed}`;
};

const rejectedTrials = (fix) =>
  (fix.candidates || [])
    .filter((c) => c.outcome === "rejected")
    .map((c) => ({
      attempt: c.attempt,
      displayNumber: candidateNumber(c, fix.candidates),
      candidate: c,
      check: (c.verdict?.tiers || []).find((t) => t.status === "failed"),
    }))
    .filter((r) => r.check)
    .sort((a, b) => a.attempt - b.attempt);

// One plain sentence from the trials' own verdicts: what stopped each one. No numbers;
// those are in noSafeNumbers.
export function noSafeHeadline(fix) {
  const trials = rejectedTrials(fix);
  if (!trials.length) return null;
  const names = [...new Set(trials.map((t) => t.check.name))];
  if (names.length === 1) {
    return `No safe improvement: ${whyClause(names[0], trials.length, fix.request)}.`;
  }
  const each = trials
    .map(
      (t, i) =>
        `Candidate ${t.displayNumber}${i === 0 ? " stopped" : ""} at “${checkLabel(t.check.name, fix.request)}”`,
    )
    .join(", ");
  return `No safe improvement: no candidate passed every check (${each}).`;
}

// The numbers behind the no-safe headline: each trial's rejecting check in plain words,
// from its verdict's own numbers.
export function noSafeNumbers(fix) {
  return {
    trials: rejectedTrials(fix).map((t) => ({
      attempt: t.displayNumber,
      label: checkLabel(t.check.name, fix.request),
      detail: tierLine(
        t.check,
        t.candidate?.verdict,
        t.candidate?.wording,
        fix.request,
      ),
    })),
  };
}

// The Candidates tab, grouped as the design groups it: the winner, the ones that
// passed and were not picked, then each check that rejected one, the furthest
// check first, since a candidate that got that far was the closest call. A
// verdict from before checks were recorded has no check to group by.
const GROUP_ORDER = [
  "winner",
  "finalist",
  "must-pass",
  "held-back",
  "repeats",
  "target",
  "ceilings",
  "model-lock",
];
// A check this list does not know sorts after the known ones.
const LAST_GROUPS = { static: 1, rejected: 2, pending: 3 };
const OPEN_GROUPS = new Set(["winner", "finalist", "must-pass"]);

const groupRank = (id) => {
  const at = GROUP_ORDER.indexOf(id);
  return at >= 0 ? at : GROUP_ORDER.length + (LAST_GROUPS[id] ?? 0);
};

const failedTierOf = (c) =>
  (c.verdict?.tiers || []).find((t) => t.status === "failed") || null;

const groupOf = (c, activeWinner) => {
  if (c.outcome === "winner") {
    return !activeWinner || c.id === activeWinner.id ? "winner" : "finalist";
  }
  return ["finalist", "pending"].includes(c.outcome)
    ? c.outcome
    : failedTierOf(c)?.name || "rejected";
};

// Each rejecting check's group, in plain words: what the candidates in it did.
const GROUP_HEADING = {
  "must-pass": "Broke a must-pass scenario",
  "held-back": "Didn't hold on the held-back scenarios",
  repeats: "Didn't hold over repeat runs",
  target: "Didn't improve the target scenarios",
  ceilings: "Went over the reply-time or cost limit",
  // The lock also fails on what the change names, with no call observed.
  "model-lock": "Didn't keep to the approved models",
  static: "The change wasn't valid",
};

// The same groups for an attempt from a person's own coding agent: its one candidate
// is that agent's change, and the held-back cases are the ones it wasn't given.
const ATTEMPT_GROUP_HEADING = {
  "must-pass": "Your coding agent's change broke a must-pass scenario",
  "held-back":
    "Your coding agent's change didn't hold on scenarios it wasn't given",
  repeats: "Your coding agent's change didn't hold over repeat runs",
  target: "Your coding agent's change didn't improve the target scenarios",
  ceilings: "Your coding agent's change went over the reply-time or cost limit",
  "model-lock": "Your coding agent's change didn't keep to the approved models",
  static: "Your coding agent's change wasn't valid",
};

function groupLabel(id, fix, live) {
  if (["winner", "finalist", "pending"].includes(id))
    return outcomeLabel(id, live);
  if (id === "rejected") return "Rejected";
  const headings = isOutsideAttempt(fix)
    ? ATTEMPT_GROUP_HEADING
    : GROUP_HEADING;
  return headings[id] || `Stopped at “${checkLabel(id, fix.request)}”`;
}

// What stopped a candidate, in the words its verdict's own numbers give.
function candidateResult(c, group, fix, live) {
  if (["winner", "finalist", "pending"].includes(group))
    return { result: outcomeLabel(group, live), broke: false };
  if (group === "rejected") return { result: "", broke: false };
  if (group === "target" || group === "held-back") {
    return {
      result: rateLine(null, failedTierOf(c)?.status === "passed"),
      broke: false,
    };
  }
  // The server's words for what it broke, as the pull request says them.
  if (group === "must-pass")
    return { result: c.wording?.must_pass || "", broke: true };
  return {
    result: tierLine(failedTierOf(c), c.verdict, c.wording, fix.request),
    broke: false,
  };
}

export function candidateGroups(fix) {
  const live = FIX_LIVE_STATES.has(fix.state);
  const activeWinner = winnerOf(fix);
  const hasWinner = !!activeWinner;
  const groups = new Map();
  (fix.candidates || []).forEach((c) => {
    const id = groupOf(c, activeWinner);
    const target = c.verdict?.target_pass_rate;
    const held = c.verdict?.held_back_pass_rate;
    groups.set(id, [
      ...(groups.get(id) || []),
      {
        id: c.id,
        attempt: c.attempt,
        displayNumber: candidateNumber(c, fix.candidates),
        // What its patch changes, from the server; the engine's note on its last
        // round is not the whole change. Verify-change candidates name the checked version.
        changes:
          c.wording?.changes ||
          (isVerifyChange(fix) && c.version_number != null
            ? `Agent v${c.version_number}`
            : ""),
        notes: c.summary || "",
        // The candidate's own check run, for its Open run.
        run: c.check_runs?.[0] || null,
        costCredits: c.cost_credits ?? null,
        target: Array.isArray(target)
          ? { score: pct(target[1]), delta: pts(target) }
          : null,
        held: Array.isArray(held)
          ? { score: pct(held[1]), delta: pts(held) }
          : null,
        ...candidateResult(c, id, fix, live),
      },
    ]);
  });
  // While the epoch runs, the candidate being checked leads, open.
  const rank = (id) => (live && id === "pending" ? -1 : groupRank(id));
  return [...groups.entries()]
    .sort(([a], [b]) => rank(a) - rank(b))
    .map(([id, rows]) => ({
      id,
      label: groupLabel(id, fix, live),
      // With no winner, the closest calls were stopped at held back.
      open:
        OPEN_GROUPS.has(id) ||
        (!hasWinner && id === "held-back") ||
        (live && id === "pending"),
      rows: rows.sort(
        (a, b) =>
          (b.target?.score ?? -1) - (a.target?.score ?? -1) ||
          a.attempt - b.attempt,
      ),
    }));
}

// The ending card of an epoch that shipped nothing: its badge, red only when a
// candidate broke a must-pass scenario.
export const endingLabel = (fix) =>
  `${fixName(fix)} · ${STATE_LABEL[fix.state] || fix.state}`;

export const endingBroke = (fix) =>
  fix.state === "no_improvement" &&
  (fix.candidates || []).some(
    (c) => c.outcome === "rejected" && failedTierOf(c)?.name === "must-pass",
  );

// The ending's one sentence. The badge already names a no-safe ending, so its
// headline drops the name.
export function endingSentence(fix) {
  const text = headline(fix);
  if (fix.state !== "no_improvement" || !text) return text;
  return sentence(text.replace(/^No safe improvement: /, ""));
}

const SPENT_ON = {
  stopped: " before it stopped",
  failed: " before it stopped",
  out_of_budget: " before it stopped",
  out_of_time: " before it stopped",
  not_reproduced: " on this check",
  too_few_cases: " reproducing the failing scenarios",
};

// What the ending spent. An epoch that never started, or spent nothing, says
// nothing about it.
export const endingSpent = (fix) =>
  fix.started_at && fix.spent_credits
    ? `Spent ${formatCredits(fix.spent_credits)}${SPENT_ON[fix.state] || ""}.`
    : null;

export const tierIcon = (status) =>
  ({
    passed: "solar:check-circle-linear",
    failed: "solar:close-circle-bold",
    pending: "solar:clock-circle-linear",
    skipped: "solar:minus-circle-linear",
  })[status] || "solar:question-circle-linear";

// A check's icon. One that ran but could not measure has its own, apart from one that
// was not run because an earlier check failed.
export const checkIcon = (check) =>
  check.status === "skipped" && !check.notRun
    ? "solar:eye-closed-linear"
    : tierIcon(check.status);

// A trial still being scored has no target rate yet.
export const hasTargetRate = (c) => Array.isArray(c.verdict?.target_pass_rate);

const bestTargetPct = (rated) =>
  Math.max(...rated.map((c) => pct(c.verdict.target_pass_rate[1])));

function searchCount(plan, candidates) {
  const tried = `${candidates.length} of up to ${plan.max_candidates} candidates`;
  const rated = candidates.filter(hasTargetRate);
  if (!rated.length) return tried;
  return `${tried} · best so far ${bestTargetPct(rated)}% on ${plan.target} target scenarios`;
}

const keptVariations = (fix) =>
  Object.keys(fix.request?.variation_parents || {}).length;

export const ranVariations = (fix) =>
  Boolean(
    fix?.failure?.code === "fix_variations_none" ||
      fix?.check_runs?.some((r) => r.label === "variations") ||
      keptVariations(fix) > 0 ||
      /wrote (?:no usable|\d+) variation/i.test(fix?.failure?.message || ""),
  );

export function checkRunHref(fix, label) {
  const run = [...(fix?.check_runs || [])]
    .reverse()
    .find((check) => check.label === label);
  return fix?.environment_id && run?.run_id && run?.test_execution_id
    ? paths.dashboard.simulate.environments.execution(
        fix.environment_id,
        run.run_id,
        run.test_execution_id,
      )
    : null;
}

function formatElapsedMinutes(seconds) {
  if (seconds == null || !Number.isFinite(seconds) || seconds < 0) return null;
  if (seconds < 60) return "under 1 min elapsed";
  return `${formatMinutes(Math.floor(seconds / 60))} elapsed`;
}

const hasVariations = (fix) =>
  fix.step === "variations" ||
  !!fix.request?.variations_pending ||
  keptVariations(fix) > 0;

function variationLines(fix) {
  const { request } = fix;
  const progress = fix.variations_progress;
  if (progress) {
    const elapsed = formatElapsedMinutes(progress.elapsed_seconds);
    if (progress.phase === "writing") {
      const drafted =
        progress.target_count > 0
          ? Math.min(progress.submitted_count, progress.target_count)
          : progress.submitted_count;
      const counts =
        progress.target_count > 0
          ? `Writing variations · ${drafted} of ${progress.target_count} drafted`
          : drafted > 0
            ? `Writing variations · ${drafted} drafted`
            : "Writing variations";
      return elapsed ? [counts, elapsed] : [counts];
    }
    const versionSuffix =
      fix.agent?.version_number != null
        ? ` on v${fix.agent.version_number}`
        : "";
    const primary =
      progress.check_total > 0
        ? `Checking ${progress.checked_count} of ${progress.check_total} scenarios${versionSuffix}`
        : `Starting variation check${versionSuffix}`;
    const written =
      progress.written_count > 0
        ? `Wrote ${progress.written_count} ${progress.written_count === 1 ? "variation" : "variations"}`
        : null;
    const sub = [written, elapsed].filter(Boolean).join(" · ");
    return sub ? [primary, sub] : [primary];
  }
  if (request.variations_pending) {
    return [
      `Writes variations of the ${request.target_scenario_keys.length} failing cases, then keeps those the current version also fails`,
    ];
  }
  const kept = keptVariations(fix);
  return [
    `Kept ${kept} ${kept === 1 ? "variation" : "variations"} the current version failed: ${request.target_scenario_keys.length} failing cases`,
  ];
}

// What the diagnosis found: every cause, the first one leading. Before it has
// run, what the stage does.
export const diagnosisCauses = (fix) =>
  (fix.diagnosis?.causes || []).map(sentence);

function diagnoseLines(fix, state) {
  if (!fix.diagnosis) {
    return [
      state === "done"
        ? "No diagnosis was recorded, so the candidates start from the failures"
        : "Reads the failures to find what to change",
    ];
  }
  const [first, ...rest] = diagnosisCauses(fix);
  if (!first)
    return ["Named no single cause, so the candidates start from the failures"];
  return [`Starts from its diagnosis: ${first}`, ...rest];
}

// An attempt's stages: the current version measured, the coding agent's change
// checked on the cases it was given, then on the cases it was not.
function attemptLines(id, fix, state) {
  const done = state === "done";
  if (id === "reproduce") {
    return [
      fix.source_run_number != null
        ? `${done ? "Measured" : "Measures"} the current version on Run ${fix.source_run_number}'s cases`
        : `${done ? "Measured" : "Measures"} the current version on the run's cases`,
    ];
  }
  if (id === "search") {
    return [
      `${done ? "Checked" : "Checks"} that your coding agent's change applies, then runs it on the failing cases it was given`,
    ];
  }
  return [
    heldBackAny(fix)
      ? `${done ? "Ran" : "Runs"} it on cases your agent wasn't given and on the must-pass cases`
      : `${done ? "Ran" : "Runs"} it on the must-pass cases`,
  ];
}

function verifyLines(id, fix, state) {
  const done = state === "done";
  const baselineNum = fix.baseline_run?.number ?? fix.source_run_number;
  if (id === "reproduce") {
    return [
      baselineNum != null
        ? `${done ? "Loaded" : "Loading"} baseline from Run ${baselineNum}`
        : `${done ? "Loaded" : "Loading"} baseline run`,
    ];
  }
  if (id === "search") {
    const label =
      fix.checked_version?.label ||
      (fix.checked_version?.version_number != null
        ? `v${fix.checked_version.version_number}`
        : "the new version");
    return [
      `${done ? "Ran" : "Running"} ${label} on the baseline's target scenarios`,
    ];
  }
  return [
    heldBackAny(fix)
      ? `${done ? "Checked" : "Checking"} held-back and must-pass scenarios`
      : `${done ? "Checked" : "Checking"} must-pass scenarios`,
  ];
}

function recheckLines(id, fix, state) {
  const done = state === "done";
  const spec = fix.request?.recheck || {};
  const targetVer =
    spec.target_version_number != null
      ? `v${spec.target_version_number}`
      : "the current version";
  if (id === "reproduce") {
    return [
      `${done ? "Applied" : "Applying"} the saved change onto ${targetVer}`,
    ];
  }
  if (id === "search") {
    return [
      `${done ? "Measured" : "Measuring"} ${targetVer} baseline on the epoch's scenarios`,
    ];
  }
  return [
    `${done ? "Checked" : "Checking"} the rebased change on target, held-back, and must-pass scenarios`,
  ];
}

function stepLines(id, fix, state) {
  const { plan } = fix;
  const candidates = fix.candidates || [];
  if (isRecheck(fix)) return recheckLines(id, fix, state);
  if (isVerifyChange(fix)) return verifyLines(id, fix, state);
  if (isOutsideAttempt(fix)) return attemptLines(id, fix, state);
  if (id === "variations") return variationLines(fix);
  if (id === "reproduce") {
    return [
      fix.source_run_number != null && fix.agent?.version_number != null
        ? `Starts from Run ${fix.source_run_number} on v${fix.agent.version_number}`
        : null,
      plan
        ? `The current version varied by ${plan.baseline_spread_pts} pts between repeats.`
        : null,
    ].filter(Boolean);
  }
  if (id === "diagnose") return diagnoseLines(fix, state);
  if (id === "search") {
    // Before it runs, or before the plan's counts arrive, what the stage does.
    if (state === "todo" || !plan)
      return [
        "Tries changes one at a time; stops early once candidates stop beating the best",
      ];
    return [searchCount(plan, candidates)];
  }
  // Before the plan, what the stage does, without its counts.
  if (!plan)
    return [
      "Checks the best candidate on scenarios it never saw and on the must-pass scenarios",
    ];
  // Must-pass holds every other scenario too, so it is larger than the
  // must-pass count the launch form showed; name both.
  const kept = plan.protected
    ? `, including the ${plan.protected} you marked must-pass`
    : "";
  const held = plan.held_back
    ? `${plan.held_back} held-back ${plan.held_back === 1 ? "scenario" : "scenarios"} it never saw and `
    : "";
  return [
    `${state === "done" ? "Checked" : "Checks"} the best candidate on ${held}${plan.must_pass} must-pass scenarios${kept}`,
  ];
}

// One row per stage, the current one running. Waiting to start reads Queued in
// the first stage's place, and a stop in progress reads Stopping on the stage
// it interrupts.
export function stepRows(fix) {
  let stages = hasVariations(fix) ? [VARIATIONS_STAGE, ...STAGES] : STAGES;
  if (isRecheck(fix)) stages = recheckStages(fix);
  else if (isVerifyChange(fix)) stages = verifyStages(fix);
  else if (isOutsideAttempt(fix)) stages = attemptStages(fix);
  const current = stages.findIndex((s) => s.id === stageOf(fix));
  const finished = fix.step === "done";
  return stages.map((s, i) => {
    let state = "todo";
    if (finished || i < current) state = "done";
    else if (i === current) state = "now";
    let { label } = s;
    if (state === "now" && fix.state === "stopping") label = "Stopping";
    else if (i === 0 && fix.state === "queued") label = "Queued";
    return { ...s, label, state, lines: stepLines(s.id, fix, state) };
  });
}

// Shown only when the platform says it measured this agent's model calls on its
// own; a read without the field shows nothing.
export const MEASURED_NOTICE =
  "Measured automatically: model, tokens and timing only. Prompts and replies are never recorded.";

export const measuredNotice = (fix) =>
  fix.request?.measured_automatically === true ? MEASURED_NOTICE : null;

export function heldToRows(fix) {
  const { request } = fix;
  if (isVerifyChange(fix)) {
    const rows = [
      { label: "Billing", value: "Charged like a run" },
      ...(FIX_LIVE_STATES.has(fix.state) && fix.spent_credits
        ? [{ label: "Spent", value: formatCredits(fix.spent_credits) }]
        : []),
      {
        label: "Must-pass cases",
        value: `${(request.protected_scenario_keys || []).length} must-pass`,
      },
      { label: "Must-pass", value: MUST_PASS_RULE },
    ];
    return rows;
  }
  const rows = [
    {
      label: "Allowed changes",
      value: request.surfaces.map((s) => SURFACE_LABEL[s] || s).join(", "),
    },
    { label: "Time cap", value: formatMinutes(request.max_minutes) },
    { label: "Budget", value: formatCredits(request.budget_credits) },
    // While it runs, what it has spent so far; the Cost tab has it after.
    ...(FIX_LIVE_STATES.has(fix.state)
      ? [
          {
            label: "Spent",
            value: `${formatRunCredits(fix.spent_credits ?? 0)} of ${formatCredits(request.budget_credits)}`,
          },
        ]
      : []),
    {
      label: "Must-pass cases",
      value: `${request.protected_scenario_keys.length} must-pass`,
    },
  ];
  if (request.locked_paths?.length) {
    rows.push({
      label: "Locked files",
      value: request.locked_paths.join(", "),
    });
  }
  rows.push({ label: "Must-pass", value: MUST_PASS_RULE });
  return [...rows, ...constraintRows(request)];
}

const NOT_TRACED =
  "unknown: this agent's model calls weren't measured. Add traceAI tracing to check them";

// The model lock and the ceilings set at launch. Without the agent's traces the lock and
// the cost limit cannot be checked, so they say so rather than read as held.
function constraintRows(request) {
  const rows = [
    {
      label: "Models",
      value:
        request.observes_models && request.allowed_models?.length
          ? request.allowed_models.join(", ")
          : NOT_TRACED,
    },
  ];
  if (Number.isFinite(request.reply_latency_margin_pct)) {
    rows.push({
      label: "Reply time",
      value: `+${request.reply_latency_margin_pct}%`,
    });
  }
  if (Number.isFinite(request.cost_margin_pct)) {
    const cost = [`+${request.cost_margin_pct}%`];
    if (request.cost_limit_usd != null) {
      cost.push(`at most $${request.cost_limit_usd} a conversation`);
    }
    if (!request.meters_agent_cost) cost.push(NOT_TRACED);
    rows.push({ label: "Agent's cost", value: cost.join(" · ") });
  }
  return rows;
}

// Nothing held back: the change was proven on its targets only. Its pull request is
// still a draft, as with Limited validation.
export function provenOnTargetsOnly(fix) {
  return !(fix.request?.held_back_scenario_keys || []).length;
}

export function heldBackCountOf(fix) {
  const keys = fix.request?.held_back_scenario_keys;
  if (Array.isArray(keys)) return keys.length;
  return typeof fix.plan?.held_back === "number" ? fix.plan.held_back : 0;
}

// The Verified badge when a ready Epoch held back enough unseen scenarios: the
// proposed version was re-run on them and on the must-pass tests after the pick.
export function verifiedHeldBackLabel(fix) {
  if (!isReadyToShip(fix) || fix.limited_validation) return null;
  const count = heldBackCountOf(fix);
  const minimum = fix.held_back_verified_min ?? 4;
  return count >= minimum ? "Verified" : null;
}

// How strong a result is, when too few cases were held back to verify it. A normal
// result has no label.
export function strengthLabel(fix) {
  if (provenOnTargetsOnly(fix)) return "Proven on the targets only";
  return fix.limited_validation ? "Limited validation" : null;
}

// The list's Result cell: the held-back result first, as the design shows it.
export function listResult(fix) {
  const result = verdictResult(fix);
  const strength = strengthLabel(fix);
  if (!result || !strength) return result;
  return { ...result, note: `${strength} · ${result.note}` };
}

// The must-pass scenarios a verdict counted as broken: it names each one once
// per check, so the count is of scenarios, not checks. Only the list counts
// here: its read carries no server wording.
const brokeCount = (verdict) =>
  mustPassScenarioKeys(verdict?.must_pass_regressions).size;

// The strip's one-line result, from the verdict's own numbers: how the proposed
// version did on the tests it never saw (or, with none, the ones it practised
// on), then whether a must-pass test broke. Null until a version is ready.
export function resultSentence(fix) {
  const winner = winnerOf(fix);
  if (!isReadyToShip(fix) || !winner || !fix.plan) return null;
  const { verdict } = winner;
  const rate = verdict.held_back_pass_rate || verdict.target_pass_rate;
  if (!rate) return null;
  const set = verdict.held_back_pass_rate
    ? "tests it never saw"
    : "tests it practised on";
  const delta = pts(rate);
  const how =
    delta > 0
      ? `Better on ${set}.`
      : delta < 0
        ? `Worse on ${set}.`
        : `No change on ${set}.`;
  const broke = winner.wording?.must_pass_broken ?? brokeCount(verdict);
  const mustPass = broke
    ? `${broke} must-pass ${broke === 1 ? "test" : "tests"} broke.`
    : "No must-pass test broke.";
  return `${how} ${mustPass}`;
}

function verdictResult(fix) {
  const winner = winnerOf(fix);
  if (!isReadyToShip(fix) || !winner || !fix.plan) return null;
  const { verdict } = winner;
  const broke = brokeCount(verdict);
  if (verdict.held_back_pass_rate) {
    return {
      text: `Tests it never saw ${rateChange(verdict.held_back_pass_rate)}`,
      note: broke ? `broke ${broke} must-pass` : "none broke",
      broke,
    };
  }
  return {
    text: `Tests it practised on ${rateChange(verdict.target_pass_rate)}`,
    note: broke ? `broke ${broke} must-pass` : "none broke",
    broke,
  };
}
