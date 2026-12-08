// What the launch dialog says about a pick, from launch-options and the
// user's choices. Nothing is estimated: the budget and the time limit are what
// hold a fix, and it stops at the limit with the best it found.
import { formatCredits, formatMinutes } from "./fixRunView";

// A bordered key-value sheet: the plan's rows read as one block.
export const sheetSx = {
  border: 1,
  borderColor: "divider",
  borderRadius: 1,
  px: 1.5,
  py: 0.5,
  "& > *:first-of-type": { pt: 1 },
};

// Fewer failing cases than a fix needs: it first writes variations of each.
export const needsVariations = (picked, limits) =>
  picked > 0 && picked < (limits?.cases_min ?? 0);

// The run's scenarios in its locked version's test split; none off one.
export const testSplitKeys = (options) =>
  (options?.scenarios || [])
    .filter((s) => s.split === "test")
    .map((s) => s.key);

export function heldBackNote(options) {
  if (options?.held_back_from !== "locked_version") return null;
  if (!options.locked_version_label) return null;
  return `Held back: lock ${options.locked_version_label}'s test split. It learns only from the train split.`;
}

// `heldBack` is heldBackOf's answer: the cases the server holds back, or why
// none are known yet.
export function countsLine(picked, protectedCount, limits, heldBack) {
  const held = heldBack?.keys?.length ?? 0;
  let failing = `${picked} failing to fix`;
  if (held) {
    failing = `${picked} failing: ${picked - held} to fix, ${held} held back to prove it`;
  } else if (needsVariations(picked, limits)) {
    failing = `${picked} failing, and up to ${picked * limits.variations_per_case} variations of them`;
  }
  return `${failing} · ${protectedCount} must-pass`;
}

// X4: One must-pass number with its breakdown ("Must-pass 9 · 5 re-run with each candidate").
export function mustPassSummaryLine(summary, protectedCount) {
  if (!summary || summary.total == null) return null;
  const rerun =
    typeof protectedCount === "number"
      ? protectedCount
      : summary.rerun_with_candidate;
  const total = Math.max(summary.total, rerun);
  if (total <= 0) return null;
  return `Must-pass ${total} · ${rerun} re-run with each candidate`;
}

// With so few, too few cases can be held back to verify the fix, however well it
// does: it ends with Limited validation at best, and a GitHub agent's pull request
// is a draft. Below `scenarios_min`, launchError already states the minimum needed
// to start so we avoid repeating contradictory threshold numbers here.
export function variationsNote(picked, limits, agentKind) {
  if (!needsVariations(picked, limits)) return null;
  if (limits?.scenarios_min != null && picked < limits.scenarios_min) {
    return null;
  }
  const note = `An epoch runs on ${limits.cases_min} failing cases, so it will first write ${limits.variations_per_case} variations of each and fix the ones the current version also fails.`;
  if (picked >= limits.verified_cases_min) return note;
  const draft = agentKind === "github" ? " and opens a draft pull request" : "";
  const range =
    limits.scenarios_min != null &&
    limits.verified_cases_min > limits.scenarios_min
      ? `With ${limits.scenarios_min}–${limits.verified_cases_min - 1} failing cases`
      : `With fewer than ${limits.verified_cases_min} failing cases`;
  return `${note} ${range} it can start, but ends with Limited validation at best${draft} (${limits.verified_cases_min}+ needed for full validation).`;
}

// The platform's refusal that disables Start, as `{code, message}`: the fix
// itself, or the variations it would write first.
export function blockerOf(options, picked) {
  if (options.blocked) return options.blocked;
  if (needsVariations(picked, options.limits)) {
    return options.variations_blocked || null;
  }
  return null;
}

const plural = (n, one, many) => `${n} ${n === 1 ? one : many}`;

function listOf(words) {
  if (words.length <= 1) return words.join("");
  return `${words.slice(0, -1).join(", ")} and ${words[words.length - 1]}`;
}

export function reviewSentence({
  targets,
  protectedCount,
  surfaces,
  all,
  budget,
  minutes,
}) {
  const labels = all
    .filter((s) => surfaces.includes(s.id))
    .map((s) => s.label.toLowerCase());
  const scope = labels.length
    ? `, changing ${listOf(labels)} only`
    : ", with no editable surfaces enabled";
  return `Fix ${plural(targets, "failing case", "failing cases")} without breaking ${plural(
    protectedCount,
    "must-pass case",
    "must-pass cases",
  )}${scope}, up to ${formatCredits(budget)} or ${formatMinutes(minutes)}.`;
}

const BUDGET_STEPS = [500, 1000, 1500, 2500, 5000, 10000, 25000, 50000];
const MINUTE_STEPS = [15, 30, 60, 120, 150, 240, 480, 1440];

function stepsWithin(base, value, max) {
  return [...new Set([...base, value])]
    .filter((n) => n > 0 && n <= max)
    .sort((a, b) => a - b);
}

export const budgetSteps = (value, limits) =>
  stepsWithin(BUDGET_STEPS, value, limits.budget_credits_max);

export const minuteSteps = (value, limits) =>
  stepsWithin(MINUTE_STEPS, value, limits.max_minutes_max);

// How much slower a candidate may reply, or how much more its agent may spend
// per conversation, than the current version, in percent.
const MARGIN_STEPS = [10, 25, 50, 100];
const MARGIN_MAX = 1000;

// 0 holds a candidate to the current version's reply time or spend: no increase.
export const marginSteps = (value) => [
  0,
  ...stepsWithin(MARGIN_STEPS, value, MARGIN_MAX),
];

// The models the run's spans show the agent called: the lock a fix starts from.
// Fallback for a backend older than dev, which doesn't send allowed_models yet
// (the current schema requires it). Remove once every environment runs current dev.
export const seenModelsOf = (options) =>
  options?.defaults?.allowed_models ?? [];
export const seesModels = (options) => seenModelsOf(options).length > 0;

export const modelKeyOf = (name) =>
  String(name || "")
    .toLowerCase()
    .split("/")
    .pop();

// The approved models from the agent's Constraints when model mode is "approved",
// or null when the agent locks the model or no Constraints were served.
export const approvedModelsOf = (options) =>
  options?.agent_constraints?.model?.mode === "approved"
    ? options.agent_constraints.model.approved ?? []
    : null;

// Initial allowed_models in the launch form: baseline seen models plus any
// agent-approved alternatives when the agent's Constraints allow switching.
export function initialAllowedModels(options) {
  const seen = seenModelsOf(options);
  if (!seen.length) return [];
  const approved = approvedModelsOf(options);
  if (!approved?.length) return seen;
  const keys = new Set(seen.map(modelKeyOf));
  const merged = [...seen];
  for (const name of approved) {
    const key = modelKeyOf(name);
    if (key && !keys.has(key)) {
      keys.add(key);
      merged.push(name);
    }
  }
  return merged;
}

// Whether the run exported the agent's model calls at all, named or not.
export const isTraced = (options) =>
  seesModels(options) || options.defaults.agent_cost_metered;

export const UNTRACED_NOTE =
  "This agent is not traced, so an epoch cannot see the models it calls or what they cost. The model lock and the cost limit will show “Unknown”.";

// Shown when the platform could not read the run's traces: the launch is refused
// until it can, so the form does not call the agent untraced.
export const tracesUnreadable = (options) =>
  options.blocked?.code === "fix_traces_unreadable";

export const NO_MODELS_NOTE =
  "This agent's traces name no model, so the model lock will show “Unknown”. Its cost is still checked.";

// Every model call the run exported was one Epoch could not measure, so none of
// them has a cost: the fix page says the same of such a call (fixRunView.js unknownWhy).
export const callsUnmeasured = (options) =>
  options.defaults.agent_calls_unmeasured === true;

export const UNMEASURED_NOTE =
  "This agent calls its model in a way Epoch can't measure, such as another SDK or a direct HTTP request. The model lock and the cost limit will show “Unknown”. Route its calls through the OpenAI or Anthropic SDK, or add traceAI tracing.";

// The limit on the agent's spend per conversation, in US dollars: null when
// left empty, NaN when it is not a number above 0.
export function costLimitOf(text) {
  const trimmed = String(text ?? "").trim();
  if (!trimmed) return null;
  const value = Number(trimmed);
  return Number.isFinite(value) && value > 0 ? value : NaN;
}

export function erroredRunStats(options) {
  const scenarios = options?.scenarios || [];
  const explicitErrored =
    options?.outcome_errored ??
    options?.source_run?.outcome_errored ??
    options?.errored_count ??
    null;
  const scenarioErrored = scenarios.filter(
    (s) => s.errored === true || s.status === "error" || s.outcome === "error",
  ).length;
  const erroredCount =
    typeof explicitErrored === "number" ? explicitErrored : scenarioErrored;
  const unmeasuredCount = scenarios.filter((s) => s.passed == null).length;
  const failedCount = scenarios.filter(
    (s) => s.passed === false || (s.failing_sub_goals || []).length > 0,
  ).length;
  const totalScenarios = scenarios.length;
  const allUnmeasured =
    totalScenarios > 0 &&
    failedCount === 0 &&
    unmeasuredCount === totalScenarios;
  return { erroredCount, unmeasuredCount, totalScenarios, allUnmeasured };
}

export function launchError({
  targets,
  protectedKeys,
  surfaces,
  hasAllowedSurfaces = true,
  limits,
  models = [],
  seenModels = [],
  approvedModels = null,
  costLimit = "",
  testKeys = [],
  erroredCount = 0,
  allUnmeasured = false,
}) {
  if (!targets.length) {
    if (erroredCount > 0) {
      return `${erroredCount} ${erroredCount === 1 ? "scenario" : "scenarios"} errored in this run, so there are no measured failing cases to fix. Inspect the run's errors and run again.`;
    }
    if (allUnmeasured) {
      return "None of this run's scenarios produced a pass/fail verdict (they errored or could not be scored). Inspect the run and run it again.";
    }
    return "Pick at least one failing case to fix.";
  }
  // Every case held back: the epoch would have nothing to learn from.
  if (testKeys.length && targets.every((key) => testKeys.includes(key))) {
    const subject =
      targets.length === 1
        ? "The only failing case is"
        : `All ${targets.length} failing cases are`;
    return `${subject} in the test split. Pick failing cases from the train split.`;
  }
  if (targets.length < limits.scenarios_min) {
    const verified =
      limits.verified_cases_min != null &&
      limits.verified_cases_min > limits.scenarios_min
        ? ` (${limits.verified_cases_min}+ for full validation)`
        : "";
    // Only for a backend older than dev: the current schema requires cases_min and
    // variations_per_case. Remove this branch once every environment runs current dev.
    if (limits.variations_per_case == null || limits.cases_min == null) {
      return `Needs at least ${limits.scenarios_min} failing cases${verified ? ` to start${verified}` : ""}.`;
    }
    return `Needs at least ${limits.scenarios_min} failing cases to start${verified}: with ${limits.variations_per_case} variations of each, they can reach the ${limits.cases_min} an epoch runs on.`;
  }
  if (targets.length > limits.scenarios_max) {
    return `Pick at most ${limits.scenarios_max} cases to fix.`;
  }
  if (protectedKeys.some((k) => targets.includes(k))) {
    return "A case can't be both a target and must-pass.";
  }
  if (!surfaces.length) {
    return hasAllowedSurfaces
      ? "Pick at least one part it may change."
      : "No editable surfaces are enabled for this agent. Open Edit agent rules to turn one on.";
  }
  return guardsError({ models, seenModels, approvedModels, costLimit });
}

// What's wrong with the model lock or the cost limit: the rows under More
// settings, which open while one is wrong.
export function guardsError({
  models = [],
  seenModels = [],
  approvedModels = null,
  costLimit = "",
}) {
  if (seenModels.length && !models.length) return "Allow at least one model.";
  // The platform compares models without their provider, as the engine's lock does.
  const kept = new Set(models.map(modelKeyOf));
  const leftOut = seenModels.filter((name) => !kept.has(modelKeyOf(name)));
  if (leftOut.length) {
    return `Allow every model this run called: ${leftOut.join(", ")}.`;
  }
  if (seenModels.length && Array.isArray(approvedModels)) {
    const allowedKeys = new Set([
      ...seenModels.map(modelKeyOf),
      ...approvedModels.map(modelKeyOf),
    ]);
    const unapproved = models.filter(
      (name) => !allowedKeys.has(modelKeyOf(name)),
    );
    if (unapproved.length) {
      return `Only models approved in this agent's Constraints are allowed: ${unapproved.join(", ")}.`;
    }
  }
  if (Number.isNaN(costLimitOf(costLimit))) {
    return "The cost limit must be a number of dollars above 0.";
  }
  return null;
}

export const scenarioStatus = (passed) => {
  if (passed === true) return "Passing";
  if (passed === false) return "Failing";
  return "Not measured";
};
