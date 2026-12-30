import { buildJevMapping } from "src/sections/evals/utils/jevMapping";

export const INSTANT_EVAL_TAG = "instant-eval";
export const INSTANT_EVAL_MODEL = "jev-latest";
export const YES_NO_LABELS = ["Yes", "No"];
export const MAX_QUESTION_LENGTH = 2000;
export const MAX_CATEGORIES = 10;
export const MAX_QUESTIONS = 5;

// The question becomes part of the Jev template source, so template syntax
// in it would be read as variables or Jinja tags. Same marks as
// futureagi/simulate/services/ask_engine.py: TEMPLATE_MARKS.
const TEMPLATE_SYNTAX = /\{\{|\}\}|\{%|%\}|\{#|#\}/;

export const ANSWER_TYPES = {
  YES_NO: "yes_no",
  CATEGORY: "category",
};

// What Jev reads from each row: each choice names the template variables its
// instructions use and the eval mapping that fills them. Traces and spans
// resolve input/output on the trace or the span itself; trace_tree is
// every span of the trace as an indented outline (kind, name, model, latency,
// errors, clipped input/output). A session's transcript is its user and
// assistant messages only; transcript_full adds every turn's tool calls,
// their results and errors, and is what a session is read as by default:
// read without them, "was it resolved?" is answered Yes where a tool failed.
export const READS = {
  input_output: {
    label: "Input and output",
    hint: "The trace's input and its final output",
    variables: ["input", "output"],
    mapping: { input: "input", output: "output" },
  },
  // The variable can't be called `trace`: the trace eval runner drops a
  // kwarg of that name and Jev reports it missing.
  trace_tree: {
    label: "The whole trace",
    hint: "Every span: LLM calls, tool calls and results, retrieval, errors",
    variables: ["whole_trace"],
    mapping: { whole_trace: "trace_tree" },
  },
  input: {
    label: "Input only",
    hint: "The trace's input",
    variables: ["input"],
    mapping: { input: "input" },
  },
  output: {
    label: "Output only",
    hint: "The trace's final output",
    variables: ["output"],
    mapping: { output: "output" },
  },
  transcript: {
    label: "The conversation only",
    hint: "User and assistant messages, without tool calls or their results",
    variables: ["transcript"],
    mapping: { transcript: "transcript" },
  },
  transcript_full: {
    label: "The whole session",
    hint: "Every turn with its tool calls, their results and errors",
    variables: ["conversation"],
    mapping: { conversation: "transcript_full" },
  },
};

// A span is read on its own: the same fields, worded for one span.
const SPAN_READS = {
  input_output: {
    label: "Span input and output",
    hint: "This span's own input and output",
  },
  input: { label: "Input only", hint: "This span's own input" },
  output: { label: "Output only", hint: "This span's own output" },
};

// The choices each view offers, the first being the default.
export const UNIT_READS = {
  traces: ["input_output", "trace_tree", "input", "output"],
  spans: ["input_output", "input", "output"],
  sessions: ["transcript_full", "transcript"],
  users: ["transcript_full", "transcript"],
};

export const readsFor = (unit) => UNIT_READS[unit] || UNIT_READS.traces;

// The kinds of project whose reads are worded in their own terms.
export const PROJECT_KINDS = { VOICE: "voice" };

// A voice project's calls are traces: the same reads, named for a call. Only
// reads whose payload is what the words say are renamed. The trace tree is
// each step's input and output, which needn't hold the call's transcript, so
// it is the call's steps, not the whole call.
const VOICE_READS = {
  trace_tree: {
    label: "The call's steps",
    hint: "Every step of the call: LLM calls, tool calls and results, errors",
  },
  transcript: {
    label: "The transcript only",
    hint: "What the caller and the agent said, without tool calls",
  },
};

// The Insights hub's words for what Jev reads, as the design names them for
// the project's own unit ("session", "run" or "call"): a session's messages,
// an agent run's whole trace tree or its task and final answer, and a voice
// call read whole (its trace tree: every turn's steps). A call's own input
// and output keep plain words: they needn't be its transcript. A voice
// project's sessions keep the voice words above.
const HUB_READS = {
  session: {
    transcript: {
      label: "Only the messages",
      hint: "What the user and the assistant said, without tool calls",
    },
  },
  run: {
    trace_tree: {
      label: "The whole run (trace tree)",
      hint: "Every step with its tool calls, file edits, commands and their output",
    },
    input_output: {
      label: "Only the task and the final answer",
      hint: "What was asked and what the agent said at the end",
    },
  },
  call: {
    trace_tree: {
      label: "The whole call",
      hint: "Every step of the call: each turn with its tool calls, their results and errors",
    },
    input_output: {
      label: "The call's input and output",
      hint: "What the call started with and its final output",
    },
  },
};
// The reads the hub offers an agent's runs and a voice project's calls, the
// whole run or call first.
export const HUB_RUN_READS = ["trace_tree", "input_output"];

/**
 * What a read choice is called and says: `{label, hint, …}`. `kind` is the
 * project's kind (voice); `hubWord` the hub's word for the project's unit
 * ("session", "run" or "call"), only inside the hub.
 */
export const readOption = (unit, reads, kind, hubWord) => {
  const base = READS[reads] || READS.input_output;
  const own =
    unit === "spans" && SPAN_READS[reads]
      ? { ...base, ...SPAN_READS[reads] }
      : base;
  // In the hub a voice project's calls take the design's words.
  if (hubWord === "call" && unit === "traces" && HUB_READS.call[reads])
    return { ...own, ...HUB_READS.call[reads] };
  if (kind === PROJECT_KINDS.VOICE && unit !== "spans" && VOICE_READS[reads])
    return { ...own, ...VOICE_READS[reads] };
  if (unit === "spans" || !hubWord) return own;
  const words = HUB_READS[hubWord]?.[reads] || HUB_READS.session[reads];
  return words ? { ...own, ...words } : own;
};

const VARIABLE_LABELS = {
  traces: { input: "Trace input", output: "Trace output" },
  spans: { input: "Span input", output: "Span output" },
};
const SHARED_VARIABLE_LABELS = {
  whole_trace: "Trace",
  transcript: "Conversation",
  conversation: "Conversation",
};

const variableLabel = (variable, unit) =>
  VARIABLE_LABELS[unit]?.[variable] ||
  SHARED_VARIABLE_LABELS[variable] ||
  VARIABLE_LABELS.traces[variable] ||
  variable;

export const cleanCategories = (categories = []) => {
  const seen = new Set();
  return categories
    .map((category) => (typeof category === "string" ? category.trim() : ""))
    .filter((category) => {
      const key = category.toLowerCase();
      if (!category || seen.has(key)) return false;
      seen.add(key);
      return true;
    });
};

export const answerLabels = ({ answerType, categories }) =>
  answerType === ANSWER_TYPES.CATEGORY
    ? cleanCategories(categories)
    : YES_NO_LABELS;

// Category definitions are Jev's decision rule for each label (sent as the
// choice criteria). Labels without one are left for Jev to read literally.
export const MAX_DEFINITION_LENGTH = 2000;

export const readDefinition = (definitions, label) => {
  if (!definitions || typeof definitions !== "object") return "";
  if (!Object.prototype.hasOwnProperty.call(definitions, label)) return "";
  const value = definitions[label];
  return value == null ? "" : `${value}`;
};

export const cleanDefinitions = (definitions = {}, labels = []) =>
  Object.fromEntries(
    labels
      .map((label) => [
        label,
        readDefinition(definitions, label)
          .trim()
          .slice(0, MAX_DEFINITION_LENGTH),
      ])
      .filter(([, definition]) => definition),
  );

// Drafts in one run share their unit and read mode. Match their remaining
// evaluator inputs just as saved-question reuse does, keeping the first draft.
export function uniqueQuestionDrafts(questions) {
  const seen = new Set();
  return questions.filter((question) => {
    const text = question.question.trim();
    // Empty editors still need their usual validation.
    if (!text) return true;
    const labels = answerLabels(question);
    const definitions = cleanDefinitions(question.definitions, labels);
    const key = JSON.stringify([
      text.toLowerCase(),
      question.answerType,
      labels,
      labels.map((label) => readDefinition(definitions, label)),
    ]);
    if (seen.has(key)) return false;
    seen.add(key);
    return true;
  });
}

export function validateInstantEval(
  { question, answerType, categories },
  noun = "trace",
) {
  const text = (question || "").trim();
  if (!text) return `Write the question Jev should answer for each ${noun}.`;
  if (text.length > MAX_QUESTION_LENGTH)
    return `Keep the question under ${MAX_QUESTION_LENGTH} characters.`;
  if (TEMPLATE_SYNTAX.test(text))
    return "A question can't contain {{ }}, {% %} or {# #}.";
  if (answerType === ANSWER_TYPES.CATEGORY) {
    const labels = cleanCategories(categories);
    if (labels.length < 2) return "Add at least two categories.";
    if (labels.length > MAX_CATEGORIES)
      return `Use at most ${MAX_CATEGORIES} categories.`;
    if (labels.some((label) => label.startsWith("__")))
      return "Category names can't start with two underscores.";
    if (labels.some((label) => label.length > 200))
      return "Keep each category under 200 characters.";
  }
  return null;
}

// Template names allow only lowercase letters, numbers, "-" and "_", and are
// unique per workspace, so a time suffix keeps repeated questions distinct.
export function evaluatorName(question, now = new Date()) {
  const slug = question
    .toLowerCase()
    .normalize("NFKD")
    .replace(/[^a-z0-9]+/g, " ")
    .trim()
    .split(/\s+/)
    .filter(Boolean)
    .slice(0, 8)
    .join("-");
  const stamp = now.toISOString().replace(/\D/g, "").slice(4, 14);
  return `${slug || "instant-eval"}-${stamp}`.slice(0, 255);
}

export function buildInstructions(question, reads, unit = "traces") {
  const variables = (READS[reads] || READS.input_output).variables;
  const context = variables
    .map((variable) => `${variableLabel(variable, unit)}:\n{{${variable}}}`)
    .join("\n\n");
  return `${question.trim()}\n\n${context}`;
}

// Yes/No questions are a two-label choice so results read "Yes" / "No" in the
// grid and filters, rather than Passed/Failed. "Yes" scores 1, so the saved
// evaluator's pass rate is the share of traces where the answer was yes.
export function buildTemplatePayload({
  question,
  answerType,
  categories,
  definitions,
  reads,
  unit,
  now,
}) {
  const labels = answerLabels({ answerType, categories });
  // Categories carry no pass/fail meaning, so each scores 1.
  const choiceScores = Object.fromEntries(
    labels.map((label) => [
      label,
      answerType === ANSWER_TYPES.CATEGORY || label === "Yes" ? 1 : 0,
    ]),
  );
  return {
    name: evaluatorName(question, now),
    eval_type: "llm",
    instructions: buildInstructions(question, reads, unit),
    model: INSTANT_EVAL_MODEL,
    output_type: "deterministic",
    choice_scores: choiceScores,
    pass_threshold: 0.5,
    multi_choice: false,
    description: question.trim(),
    tags: [INSTANT_EVAL_TAG],
    template_format: "mustache",
    jev_mapping: buildJevMapping("deterministic", choiceScores, {
      choice: { descriptions: cleanDefinitions(definitions, labels) },
    }),
  };
}

// Template variable -> the row field the backend resolves for it.
export const buildEvalMapping = (reads) => ({
  ...(READS[reads] || READS.input_output).mapping,
});
