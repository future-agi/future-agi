import { askBody } from "src/api/simulate-environments/runAsks";

/*
  Use an evaluation: which evaluations the picker lists, which part of a trial
  each input of one reads, and the request that launches it. Pure functions of
  the API's shapes; no request of their own.
*/

// The parts of a trial an input can read: every evidence kind but the recording,
// the rule a typed question has. Each value is exactly one kind: an evaluation's
// input reads one part, so it cannot read the conversation and the tool calls
// together (a typed question can, through askModel.READS).
export const EVAL_READS = [
  {
    value: "transcript",
    label: "Conversation",
    about: "What the caller and the agent said",
  },
  {
    value: "tool_calls",
    label: "Tool calls",
    about: "What the agent did in the world",
  },
  {
    value: "agent_instructions",
    label: "Agent instructions",
    about: "What the agent was told to do",
  },
  {
    value: "scenario",
    label: "Caller's goal",
    about: "The situation the caller was given",
  },
  {
    value: "world_changes",
    label: "World changes",
    about: "What the agent changed in the world",
  },
  {
    value: "world_state_start",
    label: "World at the start",
    about: "The world as the trial began",
  },
  {
    value: "world_state_end",
    label: "World at the end",
    about: "The world as the trial ended",
  },
  {
    value: "check_results",
    label: "Check results",
    about: "What the run's task checks found",
  },
  {
    value: "agent_traces",
    label: "Agent traces",
    about: "The agent's own steps, as traced",
  },
];

/** A kind's label, or the kind in words when the screen has none for it. */
const readLabelOf = (read) =>
  EVAL_READS.find((one) => one.value === read)?.label ??
  String(read).replace(/_/g, " ");

/** The evaluation's inputs, as the ask's listing gives them. */
export const inputsOf = (evaluation) => evaluation?.inputs ?? [];

/**
 * The read an input starts on: the kind the server proposes for it, or ""
 * when it proposes none (the person must choose, so Evaluate never starts on
 * a guess).
 */
export const defaultReadOf = (input) =>
  EVAL_READS.some((one) => one.value === input?.kind) ? input.kind : "";

/**
 * The picker's two groups from the ask's listing, in its order (the applied
 * ones come first): those applied to the run's environment, which carry its
 * config id, and the others. Each gets the key the picker holds it by.
 */
export function evaluationGroupsOf(evaluations = []) {
  const keyed = (evaluations || []).map((one) => ({
    ...one,
    group: one.eval_config_id ? "applied" : "platform",
    key: one.eval_config_id
      ? `applied:${one.eval_config_id}`
      : `platform:${one.name}`,
  }));
  return {
    applied: keyed.filter((one) => one.group === "applied"),
    platform: keyed.filter((one) => one.group === "platform"),
  };
}

/**
 * Each input's chosen read: the person's pick, else its default, "" when
 * neither. `picked` is { [inputKey]: read }.
 */
export const mappingOf = (evaluation, picked = {}) =>
  Object.fromEntries(
    inputsOf(evaluation).map((input) => [
      input.key,
      picked[input.key] || defaultReadOf(input),
    ]),
  );

/** True when every input has a read the check understands. */
export const isMapped = (mapping) => {
  const values = Object.values(mapping || {});
  return (
    values.length > 0 &&
    values.every((read) => EVAL_READS.some((one) => one.value === read))
  );
};

/** The evidence kinds a mapping reads, each once, in the order met. */
export const kindsOfMapping = (mapping) => [
  ...new Set(Object.values(mapping || {}).filter(Boolean)),
];

/** "Output: Conversation · Expected: Caller's goal" */
export const mappingLabelOf = (evaluation, mapping = {}) =>
  inputsOf(evaluation)
    .map((input) =>
      mapping[input.key]
        ? `${input.label}: ${readLabelOf(mapping[input.key])}`
        : null,
    )
    .filter(Boolean)
    .join(" · ");

/**
 * What a saved result's mapping read, by kind, from the mapping alone:
 * "output: Conversation · expected: Caller's goal".
 */
export const mappingSummaryOf = (mapping = {}) =>
  Object.entries(mapping)
    .map(([key, read]) => `${key.replace(/_/g, " ")}: ${readLabelOf(read)}`)
    .join(" · ");

/** Whether a saved ask scored its trials with an evaluation. */
export const evaluationOfAsk = (ask) =>
  ask?.questions?.[0]?.configured_eval ?? null;

/**
 * The request body for a check or a launch of an evaluation. The selection is
 * the ask's own. The one "question" is the evaluation: `configured_eval` names
 * it (its name, and its config id when the environment has applied it),
 * `mapping` says which evidence kind fills each of its inputs. The mapping is
 * the one source of an evaluation's kinds, so no `kinds` list is sent for it.
 */
export function evaluationAskBody(selection, evaluation, mapping) {
  const { selection: chosen } = askBody(selection, []);
  return {
    selection: chosen,
    questions: [
      {
        configured_eval: {
          name: evaluation.name,
          ...(evaluation.eval_config_id
            ? { eval_config_id: evaluation.eval_config_id }
            : {}),
        },
        mapping,
      },
    ],
  };
}

// "0: mapping: " and the like: the question's index and the field's path that
// lead each clause of a field error.
const FIELD_PATH = /^(?:\w+: )+/;

/**
 * What to tell the person about a check or a launch that failed. A field error
 * (400, `validation_error`) carries "questions: <index>: <field>: <sentence>";
 * the person is told the sentence, once, without the path. A coded refusal
 * already says why in its message.
 */
export function failureTextOf(failure, fallback = "") {
  const fields =
    failure?.type === "validation_error" ? failure?.details?.questions : null;
  if (Array.isArray(fields)) {
    const sentences = fields
      .flatMap((entry) => String(entry).split("; "))
      .map((clause) => clause.replace(FIELD_PATH, "").trim())
      .filter(Boolean);
    if (sentences.length) return [...new Set(sentences)].join(" ");
  }
  return failure?.message || fallback;
}
