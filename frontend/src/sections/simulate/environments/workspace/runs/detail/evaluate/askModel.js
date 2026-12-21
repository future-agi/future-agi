import {
  ANSWER_TYPES,
  YES_NO_LABELS,
} from "src/sections/projects/LLMTracing/InstantEval/instantEvalPayloads";
import {
  ERROR_ANSWER,
  SKIPPED_ANSWER,
} from "src/sections/projects/LLMTracing/InstantEval/instantEvalAnswers";
import { formatElapsed } from "src/sections/projects/LLMTracing/InstantEval/page/askFormat";
import { fDateTime } from "src/utils/format-time";

import {
  CUT_OFF_CAUSES,
  RESULT_STATUS,
  RESULT_STATUS_LABEL,
} from "./resultStatus";

/*
  Words and numbers for one run's asks, worked out from the ask API's
  shapes (list summary, detail rows, check) without any request of their own.
*/

// What a question reads of each call: the backend's evidence kinds.
export const READS = [
  {
    value: "conversation",
    label: "Conversation",
    about: "What the caller and the agent said",
    kinds: ["transcript"],
  },
  {
    value: "conversation_tools",
    label: "Conversation and tool calls",
    about: "Adds each tool call and what it returned",
    kinds: ["transcript", "tool_calls"],
  },
  {
    value: "tools",
    label: "Tool calls only",
    about: "What the agent did in the world",
    kinds: ["tool_calls"],
  },
];

const sameKinds = (a = [], b = []) =>
  a.length === b.length && a.every((kind) => b.includes(kind));

/** The Reads choice an ask's kinds came from, or null for another mix. */
export const readsOfKinds = (kinds) =>
  READS.find((one) => sameKinds(one.kinds, kinds))?.value ?? null;

/** "Conversation", or the kinds as words for a mix the composer doesn't offer. */
export const readsLabelOfKinds = (kinds = []) =>
  READS.find((one) => sameKinds(one.kinds, kinds))?.label ??
  kinds.map((kind) => kind.replace(/_/g, " ")).join(", ");

// The tiles and legend name the two ways a trial can end without an answer.
export const GRADING_ERROR = "Grading error";
export const NOT_READ = "Not read";

/** A question's answers in order: Yes and No, or its categories. */
export const labelsOfQuestion = (question) =>
  question?.answer_type === ANSWER_TYPES.CATEGORY
    ? question.labels || []
    : YES_NO_LABELS;

/** The question in the shape dev's answerColor reads. */
export const answerItemOf = (question) => ({
  answerType: question?.answer_type,
  labels: labelsOfQuestion(question),
});

/** A row the system closed unread when it cut the ask off. */
export const cutOffRow = (row) =>
  row?.state === "infrastructure_error" && CUT_OFF_CAUSES.has(row?.cause);

/** A row nobody will read: stopped by the person, or cut off by the system. */
export const leftUnreadRow = (row) =>
  row?.state === "cancelled" || cutOffRow(row);

/**
 * One row's mark: its answer, the error marker (the judge or a lost worker
 * didn't answer), the skipped marker (nothing to read), or null while it
 * waits or after a Stop or a cut-off left it unread.
 */
export function markOfRow(row) {
  if (!row || cutOffRow(row)) return null;
  switch (row.state) {
    case "answered":
      return row.answer ?? null;
    case "grading_error":
    case "infrastructure_error":
      return ERROR_ANSWER;
    case "unmeasured":
    case "not_applicable":
      return SKIPPED_ANSWER;
    default:
      return null;
  }
}

/** The words a mark shows under. */
export const labelOfMark = (mark) =>
  mark === ERROR_ANSWER
    ? GRADING_ERROR
    : mark === SKIPPED_ANSWER
      ? NOT_READ
      : mark;

/**
 * One question's counts, from the ask's own counts: every requested trial is
 * in exactly one of answered, errors, notRead, cancelled, pending or gone.
 * The server counts rows it closed unread on a cut-off as infrastructure
 * errors; given the question's rows, those count as left unread, as after a
 * Stop.
 */
export function tallyOf(counts = {}, rows = []) {
  const n = (key) => Number(counts[key]) || 0;
  const requested = n("requested");
  const answered = n("answered");
  const cutOff = Math.min(
    n("infrastructure_error"),
    rows.filter(cutOffRow).length,
  );
  const errors = n("grading_error") + n("infrastructure_error") - cutOff;
  const notRead = n("unmeasured") + n("not_applicable");
  const gone = n("calls_gone");
  return {
    requested,
    answered,
    errors,
    notRead,
    cancelled: n("cancelled") + cutOff,
    pending: n("pending"),
    gone,
    // Trials read so far (an answer or a grading error).
    done: answered + errors,
    // Trials there was something to read in.
    toRead: Math.max(0, requested - notRead - gone),
    labels: counts.rate?.labels || {},
  };
}

/** "44 evaluated of 54 requested · 7 not read · 3 grading errors" */
export const denominatorLine = ({
  evaluated,
  requested,
  notRead = 0,
  errors = 0,
  cancelled = 0,
  gone = 0,
}) =>
  [
    `${evaluated} evaluated of ${requested} requested`,
    notRead ? `${notRead} not read` : null,
    errors ? `${errors} grading ${errors === 1 ? "error" : "errors"}` : null,
    cancelled ? `${cancelled} left unread` : null,
    gone ? `${gone} deleted since` : null,
  ]
    .filter(Boolean)
    .join(" · ");

/** "about 0.33 credits", or null when no price is known. */
export function creditsLabel(credits) {
  if (credits == null || Number.isNaN(Number(credits))) return null;
  const value = Number(credits);
  const shown = value >= 10 ? Math.round(value) : Math.round(value * 100) / 100;
  return `about ${shown} ${shown === 1 ? "credit" : "credits"}`;
}

/** "EVR-506J": the short id a result is known by; the full id is its title. */
export const resultIdOf = (id) =>
  id ? `EVR-${String(id).replace(/-/g, "").slice(0, 4).toUpperCase()}` : "";

/** "30 Nov, 14:50" */
export const whenOf = (value) => fDateTime(value, "d MMM, HH:mm");

/** A result's name in the rail: its first question. */
export const askTitleOf = (ask) => ask?.questions?.[0]?.name || "Question";

/** "All trials", or the scope the person named when it launched. */
export const askScopeLabelOf = (ask) =>
  ask?.note ||
  (ask?.selection_kind === "calls" ? "Selected trials" : "All trials");

// A call the run's table names "<scenario> · Trial <n>".
const TRIAL_SPLIT = " · Trial ";
export const scenarioOfCallName = (name = "") =>
  String(name).split(TRIAL_SPLIT)[0] || "Untitled scenario";
export const trialOfCallName = (name = "") => {
  const at = String(name).lastIndexOf(TRIAL_SPLIT);
  return at >= 0 ? `Trial ${String(name).slice(at + TRIAL_SPLIT.length)}` : "";
};

/**
 * How long an ask took: from its start to the last row it finished, or null
 * while nothing has finished.
 */
export function elapsedMsOf(ask) {
  const start = Date.parse(ask?.created_at);
  if (Number.isNaN(start)) return null;
  const ends = (ask?.results || [])
    .map((row) => Date.parse(row.finished_at))
    .filter((at) => !Number.isNaN(at));
  if (!ends.length) return null;
  return Math.max(0, Math.max(...ends) - start);
}

/** The run's own task-check outcome for a call, in the buckets the table counts. */
export const OUTCOME_LABEL = {
  passed: "passed",
  failed: "failed",
  unmeasured: "not counted",
  error: "errored",
};
export const outcomeOfCall = (call) =>
  call && OUTCOME_LABEL[call.status] ? call.status : "unmeasured";

/** The status line under the question tabs. */
export function statusLineOf(status, tally, elapsedMs) {
  if (status === RESULT_STATUS.ANSWERING)
    return `Answering… ${tally.done} of ${tally.toRead} trials`;
  if (status === RESULT_STATUS.FAILED)
    return `Couldn't grade any of ${tally.done} trials`;
  if (status === RESULT_STATUS.COMPLETED)
    return `${RESULT_STATUS_LABEL.completed} · ${tally.done} trials read${
      elapsedMs != null ? ` in ${formatElapsed(elapsedMs)}` : ""
    }`;
  return `${RESULT_STATUS_LABEL[status]} · ${tally.done} of ${tally.toRead} trials read`;
}

// Which trials an ask reads.
export const SCOPES = [
  { value: "all", label: "All trials" },
  { value: "failed", label: "Failed trials" },
  { value: "passed", label: "Passed trials" },
];

// The calls ticked in the run's table and handed to the Evaluate tab. Its label
// is the note the ask is saved with, which askScopeLabelOf then shows.
export const SELECTED_SCOPE = { value: "selected", label: "Selected trials" };

// What a question or an evaluation can read of a call (the backend's evidence
// kinds), by the one name the Evaluate tab gives each, and why a call's part was
// not captured (its causes).
export const KIND_LABEL = {
  transcript: "Conversation",
  scenario: "Caller's goal",
  agent_instructions: "Agent instructions",
  tool_calls: "Tool calls",
  check_results: "Check results",
  world_state_start: "World at the start",
  world_changes: "World changes",
  world_state_end: "World at the end",
  agent_traces: "Agent traces",
};
export const CAUSE_LABEL = {
  level_forbids: "not kept at this run's record level",
  not_uploaded: "never uploaded",
  no_record: "no record",
  world_not_recorded: "world not recorded",
  start_not_sealed: "start not sealed",
  no_whole_instructions: "instructions not kept whole",
  no_longer_kept: "no longer kept",
  not_readable_yet: "not readable yet",
  too_large: "too large to read",
};
const words = (value) => String(value || "").replace(/_/g, " ");

/**
 * Explanation for a trial that was not read or left unread, built from the
 * row's state and cause.
 */
export function whyOfUnreadRow(row) {
  if (!row) return "";
  if (leftUnreadRow(row)) {
    return "Left unread: the ask stopped before this trial was read.";
  }
  const cause = row.cause;
  if (row.state === "not_applicable") {
    if (cause) {
      const part = KIND_LABEL[cause] || words(cause);
      return `${part} is not part of this kind of call.`;
    }
    return "Not part of this kind of call.";
  }
  if (cause === "too_large") return "Too large to read.";
  if (cause === "calls_gone") return "This call was deleted.";
  if (cause === "not_found") return "This call is no longer in this workspace.";
  if (cause === "input_missing") {
    return "An input the question reads is missing.";
  }
  if (cause && CAUSE_LABEL[cause]) {
    return `Not captured: ${CAUSE_LABEL[cause]}.`;
  }
  return "This trial could not be read.";
}

/** Each part a check found missing: the part, why, and on how many trials. */
export function missingPartsOf(checked) {
  return Object.entries(checked?.by_kind || {}).flatMap(([kind, row]) => [
    ...Object.entries(row?.not_captured || {})
      .filter(([, n]) => n > 0)
      .map(([cause, n]) => ({
        key: `${kind}-${cause}`,
        part: KIND_LABEL[kind] || words(kind),
        why: CAUSE_LABEL[cause] || words(cause),
        n,
        trials: Array.isArray(row?.trials_by_cause?.[cause])
          ? row.trials_by_cause[cause]
          : [],
      })),
    ...(row?.not_applicable > 0
      ? [
          {
            key: `${kind}-not-applicable`,
            part: KIND_LABEL[kind] || words(kind),
            why: "not part of this kind of call",
            n: row.not_applicable,
            trials: Array.isArray(row?.not_applicable_trials)
              ? row.not_applicable_trials
              : [],
          },
        ]
      : []),
  ]);
}
