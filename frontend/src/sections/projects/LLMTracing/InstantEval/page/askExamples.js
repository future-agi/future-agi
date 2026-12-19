import { ANSWER_TYPES, answerLabels } from "../instantEvalPayloads";

// Questions worth asking each kind of row, offered on an empty composer.
// `problemAnswer` names the answer you want less of, where one clearly is.
export const EXAMPLES = {
  traces: [
    {
      question:
        "Did the agent promise a refund without checking the order first?",
      answerType: ANSWER_TYPES.YES_NO,
      problemAnswer: "Yes",
    },
    {
      question: "Is the customer frustrated or upset?",
      answerType: ANSWER_TYPES.YES_NO,
      problemAnswer: "Yes",
    },
    {
      question: "What is the customer contacting support about?",
      answerType: ANSWER_TYPES.CATEGORY,
      categories: [
        "Refund",
        "Shipping",
        "Product question",
        "Account",
        "Other",
      ],
    },
  ],
  spans: [
    {
      question: "Did the model follow the system prompt?",
      answerType: ANSWER_TYPES.YES_NO,
      problemAnswer: "No",
    },
    {
      question: "Does the output make a claim the input doesn't support?",
      answerType: ANSWER_TYPES.YES_NO,
      problemAnswer: "Yes",
    },
    {
      question: "What kind of step is this?",
      answerType: ANSWER_TYPES.CATEGORY,
      categories: ["Planning", "Tool call", "Retrieval", "Answer", "Other"],
    },
  ],
  sessions: [
    {
      question: "Did the customer get what they came for?",
      answerType: ANSWER_TYPES.YES_NO,
      problemAnswer: "No",
    },
    {
      question: "Did the customer have to repeat themselves?",
      answerType: ANSWER_TYPES.YES_NO,
      problemAnswer: "Yes",
    },
    {
      question: "How did the conversation end?",
      answerType: ANSWER_TYPES.CATEGORY,
      categories: ["Resolved", "Handed to a human", "Abandoned", "Unclear"],
      problemAnswer: "Abandoned",
    },
  ],
  users: [
    {
      question: "Did the customer get what they came for?",
      answerType: ANSWER_TYPES.YES_NO,
      problemAnswer: "No",
    },
    {
      question: "Did the customer ask to speak to a human?",
      answerType: ANSWER_TYPES.YES_NO,
      problemAnswer: "Yes",
    },
    {
      question: "What did the customer come for?",
      answerType: ANSWER_TYPES.CATEGORY,
      categories: [
        "Order status",
        "Returns and refunds",
        "Product advice",
        "Account",
        "Other",
      ],
    },
  ],
};

// The hub's examples for the traces of a project of its own kind: an
// agent's runs and a voice project's calls, where the unit's support
// questions would read wrong (a refund question for a coding agent).
export const KIND_EXAMPLES = {
  run: [
    {
      question: "Did the agent finish the task it was given?",
      answerType: ANSWER_TYPES.YES_NO,
      problemAnswer: "No",
    },
    {
      question: "Did the agent run a command that failed and carry on?",
      answerType: ANSWER_TYPES.YES_NO,
      problemAnswer: "Yes",
    },
    {
      question: "What kind of task was it?",
      answerType: ANSWER_TYPES.CATEGORY,
      // The design's labels for an agent's runs and a voice project's calls.
      categories: [
        "Fix or debug",
        "New feature",
        "Refactor",
        "Tests",
        "Something else",
      ],
    },
  ],
  call: [
    {
      question: "Did the agent confirm the date back to the caller?",
      answerType: ANSWER_TYPES.YES_NO,
      problemAnswer: "No",
    },
    {
      question: "Did the caller ask for a person?",
      answerType: ANSWER_TYPES.YES_NO,
      problemAnswer: "Yes",
    },
    {
      question: "Why did the caller call?",
      answerType: ANSWER_TYPES.CATEGORY,
      categories: [
        "Appointments",
        "Prescriptions",
        "Billing and insurance",
        "Clinic info",
        "Something else",
      ],
    },
  ],
};

/**
 * The examples offered for a unit: a project's own kind's for its traces
 * in the hub (`unitWord` "run" or "call"), else the unit's.
 */
export const examplesFor = (unit, unitWord) =>
  (unit === "traces" && KIND_EXAMPLES[unitWord]) ||
  EXAMPLES[unit] ||
  EXAMPLES.traces;

/** The labels a new Categories question starts from, for this unit. */
export const presetLabels = (unit, unitWord) =>
  examplesFor(unit, unitWord).find(
    (example) => example.answerType === ANSWER_TYPES.CATEGORY,
  )?.categories || [];

const wording = (text) =>
  typeof text === "string"
    ? text.trim().replace(/\s+/g, " ").toLowerCase()
    : "";

const sameLabels = (a, b) =>
  a.length === b.length && a.every((label, index) => label === b[index]);

const NAMED = [...Object.values(EXAMPLES), ...Object.values(KIND_EXAMPLES)]
  .flat()
  .filter((example) => example.problemAnswer);

/**
 * The answer you want less of for an example question asked as offered: the
 * same wording (whatever its case or spacing) in any of `texts`, with the
 * same answers (`labels`). Any other question names none.
 */
export function exampleProblemAnswer(texts = [], labels = []) {
  const asked = new Set(texts.map(wording).filter(Boolean));
  if (!asked.size || !Array.isArray(labels)) return null;
  const match = NAMED.find(
    (example) =>
      asked.has(wording(example.question)) &&
      sameLabels(answerLabels(example), labels),
  );
  return match && labels.includes(match.problemAnswer)
    ? match.problemAnswer
    : null;
}
