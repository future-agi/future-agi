import { problemInWords } from "src/sections/topics/explore/track/problemAnswer";
import {
  ERROR_ANSWER,
  LOW_CONFIDENCE,
  SKIPPED_ANSWER,
} from "../../instantEvalAnswers";
import { ANSWER_TYPES } from "../../instantEvalPayloads";
import { exampleProblemAnswer } from "../askExamples";

// What one row's answer to one question is right now, for the charts:
//   "waiting"   no answer yet (the key is missing)
//   "reading"   Jev is reading it (status pending or running)
//   "failed"    Jev could not answer
//   "skipped"   nothing to read
//   "answered"  a label, with `unsure` when confidence < 0.6
const IN_FLIGHT = new Set(["pending", "running", "queued"]);
const FAILED = new Set(["error", "errored", "failed"]);

export function answerState(record, configId) {
  const entry = record?.answers?.[configId];
  if (!entry) return { state: "waiting", answer: null, unsure: false };
  const answer =
    typeof entry.answer === "string" && entry.answer ? entry.answer : null;
  const status = typeof entry.status === "string" ? entry.status : "";
  if (answer === ERROR_ANSWER || FAILED.has(status))
    return { state: "failed", answer: ERROR_ANSWER, unsure: false };
  if (answer === SKIPPED_ANSWER)
    return { state: "skipped", answer: SKIPPED_ANSWER, unsure: false };
  if (!answer || IN_FLIGHT.has(status))
    return { state: "reading", answer: null, unsure: false };
  const confidence =
    typeof entry.confidence === "number" ? entry.confidence : null;
  return {
    state: "answered",
    answer,
    unsure: confidence !== null && confidence < LOW_CONFIDENCE,
    confidence,
  };
}

/** The labels a question can answer with, in display order. */
export const questionLabels = (question) =>
  Array.isArray(question?.labels) && question.labels.length
    ? question.labels
    : ["Yes", "No"];

export const isYesNo = (question) =>
  question?.answerType === ANSWER_TYPES.YES_NO ||
  (questionLabels(question).length === 2 &&
    questionLabels(question).includes("Yes") &&
    questionLabels(question).includes("No"));

/**
 * The answer to look at when none is focused: "No" for a yes/no question,
 * otherwise the least common label among the answers so far (ties go to the
 * later label), or the last label before any answer.
 */
export function defaultAnswer(question, records = []) {
  const labels = questionLabels(question);
  if (isYesNo(question)) return "No";
  const counts = new Map(labels.map((label) => [label, 0]));
  records.forEach((record) => {
    const { state, answer } = answerState(record, question?.configId);
    if (state === "answered" && counts.has(answer))
      counts.set(answer, counts.get(answer) + 1);
  });
  const answered = [...counts.values()].some((count) => count > 0);
  if (!answered) return labels[labels.length - 1];
  let best = null;
  counts.forEach((count, label) => {
    if (count === 0) return;
    if (best === null || count <= counts.get(best)) best = label;
  });
  return best;
}

/**
 * The answer you want less of, only when the question names it
 * (`problemAnswer`, one of its labels) or is one of the composer's examples
 * asked as offered, which name theirs. Otherwise no answer is marked as
 * better or worse: "No" is not always the bad one ("Is this a repeat
 * customer?").
 */
export function problemAnswer(question) {
  if (!question) return null;
  const labels = questionLabels(question);
  if (question.problemAnswer && labels.includes(question.problemAnswer))
    return question.problemAnswer;
  return exampleProblemAnswer(
    [question.question, question.fullQuestion],
    labels,
  );
}

/**
 * The answer you want less of, as the hub marks it on the run's page and on
 * its card alike: the one the run's origin names for it (`named`), else the
 * one the question names, else, for a Yes/No question, the one its words
 * leave no doubt about. Null for a neutral question ("Is this a repeat
 * customer?").
 */
export function unwantedAnswer(question, named = null) {
  if (!question) return null;
  if (named && questionLabels(question).includes(named)) return named;
  const own = problemAnswer(question);
  if (own || question.answerType !== ANSWER_TYPES.YES_NO) return own;
  return problemInWords(question.fullQuestion || question.question);
}

/** The question with the answer you want less of, where there is one. */
export function withUnwanted(question, named = null) {
  const unwanted = unwantedAnswer(question, named);
  return unwanted ? { ...question, problemAnswer: unwanted } : question;
}

/** The question being coloured, and the answer in focus (or the default). */
export function resolveFocus(focus, questions, records) {
  const question =
    questions.find((q) => q.configId === focus?.configId) || questions[0];
  if (!question) return { question: null, answer: null, explicit: false };
  const labels = questionLabels(question);
  const explicit = Boolean(focus?.answer) && labels.includes(focus.answer);
  return {
    question,
    answer: explicit ? focus.answer : defaultAnswer(question, records),
    explicit,
  };
}

/**
 * Stacking order inside a column, bottom first: each label in order, then
 * failures and skips, then rows being read, then rows not reached yet.
 */
export function stackRank(state, answer, labels) {
  if (state === "answered") {
    const index = labels.indexOf(answer);
    return index >= 0 ? index : labels.length;
  }
  if (state === "failed") return labels.length + 1;
  if (state === "skipped") return labels.length + 2;
  if (state === "reading") return labels.length + 3;
  return labels.length + 4;
}

/** Counts per answer for the legend: {labels: [{answer, count}], failed, skipped, reading, waiting, unsure}. */
export function answerCounts(records, question) {
  const labels = questionLabels(question);
  const counts = {
    labels: labels.map((answer) => ({ answer, count: 0, unsure: 0 })),
    failed: 0,
    skipped: 0,
    reading: 0,
    waiting: 0,
  };
  const byLabel = new Map(counts.labels.map((entry) => [entry.answer, entry]));
  records.forEach((record) => {
    const { state, answer, unsure } = answerState(record, question?.configId);
    if (state === "answered") {
      const entry = byLabel.get(answer);
      if (entry) {
        entry.count += 1;
        if (unsure) entry.unsure += 1;
      }
    } else counts[state] += 1;
  });
  return counts;
}

const NUMBER = new Intl.NumberFormat("en-US");
export const formatCount = (value) =>
  Number.isFinite(value) ? NUMBER.format(value) : "–";

// A count written short, as the design writes it: "940", "12.4k", "184k",
// "1.2M", "12M". One decimal below 100k and below 10M, none from there,
// and a count that rounds up to the next unit reads in it (999,999 is
// "1M", not "1000k").
export function compactCount(value) {
  if (!Number.isFinite(value)) return "–";
  const abs = Math.abs(value);
  const sign = value < 0 ? "-" : "";
  const scaled = (size, wide) =>
    Number((abs / size).toFixed(abs >= wide ? 0 : 1));
  if (Math.round(abs) < 1e3) return `${sign}${Math.round(abs)}`;
  const thousands = scaled(1e3, 1e5);
  if (abs < 1e6 && thousands < 1e3) return `${sign}${thousands}k`;
  return `${sign}${scaled(1e6, 1e7)}M`;
}

// "2.4k" past a thousand, for a count in a narrow column (a group's "k of
// n" was cut to "2,417 of 2,4…"); its tip keeps the whole number.
export const shortCount = (value) =>
  Number.isFinite(value) && value >= 1000
    ? compactCount(value)
    : formatCount(value);

export function formatShare(value) {
  if (!Number.isFinite(value)) return "–";
  const pct = value * 100;
  if (pct > 0 && pct < 0.5) return "<1%";
  if (pct < 100 && pct > 99.5) return ">99%";
  return `${Math.round(pct)}%`;
}

// "+12" or "−8": points of a group's share against the whole run's.
export const pointsText = (delta) =>
  `${delta > 0 ? "+" : "−"}${Math.round(Math.abs(delta) * 100)}`;

/**
 * Each count's share of `total` in whole percents that add up to what the
 * counts cover together (100 when they are all of `total`): each is rounded
 * down, then the points still missing go to the largest remainders, a tie
 * to the larger count, then to the earlier one. Worked in whole numbers, so
 * a 705 / 295 split ties exactly and reads 71 / 29, never 71 / 30.
 */
export function wholePercents(counts, total) {
  const kept = counts.map((count) =>
    Number.isFinite(count) && count > 0 ? count : 0,
  );
  if (!Number.isFinite(total) || total <= 0) return kept.map(() => 0);
  const covered = kept.reduce((sum, count) => sum + count, 0);
  const rests = kept.map((count) => (count * 100) % total);
  const whole = kept.map((count, at) => (count * 100 - rests[at]) / total);
  let left =
    Math.round((covered * 100) / total) -
    whole.reduce((sum, percent) => sum + percent, 0);
  kept
    .map((count, at) => ({ count, at, rest: rests[at] }))
    .sort((a, b) => b.rest - a.rest || b.count - a.count || a.at - b.at)
    .forEach(({ at, rest }) => {
      if (left <= 0 || rest === 0) return;
      whole[at] += 1;
      left -= 1;
    });
  return whole;
}

/**
 * The shares of one whole as a legend shows them side by side, in whole
 * percents that add up (see `wholePercents`). A count that rounds to none
 * reads "<1%", and one that rounds to all while others have some ">99%".
 */
export function formatShares(counts, total) {
  return wholePercents(counts, total).map((percent, at) => {
    const count = counts[at];
    if (percent === 0 && count > 0) return "<1%";
    if (percent >= 100 && count < total) return ">99%";
    return `${percent}%`;
  });
}
