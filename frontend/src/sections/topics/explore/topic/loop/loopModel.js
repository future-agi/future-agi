import {
  formatCost,
  formatCount,
  formatPercent,
} from "src/sections/projects/Insights/insightsFormat";

// What Close the loop says and creates on a live topic page: its steps, the
// goal line, the eval's question, the dataset's name and columns. Every
// number comes from the topic page's read; nothing here is made up. Kept
// free of the page's other modules, so the report path's plan can read
// watchKind from here too.

const DAY = 86400000;
const DAY_LABEL = new Intl.DateTimeFormat("en-US", {
  month: "short",
  day: "numeric",
  timeZone: "UTC",
});
const shortDay = (day) =>
  Number.isFinite(Date.parse(day)) ? DAY_LABEL.format(new Date(day)) : "–";

export const STEP_IDS = Object.freeze({
  eval: "eval",
  route: "route",
  dataset: "dataset",
  simulate: "simulate",
  watch: "watch",
});

// The address actions that ask for a step: Explore and the overview send
// the page here with ?action=<step>, and the step is outlined (Create eval
// and Simulate fix open too). "fix" only scrolls to the card.
export const STEP_ACTIONS = new Set(["eval", "route", "dataset", "simulate"]);

/**
 * The steps in order: Cheaper model replaces Create eval on a route, and
 * Simulate fix shows only where an environment can replay the cases (the
 * design hides it without an agent to run against).
 */
export function stepOrder({ route, simulate = true }) {
  return [
    route ? STEP_IDS.route : STEP_IDS.eval,
    STEP_IDS.dataset,
    ...(simulate ? [STEP_IDS.simulate] : []),
    STEP_IDS.watch,
  ];
}

// The steps whose result Topics reads back (the eval's task, the dataset,
// Simulate's finished run with its winning fix, the alert). Gateway keeps
// its routing rules, so Cheaper model is a hand-off: it is not numbered or
// counted in "N/M done".
export const TRACKED_STEPS = new Set([
  STEP_IDS.eval,
  STEP_IDS.dataset,
  STEP_IDS.simulate,
  STEP_IDS.watch,
]);

/**
 * Each counted step's number, in the order shown: `{id: n}`. A hand-off
 * (Cheaper model, Check in Ask) has none, so the numbers run 1..M under
 * "N/M done".
 */
export function stepNumbers(tracked) {
  return Object.fromEntries(tracked.map((id, i) => [id, i + 1]));
}

/** The Fix plan button's tooltip, from the steps the card shows. */
export function fixPlanTip({ route, steps }) {
  if (route) return "The plan below: route it to a cheaper model";
  return Number.isFinite(steps) && steps > 0
    ? `The ${steps}-step plan below`
    : "The plan below";
}

/** "fix 88%": what Simulate's finished run found, beside the goal. */
export const fixLine = (simulation) =>
  Number.isFinite(simulation?.with_fix)
    ? `fix ${formatPercent(simulation.with_fix)}`
    : null;

/** The tooltip of "fix 88%": a test run, on the topic's failing cases. */
export function fixTip(simulation, many = "sessions") {
  const cases = Number.isFinite(simulation?.cases)
    ? `${formatCount(simulation.cases)} of this topic's failing ${many}`
    : `this topic's failing ${many}`;
  return `Test run in Simulate, not live: ${formatPercent(simulation.with_fix)} of ${cases} pass with the fix, against ${formatPercent(simulation.was)} without it.`;
}

const DATASET_PREFIX = /^Error creating the dataset observe\s*/i;
/**
 * Why Build dataset was refused, in the server's words: the dataset route
 * refuses the whole build when a case's session is no longer stored. Never
 * blames permissions for it.
 */
export function datasetError(error, many = "sessions") {
  const data = error?.response?.data ?? error ?? {};
  const said = [data.message, data.result, data.detail, error?.message].find(
    (text) => typeof text === "string" && text.trim(),
  );
  const reason = said ? said.replace(DATASET_PREFIX, "").trim() : "";
  if (/could not be found/i.test(reason))
    return `Some of these ${many} are no longer stored, so the dataset could not be built. Nothing was created.`;
  if (reason && reason.length <= 200)
    return `The dataset could not be built: ${reason.replace(/\.?$/, ".")}`;
  return "The dataset could not be built. Nothing was created; try again.";
}

// An environment takes cases as the Simulate hand-off reads it: built, or
// with no status. One still building or stopped does not.
const READY_ENVIRONMENT = new Set(["completed", "ready"]);
export const takesCases = (env) =>
  !env?.status || READY_ENVIRONMENT.has(env.status);

// ---- The goal line ---------------------------------------------------------

export const capital = (text) =>
  text ? text.charAt(0).toUpperCase() + text.slice(1) : text;
const sentence = (text) =>
  text ? capital(String(text).replace(/\.?$/, ".")) : "";

/**
 * "61% → goal 90%" for a rate, "231 a day → goal 160 a day" on the
 * falls-short lens, "$0.12 → $0.05" on a route; each with why the goal is
 * there. Null when the page has no goal to show.
 */
export function goalLine({ now, goal, goalWhy, countGoal, route }) {
  if (route) {
    const saving = Math.round(route.saving * 100);
    return {
      kind: "cost",
      value: formatCost(route.cost),
      goal: formatCost(route.routed_cost),
      why: `about ${saving}% lower cost on ${route.model}, which already resolves as well`,
    };
  }
  if (countGoal && Number.isFinite(countGoal.goal)) {
    return {
      kind: "count",
      value: `${formatCount(countGoal.now)} a day`,
      goal: `${formatCount(countGoal.goal)} a day`,
      why: countGoal.why || null,
    };
  }
  if (Number.isFinite(now) && Number.isFinite(goal)) {
    return {
      kind: "rate",
      value: formatPercent(now),
      goal: formatPercent(goal),
      why: goalWhy || null,
    };
  }
  return null;
}

/** The goal's tooltip: why it is there, and that a click changes it. */
export const goalTip = (line) =>
  [sentence(line?.why), "Click to change it."].filter(Boolean).join(" ");

/**
 * The card's ⓘ: what fixing the topic means, its goal and why, a silent
 * failure, and how the steps work (topic.js:1500-1503).
 */
const STEP_COUNT = ["No", "One", "Two", "Three", "Four"];

/** "(step 3 watches it)": where the route's guard is watched, if shown. */
export const guardNote = (watchStep) =>
  Number.isFinite(watchStep)
    ? ` (step ${watchStep} watches it)`
    : " (Watch after release watches it)";

export function planTip({ name, line, route, silent, steps = 4, watchStep }) {
  const parts = [];
  if (route) {
    const saving = Math.round(route.saving * 100);
    const guard = formatPercent(route.guard);
    const text = `Same answers for less: ${name} on ${route.model}, about ${saving}% lower cost. Resolution must stay above ${guard}${guardNote(watchStep)}.`;
    parts.push(text);
  } else if (line) {
    const what =
      line.kind === "count"
        ? `Fewer ${name} a day: goal ${line.goal}.`
        : `${name}: goal ${line.goal} resolved.`;
    parts.push(what);
    if (line.why) parts.push(sentence(`Goal ${line.goal}: ${line.why}`));
  }
  if (silent) {
    const text =
      "Silent failure: nothing reaches Error Feed, so the eval is the only way to catch it.";
    parts.push(text);
  }
  // The steps the card shows (Simulate fix waits for an environment).
  parts.push(
    `${STEP_COUNT[steps] ?? steps} steps in any order. Each one shows what it creates before you confirm.`,
  );
  return parts.join(" ");
}

// ---- Create eval -----------------------------------------------------------

/**
 * The start of the eval's question, the same whatever "Passes when" says.
 * The eval answers every new session, so the question scopes itself: a
 * session about something else passes.
 */
export const evalPrefix = (name) =>
  `Did the agent get this right for “${name}”? Answer Yes if the session is not about it.`;
const PASSES = " It passes when: ";

/**
 * "Passes when", prefilled from the topic's reported fix. Without one, a
 * falls-short topic names its own failure (the topic is the problem the
 * agent fell short with); a request topic asks that it is resolved.
 */
export function defaultPassesWhen(topic, lens) {
  const fix = String(topic?.root_cause?.fix ?? "").trim();
  if (fix) return fix;
  const name = String(topic?.name ?? "").trim();
  if (lens === "short" && name) return `The session does not show “${name}”.`;
  return "The request is resolved.";
}

// The longest "Passes when" a link may seed, in characters.
const SEEDED_MAX = 300;

/**
 * "Passes when" as a link seeds it (`?passes=`, from an explanation's
 * Create eval), trimmed and cut to SEEDED_MAX; "" without one.
 */
export function seededPassesWhen(params) {
  const seed = String(params?.get?.("passes") ?? "").trim();
  return seed.slice(0, SEEDED_MAX);
}

/** The yes/no question the eval asks of each session. */
export const evalQuestion = (name, passesWhen) =>
  `${evalPrefix(name)}${PASSES}${String(passesWhen ?? "").trim()}`;

/** "Passes when" read back from a saved eval's question (or its task name). */
export function passesWhenOf(text) {
  const at = String(text ?? "").indexOf(PASSES);
  return at < 0
    ? ""
    : String(text)
        .slice(at + PASSES.length)
        .trim();
}

/**
 * The project's sessions a day over the window, from the topic's count and
 * share: what an eval on every new session answers. Null without a share.
 */
export function projectPerDay(topic, window) {
  const share = Number(topic?.share);
  if (!(share > 0) || !Number.isFinite(topic?.sessions)) return null;
  return perDay(topic.sessions / share, window);
}

/** A count over the window, a day. */
export function perDay(sessions, window) {
  const days = (Date.parse(window?.end) - Date.parse(window?.start)) / DAY;
  if (!Number.isFinite(days) || days <= 0 || !Number.isFinite(sessions))
    return null;
  return sessions / Math.max(1, days);
}

/** Fail and pass counts of the sessions Topics labelled from how they ended. */
export function labelled(topic) {
  const pass = Number(topic?.outcomes?.resolved) || 0;
  const total = Number(topic?.sessions) || 0;
  return { fail: Math.max(0, total - pass), pass, total };
}

// ---- Build dataset ---------------------------------------------------------

// As many cases as the step copies: those that went wrong, then a few that
// went right to compare them with (SPEC.md:86).
export const FAILING_CAP = 200;
export const PASSING_CAP = 50;
// The outcome buckets a failing case is read from, worst first.
export const FAILING_BUCKETS = ["unresolved", "escalated", "partial"];

// Six columns from each case's root span: what was asked and answered, the
// model, the trace to open it by, its cost and how long it took.
export const DATASET_COLUMNS = [
  { col_name: "input", data_type: "json", span_field: "input" },
  { col_name: "output", data_type: "json", span_field: "output" },
  { col_name: "model", data_type: "text", span_field: "model" },
  { col_name: "trace_id", data_type: "text", span_field: "trace_id" },
  { col_name: "cost", data_type: "float", span_field: "cost" },
  { col_name: "latency_ms", data_type: "integer", span_field: "latency_ms" },
];
const columnNames = DATASET_COLUMNS.map((column) => column.col_name);
export const DATASET_COLUMN_LIST = columnNames.join(", ");

/** The start of every dataset this step names for the topic. */
export const datasetPrefix = (name) => `${name} · cases from `;

/** "<topic> · cases from Dec 14": named for the day the window ends. */
export const datasetName = (name, end) =>
  `${datasetPrefix(name)}${shortDay(end)}`.slice(0, 170);

/** The cases a dataset would copy, from how the topic's sessions ended. */
export function expectedCases(topic) {
  const total = Number(topic?.sessions) || 0;
  const right = Number(topic?.outcomes?.resolved) || 0;
  return (
    Math.min(FAILING_CAP, Math.max(0, total - right)) +
    Math.min(PASSING_CAP, right)
  );
}

/**
 * The cases a dataset copies: up to 200 that went wrong (worst outcome
 * first) and 50 that went right, each a unit id once.
 */
export function pickCases({ failing = [], passing = [] }) {
  const seen = new Set();
  const take = (ids, cap) => {
    const out = [];
    for (const id of ids) {
      if (out.length >= cap) break;
      if (!id || seen.has(id)) continue;
      seen.add(id);
      out.push(id);
    }
    return out;
  };
  const wrong = take(failing, FAILING_CAP);
  const right = take(passing, PASSING_CAP);
  return { wrong, right, ids: [...wrong, ...right] };
}

// ---- Simulate fix ----------------------------------------------------------

// The cases a hand-off carries, as Simulate's Add scenarios takes them.
export const SIMULATE_CAP = 50;

/**
 * Every Simulate fix button's tooltip, with the step's own run count:
 * "Replays up to 50 sessions in Simulate".
 */
export const simulateTip = (units) =>
  `Replays up to ${formatCount(SIMULATE_CAP)} ${units?.many || "sessions"} in Simulate`;
const UUID = /^[a-f0-9]{8}-[a-f0-9]{4}-[a-f0-9]{4}-[a-f0-9]{4}-[a-f0-9]{12}$/i;
const FAILED = new Set([
  "escalated",
  "unresolved",
  "abandoned",
  "partially_resolved",
  "partial",
]);

/** The failing cases' unit ids, each once, at most 50. */
export function failingIds(rows) {
  const ids = new Set();
  for (const row of rows ?? []) {
    if (!FAILED.has(row.outcome) || !UUID.test(row.unit_id)) continue;
    ids.add(row.unit_id);
    if (ids.size === SIMULATE_CAP) break;
  }
  return [...ids];
}

// ---- Watch after release ---------------------------------------------------

/**
 * The alert a resolution step saves: "back above" while the topic is under
 * the threshold, so it is not met before anything changes; "drops below"
 * once it is at or over it. Error alerts always watch for a climb.
 */
export function watchKind({ basic, now, threshold }) {
  if (basic) return "measure_above";
  return Number.isFinite(now) && now * 100 < threshold
    ? "measure_above"
    : "measure_below";
}

// The alert a count goal saves: back under N units a day.
export const COUNT_KIND = "volume_below";
// The rate alerts Watch after release saves, the drop below first.
export const WATCH_RATE_KINDS = ["measure_below", "measure_above"];

/** The rate Watch after release watches: errors on a basic read. */
export const watchMeasure = ({ basic }) =>
  basic ? "error_share" : "resolution_rate";

/**
 * The topic's alert Watch after release shows and changes, from the
 * topic's alert list (E39): a count goal's alert, else the rate alert on
 * the step's measure (of `kind` when given). A topic keeps one alert per
 * condition and measure, so another measure's alert is never it. Null when
 * there is none.
 */
export function watchAlert(alerts, { counts, measure, kind = null }) {
  const list = Array.isArray(alerts) ? alerts : [];
  if (counts) return list.find((alert) => alert?.kind === COUNT_KIND) ?? null;
  return (
    (kind ? [kind] : WATCH_RATE_KINDS)
      .map((each) =>
        list.find((alert) => alert?.kind === each && alert.measure === measure),
      )
      .find(Boolean) ?? null
  );
}

/**
 * "Refund status is back above 90%" (or, on a count goal, "Said it was done
 * but the tool failed is back under 640 sessions a day"): what the alert
 * tells you.
 */
export function watchCondition({
  name,
  basic,
  kind,
  threshold,
  many = "sessions",
}) {
  if (kind === COUNT_KIND)
    return `${name} is back under ${formatCount(Number(threshold))} ${many} a day`;
  const value = `${Number(threshold)}%`;
  if (basic) return `${name} has errors in more than ${value} of sessions`;
  return kind === "measure_above"
    ? `${name} is back above ${value}`
    : `${name} drops below ${value}`;
}
