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

// What an input's own `source` (the eval table's piece of a call) reads by
// default. A source with no entry (the recording) has no default: the person
// must choose, so Evaluate never starts on a guess.
const DEFAULT_READ_BY_SOURCE = {
  transcript: "transcript",
  agent_prompt: "agent_instructions",
  "scenario_columns.situation.value": "scenario",
  tool_calls: "tool_calls",
  world_changes: "world_changes",
  world_state_end: "world_state_end",
};

/** The evaluation's inputs: its `inputs` as sent, or one per required key. */
export function inputsOf(evaluation) {
  if (Array.isArray(evaluation?.inputs) && evaluation.inputs.length)
    return evaluation.inputs;
  return (evaluation?.required_keys || []).map((key) => ({
    key,
    source: key,
    label: key.replace(/_/g, " "),
  }));
}

/** The read an input starts on, or "" when nothing fills it by default. */
export const defaultReadOf = (input) =>
  DEFAULT_READ_BY_SOURCE[input?.source] ||
  DEFAULT_READ_BY_SOURCE[input?.key] ||
  "";

/** The key the picker holds an evaluation by (the applied ones have an id). */
export const evalKeyOf = (evaluation, group) =>
  `${group}:${evaluation.id || evaluation.name}`;

/**
 * The picker's two lists: those applied to the environment and the platform
 * ones not already applied, each with its picker key. Applied ones the
 * environment can't run (`runnable: false`) are left out.
 */
export function offeredEvaluationsOf(applied = [], available = []) {
  const mine = applied
    .filter((one) => one.runnable !== false)
    .map((one) => ({
      ...one,
      group: "applied",
      key: evalKeyOf(one, "applied"),
    }));
  const names = new Set(mine.map((one) => one.name));
  const platform = available
    .filter((one) => !names.has(one.name))
    .map((one) => ({
      ...one,
      group: "platform",
      key: evalKeyOf(one, "platform"),
    }));
  return { applied: mine, platform };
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
          ...(evaluation.id ? { eval_config_id: evaluation.id } : {}),
        },
        mapping,
      },
    ],
  };
}
