// The reader's own answer to one score, and which of the differences between
// reviewers still wait for one. Pure.

/** The choices one press answers; from more of them one picks in a list. */
export const MAX_ONE_PRESS = 6;

/** What was scored, as one word that tells it from the rest of a list. */
export const itemKey = (item) =>
  [item.source_type, item.trace_id, item.span_id, item.session_id]
    .map((part) => part ?? "")
    .join("|");

// Where a stored value holds its answer, the first key that is there: the page
// counts what the API and older writers left too (score_filter.py).
const NUMBER_KEYS = ["rating", "value", "score"];
const KEYS = {
  star: NUMBER_KEYS,
  numeric: NUMBER_KEYS,
  thumbs_up_down: ["value"],
  categorical: ["selected"],
  text: ["text", "value"],
};
const THUMB_WORDS = {
  up: "up",
  true: "up",
  1: "up",
  down: "down",
  false: "down",
  0: "down",
};

const heldIn = (stored, keys) =>
  stored && typeof stored === "object" && !Array.isArray(stored)
    ? stored[keys.find((key) => key in stored)]
    : stored;

/** The answer in a stored value, as the page's own answers are:
 * { value, values, text }. */
export function answerOf(type, stored) {
  const held = heldIn(stored, KEYS[type]) ?? null;
  const isText = typeof held === "string";
  const none = { value: null, values: [], text: "" };
  if (type === "text") return { ...none, text: isText ? held : "" };
  if (type === "star" || type === "numeric") {
    const value = isText && held.trim() ? Number(held) : held;
    return { ...none, value: Number.isFinite(value) ? value : null };
  }
  if (type === "thumbs_up_down") {
    const thumb =
      (isText || typeof held === "boolean") &&
      THUMB_WORDS[String(held).trim().toLowerCase()];
    return { ...none, values: thumb ? [thumb] : [] };
  }
  return {
    ...none,
    values: (Array.isArray(held) ? held : [held])
      .filter((one) => one != null)
      .map(String),
  };
}

/** An answer as the server takes it. */
export function storedValue(type, { value, values, text }) {
  if (type === "star") return { rating: value };
  if (type === "numeric") return { value };
  if (type === "text") return { text };
  if (type === "thumbs_up_down") return { value: values[0] };
  return { selected: values };
}

/** The answers one press gives, in the order of the keys 1 to 9; null for a
 * score that takes more than a press. */
export function onePressChoices({ type }, form, scale) {
  const named = (values) =>
    values.map((value) => ({ value: null, values: [value], text: "" }));
  if (type === "thumbs_up_down") return named(["up", "down"]);
  if (type === "star")
    return [...Array(scale?.max ?? 5).keys()].map((index) => ({
      value: index + 1,
      values: [],
      text: "",
    }));
  const choices = form?.choices ?? [];
  return type === "categorical" &&
    !form?.multi_choice &&
    choices.length > 0 &&
    choices.length <= MAX_ONE_PRESS
    ? named(choices)
    : null;
}

export const isSameAnswer = (a, b) =>
  Boolean(a && b) &&
  a.value === b.value &&
  (a.text ?? "") === (b.text ?? "") &&
  (a.values ?? []).join("|") === (b.values ?? []).join("|");

/** How a difference stands. Open: no answer has more than half of the
 * reviewers. Opposed: they all say the same and the end user does not. */
export const STANDINGS = ["open", "opposed", "settled"];

const isOneAnswer = (answers) =>
  new Set(
    answers.map(({ value, values }) =>
      [value, ...[...(values ?? [])].sort()].join("|"),
    ),
  ).size === 1;

/** What the reviewers differ on, and what the end user says otherwise than all
 * of them, as one list: each thing once, with everybody's answer and how it
 * stands (STANDINGS). `reviewers` and `endUsers` are the server's. */
export function allDifferences(reviewers, endUsers) {
  const asked = new Map(
    (endUsers?.differences ?? []).map((entry) => [itemKey(entry.item), entry]),
  );
  const among = reviewers.differences.map((entry) => ({
    ...entry,
    answers: asked.get(itemKey(entry.item))?.answers ?? entry.answers,
    standing: entry.majority ? "settled" : "open",
  }));
  among.forEach((entry) => asked.delete(itemKey(entry.item)));
  // One on which the reviewers differ too is in their list, or that is cut.
  const opposed = [...asked.values()]
    .filter(({ answers }) =>
      isOneAnswer(answers.filter((one) => one.score_source === "human")),
    )
    .map((entry) => ({ ...entry, standing: "opposed" }));
  return [...among, ...opposed];
}

const isAnsweredBy = (entry, userId) =>
  Boolean(userId) &&
  (entry.answers ?? []).some((answer) => answer.annotator_id === userId);

/** Whether a difference waits for the reader: it is open, and the reader has
 * given no answer. */
export const isOpenFor = (entry, userId) =>
  entry.standing === "open" && !isAnsweredBy(entry, userId);

/** The differences in the order to go through them: those that wait for the
 * reader, then by how they stand. */
export function inOrder(differences, userId) {
  const rank = (entry) =>
    isOpenFor(entry, userId) ? -1 : STANDINGS.indexOf(entry.standing);
  return [...differences].sort((a, b) => rank(a) - rank(b));
}

/** Whether an entry of the list still waits, with what was answered on the way
 * through it: `given`, by itemKey; null where an answer was taken back. */
export function isWaiting(entry, given, userId) {
  const mine = given[itemKey(entry.item)];
  return mine === undefined
    ? isOpenFor(entry, userId)
    : entry.standing === "open" && mine === null;
}

/** What was said of a thing with the reader's own answer as it is saved now:
 * `mine` as in `given`, undefined where it is still the listed one. */
export function withOwn(answers, mine, user) {
  if (mine === undefined) return answers;
  const isMine = (one) => Boolean(user?.id) && one.annotator_id === user.id;
  if (mine === null) return answers.filter((one) => !isMine(one));
  const saved = {
    score_source: "human",
    annotator_id: user?.id,
    name: user?.name || "You",
    ...answers.find(isMine),
    ...mine,
  };
  return answers.some(isMine)
    ? answers.map((one) => (isMine(one) ? saved : one))
    : [...answers, saved];
}

/** The next entry after `index` that still waits for the reader, from the
 * start again after the last; null when none does. */
export function nextOpen(entries, index, given, userId) {
  for (let step = 1; step < entries.length; step += 1) {
    const at = (index + step) % entries.length;
    if (isWaiting(entries[at], given, userId)) return at;
  }
  return null;
}
