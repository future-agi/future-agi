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

// Variations written per failing case when picked is below cases_min:
// base variations_per_case, oversampled up to variations_per_case_max (40%
// reproduction clears cases_min where uncapped; matches backend variations_per_case_for).
export function variationsPerCaseFor(picked, limits) {
  const floor = limits?.cases_min ?? 0;
  const base = limits?.variations_per_case;
  if (base == null || base <= 0 || picked <= 0 || picked >= floor) return 0;
  const cap = Math.max(base, limits?.variations_per_case_max ?? base);
  const shortfall = floor - picked;
  const needed = Math.floor((5 * shortfall + 2 * picked - 1) / (2 * picked));
  return Math.max(base, Math.min(cap, needed));
}

// The run's scenarios in its locked version's test split; none off one.
export const testSplitKeys = (options) =>
  (options?.scenarios || [])
    .filter((s) => s.split === "test")
    .map((s) => s.key);

export function excludedWithoutSubGoalNote(count) {
  if (!count || count <= 0) return null;
  return count === 1
    ? "1 failed scenario has no failing sub-goal and can't be targeted by Epoch."
    : `${count} failed scenarios have no failing sub-goal and can't be targeted by Epoch.`;
}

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
    const perCase = variationsPerCaseFor(picked, limits);
    if (perCase > 0) {
      failing = `${picked} failing, and up to ${picked * perCase} variations of them`;
    }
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

// Below cases_min, an epoch writes variations first, using credits and time,
// and stops without proposing candidates unless originals + failing variations
// reach cases_min. Fewer than verified_cases_min starting cases caps validation
// at Limited validation at best even when it reaches cases_min.
export function variationsNote(picked, limits, agentKind) {
  if (!needsVariations(picked, limits)) return null;
  if (limits?.scenarios_min != null && picked < limits.scenarios_min)
    return null;
  const perCase = variationsPerCaseFor(picked, limits);
  if (perCase <= 0) return null;
  const needed = limits.cases_min - picked;
  const max = picked * perCase;
  const note =
    `An epoch requires at least ${limits.cases_min} total failing scenarios (originals plus variations that fail) to search for a fix. ` +
    `It writes up to ${max} variations (${perCase} each) first, spending builder credits and time. ` +
    `At least ${needed} of ${max} variations must also fail or the epoch stops without proposing candidates.`;
  if (
    limits.verified_cases_min == null ||
    picked >= limits.verified_cases_min
  ) {
    return note;
  }
  const draft = agentKind === "github" ? " and opens a draft pull request" : "";
  return `${note} With fewer than ${limits.verified_cases_min} starting failing cases it ends with Limited validation at best${draft}, even if it reaches ${limits.cases_min}.`;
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

// Whole credits ($1 each), up to the API's budget_credits maximum.
const BUDGET_STEPS = [5, 10, 15, 25, 50, 100, 250, 500];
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
}) {
  if (!targets.length) return "Pick at least one failing case to fix.";
  // Every case held back: the epoch would have nothing to learn from.
  if (testKeys.length && targets.every((key) => testKeys.includes(key))) {
    const subject =
      targets.length === 1
        ? "The only failing case is"
        : `All ${targets.length} failing cases are`;
    return `${subject} in the test split. Pick failing cases from the train split.`;
  }
  if (targets.length < limits.scenarios_min) {
    // Only for a backend older than dev: the current schema requires cases_min and
    // variations_per_case. Remove this branch once every environment runs current dev.
    if (limits.variations_per_case == null || limits.cases_min == null) {
      return `Needs at least ${limits.scenarios_min} failing cases.`;
    }
    if (
      limits.variations_per_case_max != null &&
      limits.variations_per_case_max > limits.variations_per_case
    ) {
      return `Needs at least ${limits.scenarios_min} failing cases to start an epoch.`;
    }
    return `Needs at least ${limits.scenarios_min} failing cases: with ${limits.variations_per_case} variations of each, they can reach the ${limits.cases_min} an epoch needs.`;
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

// When the run itself has too few cases to fix, what to ask the environment's
// builder for: more cases like the failing ones. Null when the run has enough,
// so picking more is the way forward, or none to model new cases on.
export function addCasesMessage(options) {
  const failing = options.scenarios.filter((s) => s.failing_sub_goals.length);
  const min = options.limits.scenarios_min;
  if (!failing.length || failing.length >= min) return null;
  const cases = failing
    .map((s) => `${s.key} (${s.failing_sub_goals.join(", ")})`)
    .join("; ");
  // As many per case as the fix writes itself, so some can pass and still leave enough.
  return `Add ${options.limits.variations_per_case} more cases like each of these, which fail in this run, checking the same sub-goals: ${cases}. Improving the agent needs at least ${min} failing cases.`;
}

export const scenarioStatus = (passed) => {
  if (passed === true) return "Passing";
  if (passed === false) return "Failing";
  return "Not measured";
};

// Picked at least one failing case, but still below the minimum needed to start
// even with generated variations.
export const isBelowScenariosMin = (picked, limits) =>
  picked > 0 && limits?.scenarios_min != null && picked < limits.scenarios_min;

// Summary line for the Scenarios row: drops variation promises when picked is
// below scenarios_min and Epoch cannot run.
export function scenariosSummaryLine(picked, protectedCount, limits, heldBack) {
  if (isBelowScenariosMin(picked, limits)) {
    return `${picked} failing · ${protectedCount} must-pass`;
  }
  return countsLine(picked, protectedCount, limits, heldBack);
}

const LAUNCH_BLOCK_TITLE = "Can't run Epoch yet";

// Top-of-panel callout when Epoch cannot start, replacing the ready-to-run
// summary sentence so a blocked drawer never looks launchable.
export function launchBlockNotice({
  blockedReason,
  error,
  targets,
  fixableScenarios = [],
  limits,
  testKeys = [],
  excludedWithoutSubGoalCount = 0,
}) {
  if (blockedReason) {
    return { title: LAUNCH_BLOCK_TITLE, message: blockedReason, hint: null };
  }
  if (!error) return null;
  const fixableCount = fixableScenarios.length;
  const allInTestSplit =
    testKeys.length > 0 &&
    targets.length > 0 &&
    targets.every((key) => testKeys.includes(key));
  let hint = null;
  if (!allInTestSplit && isBelowScenariosMin(targets.length, limits)) {
    const min = limits.scenarios_min;
    if (fixableCount >= min) {
      hint = `Select at least ${min} failing cases below to run Epoch.`;
    } else if (fixableCount > 0) {
      hint =
        excludedWithoutSubGoalCount > 0
          ? `Add more scenarios with failing checks or pick a run with at least ${min} failing cases.`
          : `This run has only ${plural(fixableCount, "failing case", "failing cases")}. Add more scenarios or pick a run with at least ${min} failing cases.`;
    }
  } else if (
    targets.length === 0 &&
    fixableCount === 0 &&
    excludedWithoutSubGoalCount <= 0
  ) {
    hint = "No scenario failed in this run. Pick a run with failing cases.";
  }
  return { title: LAUNCH_BLOCK_TITLE, message: error, hint };
}
