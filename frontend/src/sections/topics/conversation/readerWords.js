import { count, letters, same, plain } from "./readerText";
import { isQuiet } from "./verdictModel";

// Which sentence is made from which stored field, for the reader, the list
// of conversations and the cards of a topic. A missing field falls back on
// the next one that is known, never on a guess, and nothing is said of what
// was not recorded.

// One conversation's outcome: its label and badge colour. The project's own
// words (outcome_labels) rename them.
export const OUTCOMES = {
  resolved: ["Resolved", "success"],
  partial: ["Partly resolved", "warning"],
  escalated: ["Escalated", "warning"],
  unresolved: ["Unresolved", "error"],
  unclear: ["Unclear", "default"],
};

/** Whose a message is, by its role; "other" is a third person on a recorded
 * call. */
export const WHO = {
  user: "User",
  agent: "Agent",
  tool: "Tool",
  other: "Someone else",
};

export const cap = (text) => text.charAt(0).toUpperCase() + text.slice(1);
const small = (text) => text.charAt(0).toLowerCase() + text.slice(1);

/** An outcome in the project's words; the word itself for one not known. */
export const outcomeWords = (outcome, labels) =>
  labels?.[outcome] ||
  OUTCOMES[outcome]?.[0] ||
  cap(String(outcome || "").replace(/_/g, " "));

/** A sentence with its full stop. */
export function dot(text) {
  const value = String(text || "").trim();
  return value && !/[.!?…。؟！？]$/.test(value) ? `${value}.` : value;
}

/** "a", "a and b", "a, b and c". */
export const inWords = (list) =>
  list.length < 2
    ? list.join("")
    : `${list.slice(0, -1).join(", ")} and ${list.at(-1)}`;

// ---- Numbers and times ----

export function money(value) {
  if (!value) return null;
  if (value < 0.0001) return "under $0.0001";
  if (value >= 0.995) return `$${value.toFixed(2)}`;
  if (value >= 0.0095) return `$${value.toFixed(3).replace(/0$/, "")}`;
  return `$${Number(value.toPrecision(2)).toFixed(
    Math.min(8, 1 - Math.floor(Math.log10(value))),
  )}`;
}

const MINUTE = 60000;
const HOUR = 60 * MINUTE;
export const DAY = 24 * HOUR;

/** How long: "45 s", "19 min", "2 h 5 min"; in days from a day on. */
export function lasted(ms) {
  if (ms < 1.5 * MINUTE) return `${Math.round(ms / 1000)} s`;
  const minutes = Math.round(ms / MINUTE);
  if (minutes < 60) return `${minutes} min`;
  if (ms >= DAY) return count(Math.round(ms / DAY), "day");
  const rest = minutes % 60;
  return `${Math.floor(minutes / 60)} h${rest ? ` ${rest} min` : ""}`;
}

/** The time between two turns: "40 min later", "6 hours later". */
export const later = (ms) =>
  ms > 3 * HOUR && ms < DAY
    ? `${Math.round(ms / HOUR)} hours later`
    : `${lasted(ms)} later`;

export const clock = (date) =>
  date.toLocaleTimeString("en-GB", { hour: "2-digit", minute: "2-digit" });
export const dayOf = (date) =>
  date.toLocaleDateString("en-GB", { day: "numeric", month: "short" });
export const sameDay = (a, b) => a.toDateString() === b.toDateString();
export const dayAndClock = (date) => `${dayOf(date)}, ${clock(date)}`;

/** The full moment, to find it again in one's own logs. */
export function moment(date) {
  const day = date.toLocaleDateString("en-GB", {
    day: "numeric",
    month: "short",
    year: "numeric",
  });
  const zone = new Intl.DateTimeFormat("en-GB", { timeZoneName: "short" })
    .formatToParts(date)
    .find((part) => part.type === "timeZoneName")?.value;
  return `${day}, ${date.toLocaleTimeString("en-GB")}, ${zone}`;
}

/** A Date, or null for a time that isn't there or can't be read. */
export function dateOf(value) {
  const at = value ? new Date(value) : null;
  return at && Number.isFinite(at.getTime()) ? at : null;
}

// ---- What the reading says ----

/** Whether a model read the conversation. */
export const isRead = (diagnosis) => Boolean(diagnosis?.by_model);

/** "The user wanted the agent to" opens nearly every want: the label Wanted
 * says it. */
export const wantedOf = (diagnosis) =>
  cap(
    dot(diagnosis?.wanted).replace(
      /^the (user|caller) (wanted|asked) (the )?(agent|assistant|ai) to /i,
      "",
    ),
  );

/** What failed though the reading finds nothing wrong: the evals by name and
 * how many steps. */
export function missedOf(diagnosis) {
  if (!isRead(diagnosis) || diagnosis.failure_present) {
    return { evals: [], errors: 0 };
  }
  return {
    evals: (diagnosis.evals ?? [])
      .filter((one) => one.passed === false)
      .map((one) => one.name),
    errors: diagnosis.metrics?.error_count || 0,
  };
}

const NOT_SOLVED = new Set(["partial", "unresolved", "escalated"]);

/** What went wrong, in a few words. A reading that finds no failure in a
 * conversation that is not resolved says both. */
export function titleOf(diagnosis, outcome, labels) {
  const missed = missedOf(diagnosis).evals.length;
  if (missed) {
    return `The reading finds nothing wrong, ${missed > 1 ? `${missed} evals do` : "an eval does"}`;
  }
  if (!isRead(diagnosis)) return "Not read yet";
  if (diagnosis.failure_present) {
    if (diagnosis.title) return diagnosis.title;
    return diagnosis.mode ? cap(diagnosis.mode) : "Something went wrong";
  }
  if (!outcome || outcome === "resolved") {
    return "Nothing went wrong, by this reading";
  }
  const word = outcomeWords(outcome, labels).toLowerCase();
  return NOT_SOLVED.has(outcome)
    ? `No failure found, yet ${word}`
    : `No failure found, outcome ${word}`;
}

/** What went wrong, in a sentence. */
export function sentenceOf(diagnosis, one = "session") {
  if (!isRead(diagnosis)) {
    return `No AI reading of this ${one} exists, so nothing is marked in it and nothing is claimed.`;
  }
  const did = cap(dot(diagnosis.did));
  if (!diagnosis.failure_present) return did;
  const claim = cap(dot(diagnosis.sentence));
  if (claim) return claim;
  return `The reading gives no reason.${did ? ` What the agent did: ${did}` : ""}`;
}

export const shortId = (id) => String(id ?? "").slice(0, 8);

/** A conversation's name in a list: what broke, else what was wanted, else
 * the user's first words. */
export function nameOf(diagnosis, { ask = "", id = "", one = "session" } = {}) {
  if (isRead(diagnosis) && diagnosis.failure_present) return titleOf(diagnosis);
  return (
    (isRead(diagnosis) && (diagnosis.wanted_label || wantedOf(diagnosis))) ||
    plain(ask).slice(0, 80) ||
    `${cap(one)} ${shortId(id)}`
  );
}

/** The quote that stands for a conversation in a list: the words that broke,
 * else the first; none where the reading found no failure. Nothing broke
 * there, by the newest word of a person, once that finds the reading wrong. */
export function quoteOf(diagnosis) {
  if (!isRead(diagnosis) || !diagnosis.failure_present) return null;
  const quotes = diagnosis.quotes ?? [];
  const broke = quotes.find((quote) => quote.broke);
  if (broke && isQuiet(diagnosis.verdict, diagnosis.broke_turn)) {
    return { ...broke, broke: false };
  }
  return broke ?? quotes[0] ?? null;
}

/** The outcome most of these rows have: a list says only another one. */
export function usualOutcome(rows) {
  const tally = new Map();
  rows.filter(Boolean).forEach((row) => {
    if (isRead(row.diagnosis)) {
      tally.set(row.outcome, (tally.get(row.outcome) ?? 0) + 1);
    }
  });
  return [...tally].sort((p, q) => q[1] - p[1])[0]?.[0];
}

const SIGNALS = {
  reasked: "asked again",
  corrected: "corrected the agent",
  asked_human: "asked for a person",
  left_mid: "left in the middle",
};

/** How the user took it: `{text, more}`, "Asked again and corrected the
 * agent. Frustrated." and the longer form with the reading's own sentence.
 * Only what is stored: nothing is said of what the user did not do. */
export function reactionOf(diagnosis) {
  if (!isRead(diagnosis)) return { text: "", more: "" };
  const did = (diagnosis.signals ?? [])
    .map((name) => SIGNALS[name])
    .filter(Boolean);
  const first = did.length ? `${cap(inWords(did))}.` : "";
  const feeling =
    diagnosis.feeling && diagnosis.feeling !== "neutral"
      ? diagnosis.feeling
      : "";
  const words = dot(diagnosis.feeling_words);
  const text = [first, feeling && `${cap(feeling)}.`].filter(Boolean).join(" ");
  if (!feeling || !words || letters(words).s === letters(feeling).s) {
    return { text, more: "" };
  }
  const opens = letters(words).s.startsWith(letters(feeling).s);
  const longer = opens ? words : `${cap(feeling)}. ${words}`;
  return { text, more: [first, longer].filter(Boolean).join(" ") };
}

/** How it ended and how the user took it, in one row: `{label, outcome,
 * even, user}`. The outcome is left out where the title says it already. */
export function endingOf({ diagnosis, outcome, labels, title, reaction }) {
  if (!isRead(diagnosis)) return null;
  const said =
    !diagnosis.failure_present && title.startsWith("No failure found")
      ? ""
      : outcomeWords(outcome, labels);
  if (!said && !reaction) return null;
  return {
    label: said ? "Outcome" : "User",
    outcome: said,
    // It broke and still counts as resolved: the one that is easy to miss.
    even: diagnosis.failure_present && outcome === "resolved",
    user: said && reaction ? `User ${small(reaction)}` : reaction,
  };
}

const scored = (one) => {
  if (one.passed === true) return `${one.name} passed`;
  if (one.passed === false) return `${one.name} failed`;
  if (Number.isFinite(one.score)) {
    return `${one.name} score ${Math.round(one.score * 100) / 100}`;
  }
  return `${one.name} ${one.label || "gave no result"}`;
};

/** What the evals gave: `{unnoticed, text}` or null. `unnoticed`: it broke,
 * by the reading, and every eval that judges passed: said once, in front of
 * their names. */
export function evalsOf(diagnosis) {
  const evals = diagnosis?.evals ?? [];
  if (!evals.length) return null;
  const judges = evals.filter((one) => typeof one.passed === "boolean");
  const missed =
    isRead(diagnosis) &&
    diagnosis.failure_present &&
    judges.length > 0 &&
    judges.every((one) => one.passed);
  if (!missed || judges.length < evals.length) {
    return {
      unnoticed: missed ? "No eval failed it." : "",
      text: `${evals.map(scored).join(", ")}.`,
    };
  }
  const all = { 1: "Its one eval", 2: "Both evals" }[evals.length];
  return {
    unnoticed: `${all ?? `All ${evals.length} evals`} passed.`,
    text: `${evals.map((one) => one.name).join(", ")}.`,
  };
}

// The stored reason speaks only when it adds something: not when most of its
// longer words, compared by how they begin, already stand in the title and
// the sentence. Words that only join others do not count.
const JOINS =
  /^(after|again|also|been|before|both|does|each|even|from|have|into|just|more|only|over|same|some|such|than|that|their|them|then|there|these|they|this|those|though|under|very|were|what|when|where|which|while|with|without|would|your)$/;
const stems = (text) =>
  new Set(
    (text.toLowerCase().match(/\p{L}{4,}/gu) || [])
      .filter((word) => !JOINS.test(word))
      .map((word) => word.slice(0, 5)),
  );

/** Whether the stored reason says more than the title and the sentence. */
export function adds(reason, title, sentence) {
  if (!reason) return false;
  const mine = [...stems(reason)];
  if (!mine.length) return !same(reason, title);
  const there = stems(`${title} ${sentence}`);
  return mine.filter((word) => !there.has(word)).length > 0.4 * mine.length;
}
