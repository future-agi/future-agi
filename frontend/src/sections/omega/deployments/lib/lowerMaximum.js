import { isGrandfatheredReplicaCap } from "./scalingTracing";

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

/** Whether the server could count what is stored; it says null when not. */
const isCounted = ({ conversations, runs }) =>
  isCount(conversations) && isCount(runs);

const counted = (n, one) =>
  n ? `${n.toLocaleString("en-US")} ${one}${n === 1 ? "" : "s"}` : "";

const replicas = (n) => `${n} ${n === 1 ? "replica" : "replicas"}`;

// Whose limit it is, as `replicaCapOf` says it.
const ALLOWS = {
  server: "This server allows",
  deployment: "This deployment may have",
};

/**
 * Why a maximum of `from` cannot be set again once it was lowered, without a
 * full stop; "" when nothing known stands against it. A deployment may keep a
 * maximum above what is allowed today, but not go back to it.
 * `replicaCap` is what may be set now (`replicaCapOf`).
 */
export function noWayBack(replicaCap, from) {
  const { cap, from: whose } = replicaCap ?? {};
  if (!isGrandfatheredReplicaCap(cap, from)) return "";
  return `${ALLOWS[whose] ?? "Your plan allows"} at most ${replicas(cap)} now, so the maximum cannot be set back to ${from} afterwards`;
}

/**
 * What is out of reach until the maximum is raised again; "" when nothing is.
 * The server counts what was started through the public address, and goes on
 * counting what was deleted since.
 */
function storedSentence({ conversations, runs }, to) {
  const known = isCounted({ conversations, runs });
  if (known && conversations + runs === 0) return "";
  const started = [counted(conversations, "conversation"), counted(runs, "run")]
    .filter(Boolean)
    .join(" and ");
  const were = conversations + runs === 1 ? "was" : "were";
  const what = known
    ? `At least ${started} ${were} started on replicas that will be switched off, deleted ones included.`
    : "Conversations and runs may be stored on replicas that will be switched off.";
  return `${what} What is stored there cannot be opened while the maximum is ${to}.`;
}

/**
 * Whether, and how, it can be opened again. The page says how only when it
 * knows a limit that allows it and the server could count what is there.
 */
function laterSentence(stored, known, replicaCap, from) {
  const closed = noWayBack(replicaCap, from);
  if (closed)
    return stored
      ? `Nothing is deleted. ${closed}: what is stored on replicas above ${replicaCap.cap} cannot be opened again until that changes.`
      : `${closed}.`;
  if (!stored) return "";
  if (!known || (replicaCap?.cap ?? null) === null)
    return "Nothing is deleted.";
  const who =
    replicaCap.from === "plan"
      ? "your plan and this server allow"
      : "this server allows";
  return `Nothing is deleted: it can be opened again with a maximum of ${from}, as long as ${who} that many.`;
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
 * `replicaCap` is what may be set as the maximum today.
 */
export function lowerMaximumQuestion({ name, from, to, detail, replicaCap }) {
  const numbers = detail ?? {};
  const stored = storedSentence(numbers, to);
  const later = laterSentence(stored, isCounted(numbers), replicaCap, from);
  const calls = callsSentence(numbers);
  const off = `Replicas above ${to} will be switched off.`;
  return {
    title: `Lower the maximum of ${name} to ${replicas(to)}?`,
    description: [stored || off, later, calls].filter(Boolean).join(" "),
  };
}
