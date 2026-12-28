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

/** Of these, one that says so: it lists what a change may hold. */
export const doesNotKnowQuestion = (error) =>
  cannotBeAsked(error) && /requires only/i.test(error.message ?? "");

const isCount = (value) => Number.isSafeInteger(value) && value >= 0;

const counted = (n, one) =>
  `${n.toLocaleString("en-US")} ${one}${n === 1 ? "" : "s"}`;

const replicas = (n) => `${n} ${n === 1 ? "replica" : "replicas"}`;

// Whose limit it is, as `replicaCapOf` says it.
const WHOSE_LIMIT = {
  server: "This server allows",
  deployment: "This deployment may have",
  plan: "Your plan allows",
};

/**
 * Why a maximum of `from` cannot be set again once it was lowered, without a
 * full stop; "" when nothing known stands against it. A deployment may keep a
 * maximum above what is allowed today, but not go back to it.
 * `replicaCap` is what may be set now (`replicaCapOf`), its `from` null when
 * it is not known who allows no more.
 */
export function noWayBack(replicaCap, from) {
  const { cap, from: whose } = replicaCap ?? {};
  if (!isGrandfatheredReplicaCap(cap, from)) return "";
  const most = `at most ${replicas(cap)}`;
  const allowed = WHOSE_LIMIT[whose]
    ? `${WHOSE_LIMIT[whose]} ${most} now`
    : `Now ${most} ${cap === 1 ? "is" : "are"} allowed`;
  return `${allowed}, so the maximum cannot be set back to ${from} afterwards`;
}

/**
 * What is out of reach until the maximum is raised again; "" when nothing is.
 * A replica that cannot say what it keeps gives null, or the number of what was
 * started on it through the public address: "at least" is right for both.
 */
function storedSentence({ conversations, runs }, to) {
  const kinds = [
    [conversations, "conversation"],
    [runs, "run"],
  ];
  const started = kinds
    .filter(([n]) => isCount(n) && n > 0)
    .map(([n, one]) => counted(n, one))
    .join(" and ");
  const notKnown = kinds
    .filter(([n]) => !isCount(n))
    .map(([, one]) => `${one}s`)
    .join(" and ");
  if (!started && !notKnown) return "";
  const were = /^1 \w+$/.test(started) ? "was" : "were";
  const what = started
    ? `At least ${started} ${were} started on replicas that will be switched off${notKnown && `, and there may be ${notKnown} too`}.`
    : `${notKnown[0].toUpperCase()}${notKnown.slice(1)} may be stored on replicas that will be switched off.`;
  return `${what} What is stored there cannot be opened while the maximum is ${to}.`;
}

/**
 * What can be set as the maximum after the change. The server knows it best;
 * what the page knows says whose limit it is.
 */
const capAfter = ({ highestMaximum }, replicaCap) =>
  !isCount(highestMaximum) || highestMaximum === replicaCap?.cap
    ? replicaCap
    : { cap: highestMaximum, from: null };

/**
 * Whether, and how, it can be opened again. The page says how only when the
 * server said that the maximum of before can be set again.
 */
function laterSentence(stored, { highestMaximum }, cap, from) {
  const closed = noWayBack(cap, from);
  if (closed)
    return stored
      ? `Nothing is deleted. ${closed}: what is stored on replicas above ${cap.cap} cannot be opened again until that changes.`
      : `${closed}.`;
  if (!stored) return "";
  return isCount(highestMaximum)
    ? `Nothing is deleted: it can be opened again with a maximum of ${from}, as long as that many are allowed.`
    : "Nothing is deleted.";
}

/**
 * What does not come back: open calls and unfinished runs. `calls` is null when
 * the server cannot tell.
 */
function callsSentence({ calls }) {
  if (calls === null)
    return "Calls and runs that are in progress there now can be cut off.";
  if (!isCount(calls) || calls === 0) return "";
  return `${calls.toLocaleString("en-US")} ${calls === 1 ? "call or run is" : "calls or runs are"} in progress there now and can be cut off.`;
}

/**
 * The question for a maximum of `to` instead of `from`. `detail` holds the
 * server's numbers for the replicas that would be switched off:
 * `{ conversations, runs, calls, highestMaximum }`, null for a number that it
 * does not know. `highestMaximum` is what can be set after this change, up to
 * `from`. `replicaCap` is what the page knows of that itself.
 */
export function lowerMaximumQuestion({ name, from, to, detail, replicaCap }) {
  const numbers = detail ?? {};
  const stored = storedSentence(numbers, to);
  const cap = capAfter(numbers, replicaCap);
  const later = laterSentence(stored, numbers, cap, from);
  const calls = callsSentence(numbers);
  const off = `Replicas above ${to} will be switched off.`;
  return {
    title: `Lower the maximum of ${name} to ${replicas(to)}?`,
    description: [stored || off, later, calls].filter(Boolean).join(" "),
  };
}
