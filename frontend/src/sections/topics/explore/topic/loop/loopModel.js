import {
  formatCost,
  formatCount,
  formatPercent,
} from "src/sections/projects/Insights/insightsFormat";
import { FURTHER } from "../trackModel";
import { higherIsWorse } from "../topicPageModel";

// What Close the loop says and creates on a live topic page: its three
// steps, the goal line, the eval's question, which sessions went wrong, the
// dataset's name and columns, and what an environment can take. Every number
// comes from the topic page's read; nothing here is made up. Kept free of
// the page's other modules, so the report path's plan can read watchKind
// from here too.

const DAY = 86400000;
const DAY_LABEL = new Intl.DateTimeFormat("en-US", {
  month: "short",
  day: "numeric",
  timeZone: "UTC",
});
const shortDay = (day) =>
  Number.isFinite(Date.parse(day)) ? DAY_LABEL.format(new Date(day)) : "–";

export const capital = (text) =>
  text ? text.charAt(0).toUpperCase() + text.slice(1) : text;
const sentence = (text) =>
  text ? capital(String(text).replace(/\.?$/, ".")) : "";

/**
 * "Sam Lee made it. ", before an Undo of what somebody else made (`madeBy`,
 * as the server names them); "" for one's own, and where nobody is named.
 */
export const makerWords = (madeBy, user) =>
  madeBy?.name && String(madeBy.id) !== String(user?.id)
    ? `${madeBy.name} made it. `
    : "";

/** "1 session", "1,204 sessions": a count with its noun. */
export const counted = (n, units) =>
  `${formatCount(n)} ${n === 1 ? units?.one || "session" : units?.many || "sessions"}`;
export const CASES = Object.freeze({ one: "case", many: "cases" });

// How long the message of a step stays that leads to what the step made: on a
// busy page the usual 4 seconds are over before it is read and pressed.
export const VIEW_MS = 10_000;

// ---- The steps -------------------------------------------------------------

export const STEP_IDS = Object.freeze({
  eval: "eval",
  route: "route",
  tests: "tests",
  watch: "watch",
});

// The two equal ways to build tests. Their ids are the address actions that
// open the step on them.
export const CHOICES = Object.freeze({
  dataset: "dataset",
  environment: "simulate",
});

const ASKED = {
  eval: { step: STEP_IDS.eval },
  route: { step: STEP_IDS.route },
  tests: { step: STEP_IDS.tests },
  dataset: { step: STEP_IDS.tests, choice: CHOICES.dataset },
  simulate: { step: STEP_IDS.tests, choice: CHOICES.environment },
  watch: { step: STEP_IDS.watch },
};

/**
 * What an address action (`?action=…`) asks of the card: the step to open
 * and, in Build tests, on which choice. Null for "fix", which only scrolls
 * to the card, and for anything else.
 */
export const askedStep = (action) =>
  Object.hasOwn(ASKED, action ?? "") ? ASKED[action] : null;

/** The steps in order: Cheaper model replaces Create eval on a route. */
export function stepOrder({ route }) {
  return [
    route ? STEP_IDS.route : STEP_IDS.eval,
    STEP_IDS.tests,
    STEP_IDS.watch,
  ];
}

// The steps whose result Topics reads back (the eval's live task, the
// dataset or the tests, the alert). Gateway keeps its routing rules, so
// Cheaper model is a hand-off: it is not numbered or counted in "N/M done".
export const TRACKED_STEPS = new Set([
  STEP_IDS.eval,
  STEP_IDS.tests,
  STEP_IDS.watch,
]);

/**
 * Each counted step's number, in the order shown: `{id: n}`. A hand-off
 * (Cheaper model) has none, so the numbers run 1..M under "N/M done".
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

/**
 * "fix 88%": what Simulate's finished run found, beside the goal. None for a
 * run on another topic's cases (`through` names it): the step says that one.
 */
export const fixLine = (simulation) =>
  Number.isFinite(simulation?.with_fix) && !simulation.through
    ? `fix ${formatPercent(simulation.with_fix)}`
    : null;

/** The tooltip of "fix 88%": a test run, on so many of the topic's cases. */
export function fixTip(simulation, many = "sessions") {
  const { cases, tried, held } = simulation;
  const of = Number.isFinite(cases)
    ? `the ${counted(cases, CASES)} tried`
    : "the cases tried";
  const whose =
    held < tried
      ? `${formatCount(held)} of the ${formatCount(tried)} ${many} they are made from are this topic's.`
      : `They are made from this topic's failing ${many}.`;
  return `Test run in Simulate, not live: ${formatPercent(simulation.with_fix)} of ${of} pass with the fix, against ${formatPercent(simulation.was)} without it. ${whose} Click to open it.`;
}

/**
 * What a run on another topic's cases was tried on, after its result: "20
 * sessions of “Prompt generation”, 18 of them in this topic too"; "" for the
 * topic's own.
 */
export function fixThrough(simulation, units) {
  if (!simulation?.through) return "";
  const { through, tried, held } = simulation;
  const both = held === tried ? "all of them" : `${formatCount(held)} of them`;
  return `${counted(tried, units)} of “${through}”, ${both} in this topic too`;
}

// ---- The goal line ---------------------------------------------------------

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
    : " (Track watches it)";

export function planTip({ name, line, route, silent, steps = 3, watchStep }) {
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
  parts.push(
    `${STEP_COUNT[steps] ?? steps} steps in any order. Each one shows what it creates before you confirm.`,
  );
  return parts.join(" ");
}

// ---- Which sessions went wrong ---------------------------------------------

// The grouping whose topics are the ways the agent falls short.
export const SHORT = "short";
// The outcome buckets of a session that went wrong, worst first (the server
// counts abandoned sessions as unresolved).
export const FAILING_BUCKETS = ["unresolved", "escalated", "partial"];

/**
 * How a session of the topic went, the one rule every step shares (the
 * server's `case_result`): "wrong", "right" or "unclear". Every session of a
 * falls-short topic shows the shortfall, however it ended; anywhere else it
 * is how the session ended.
 */
export function caseResult(lens, outcome) {
  if (lens === SHORT || FAILING_BUCKETS.includes(outcome)) return "wrong";
  return outcome === "resolved" ? "right" : "unclear";
}

/** `{wrong, right, unclear, total}` of the topic's sessions. */
export function caseCounts(topic, lens) {
  const total = Number(topic?.sessions) || 0;
  if (lens === SHORT) return { wrong: total, right: 0, unclear: 0, total };
  const outcomes = topic?.outcomes ?? {};
  const right = Math.min(total, Number(outcomes.resolved) || 0);
  const wrong = Math.min(
    total - right,
    FAILING_BUCKETS.reduce((sum, key) => sum + (Number(outcomes[key]) || 0), 0),
  );
  return { wrong, right, unclear: total - right - wrong, total };
}

/** What the page is narrowed to, in words: "Status is ERROR and Model …". */
export const filterWords = (filters, describe) =>
  (filters ?? [])
    .map((item) => describe(item))
    .filter(Boolean)
    .join(" and ")
    .slice(0, 300);

// ---- Create eval -----------------------------------------------------------

// What the eval asks, by grouping, and when it passes. A grouping a project
// added itself asks the general question.
const ASKS = {
  want: {
    ask: (name) =>
      `Did the agent get this right for “${name}”? Answer Yes if the {unit} is not about it.`,
    passes: () => "The request is resolved.",
  },
  short: {
    ask: (name) => `Did the agent avoid “${name}” in this {unit}?`,
    passes: (name) => `The {unit} does not show “${name}”.`,
  },
  did: {
    ask: (name) =>
      `Did the agent do this right: “${name}”? Answer Yes if it did not do it.`,
    passes: () =>
      "The action fits the request, and the user is told what really happened.",
  },
  feel: {
    ask: (name) =>
      `Did the agent handle this well: a user who is “${name}”? Answer Yes if the user is not.`,
    passes: () => "The user ends the {unit} with their problem solved.",
  },
};
const inUnit = (text, unit) => text.replaceAll("{unit}", unit || "session");

/**
 * The start of the eval's question, the same whatever "Passes when" says.
 * The eval answers every new session, so the question scopes itself: a
 * session about something else passes.
 */
export const evalPrefix = (name, lens = "want", unit = "session") =>
  inUnit((ASKS[lens] ?? ASKS.want).ask(name), unit);
// The eval's name where evals are listed (Error Feed, the trace list's
// columns, Usage), in place of its whole question. Yes, its pass, reads right
// beside it.
const NAMES = {
  want: (name) => `${name}: handled right`,
  short: (name) => `Avoided: ${name}`,
  did: (name) => `${name}: done right`,
  feel: (name) => `${name}: handled well`,
};
export const evalName = (name, lens = "want") =>
  (NAMES[lens] ?? NAMES.want)(String(name ?? "").slice(0, 70));
const PASSES = " It passes when: ";

/**
 * "Passes when", prefilled from what the grouping sorts by: a request is
 * resolved, a shortfall is not shown. Never from the topic's reported fix: that
 * is a task for whoever builds the agent, which no session can pass.
 */
export function defaultPassesWhen(topic, lens, unit = "session") {
  const name = String(topic?.name ?? "").trim();
  return inUnit((ASKS[lens] ?? ASKS.want).passes(name), unit);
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
export const evalQuestion = (name, passesWhen, lens, unit) =>
  `${evalPrefix(name, lens, unit)}${PASSES}${String(passesWhen ?? "").trim()}`;

/**
 * Which new sessions a live eval answers: "every new session", "20% of new
 * sessions" once its sampling was lowered in Tasks, or "some new sessions"
 * where a sampling rule picks them (`sampling_rate` null).
 */
export function answeredWords(made, units) {
  const rate = made?.sampling_rate;
  if (rate === null) return `some new ${units.many}`;
  return Number.isFinite(rate) && rate < 100
    ? `${rate}% of new ${units.many}`
    : `every new ${units.one}`;
}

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

const daysOf = (window) =>
  (Date.parse(window?.end) - Date.parse(window?.start)) / DAY;

/** Whether the page shows less than a day, which says nothing of a whole one. */
export const underADay = (window) => daysOf(window) < 1;

/** A count over the window, a day. */
export function perDay(sessions, window) {
  const days = daysOf(window);
  if (!Number.isFinite(days) || days <= 0 || !Number.isFinite(sessions))
    return null;
  return sessions / Math.max(1, days);
}

// ---- Build tests: a dataset ------------------------------------------------

// As many cases as the step copies: those that went wrong, then a few that
// went right to compare them with (SPEC.md:86).
export const FAILING_CAP = 200;
export const PASSING_CAP = 50;

const column = (col_name, data_type, span_field = col_name) => ({
  col_name,
  data_type,
  span_field,
});
/**
 * A row for each turn (a trace): what was asked and answered, how its
 * session went, what its whole trace used, and the ids to open it by. A
 * project that counts traces has no session to name.
 */
export const datasetColumns = (unit) => [
  column("input", "json"),
  column("output", "json"),
  // Before the short ones, so it is seen without scrolling.
  column("what_went_wrong", "text", "topic_failure"),
  column("result", "text", "topic_result"),
  column("outcome", "text", "topic_outcome"),
  column("model", "text", "trace_model"),
  column("cost", "float", "trace_cost"),
  column("latency_ms", "integer"),
  ...(unit === "sessions" ? [column("session_id", "text")] : []),
  column("trace_id", "text"),
];

/**
 * Why Undo leaves a dataset alone, or null where it is as the step made it, as
 * far as can be told. `seen` is the dataset as this page first read it, `now`
 * as the topic has it (null: none), `columns` the names of its columns. The
 * server does not say how many rows it was built with: rows that somebody
 * added before the page read it are not noticed, so Undo says how many go.
 */
export function datasetKept({ seen, now, columns = [], unit }) {
  if (!now) return "Not undone: the topic has no dataset any more.";
  if (now.id !== seen.id)
    return "Not undone: the topic has another dataset by now. Open Build tests to see it.";
  if (now.filling)
    return "Not undone: its rows are still coming in. Try again once they are there.";
  const byHand = "Delete it in Datasets if nobody needs it.";
  const had = seen.filling ? seen.expected_rows : seen.rows;
  if (now.rows !== had)
    return `Not undone: it had ${formatCount(had)} rows and has ${formatCount(now.rows)} by now, so somebody may be working with it. ${byHand}`;
  const own = new Set(datasetColumns(unit).map(({ col_name: name }) => name));
  const added = columns.filter((name) => !own.has(name));
  if (added.length)
    return `Not undone: it has columns that were added since it was built (${added.slice(0, 3).join(", ")}${added.length > 3 ? ", …" : ""}). ${byHand}`;
  return null;
}

/**
 * "<topic> · cases from Dec 14": named for the day the window ends, and
 * for a filter that was on.
 */
export const datasetName = (name, end, filtered = false) =>
  `${name.slice(0, 140)} · cases from ${shortDay(end)}${filtered ? " · filtered" : ""}`;

/** The cases a dataset would copy, from how the topic's sessions went. */
export function expectedCases(topic, lens) {
  const { wrong, right } = caseCounts(topic, lens);
  return Math.min(FAILING_CAP, wrong) + Math.min(PASSING_CAP, right);
}

/**
 * The cases a dataset copies: up to 200 that went wrong (worst outcome
 * first) and 50 that went right, each a unit id once; and `failing`, every
 * one that went wrong as it was read, for tests, which go on where the last
 * hand-over ended.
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
  return {
    wrong,
    right,
    ids: [...wrong, ...right],
    failing: [...new Set(failing.filter(Boolean))],
  };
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
  if (/no rows match/i.test(reason))
    return `No trace of these ${many} is stored, so there is nothing to copy. Nothing was created.`;
  if (reason && reason.length <= 200)
    return `The dataset could not be built: ${reason.replace(/\.?$/, ".")}`;
  return "The dataset could not be built. Nothing was created; try again.";
}

// ---- Build tests: an environment -------------------------------------------

// The cases one hand-over carries, as Simulate's Add scenarios takes them.
export const TESTS_CAP = 50;
const UUID = /^[a-f0-9]{8}-[a-f0-9]{4}-[a-f0-9]{4}-[a-f0-9]{4}-[a-f0-9]{12}$/i;

const lowered = (ids) => new Set((ids ?? []).map((id) => id.toLowerCase()));

/**
 * The next of the topic's failing cases for an environment, at most 50, after
 * those it was sent already (`one`, the environment's entry of the loop
 * read) and those that were sent there from elsewhere (`others`, its entry of
 * `shared`), which it takes no second time, archived tests among them: `{ids,
 * sent, there, archived, again}`. `sent` is how many of `failing` the topic
 * sent, `there` how many others did, and `archived` how many more of theirs
 * were archived. Once every one is there, those that were left out (a draft
 * rejected, a test removed) can go again, and `again` says so.
 */
export function nextTests(failing, one = null, others = null) {
  const held = lowered(one?.held_ids);
  const left = lowered(one?.left_ids);
  const shared = lowered(others?.session_ids);
  const shelved = lowered(others?.archived_ids);
  const all = (failing ?? []).filter((id) => UUID.test(id));
  const archived = all.filter((id) => shelved.has(id.toLowerCase())).length;
  const ids = all.filter(
    (id) => !shared.has(id.toLowerCase()) && !shelved.has(id.toLowerCase()),
  );
  const wasSent = (id) =>
    held.has(id.toLowerCase()) || left.has(id.toLowerCase());
  const fresh = ids.filter((id) => !wasSent(id));
  const again = ids.filter((id) => left.has(id.toLowerCase()));
  return {
    ids: (fresh.length ? fresh : again).slice(0, TESTS_CAP),
    sent: ids.length - fresh.length,
    there: all.length - ids.length - archived,
    archived,
    again: !fresh.length && again.length > 0,
  };
}

/**
 * The most of the topic's sessions one environment has that were sent from
 * elsewhere (another topic, a report, Observe): `{sessions, archived, tests}`,
 * `archived` those whose test was archived since, and `tests` those that are
 * tests, where they are enough to stand for the topic's own (`covers`, as the
 * server says it): one test of a hundred is none.
 */
export function sharedMost(shared) {
  const most = (read) => Math.max(0, ...(shared ?? []).map(read));
  return {
    sessions: most((one) => one.session_ids.length),
    archived: most((one) => one.archived_ids?.length ?? 0),
    tests: most((one) => (one.covers ? one.tests : 0)),
  };
}

/**
 * Every Simulate fix button's tooltip: what it does with an environment
 * there, with the step's own count.
 */
export const simulateTip = (units) =>
  `Adds up to ${formatCount(TESTS_CAP)} ${units?.many || "sessions"} as tests in your environment, to run your agent against`;

const READY = new Set(["completed", "ready"]);
const WAITS = new Set(["needs_input", "needs_review", "awaiting_approval"]);
const STOPPED = new Set(["failed", "source_failed"]);
// Environments whose world came from elsewhere take no sessions of an agent
// of ours: a ready world with an agent put in it, or a design.
const CLOSED_KINDS = new Set(["adaptation_run", "design"]);

const isReady = (env) => !env?.status || READY.has(env.status);
const isOwn = (env) => !CLOSED_KINDS.has(env?.sourceKind);

/**
 * Whether an environment can take a topic's cases as tests now. One that is
 * built keeps versions, or nothing can be drafted into it; one still being
 * built has none yet.
 */
export const takesCases = (env) =>
  isReady(env) && isOwn(env) && env?.versioned !== false;

// The agents whose code Simulate has, and so an Epoch can change.
const CODE_SOURCES = new Set(["github", "archive"]);

/**
 * "An Epoch can't change this agent …" of an environment whose agent is
 * reached by address, or "": its tests run, a fix is made by hand.
 */
export const byHandWords = (env) =>
  env?.sourceKind && !CODE_SOURCES.has(env.sourceKind)
    ? " This agent is connected by its address: tests run against it, but an Epoch can't change it, so a fix is made by hand."
    : "";

/** Whether an environment is still being made, so it is read again. */
export const isBuilding = (env) =>
  !isReady(env) && !WAITS.has(env.status) && !STOPPED.has(env.status);

/**
 * What the Environment choice can do for the project, one of:
 *
 * - `ready` {environments}: these take the cases;
 * - `building` / `waiting` / `stopped` {environment}: the agent's newest is
 *   being made, waits for a person, or its build stopped;
 * - `closed` {environment}: it is ready, but keeps no versions, so nothing
 *   can be drafted into it;
 * - `build` {agent}: the project's agent has no environment that could;
 * - `link`: no agent of this workspace is said to have these sessions;
 * - `unavailable` {reason}: this installation runs no environments.
 */
export function environmentSituation({
  environments = [],
  linkedAgent = null,
  runner = null,
}) {
  if (runner?.hostedRunnerReady === false)
    return {
      kind: "unavailable",
      reason:
        runner.hostedRunnerBlockers?.[0]?.message ||
        "This installation can't run environments yet.",
    };
  const own = environments.filter(isOwn);
  const ready = own.filter(takesCases);
  if (ready.length) return { kind: "ready", environments: ready };
  const waiting = own.find((env) => WAITS.has(env.status));
  if (waiting) return { kind: "waiting", environment: waiting };
  const building = own.find(isBuilding);
  if (building) return { kind: "building", environment: building };
  const agent =
    linkedAgent ?? environments.find((env) => env.agent)?.agent ?? null;
  const stopped = own.find((env) => STOPPED.has(env.status));
  if (stopped) return { kind: "stopped", environment: stopped, agent };
  const closed = own.find(isReady);
  if (closed) return { kind: "closed", environment: closed };
  return agent ? { kind: "build", agent } : { kind: "link" };
}

const TEST = Object.freeze({ one: "test", many: "tests" });
const DRAFT = Object.freeze({ one: "draft", many: "drafts" });

/**
 * What the topic's sessions became, over every environment they were sent
 * to: `{sent, waiting, drafting, to_review, to_save, added, archived,
 * inside}`. All but `sent` count tests and drafts, not the sessions behind
 * them. `inside` is what an environment holds of them now: a hand-over whose
 * drafts were all removed, or whose tests were all archived, holds none.
 */
export function testTotals(tests) {
  const keys = [
    "sent",
    "waiting",
    "drafting",
    "to_review",
    "to_save",
    "added",
    "archived",
  ];
  const totals = Object.fromEntries(
    keys.map((key) => [
      key,
      (tests ?? []).reduce((sum, one) => sum + (Number(one?.[key]) || 0), 0),
    ]),
  );
  const inside =
    totals.waiting +
    totals.drafting +
    totals.to_review +
    totals.to_save +
    totals.added;
  return { ...totals, inside };
}

/**
 * "28 tests · 12 drafts to review, from 50 sessions": what became of them.
 * Sessions of one conversation share a test, so the sessions are said where
 * they are more.
 */
export function testsLine(one, units) {
  const { waiting, drafting, to_review: review, to_save: unsaved, added } = one;
  const parts = [
    added > 0 && counted(added, TEST),
    unsaved > 0 && `${counted(unsaved, TEST)} to save`,
    review > 0 && `${counted(review, DRAFT)} to review`,
    drafting > 0 && `${formatCount(drafting)} being drafted`,
    waiting > 0 && `${formatCount(waiting)} not drafted yet`,
    one.archived > 0 && `${formatCount(one.archived)} archived`,
  ].filter(Boolean);
  if (!parts.length) return "None kept";
  const held = one.held_ids?.length ?? 0;
  const { inside, archived } = testTotals([one]);
  const from = held > inside + archived ? `, from ${counted(held, units)}` : "";
  return `${parts.join(" · ")}${from}`;
}

/**
 * What a person does next with the tests of an environment (`one`), and why:
 * `{todo, says}`, `todo` being "review", "save", "wait", "draft" or "run".
 * What waits for the person comes first.
 */
export function testsTodo(one) {
  const totals = testTotals([one]);
  if (totals.to_review > 0)
    return {
      todo: "review",
      says: "A draft becomes a test once you add it. Nothing is run before that.",
    };
  if (totals.to_save > 0)
    return {
      todo: "save",
      says: "Added, but not saved: a run leaves them out until you save them in the environment. It validates them first, then you save.",
    };
  if (totals.drafting > 0)
    return {
      todo: "wait",
      says: "Drafts are being written; you can leave. They wait here for your review.",
    };
  if (totals.waiting > 0)
    return {
      todo: "draft",
      says: "They are in the environment, but nothing is written yet. Drafting starts when you ask for it, and uses credits.",
    };
  return {
    todo: "run",
    says: "They run against your agent there, so a change can be tried before it is released.",
  };
}

// An Epoch on the topic's tests, as the step says it. One that won is said
// with its result (`fixLine`).
export const EPOCH_WORDS = Object.freeze({
  running: "Running",
  no_fix: "No fix found",
  ended: "Ended without a result",
});

/**
 * What an environment is asked to test, prefilled from the topic: its name
 * and its reported fix, never a word of a conversation, for it is an
 * instruction to whoever builds the environment.
 */
export function defaultTestFocus(topic, lens) {
  const name = String(topic?.name ?? "").trim();
  const fix = String(topic?.root_cause?.fix ?? "").trim();
  const what =
    lens === SHORT
      ? `Where the agent falls short: “${name}”.`
      : `Requests about “${name}”, above all those it leaves unresolved.`;
  return [what, fix && sentence(`What should happen: ${fix}`)]
    .filter(Boolean)
    .join(" ");
}

// A project's environment, on its way, stuck, or ready for the topic's first
// sessions: what the tile says of it.
const ENVIRONMENT_NEWS = Object.freeze({
  ready: "environment ready",
  building: "environment being built",
  waiting: "environment waits for you",
  stopped: "environment build stopped",
});

/** Whether there is news of the project's environment (`ENVIRONMENT_NEWS`). */
export const environmentNews = (situation) =>
  ENVIRONMENT_NEWS[situation?.kind] ?? null;

/**
 * What a dataset that is no use yet says of itself, or null for one whose rows
 * are in: "filling" while some are on their way, else "empty", for none came
 * in or all were removed since.
 */
export const hollow = (dataset) => {
  if (dataset?.filling) return "filling";
  return dataset?.rows === 0 ? "empty" : null;
};
const hollowNews = (dataset) => {
  const state = hollow(dataset);
  if (state !== "filling") return state && "dataset is empty";
  return dataset.rows > 0
    ? `dataset ${formatCount(dataset.rows)} of ${formatCount(dataset.expected_rows)} rows`
    : "dataset being filled";
};

/**
 * The Build tests tile: `{done, text}`. Done once a dataset's rows are in or a
 * session is a test in an environment that a run takes; what waits there is
 * said beside it, or alone when nothing is done yet. Tests sent from elsewhere
 * (`shared`) count as its own do where they stand for them, whatever days the
 * page shows, and the tile says that they were there already; too few of them
 * are said, and leave the step to do. Archived tests are said too, and count
 * for none. Null text: nothing was started.
 */
export function testsState({ dataset, tests, shared, situation }) {
  const totals = testTotals(tests);
  const there = sharedMost(shared);
  const others = totals.added > 0 ? 0 : there.tests;
  const made = [
    dataset && !hollow(dataset) && "dataset",
    totals.added + others > 0 && "environment",
  ].filter(Boolean);
  const pending =
    totals.to_review > 0
      ? `${counted(totals.to_review, DRAFT)} to review`
      : totals.to_save > 0
        ? `${counted(totals.to_save, TEST)} to save`
        : totals.drafting > 0
          ? `${formatCount(totals.drafting)} being drafted`
          : totals.waiting > 0
            ? `${formatCount(totals.waiting)} not drafted yet`
            : others > 0
              ? `${counted(others, TEST)} there already`
              : hollowNews(dataset) ??
                (totals.archived > 0
                  ? `${counted(totals.archived, TEST)} archived`
                  : totals.added + there.sessions > 0 ||
                      // Beside what is made it would read as made too.
                      (made.length && situation?.kind === "ready")
                    ? null
                    : environmentNews(situation));
  if (made.length)
    return {
      done: true,
      text: [capital(made.join(" and ")), pending].filter(Boolean).join(" · "),
    };
  const said =
    pending ??
    (there.sessions > 0
      ? `${formatCount(there.sessions)} already in an environment`
      : null);
  return { done: false, text: capital(said) };
}

// ---- Track -----------------------------------------------------------------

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

/**
 * The share a new alert starts at: the goal, which the topic is to come back
 * above; for one doing well (`behind` false), a little under today, so that
 * a release that breaks it is told.
 */
export function watchStart({ now, goal, behind }) {
  if (behind === false && Number.isFinite(now))
    return Math.max(0.01, now - FURTHER / 100);
  return goal ?? 0.9;
}

/**
 * The share a new alert on errors starts at: 5%, or, where as many have one
 * already, the next 5 points at least 3 over today, for it tells of a rise.
 */
export function errorStart(now) {
  const today = Number.isFinite(now) ? 100 * now : 0;
  return Math.min(95, Math.max(5, 5 * Math.ceil((today + 3) / 5))) / 100;
}

// The alert a count goal saves: back under N units a day.
export const COUNT_KIND = "volume_below";
// The alerts that set a measure against a line; any other watches something
// else than a rate.
export const LEVEL_KINDS = new Set(["measure_below", "measure_above"]);

/** Units a day, as an average gives them: "4.3", "12", "1,268". */
export const dailyCount = (value) =>
  value >= 10
    ? formatCount(Math.round(value))
    : String(Number(value.toFixed(1)));

/**
 * What a falls-short topic counts, `{now, goal}` units a day: the server's
 * goal, or, for a topic too small for one, a fifth fewer than now.
 */
export function shortCount(countGoal, topic, window) {
  if (Number.isFinite(countGoal?.goal)) return countGoal;
  const now = perDay(Number(topic?.sessions), window) ?? 0;
  return { now, goal: Math.max(1, Math.floor(now * 0.8)) };
}

// What this step's alerts watch, by the measure they are saved with; an alert
// on any other (made in Alerts, or on an eval) is somebody else's.
const WATCHES = Object.freeze({
  resolution_rate: "resolution",
  error_share: "errors",
});

/**
 * What an alert watches, "count", "resolution" or "errors", or null for one
 * this step does not make.
 */
export function watches(alert) {
  if (alert?.kind === COUNT_KIND) return "count";
  return LEVEL_KINDS.has(alert?.kind) ? WATCHES[alert.measure] ?? null : null;
}

/**
 * The topic's alert the step shows and changes, of all on the topic: the one
 * on what the page measures (`shows`, as `watches` says it), else another of
 * its own that is on. What the page measures can change under an alert (a
 * project read in basic mode shows errors), and it goes on watching. Of two,
 * the one that has somebody to tell (`reaches`) keeps the topic tracked.
 */
export function ourAlert(alerts, shows) {
  const own = (alerts ?? []).filter((alert) => watches(alert));
  const fits = own.filter((alert) => watches(alert) === shows);
  const on = (list) => {
    const live = list.filter((alert) => alert.status === "on");
    return live.find(reaches) ?? live[0];
  };
  return on(fits) ?? on(own) ?? fits[0] ?? null;
}

/**
 * An alert of the topic's that is muted, beside the one the step shows
 * (`shown`, or null), or null: a second one is not made unawares.
 */
export const mutedAlert = (alerts, shown) =>
  (alerts ?? []).find(
    (alert) =>
      watches(alert) && alert.id !== shown?.id && alert.status === "muted",
  ) ?? null;

/**
 * Whether an alert has somebody to tell: the last address on it may have taken
 * itself off in one of its mails. The page's own alert does not say (no
 * `send_to`), which counts as yes.
 */
export const reaches = ({ send_to: to } = {}) =>
  !to || Boolean(to.slack || to.other || to.emails?.length);

/** The topic's alerts that are on, of any kind, beside the one shown. */
export const othersOn = (alerts, shown) =>
  (alerts ?? []).filter(
    (alert) => alert.id !== shown?.id && alert.status === "on",
  );

/**
 * How often an alert of this kind tells: a drop is told again while it lasts,
 * once the `days` it was judged on have passed, the others (and a way back
 * below on a `measure` where higher is worse) each time the line is crossed.
 */
export function tellsWhen(kind, days, measure) {
  if (kind !== "measure_below" || higherIsWorse(measure))
    return "It sits in Alerts and tells you each time this happens, at most once a day.";
  const every = days > 1 ? `every ${days} days` : "every day";
  return `It sits in Alerts and tells you when it drops, then ${every} while it stays below.`;
}

// The hourly check judges on up to 14 days that hold this many units
// (tracer.services.topics.alerts).
export const JUDGED_UNITS = 30;
const JUDGED_DAYS = 14;

/** "the last 24 hours", "the last 3 days". */
export const daysWords = (days) =>
  days > 1 ? `the last ${days} days` : "the last 24 hours";

/**
 * Why an alert stays quiet for now: too few to judge, no full week yet to
 * compare a count with, or a `line` (in percent) that no rate of so few can
 * be told from (`above` or below it). `level` is what the check found,
 * `counts` whether it counts units a day.
 */
export function tooFewWords(
  units,
  { counts = false, level = null, line = null, above = true } = {},
) {
  const many = units?.many || "sessions";
  if (line !== null)
    return `${counted(level.units, units)} over ${daysWords(level.days)} are too few to tell a rate ${above ? "above" : "below"} ${line}% from chance. Pick a ${above ? "lower" : "higher"} line, or the alert stays quiet until there are more.`;
  if (counts && level?.judged_from)
    return `A count is judged against a full week of all ${many} before it, and there is none yet. The alert stays quiet until ${shortDay(level.judged_from)}.`;
  if (counts)
    return `A line this low is ${JUDGED_UNITS} ${many} in ${JUDGED_DAYS} days or fewer: one quiet day would cross it. The alert stays quiet; from about ${Math.ceil(JUDGED_UNITS / JUDGED_DAYS)} a day it tells you.`;
  const has = Number.isFinite(level?.units)
    ? `This topic has ${formatCount(level.units)}`
    : "This topic has fewer";
  return `A rate needs ${JUDGED_UNITS} ${many} within ${JUDGED_DAYS} days to be judged. ${has}, so the alert stays quiet until there are more.`;
}

// The server says that all sessions moved from a tenth on (growth.ALL_MOVED).
const QUIET = 0.9;

/**
 * What a count's line of `value` a day is taken for now, or null where it is
 * taken as it is: on days quiet for every topic the check lowers it as much.
 * `level` is what the check found for it.
 */
export function quietLine(level, value) {
  if (!level?.judged || !Number.isFinite(level.line)) return null;
  return level.line <= QUIET * value ? level.line : null;
}

/**
 * From which rate on, `{percent, within}` in whole percent, a rate is past a
 * line of `value` percent, `above` it or below: chance moves the rate of so few
 * sessions by less than the check's `margin_over` or `margin_under`. `within`
 * is false where no rate is that far from it. Null where the check gives none.
 */
export function pastLine(level, value, above) {
  const far = above ? level?.margin_over : level?.margin_under;
  if (!level?.judged || !Number.isFinite(far)) return null;
  const margin = 100 * far;
  const percent = above
    ? Math.floor(value + margin) + 1
    : Math.ceil(value - margin) - 1;
  return { percent, within: percent >= 0 && percent <= 100 };
}

/**
 * Whether a rate of `now` (a share) is clearly over a line of `value` percent
 * already, so an alert on its rise waits until it was under it once.
 */
export const isOver = (level, value, now) =>
  Boolean(level?.judged) &&
  Number.isFinite(level.margin_over) &&
  now > value / 100 + level.margin_over;

/**
 * Why an alert that is on tells nothing for now, `{state, words}`, or null
 * while it is judged: `alert` is its row, `units` the project's word for
 * what it counts.
 */
export function quietAlert(alert, units) {
  const level = alert?.level;
  if (!level || alert.status !== "on") return null;
  const counts = alert.kind === COUNT_KIND;
  const above = alert.kind === "measure_above";
  const line = Math.round(100 * alert.threshold);
  const past = counts ? null : pastLine(level, line, above);
  const outOfReach = past !== null && !past.within;
  if (level.judged && !outOfReach) return null;
  return {
    state: level.judged_from ? "too early to judge" : "too few to judge yet",
    words: tooFewWords(units, {
      counts,
      level,
      line: outOfReach ? line : null,
      above,
    }),
  };
}

/** Why a line can't be saved, in words, or null for one that can. */
export function lineProblem(text, counts) {
  const value = Number(text);
  const typed = String(text ?? "").trim() !== "" && Number.isFinite(value);
  if (counts) return typed && value >= 1 ? null : "At least 1 a day.";
  return typed && value >= 1 && value <= 99 ? null : "From 1 to 99.";
}

const EMAIL = /^[^\s@,]+@[^\s@,]+\.[^\s@,]+$/;
/** The addresses of a field that takes several, separated by commas. */
export const emailsOf = (text) =>
  String(text ?? "")
    .split(",")
    .map((one) => one.trim())
    .filter(Boolean);
export const isEmail = (text) => EMAIL.test(text);

/**
 * "Refund status is back above 90%" (or, on a count goal, "Said it was done
 * but the tool failed is back under 640 sessions a day"): what the alert
 * tells you.
 */
export function watchCondition({ name, basic, kind, threshold, units }) {
  if (kind === COUNT_KIND)
    return `${name} is back under ${counted(Number(threshold), units)} a day`;
  const value = `${Number(threshold)}%`;
  if (basic)
    return `${name} has errors in more than ${value} of ${units?.many || "sessions"}`;
  return kind === "measure_above"
    ? `${name} is back above ${value}`
    : `${name} drops below ${value}`;
}
