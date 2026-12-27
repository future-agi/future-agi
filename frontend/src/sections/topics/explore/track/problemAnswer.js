import { isFailure } from "src/sections/projects/LLMTracing/InstantEval/instantEvalAnswers";

// Which answer of a yes/no Ask question is the problem one, for Track as
// topic: only that answer becomes a topic. The design keeps it per question
// (ask.js badOf: "no" unless the question says otherwise); here it is the
// answer in focus, else the one the run's origin names ("Yes" to "Did this
// trace fail?"), else the one the question's own words point to.

// A question asking whether something went wrong ("Did the agent say the
// refund was done while the tool said pending?") has "Yes" for its problem
// answer; one asking whether it went right ("Did the assistant resolve the
// issue?") has "No".
// Only words that leave no doubt: "without", "escalate" or "repeat" can sit
// in a question about what went right ("Did it resolve without
// escalating?"), so they decide nothing and "No" stays the problem.
const ASKS_WHAT_WENT_WRONG =
  /\b(fail(?:s|ed|ing|ure)?|wrong|incorrect(?:ly)?|hallucinat\w*|mislead\w*|frustrated|angry|complain\w*|refus\w*|ignor(?:e|ed|ing)|contradict\w*|unresolved|unhelpful|gave up|give up|stuck|confused|while the tool)\b/i;

const ASKS_WHAT_WENT_RIGHT =
  /\b(resolv(?:e|ed|es|ing)|solved?|correct(?:ly)?|helpful|successful(?:ly)?|agent avoid|(?:get|do) this right|handle this well)\b/i;

// What a question is about is not what it asks: a topic's eval names the
// topic in “ ” ("Did the agent avoid “the tool failed” …?") and ends with
// its pass rule. Neither says which answer is the bad one.
const ABOUT = /“[^”]*”|\bIt passes when:[\s\S]*$/g;

/** Whether a question ends with a pass rule, as a topic's eval writes it. */
export const hasPassRule = (question) =>
  String(question ?? "").includes(" It passes when: ");

const YES_NO = new Set(["Yes", "No"]);

/** The problem answer a yes/no question's own words point to, or null. */
export function problemInWords(question) {
  const asks = String(question ?? "").replace(ABOUT, " ");
  if (ASKS_WHAT_WENT_WRONG.test(asks)) return "Yes";
  return ASKS_WHAT_WENT_RIGHT.test(asks) ? "No" : null;
}

/**
 * "Yes" or "No": the problem answer of a yes/no question, from the answer
 * in focus, the origin's problem answer, or the question's words.
 */
export function problemAnswer({ focus = null, origin = null, question = "" }) {
  if (focus && !isFailure(focus)) return String(focus);
  if (YES_NO.has(origin)) return origin;
  return problemInWords(question) ?? "No";
}
