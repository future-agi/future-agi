import {
  ERROR_ANSWER,
  SKIPPED_ANSWER,
} from "src/sections/projects/LLMTracing/InstantEval/instantEvalAnswers";
import { ANSWER_TYPES } from "src/sections/projects/LLMTracing/InstantEval/instantEvalPayloads";
import { problemAnswer } from "src/sections/topics/explore/track/problemAnswer";
import { formatPair } from "./whyApi";

// When an Ask answer's share stepped on a day inside the run, for the
// timeline's "Why “No” rose" link. Only an honest step counts: the share
// before and after a day boundary at least 8 points apart and 3 standard
// errors apart, with 30 or more answers on each side. A run whose share
// only drifts gets no link.

const DAY_MS = 24 * 3600 * 1000;
export const ASK_STEP = Object.freeze({ minEach: 30, minGap: 0.08, minZ: 3 });

const isText = (value) => typeof value === "string" && value.trim() !== "";

// A timeline bin's time in ms, sent as ms or as an ISO string; NaN for
// anything else. (Date.parse reads a number as text and gives NaN, so every
// bin of a real run was dropped and no run ever got the link.)
const binTime = (value) => {
  if (typeof value === "number") return Number.isFinite(value) ? value : NaN;
  return isText(value) ? Date.parse(value) : NaN;
};

// Each UTC day's answers to the question, and how many were `answer`.
function dailyAnswers(timeline, configId, answer) {
  const days = new Map();
  const bins = Array.isArray(timeline?.bins) ? timeline.bins : [];
  bins.forEach((bin) => {
    // The summary sends a bin's time in ms; an ISO string reads the same.
    const t = binTime(bin?.t);
    const counts = bin?.counts?.[configId];
    if (!Number.isFinite(t) || !counts || typeof counts !== "object") return;
    let n = 0;
    let k = 0;
    Object.entries(counts).forEach(([label, count]) => {
      if (!Number.isFinite(count) || count <= 0) return;
      if (label === ERROR_ANSWER || label === SKIPPED_ANSWER) return;
      n += count;
      if (label === answer) k += count;
    });
    const day = Math.floor(t / DAY_MS) * DAY_MS;
    const held = days.get(day) ?? { n: 0, k: 0 };
    days.set(day, { n: held.n + n, k: held.k + k });
  });
  return days;
}

/**
 * How many rows the timeline counts as answering the question (errors and
 * skips left out), so the explanation can read a sparse question by day.
 */
export function askAnswered(timeline, configId) {
  if (!isText(configId)) return 0;
  let rows = 0;
  dailyAnswers(timeline, configId, "").forEach(({ n }) => {
    rows += n;
  });
  return rows;
}

/**
 * The strongest day the share of `answer` stepped on: `{ at, up, before,
 * after }`, `at` the UTC midnight the after side starts (ms) and `before`
 * and `after` the shares (0–1) either side. Null without such a step.
 */
export function askStep(timeline, configId, answer, rule = ASK_STEP) {
  if (!isText(configId) || !isText(answer)) return null;
  const days = dailyAnswers(timeline, configId, answer);
  const order = [...days.keys()].sort((a, b) => a - b);
  let best = null;
  for (let split = 1; split < order.length; split += 1) {
    let nb = 0;
    let kb = 0;
    let na = 0;
    let ka = 0;
    order.forEach((day, index) => {
      const { n, k } = days.get(day);
      if (index < split) {
        nb += n;
        kb += k;
      } else {
        na += n;
        ka += k;
      }
    });
    if (nb < rule.minEach || na < rule.minEach) continue;
    const pb = kb / nb;
    const pa = ka / na;
    const pooled = (kb + ka) / (nb + na);
    const se = Math.sqrt(
      Math.max(1e-9, pooled * (1 - pooled) * (1 / nb + 1 / na)),
    );
    const z = Math.abs(pa - pb) / se;
    if (Math.abs(pa - pb) >= rule.minGap && z >= rule.minZ) {
      if (!best || z > best.z) {
        best = { at: order[split], up: pa > pb, z, before: pb, after: pa };
      }
    }
  }
  if (!best) return null;
  const { at, up, before, after } = best;
  return { at, up, before, after };
}

/**
 * The answer the link asks about: the one in focus, else the one you want
 * less of (`unwanted`), else the question's "No" when it has one; ""
 * otherwise.
 */
export function askWhyAnswer(labels, focus, unwanted = null) {
  if (isText(focus)) return focus;
  const list = Array.isArray(labels) ? labels : [];
  if (isText(unwanted) && list.includes(unwanted)) return unwanted;
  return list.find((label) => String(label).toLowerCase() === "no") ?? "";
}

const MONTHS = [
  "Jan",
  "Feb",
  "Mar",
  "Apr",
  "May",
  "Jun",
  "Jul",
  "Aug",
  "Sep",
  "Oct",
  "Nov",
  "Dec",
];

/**
 * The newest finished explanation of a live question's answers, from the
 * project's saved list (`metric` `{ type: "ask_answer", task_id }`), for the
 * rail's "Why?" beside its Live line: the design offers it only when one
 * exists. Null with none.
 */
export function askExplanationOf(explanations, taskId) {
  if (!isText(String(taskId ?? ""))) return null;
  const rows = Array.isArray(explanations) ? explanations : [];
  const asks = (row) =>
    row?.status === "completed" &&
    row.metric?.type === "ask_answer" &&
    String(row.metric.task_id) === String(taskId);
  const time = (row) => Date.parse(row.snapshot_at ?? row.created_at) || 0;
  const found = rows.filter(asks).sort((a, b) => time(b) - time(a));
  return found[0] ?? null;
}

// A question about whether the customer's issue was resolved: the design's
// resolution question, whose answers move with the project's resolution
// rate.
const RESOLUTION_WORDS = /\bresol(?:ve|ved|ves|ving|ution)\b/i;
// One asking the other way round ("Was it not resolved?", "Did it fail to
// resolve the issue?") has "Yes" for its problem, so which way its answers
// move with the rate is not known from the words.
const NEGATED_RESOLUTION =
  /(?:\b(?:not|never|fail(?:s|ed|ing)?\s+to)|n't)\s+(?:\w+\s+){0,2}resol/i;

const questionText = (question) =>
  question?.fullQuestion || question?.question || "";

/** Whether an Ask question asks if the issue was resolved. */
export function isResolutionQuestion(question) {
  const text = questionText(question);
  return (
    isText(text) &&
    RESOLUTION_WORDS.test(text) &&
    !NEGATED_RESOLUTION.test(text)
  );
}

// A run needs this many answers before its timeline says why anything
// moved, as the design's does.
export const ASK_MIN_ANSWERS = 60;

/**
 * The answer a resolution question's "since last week" link asks about:
 * the question's problem answer, never the one in focus, as the design
 * always reads it (its "No"). Only for a yes/no question whose problem
 * answer is "No", so it rises as the resolution rate falls; "" otherwise.
 */
export function resolutionAnswer(question) {
  if (!isResolutionQuestion(question)) return "";
  if (question.answerType === ANSWER_TYPES.CATEGORY) return "";
  const problem = problemAnswer({
    origin: question.problemAnswer ?? null,
    question: questionText(question),
  });
  if (problem !== "No") return "";
  return askWhyAnswer(question.labels, null);
}

/**
 * The resolution rate's two levels in the link's tooltip, as the design
 * writes them: a rate at one decimal, "75.2%" and "70.1%" (and "70.0%");
 * any other unit, or two levels that meet at one decimal, as the page
 * writes a pair.
 */
export function sinceLevels(move, unit) {
  const tenth = (value) => `${(Math.round(value * 10) / 10).toFixed(1)}%`;
  if (unit === "%") {
    const levels = [tenth(move.before), tenth(move.after)];
    if (levels[0] !== levels[1]) return levels;
  }
  return formatPair(move.before, move.after, unit);
}

// The whole project's resolution rate, as Topics measures it over every
// topic.
const RESOLUTION_MEASURE = "resolution_rate";

/**
 * The newest finished explanation of the whole project's resolution rate
 * that found a move (not normal ups and downs) that still holds, from the
 * project's saved list, for a resolution question's 'Why “No” rose' when
 * no day inside the run stands out (the design's "since last week" link).
 * Only one whose days end inside the run's last week, after `since` and no
 * later than `until` (ms), so the link's "last week … this week" is about
 * the run's own days, never weeks after it. Null with none, or without both
 * bounds.
 */
export function resolutionExplanationOf(
  explanations,
  { since = null, until = null } = {},
) {
  if (!Number.isFinite(since) || !Number.isFinite(until)) return null;
  const rows = Array.isArray(explanations) ? explanations : [];
  const recent = (row) => {
    const end = Date.parse(row?.window?.end ?? "");
    return end > since && end <= until;
  };
  const moved = (row) => {
    const metric = row?.metric;
    return (
      row?.status === "completed" &&
      isText(row.family) &&
      row.family !== "noise" &&
      row.truth_status !== "recovered" &&
      recent(row) &&
      metric?.type === "topic_measure" &&
      String(metric.id ?? "").toLowerCase() === RESOLUTION_MEASURE &&
      !isText(metric.topic_id) &&
      !isText(metric.run_id)
    );
  };
  const time = (row) => Date.parse(row.snapshot_at ?? row.created_at) || 0;
  const found = rows.filter(moved).sort((a, b) => time(b) - time(a));
  return found[0] ?? null;
}

/**
 * The words of a resolution question's link to the project's own
 * explanation, as the design writes them: `{ label, tip }`, 'Why “No”
 * rose' and 'Why did “No” go up since last week? Resolution rate went from
 * 75.2% last week to 70.1% this week. Cancel subscription · Likely'. "No"
 * rises as the rate falls; any other answer moves with it. `move` is the
 * explanation's `{ before, after, delta }` and `levels` the two written;
 * `line` its cause and how sure. Null without a move.
 */
export function askSinceWords(answer, move, levels, line = "") {
  if (!isText(answer) || !move || !move.delta) return null;
  const no = answer.trim().toLowerCase() === "no";
  const up = no ? move.delta < 0 : move.delta > 0;
  const [before, after] = levels;
  const tip = [
    `Why did “${answer}” go ${up ? "up" : "down"} since last week?`,
    `Resolution rate went from ${before} last week to ${after} this week.`,
    isText(line) ? line.trim() : "",
  ]
    .filter(Boolean)
    .join(" ");
  return { label: `Why “${answer}” ${up ? "rose" : "fell"}`, tip };
}

/**
 * The link's words and tooltip: `{ label, tip }`, 'Why “No” rose' and 'Why
 * did “No” go up on Nov 28?'.
 */
export function askStepWords(answer, step) {
  const day = new Date(step.at);
  const when = `${MONTHS[day.getUTCMonth()]} ${day.getUTCDate()}`;
  return {
    label: `Why “${answer}” ${step.up ? "rose" : "fell"}`,
    tip: `Why did “${answer}” go ${step.up ? "up" : "down"} on ${when}?`,
  };
}
