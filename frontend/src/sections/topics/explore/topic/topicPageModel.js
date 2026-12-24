import { metric, shortDay } from "../exploreModel";
import { MEASURES } from "../measures";
import { chartMarks, releaseStep } from "../live/evalLinesModel";
import { sliceAttrLabel } from "../topicSessionsLink";

// The live topic page's rules, apart from its components: the order its
// sections tell the topic's story in, the words of its No errors chip and
// its chart's caption, the behaviour signals it compares, and why a
// conversation broke where it did.

// The sections in the order that tells this topic's story first, as the
// design orders them (topic.js): a silent failure leads with the
// breakdown, since only behaviour shows it; a topic of Where AI falls short
// (concentrated or not) leads with Close the loop, then the breakdown and
// the chart; any other topic leads with the chart.
const DEFAULT_ORDER = ["time", "loop", "cause", "bd", "subs"];
const LOOP_FIRST = ["loop", "bd", "time", "cause", "subs"];
const SILENT_ORDER = ["bd", "time", "loop", "cause", "subs"];

export function storyOrder(story, lens) {
  if (story === "silent") return SILENT_ORDER;
  if (lens === "short" && (story === "falls_short" || story === "concentrated"))
    return LOOP_FIRST;
  return DEFAULT_ORDER;
}

// The behaviour signals the server reads in every session, and how far
// over the project's rate counts as a lift (5 points, the server's rule).
export const SIGNALS = {
  reasked: "Re-asked",
  corrected: "Corrected the agent",
  left_mid: "Left mid-conversation",
  asked_human: "Asked for a human",
};
// What each signal says a user did, for a sentence ("38% of users asked
// again").
export const SIGNAL_VERBS = {
  reasked: "asked again",
  corrected: "corrected the agent",
  left_mid: "left mid-conversation",
  asked_human: "asked for a human",
};
export const SIGNAL_LIFT = 0.05;

/**
 * The signal that lifts most over the project's average, as `{key, rate,
 * gap}`, or null when none is 5 points or more over it.
 */
export function topSignal(signals) {
  let best = null;
  Object.keys(SIGNALS).forEach((key) => {
    const item = signals?.[key];
    if (!Number.isFinite(item?.rate) || !Number.isFinite(item?.project_rate))
      return;
    const gap = item.rate - item.project_rate;
    if (gap < SIGNAL_LIFT - 1e-9) return;
    if (!best || gap > best.gap) best = { key, rate: item.rate, gap };
  });
  return best;
}

// The No errors chip's words, from the signal that lifts most: "No errors
// in Error Feed, but 38% of users asked again".
export function silentTip(signals, units = "sessions") {
  const top = topSignal(signals);
  if (!top) return null;
  const who = units === "sessions" ? "users" : units;
  return `No errors in Error Feed, but ${metric(top.rate, "pct")} of ${who} ${SIGNAL_VERBS[top.key]}`;
}

// A Topics row's No errors chip in the same words, from the signal the
// list's read names (`silent`: {signal, rate, project_rate}); undefined
// without one, so the chip keeps its general tooltip.
export function silentChipTip(silent, units = "sessions") {
  if (!silent?.signal) return undefined;
  const signals = {
    [silent.signal]: { rate: silent.rate, project_rate: silent.project_rate },
  };
  return silentTip(signals, units) ?? undefined;
}

// The design's tooltip on What users did: nobody was asked, and what red
// means.
export function didTip(units, silent) {
  const one = units.endsWith("s") ? units.slice(0, -1) : units;
  return `Read from behaviour in every ${one}. Nobody was asked. Red = 5 points or more above the project average.${silent ? " Silent failure: no errors were logged, so only behaviour shows this problem." : ""}`;
}

// The chart header's "92% → 61%": the same two figures as the metric strip
// (the compared period's rate, then this period's), not the chart's first
// and last days. The end value takes a colour only when the move is
// significant, as the strip's chip does. Its tooltip is the chart's caption:
// with a release this topic is clearly worse on, "Resolution rate fell from
// 92% to 61% after Prompt v2.4 on Nov 24."
export function chartPeriod(cell, against, release = null) {
  if (!cell || cell.unit !== "pct") return undefined;
  if (!Number.isFinite(cell.previous) || !Number.isFinite(cell.value))
    return undefined;
  const down = cell.value < cell.previous;
  const moved = cell.value !== cell.previous && cell.significant;
  // The chart's head shows "92% → 61%" only for a move that counts: a
  // topic that held ("55% → 55%") shows none.
  if (!moved) return undefined;
  const name = cell.label || "The rate";
  const caption =
    release && moved
      ? `${name} ${down ? "fell" : "rose"} from ${metric(cell.previous, "pct")} to ${metric(cell.value, "pct")} after ${release.label} on ${shortDay(release.date)}. `
      : "";
  const tip = `${caption}${metric(cell.previous, "pct")} over ${against}, then ${metric(cell.value, "pct")} over this time range.`;
  return {
    from: cell.previous,
    to: cell.value,
    worse: moved ? (cell.higher_is_better ? down : !down) : undefined,
    tip,
  };
}

// The release the chart head's caption credits: the first release this
// topic is clearly worse on, under its own name (its label). A change
// marked as expected is drawn as a break but never credited for the move.
export function captionRelease(marker) {
  const found = (marker?.cohorts ?? [])
    .slice(1)
    .find((group) => group?.release && !group.expected);
  return found ?? null;
}

// The chart's one-word legend for its line: the project's word for
// resolved on the resolution rate, else the measure's first word.
export function lineWord(measureId, label, labels) {
  if (measureId === "resolution_rate") return labels?.resolved || "Resolved";
  const word = String(label || "")
    .replace(/^Eval · /, "")
    .split(" ")[0];
  return word || "Measure";
}

const ERROR_WORDS = /error|pending|declined|timeout|undefined|failed/i;

/**
 * Why a conversation broke at a turn, as the design words it: on a
 * falls-short topic, the topic itself; an agent reply after a tool said
 * otherwise; else that the reply did not do what was asked.
 */
export function brokeReason(turn, turns = [], shortName = null) {
  if (shortName && turn?.role === "agent")
    return shortName.charAt(0).toLowerCase() + shortName.slice(1);
  const tool = turns.find(
    (item) =>
      item?.role === "tool" &&
      (item.tool?.status === "error" || ERROR_WORDS.test(item.text || "")),
  );
  if (turn?.role === "agent" && tool)
    return "the agent said it was done, but the tool reply says otherwise";
  if (turn?.role === "agent") return "this reply did not do what was asked";
  return "the request was not met here";
}

// An alert's condition in words, by its kind. Above the line is the way
// back on a rate where higher is better, and bad news on one where higher
// is worse (Ended badly "rises above 35%"); below it the other way round.
const WORDS = {
  measure_below: (label, t, units, worse) =>
    `${label} ${worse ? "back below" : "below"} ${metric(t, "pct")}`,
  measure_above: (label, t, units, worse) =>
    `${label} ${worse ? "rises above" : "back above"} ${metric(t, "pct")}`,
  measure_drop_points: (label, t) =>
    `${label} drops ${Math.round((t ?? 0) * 100)} points`,
  volume_jump: (label, t, units) => `${units} up more than ${t}% in a day`,
  volume_below: (label, t, units) =>
    `back under ${Math.round(t ?? 0).toLocaleString("en-US")} ${units} a day`,
};

// The built-in measures the alert names read as lower-is-better beyond the
// ones the Measure menu lists (measures.py BUILTIN), so the When line and
// the alert's name agree.
const LOWER_BUILTIN = new Set([
  "unresolved_rate",
  "thumbs_down_rate",
  "signal_reasked",
  "signal_corrected",
  "signal_left_mid",
  "signal_asked_human",
  "frustrated_share",
  "confused_share",
]);
// An attribute measure is lower-is-better when its key names an error, a
// cost or a wait, as the backend reads it (measures.higher_is_better).
const LOWER_ATTR =
  /(error|fail|latency|cost|thumbs.?down|escalat|retry|timeout|abandon)/i;

// Whether a higher value of the measure is worse (Ended badly, error share).
export function higherIsWorse(measureId) {
  const id = String(measureId ?? "");
  if (id.startsWith("attr:")) return LOWER_ATTR.test(id.slice(5));
  if (id.startsWith("eval:")) return false;
  if (LOWER_BUILTIN.has(id)) return true;
  return MEASURES.find((m) => m.id === id)?.higher_is_better === false;
}

/** A measure's name from its id, for an alert that watches another one. */
export function alertMeasureLabel(measureId) {
  const known = MEASURES.find((m) => m.id === measureId);
  if (known) return known.label;
  const words = String(measureId ?? "")
    .split(":")
    .pop()
    .replace(/_/g, " ")
    .trim();
  return words ? words.charAt(0).toUpperCase() + words.slice(1) : "";
}

/** "Resolution rate below 85%", as the design's alert view words it. */
export function alertWhen(alert, label, units = "sessions") {
  const word = WORDS[alert?.kind];
  return word
    ? word(label, alert.threshold, units, higherIsWorse(alert.measure))
    : "";
}

// The kinds that draw a line on the measure, before the volume ones.
const LEAD_ORDER = ["measure_below", "measure_above", "volume_below"];

/**
 * The alert the view leads with when a topic has several: the default
 * alert saves a drop below N% and a growth in a day, and the measure one
 * gives the bullet its "alert at N%" mark, whichever was saved last. An
 * alert on the page's measure comes before one on another measure.
 */
export function leadAlert(alerts, measure = null) {
  const list = (alerts ?? []).filter((a) => a && a.kind !== "new_topic");
  if (!list.length) return alerts?.[0];
  const rank = (a) => {
    const at = LEAD_ORDER.indexOf(a.kind);
    const other = measure && a.measure && a.measure !== measure ? 1 : 0;
    return other * 10 + (at < 0 ? LEAD_ORDER.length : at);
  };
  return list.reduce((best, a) => (rank(a) < rank(best) ? a : best));
}

/** "On · hourly": the status and how often it is checked. */
export function alertStatus(alert) {
  const state =
    alert?.status === "muted"
      ? "Muted"
      : alert?.status === "disabled"
        ? "Off"
        : "On";
  const minutes = Number(alert?.frequency_min);
  let every = "hourly";
  if (minutes === 1440) every = "daily";
  else if (minutes > 60) every = `every ${Math.round(minutes / 60)} hours`;
  return `${state} · ${every}`;
}

/** "8f3a51c2…" for a long id, so the title stays on one line. */
export const shortId = (id) => {
  const text = String(id ?? "");
  return text.length > 12 ? `${text.slice(0, 8)}…` : text;
};

// Track as topic's names for a question's Yes and No conversations when the
// topic gives none (ask.js:1303).
const DONE_NAMES = ["done", "not done"];
const FOUND_NAMES = ["problem found", "no problem found"];

/**
 * What "Ask about it" asks of each conversation, as the design writes it
 * (ask.js questionFor): the yes/no question Topics wrote with the topic's
 * root cause, else one from its grouping. `problem` is the answer you want
 * less of, `writtenFrom` what Ask says the question was written from, and
 * `trackNames` what Track as topic calls the Yes and the No conversations.
 */
export function askCheck({ name, lens, rootCause = null, one = "session" }) {
  const written = String(rootCause?.question ?? "").trim();
  if (written) {
    const named = rootCause.track;
    const own =
      Array.isArray(named) &&
      named.length === 2 &&
      named.every((item) => String(item ?? "").trim());
    return {
      question: written,
      problem: "Yes",
      writtenFrom: "root_cause",
      trackNames: own ? named : FOUND_NAMES,
    };
  }
  // A voice project's person is the caller (ask.js questionFor).
  const person = one === "call" ? "caller" : "user";
  if (lens === "want")
    return {
      question: `Did the ${person} get “${name}” done?`,
      problem: "No",
      writtenFrom: "resolution",
      trackNames: DONE_NAMES,
    };
  if (lens === "feel")
    return {
      // A feeling can be good or bad: no answer is the problem one.
      question: `Was the ${person} ${String(name).toLowerCase()} by the end?`,
      problem: null,
      writtenFrom: null,
      trackNames: FOUND_NAMES,
    };
  return {
    question: `Does this ${one} show “${name}”?`,
    problem: "Yes",
    writtenFrom: null,
    trackNames: FOUND_NAMES,
  };
}

/**
 * The release a topic page's "Did your evals notice?" answer ends on
 * (explore.js t2Card: "Resolved 61% · eval 89% · since Prompt v2.4"): the
 * one users stepped down on by 5+ points, as the chart marks it, when the
 * eval missed what they got; null otherwise.
 */
export function evalsSince(lead, releases, evalChanged = null) {
  if (lead?.chip !== "eval_missed") return null;
  const series = lead.series ?? [];
  const step = releaseStep(series, chartMarks(series, releases, evalChanged));
  return step?.mark?.name || null;
}

// A topic attribute the grid can cross: text, with a few values.
const PAIR_VALUES_MAX = 12;

const pairAttribute = (item) =>
  typeof item?.key === "string" &&
  item.value_type === "string" &&
  item.distinct >= 2 &&
  item.distinct <= PAIR_VALUES_MAX
    ? {
        key: item.key,
        type: "attribute",
        value_type: "string",
        label: sliceAttrLabel(item.key),
      }
    : null;

/**
 * The two attributes "One group, or two together?" crosses: the Which
 * groups cards' first, then the ones Split by suggests for the topic, then
 * the topic's own text attributes of a few values each (most held first),
 * each key once. A falls-short topic often has one Which groups card and
 * no other suggestion, so the last fills its second axis. Fewer than two
 * draws no grid.
 */
export function pairAxes(axes, suggested, attributes) {
  const out = [];
  const seen = new Set();
  const held = (attributes ?? []).map(pairAttribute).filter(Boolean);
  for (const item of [...(axes ?? []), ...(suggested ?? []), ...held]) {
    const key = item?.key;
    if (!key || seen.has(key)) continue;
    seen.add(key);
    out.push(item);
    if (out.length === 2) break;
  }
  return out;
}
