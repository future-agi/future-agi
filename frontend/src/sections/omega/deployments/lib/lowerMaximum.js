// Every replica keeps its conversations and runs on its own storage. A lower
// maximum switches replicas off, and what they keep cannot be opened until the
// maximum is raised again. Asked to (`keepConversations`), the server refuses
// such a change and says how many there are, so the page can ask first.

export const holdsConversations = (error) =>
  error?.status === 409 && error.code === "replicas_hold_conversations";

/** An older server does not know the question and refuses the whole request. */
export const cannotBeAsked = (error) =>
  error?.status === 400 && error.code === "validation";

const isCount = (value) => Number.isSafeInteger(value) && value >= 0;

const counted = (n, one) =>
  n ? `${n.toLocaleString("en-US")} ${one}${n === 1 ? "" : "s"}` : "";

/**
 * What is out of reach until the maximum is raised again; "" when nothing is.
 * The server counts what was started through the public address, and goes on
 * counting what was deleted since.
 */
function storedSentence({ conversations, runs }, from, to) {
  const known = isCount(conversations) && isCount(runs);
  if (known && conversations + runs === 0) return "";
  const started = [counted(conversations, "conversation"), counted(runs, "run")]
    .filter(Boolean)
    .join(" and ");
  const were = conversations + runs === 1 ? "was" : "were";
  const what = known
    ? `At least ${started} ${were} started on replicas that will be switched off, deleted ones included.`
    : "Conversations and runs may be stored on replicas that will be switched off.";
  return `${what} What is stored there cannot be opened while the maximum is ${to}. Nothing is deleted: set the maximum back to ${from} to open it again.`;
}

/** What does not come back: `calls` is null when the server cannot tell. */
function callsSentence({ calls }) {
  if (calls === null)
    return "Calls that are being answered there now can be cut off.";
  if (!isCount(calls) || calls === 0) return "";
  return `${counted(calls, "call")} ${calls === 1 ? "is" : "are"} being answered there now and can be cut off.`;
}

/**
 * The question for a maximum of `to` instead of `from`. `detail` holds the
 * server's numbers for the replicas that would be switched off:
 * `{ conversations, runs, calls }`, null for what it does not know.
 */
export function lowerMaximumQuestion({ name, from, to, detail }) {
  const numbers = detail ?? {};
  const stored = storedSentence(numbers, from, to);
  const calls = callsSentence(numbers);
  const off = `Replicas above ${to} will be switched off.`;
  return {
    title: `Lower the maximum of ${name} to ${to} ${to === 1 ? "replica" : "replicas"}?`,
    description: [stored || off, calls].filter(Boolean).join(" "),
  };
}
