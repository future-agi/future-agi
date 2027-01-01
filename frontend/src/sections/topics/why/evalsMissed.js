import { paths } from "src/routes/paths";
import { changeOf, eventById, promptDiffLines } from "./whyApi";

// "Evals missed it": a topic's resolution fell with a cause found, but the
// eval that scores the topic's sessions barely moved over the same days
// ("Task completion 88% → 87% · Only resolution caught this"). Read from
// Explore's Evals vs users for the topic over the explanation's days: the
// users' rate and the eval's, day by day.

// Users moved at least this much (5 points), and the eval less than a third
// as much, as Evals vs users calls a topic missed.
export const USERS_MOVE = 0.05;
const MISSED_SHARE = 1 / 3;
// Readings each side needs to be read at all.
const MIN_DAYS = 2;
// The measure Evals vs users compares the eval with.
const RESOLUTION = "resolution_rate";

const isText = (value) => typeof value === "string" && value.trim() !== "";
const finite = (value) => typeof value === "number" && Number.isFinite(value);
const mean = (values) =>
  values.length ? values.reduce((sum, v) => sum + v, 0) / values.length : null;
const dayOf = (t) => new Date(t).toISOString().slice(0, 10);
const pct = (value) => Math.round(value * 100);

/**
 * The Evals vs users read for a topic explanation's cause: the topic's
 * resolution over the explanation's days, `{ project_id, view, lens,
 * topic_id, start, end }`; null for any other explanation (another verdict,
 * measure or scope, a report sample, no change found, or a topic no longer
 * in the project, which has no page to create an eval on).
 */
export function evalsMissedParams(explanation) {
  const metric = explanation?.request?.metric;
  const window = explanation?.request?.window;
  if (explanation?.topic_gone) return null;
  if (explanation?.result?.verdict?.kind !== "cause") return null;
  if (metric?.type !== "topic_measure" || metric.id !== RESOLUTION) return null;
  if (!isText(metric.topic_id) || !isText(metric.lens)) return null;
  if (isText(metric.run_id) || !changeOf(explanation.result)) return null;
  if (!isText(window?.start) || !isText(window?.end)) return null;
  return {
    project_id: explanation.project_id,
    view: "evals",
    lens: metric.lens,
    topic_id: metric.topic_id,
    start: window.start,
    end: window.end,
  };
}

/**
 * What the strip says, from the Evals vs users read: `{ label, before,
 * after, tip }`, the eval's rate before the change and after it in whole
 * percent and the tooltip's sentence; null when the eval moved with users,
 * users moved less than 5 points, or either side has too few readings.
 */
export function evalsMissedModel(explanation, view) {
  const metric = explanation?.request?.metric;
  const onset = Date.parse(explanation?.result?.change?.onset?.t ?? "");
  if (!Number.isFinite(onset)) return null;
  const items = Array.isArray(view?.items) ? view.items : [];
  const row = items.find((item) => item?.topic_id === metric?.topic_id);
  const series = Array.isArray(row?.series) ? row.series : [];
  // The days from the onset's own day on are after it.
  const from = dayOf(onset);
  const isAfter = (day) => day.date >= from;
  const side = (after, key) => {
    const days = series.filter((day) => isText(day?.date));
    const kept = days.filter((day) => isAfter(day) === after);
    return kept.map((day) => day[key]).filter(finite);
  };
  const evalBefore = side(false, "eval");
  const evalAfter = side(true, "eval");
  const usersBefore = side(false, "outcome");
  const usersAfter = side(true, "outcome");
  const sides = [evalBefore, evalAfter, usersBefore, usersAfter];
  if (sides.some((values) => values.length < MIN_DAYS)) return null;
  const evalMove = mean(evalAfter) - mean(evalBefore);
  const usersMove = mean(usersAfter) - mean(usersBefore);
  if (Math.abs(usersMove) < USERS_MOVE - 1e-9) return null;
  if (Math.abs(evalMove) >= Math.abs(usersMove) * MISSED_SHARE) return null;
  const extra = view?.extra ?? {};
  const named = (extra.evals ?? []).find((e) => e?.id === extra.eval_id);
  const name = named?.label || row?.eval_label || "Eval";
  const label = String(name).replace(/^Eval · /, "");
  const before = pct(mean(evalBefore));
  const after = pct(mean(evalAfter));
  const [lo, hi] = [Math.min(before, after), Math.max(before, after)];
  const stayed = lo === hi ? `${lo}%` : `${lo}–${hi}%`;
  return {
    label,
    before,
    after,
    tip: `${label} stayed at ${stayed}. Only resolution caught this.`,
  };
}

// The longest "Passes when" a seeded eval takes, in characters.
export const SEED_MAX = 300;

const cut = (text) =>
  text.length <= SEED_MAX ? text : `${text.slice(0, SEED_MAX - 1).trimEnd()}…`;

/**
 * What the drafted eval checks, seeded with the line the cause changed, as
 * the design's Create eval is: when the prompt change took a rule out, the
 * eval passes when the reply still keeps it; when it only put lines in,
 * the eval passes when the reply does not do what the first new line says.
 * "" when the cause saved no prompt diff.
 */
export function seededPasses(explanation) {
  const result = explanation?.result;
  const event = eventById(result, result?.cause_event_id);
  if (event?.kind !== "prompt") return "";
  const lines = promptDiffLines(event.diff);
  const removed = lines.find((line) => line.op === "del" && isText(line.text));
  if (removed) return cut(removed.text.trim());
  const added = lines.find((line) => line.op === "add" && isText(line.text));
  return added ? cut(`The reply does not follow: "${added.text.trim()}"`) : "";
}

/**
 * Where Create eval goes: the topic's page over the explanation's days,
 * with its Create eval step open (its fix plan's step 1), as Evals vs
 * users' Create eval opens it, its "Passes when" seeded with the changed
 * line (seededPasses) when the cause saved one.
 */
export function createEvalPath(explanation) {
  const metric = explanation?.request?.metric ?? {};
  const window = explanation?.request?.window ?? {};
  const query = new URLSearchParams({ source: "live", measure: metric.id });
  if (isText(window.start)) query.set("start", window.start);
  if (isText(window.end)) query.set("end", window.end);
  query.set("action", "eval");
  const passes = seededPasses(explanation);
  if (passes) query.set("passes", passes);
  const page = paths.dashboard.insightsHub.topic(
    explanation?.project_id,
    metric.lens,
    metric.topic_id,
  );
  return `${page}?${query}`;
}
