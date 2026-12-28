import { addMinutes, differenceInDays } from "date-fns";

// The words of the Annotation scores page, made from the numbers. Pure: each
// takes the server's answer and returns text, so every sentence can be tested
// for each kind of score and for none, one and many.

const DAY_MS = 24 * 3600 * 1000;

export const plural = (n, one, many = `${one}s`) =>
  `${n.toLocaleString()} ${n === 1 ? one : many}`;

/** "a", "a and b", "a, b and c". */
export const list = (words) =>
  words.length > 1
    ? `${words.slice(0, -1).join(", ")} and ${words[words.length - 1]}`
    : words[0] ?? "";

const capital = (text) => text.charAt(0).toUpperCase() + text.slice(1);

export const SOURCE_LABELS = {
  human: "People",
  end_user: "End users",
  api: "API",
  auto: "Automatic",
  imported: "Imported",
};

/** One giver beside what it gave, where people are named. */
export const GIVER_NAMES = {
  end_user: "End user",
  api: "API",
  auto: "Automatic",
  imported: "Imported",
};

/** Who gave one answer, in a word: "Asha", "End user". */
export const giverShort = (answer) =>
  answer.score_source === "human"
    ? (answer.name || "Someone").split(" ")[0]
    : GIVER_NAMES[answer.score_source] ?? answer.score_source;

/** A share as people say it. Never 0% of something there is, nor 100% of
 * something with an exception. */
export function percent(ratio) {
  if (ratio == null || Number.isNaN(ratio)) return "—";
  if (ratio > 0 && ratio < 0.005) return "under 1%";
  if (ratio < 1 && ratio >= 0.995) return "over 99%";
  return `${Math.round(ratio * 100)}%`;
}

const digitsFor = (type, scale) => {
  if (type === "star") return 1;
  const span =
    scale?.min != null && scale?.max != null ? scale.max - scale.min : null;
  if (span == null) return 2;
  if (span <= 1) return 2;
  return span <= 100 ? 1 : 0;
};

/** An answer on the label's own scale. */
export function number(value, type, scale, minimumFractionDigits = 0) {
  if (value == null || Number.isNaN(value)) return "—";
  if (Math.abs(value) >= 1e9) return value.toPrecision(3);
  const rounded = Number(value.toFixed(digitsFor(type, scale)));
  // -0 reads as 0.
  return (rounded || 0).toLocaleString(undefined, {
    minimumFractionDigits,
    maximumFractionDigits: 2,
  });
}

/** An average: as fine as its scale needs at every value, 3.0 beside 2.7.
 * Without a scale nothing says how fine that is. */
export const average = (value, type, scale) =>
  number(
    value,
    type,
    scale,
    type === "star" || (scale?.min != null && scale?.max != null)
      ? digitsFor(type, scale)
      : 0,
  );

const THUMBS = { up: "Thumbs up", down: "Thumbs down" };

/** A chosen value as it is shown. */
export const valueName = (type, value) =>
  type === "thumbs_up_down" ? THUMBS[value] ?? value : value;

/** One given answer in a chip or beside a comment: "Down", "2 stars". */
export function answerName(type, { value, values }, scale) {
  if (value != null)
    return type === "star"
      ? plural(Number(number(value, type)), "star")
      : number(value, type, scale);
  return (values || []).map((item) => valueName(type, item)).join(", ");
}

const scaleText = (scale) =>
  scale?.min != null && scale?.max != null
    ? `${number(scale.min, null, scale)} to ${number(scale.max, null, scale)}`
    : "";

/** The number read first in the list of all scores: { figure, rest }. Of a
 * text score it is what was written most often, or the latest where nothing
 * was written twice. */
export function headline({ label, kind, n, headline: top, scale, said_most }) {
  if (kind === "text") {
    if (!said_most) return { figure: "", rest: "—" };
    const quote = `“${said_most.text}”`;
    return said_most.n > 1
      ? { figure: percent(said_most.n / n), rest: quote }
      : { figure: "", rest: `Latest: ${quote}` };
  }
  if (top.value == null) return { figure: "—", rest: "" };
  if (kind === "categorical")
    return {
      figure: percent(top.value),
      rest:
        label.type === "thumbs_up_down"
          ? "thumbs up"
          : [
              top.category,
              top.second &&
                `${percent(top.second.value)} ${top.second.category}`,
            ]
              .filter(Boolean)
              .join(", "),
    };
  if (label.type === "star")
    return {
      figure: average(top.value, "star"),
      rest: `of ${scale?.max ?? 5} stars`,
    };
  const range = scaleText(scale);
  return {
    figure: average(top.value, label.type, scale),
    rest: range ? `on average, ${range}` : "on average",
  };
}

/** How long a range is, in the words that name it: "30 days", "day",
 * "6 hours". A day begun is not one more, at any hour of it: "Past 30D" is 30
 * days and today. Days are the reader's own, whole ones when the clocks change
 * in them too, and a range may end with the last second of its last day. */
export function lengthText(window) {
  const start = new Date(window.start);
  const end = new Date(window.end);
  const days = differenceInDays(addMinutes(end, 1), start);
  if (days >= 2) return `${days} days`;
  const ms = end - start;
  if (Math.abs(ms - DAY_MS) < DAY_MS * 0.1) return "day";
  return plural(Math.max(1, Math.round(ms / 3600000)), "hour");
}

/** The period before as a heading, by the length of the range it ends at: it
 * is as long, to the hour, and begins at no round one. */
export function beforeName({ start, end }) {
  const from = new Date(end);
  const range = { start: from, end: new Date(2 * from - new Date(start)) };
  return `${lengthText(range)} before`;
}

/** The same in a sentence: "the 30 days before". */
export const beforeText = (window) => `the ${beforeName(window)}`;

const points = (delta) => Math.round(Math.abs(delta) * 100);

/** How far the headline moved, with its unit: "8 points", "0.3 stars". Null
 * when it does not move by what the page shows. */
function distance({ label, kind, scale }, delta) {
  if (kind === "categorical")
    return points(delta) ? plural(points(delta), "point") : null;
  const text = number(Math.abs(delta), label.type, scale);
  if (Number(text.replace(/,/g, "")) === 0) return null;
  if (label.type !== "star") return text;
  return `${text} ${text === "1" ? "star" : "stars"}`;
}

const beforeValue = ({ label, kind, scale }, before) =>
  kind === "categorical"
    ? percent(before.value)
    : average(before.value, label.type, scale);

/** The one of the stars or categories that moved under a result that did not:
 * { name, now, was, isUp }, the shares as they are shown. Null for none. */
function movedAnswer(one, { type }) {
  if (!one) return null;
  const [now, was] = [percent(one.now), percent(one.before)];
  if (now === was) return null;
  return {
    name:
      type === "star" ? plural(Number(one.answer), "star") : `“${one.answer}”`,
    now,
    was,
    isUp: one.now > one.before,
  };
}

const toneOf = (better) => (better == null ? "known" : better ? "good" : "bad");

/** The period before, for a cell: { was, text, tone, hint }. `was` is what it
 * was, always; `text` is written out only for a change larger than chance would
 * explain, of the result or else of one of its answers, with a tone that is
 * good or bad only where the score says which way is better. */
export function changeCell(
  row,
  { beforeWindow, beforeCounted = true, givenBy },
) {
  const period = beforeText(beforeWindow);
  if (!beforeCounted)
    return {
      text: "not compared",
      tone: "quiet",
      hint: `This project has too many scores to count ${period} as well.`,
    };
  if (!row.before)
    return {
      text: "nothing before",
      tone: "quiet",
      hint: `${nobodyGave(givenBy)} this score in ${period}.`,
    };
  if (row.kind === "text")
    return {
      was: `was ${plural(row.before.n, "answer")}`,
      hint: `${plural(row.before.n, "answer")} in ${period}.`,
    };
  if (!row.change) return { text: "—", tone: "quiet", hint: "" };
  const value = beforeValue(row, row.before);
  const was = `was ${value}`;
  const wasText = `${capital(period)}: ${value} ${
    row.kind === "categorical" ? "of" : "from"
  } ${plural(row.before.n, "answer")}.`;
  const moved = distance(row, row.change.delta);
  if (row.change.clear && moved)
    return {
      was,
      text: `${moved} ${row.change.delta > 0 ? "up" : "down"}`,
      tone: toneOf(row.change.better),
      hint: `${wasText} More than chance would explain.`,
    };
  const hint = `${wasText} ${
    value === beforeValue(row, row.headline)
      ? "The same."
      : "The difference is small enough to be chance."
  }`;
  const one = movedAnswer(row.moved_answer, row.label);
  if (!one) return { was, hint };
  return {
    text: `${one.name}: ${one.now}`,
    was: `${one.isUp ? "up" : "down"} from ${one.was}`,
    tone: toneOf(row.moved_answer.better),
    hint: `${hint} That the share of ${one.name} went from ${one.was} to ${one.now} is more than chance would explain.`,
  };
}

const ORDERS = {
  name: (a, b) => a.label.name.localeCompare(b.label.name),
  answers: (a, b) => b.n - a.n,
  differ: (a, b) => b.differ - a.differ || b.n - a.n,
  last: (a, b) => new Date(b.last_at) - new Date(a.last_at),
};
const isWorse = (row) =>
  row.change?.better === false || row.moved_answer?.better === false;

/** The rows by one column, or as one looks through them: what is clearly worse
 * than before first, then those with the most answers. */
export const sortRows = (rows, by) =>
  [...rows].sort(
    ORDERS[by] ?? ((a, b) => isWorse(b) - isWorse(a) || ORDERS.answers(a, b)),
  );

// The other givers in a cell, and as a sentence names them.
const GIVERS = [
  ["end_user", "end users", "end users"],
  ["api", "API", "the API"],
  ["auto", "automatic", "automation"],
  ["imported", "imported", "an import"],
];

/** Who gave a score: ["5 people", "end users", "API"]. */
export function giversText({ people, sources }, inSentence = false) {
  const has = new Set(sources.map((entry) => entry.score_source));
  const words = GIVERS.filter(([source]) => has.has(source)).map(
    ([, cell, sentence]) => (inSentence ? sentence : cell),
  );
  if (!has.has("human")) return words;
  return [people ? plural(people, "person", "people") : "people", ...words];
}

/** Whose scores alone are looked at, as a sentence names them; "" where they
 * are everyone's. */
export function pickedGiver({ source, person } = {}) {
  if (person) return person.name || "that person";
  const [giver = ""] = source
    ? giversText({ sources: [{ score_source: source }] }, true)
    : [];
  return giver;
}

/** "Nobody gave"; of one giver's scores only that this one did not. */
export function nobodyGave(givenBy) {
  const giver = pickedGiver(givenBy);
  return giver ? `${capital(giver)} did not give` : "Nobody gave";
}

/** "1,904 traces, 312 spans and 96 sessions". */
export const itemsText = (items) =>
  list(
    [
      items.traces && plural(items.traces, "trace"),
      items.spans && plural(items.spans, "span"),
      items.sessions && plural(items.sessions, "session"),
    ].filter(Boolean),
  );

/** The word for what was scored, when it is of one kind. */
export function itemNoun(items) {
  const kinds = ["traces", "spans", "sessions"].filter((key) => items?.[key]);
  return kinds.length === 1 ? kinds[0] : "items";
}

/** "30% Missing step", and the next one beside it where chance alone could
 * have put the first there: ", 28% Too long". */
const categoryText = ({ value, category, second }) =>
  [{ value, category }, second]
    .filter(Boolean)
    .map((one) => `${percent(one.value)} ${one.category}`)
    .join(", ");

/** What one score says, with its name: "Helpful: 65% thumbs up". */
export function answerTitle({ distribution, scale, details }) {
  const { label, kind, n, categories } = distribution;
  const top = details.headline;
  const says = () => {
    if (kind === "text") return plural(n, "written answer");
    if (n === 1) {
      if (kind === "categorical")
        return `one answer, ${list(
          categories
            .filter((entry) => entry.count)
            .map((entry) =>
              label.type === "thumbs_up_down"
                ? valueName(label.type, entry.value).toLowerCase()
                : entry.value,
            ),
        )}`;
      const only = number(distribution.mean, label.type, scale);
      return label.type === "star"
        ? `one answer, ${only} of ${scale?.max ?? 5} stars`
        : `one answer, ${only}`;
    }
    if (label.type === "star")
      return `${average(top.value, "star")} of ${scale?.max ?? 5} stars`;
    if (kind === "numeric")
      return `${average(top.value, label.type, scale)} on average`;
    if (label.type === "thumbs_up_down")
      return `${percent(top.value)} thumbs up`;
    return categoryText(top);
  };
  return `${label.name}: ${says()}`;
}

/** What the title leaves out, before what was scored is named: how many
 * answers it is made from. "" where the title has said it. */
export function answerBasis({ distribution }) {
  const { kind, n } = distribution;
  if (kind === "text" || n === 1) return "";
  return `From ${plural(n, "answer")}`;
}

/** What has to be known to read the title: the scale of a number, answers that
 * lie outside it, as a request can send them, or that of two answers named the
 * first is not clearly ahead. "" for the rest. */
export function answerNote({ distribution, scale, details }) {
  const { label, n, min, max, buckets } = distribution;
  const { category, second } = details.headline;
  if (second && n > 1)
    return `“${category}” is not clearly ahead: chance alone could have put “${second.category}” first.`;
  if (label.type === "star") {
    const outside = n - buckets.reduce((sum, { count }) => sum + count, 0);
    return outside > 0
      ? `${plural(outside, "answer")} outside 1 to ${scale?.max ?? 5} stars ${
          outside === 1 ? "counts" : "count"
        } in the average, and in no bar.`
      : "";
  }
  const range = scaleText(scale);
  if (label.type !== "numeric" || !range) return "";
  return min < scale.min || max > scale.max
    ? `On a scale of ${range}, but the answers go from ${number(min, null, scale)} to ${number(max, null, scale)}.`
    : `On a scale of ${range}.`;
}

/** What the period before says about it, in a sentence; "" when unknown.
 * `givenBy` is whose answers the report is made of ({ source, person }). */
export function changeSentence({ distribution, scale, details }, givenBy) {
  const { label, kind } = distribution;
  const { before, change, before_window: window, before_too_many } = details;
  const period = beforeText(window);
  if (before_too_many)
    return `${capital(period)} hold too many answers to compare with.`;
  if (!before) return `${nobodyGave(givenBy)} this score in ${period}.`;
  if (kind === "text")
    return `In ${period} there ${before.n === 1 ? "was" : "were"} ${before.n.toLocaleString()}.`;
  if (!change) return "";
  const row = { label, kind, scale };
  // Of several categories the one it is about is named.
  const it =
    label.type === "categorical" ? `“${details.headline.category}”` : "it";
  const value = beforeValue(row, before);
  const was = `In ${period} ${it} was ${value}${
    kind === "categorical" ? " of" : ", from"
  } ${plural(before.n, "answer")}`;
  const moved = distance(row, change.delta);
  if (change.clear && moved)
    return `${was}: ${moved} ${
      change.delta > 0 ? "up" : "down"
    } since, more than chance explains.`;
  const so =
    value === beforeValue(row, details.headline)
      ? "the same"
      : "no clear change";
  const one = movedAnswer(details.moved_answer, label);
  if (!one) return `${was}: ${so}.`;
  return `${was}: ${so}, but ${one.name} ${
    one.isUp ? "rose" : "fell"
  } from ${one.was} to ${one.now} of the answers.`;
}

const times = (count) =>
  count === 1 ? "once" : `${count.toLocaleString()} times`;

/** The answers most worth opening: the thumbs down, or the lowest stars.
 * Null where the score does not say which end is bad, or nobody was there. */
export function worstAnswer({ distribution }) {
  const { label, n, categories, buckets } = distribution;
  if (label.type === "thumbs_up_down") {
    const index = categories.findIndex((entry) => entry.value === "down");
    const count = categories[index]?.count;
    if (!count || n === 1) return null;
    return {
      index,
      count,
      text: `Thumbs down was given ${times(count)}, on`,
    };
  }
  if (label.type === "star") {
    const index = buckets.findIndex((entry) => entry.count);
    if (index < 0 || n === 1) return null;
    const bucket = buckets[index];
    // The lowest rating is no bad one when it is also the best there is.
    if (index === buckets.length - 1) return null;
    // One below the first star has no bar, and is lower still.
    const lowest = distribution.min < 0.5 ? "The lowest bar" : "The lowest";
    return {
      index,
      count: bucket.count,
      text: `${lowest}, ${plural(bucket.lower, "star")}, was given ${times(
        bucket.count,
      )}, on`,
    };
  }
  return null;
}

/** What the score is about, in a phrase after a number: "thumbs up", "stars",
 * "“Correct”", "on average". */
const unitText = ({ label, kind }, category) => {
  if (label.type === "thumbs_up_down") return "thumbs up";
  if (label.type === "star") return "stars";
  return kind === "categorical" ? `“${category}”` : "on average";
};

// As of the groups themselves: fewer answers than this say little of one.
const FEWEST_OF_A_GROUP = 20;

/** What a group was in the period before; null where hardly anybody said. */
export const groupBefore = ({ before }) =>
  before?.n >= FEWEST_OF_A_GROUP ? before : null;

/** The group of traces that stands out most, as a sentence in three parts so
 * that its name can be a link: { before, name, after }. Null where none does. */
export function whereSentence(where, { distribution, details }) {
  const { top } = where;
  if (!top) return null;
  const one = where.keys
    .find((entry) => entry.key === top.key)
    ?.values.find((entry) => entry.value === top.value);
  if (!one) return null;
  const { scale, headline: head } = details;
  const say = (period) => measureValue(distribution, period.value, scale);
  const name = `${top.key} “${top.value}”`;
  if (!one.moved || !one.before || !one.rest_before) {
    // Whether it has always been so: the figures, and no claim.
    const was = (period) =>
      groupBefore(one) && one.rest_before ? ` (${say(period)} before)` : "";
    return {
      before: "Traces with ",
      name,
      after: ` stand out: ${say(one.now)} ${unitText(
        distribution,
        head.category,
      )}${was(one.before)}, all others ${say(one.rest)}${was(one.rest_before)}.`,
    };
  }
  const path = (from, to) => {
    if (say(from) === say(to)) return `stayed at ${say(to)}`;
    return `${to.value > from.value ? "rose" : "fell"} from ${say(from)} to ${say(to)}`;
  };
  return {
    before: "Traces with ",
    name,
    after: ` ${path(one.before, one.now)} while all others ${path(
      one.rest_before,
      one.rest,
    )}.`,
  };
}

/** What sets one group apart, beside it: { text, isWorse }. `text` is ""
 * where chance explains it. */
export function whereNote(one, { label, kind }, scale) {
  const row = { label, kind, scale };
  const betterIsHigh = label.type === "thumbs_up_down" || label.type === "star";
  const gap = one.now.value - one.rest.value;
  const change = one.before && one.now.value - one.before.value;
  const parts = [];
  let isWorse = false;
  const far = one.differs && distance(row, gap);
  if (far) {
    parts.push(`${far} ${gap > 0 ? "above" : "below"} the rest`);
    isWorse = betterIsHigh && gap < 0;
  }
  const moved = one.moved && distance(row, change);
  if (moved) {
    parts.push(`${moved} ${change > 0 ? "up" : "down"}, unlike the rest`);
    isWorse ||= betterIsHigh && change < 0;
  }
  return { text: parts.join("; "), isWorse };
}

/** The attributes that say something: one with a single group does only where
 * that group stands out. */
export const whereShown = (keys) =>
  keys.filter(
    ({ values }) =>
      values.length > 1 || values.some((one) => one.differs || one.moved),
  );

/** Why it is not known whether there are groups; "" where it is. */
export function whereMissing({ status }) {
  if (status === "too_many")
    return "This range holds too many scored traces to sort by what they are about. A shorter one can be.";
  return status === "unavailable"
    ? "What the scored traces are about could not be read just now."
    : "";
}

/** Which scored traces the groups are of, where a range holds more than one
 * read covers; "" where it is all of them. */
export function whereCounted({ traces, scored_traces: scored, ...where }) {
  return [
    scored > traces &&
      `From the latest ${traces.toLocaleString()} of ${scored.toLocaleString()} scored traces.`,
    where.before_left_out &&
      "The period before is left out: together they are too many to sort.",
  ]
    .filter(Boolean)
    .join(" ");
}

/** How far one person is from the others on the same things: "0.8 stars below
 * the others on the 34 they share". "" for the rest. */
export function apartText(apart, { label, kind }, scale) {
  if (!apart) return "";
  const far = distance({ label, kind, scale }, apart.delta);
  if (!far) return "";
  return `${far} ${apart.delta > 0 ? "above" : "below"} the others on the ${apart.n.toLocaleString()} they share`;
}

/** What the trend and the people column show: "Thumbs up", "“Correct”". */
export function measureName({ label, kind }, category) {
  if (kind === "text") return "Answers";
  if (label.type === "thumbs_up_down") return "Thumbs up";
  if (kind === "categorical") return `“${category}”`;
  return label.type === "star" ? "Average stars" : "Average";
}

export const measureValue = ({ label, kind }, value, scale) =>
  kind === "categorical"
    ? percent(value)
    : kind === "text"
      ? ""
      : average(value, label.type, scale);

/** "75 traces", "1 trace", for things of one kind; "12 items" for several. */
const countOf = (n, items) => {
  const noun = itemNoun(items);
  return n === 1
    ? `1 ${noun.replace(/s$/, "")}`
    : `${n.toLocaleString()} ${noun}`;
};

// From so many shared things on, no clear agreement is a finding and not a
// want of numbers.
const ENOUGH_SHARED = 30;

/** What the agreement of the reviewers means for whoever relies on one of
 * them, from the measure's usual bands; first whether it can be told from
 * luck. */
function agreementMeans({ n, alpha, beyond_chance: isBeyond, items }) {
  if (!isBeyond && n < ENOUGH_SHARED)
    return `Too few shared ${itemNoun(items)} to tell whether that is more than chance.`;
  // What is measured is agreement: only its proof is missing.
  if (!isBeyond && alpha >= 0.3)
    return `Probably more than chance: ${countOf(n, items)} are too few to be sure.`;
  if (!isBeyond)
    return "Not clearly more than chance: settle what the answers mean first.";
  if (alpha >= 0.8) return "One reviewer's answer says what the others would.";
  if (alpha >= 0.6)
    return "Far better than chance, with some differences to settle.";
  if (alpha >= 0.3)
    return "Better than chance, not enough to rely on one reviewer.";
  return "Little better than chance: settle what the answers mean first.";
}

const apart = (value, type, scale) => {
  const text = number(value, type, scale);
  return type === "star" ? `${text} ${text === "1" ? "star" : "stars"}` : text;
};

/** Whether the people who scored the same things agree: { fact, means, hint }.
 * The fact is counted; what it means follows from the measure in the hint. */
export function agreementText(reviewers, { label, kind }, scale) {
  const { n, agreed, expected, alpha, typical_gap, random_gap } = reviewers;
  const shared = countOf(n, reviewers.items);
  if (!n)
    return {
      fact: "Nothing here was scored by two people, so nothing says whether they agree.",
      means: "",
      hint: "",
    };
  if (n < reviewers.min_overlap)
    return {
      fact: `Two or more people scored ${shared}: too few to say whether they agree.`,
      means: "",
      hint: "",
    };
  const hint =
    alpha == null
      ? ""
      : `Krippendorff's alpha ${alpha.toFixed(
          2,
        )}: 1 is full agreement, 0 is what chance gives.`;
  const means = alpha == null ? "" : agreementMeans(reviewers);
  if (agreed === n)
    return { fact: `They agree on all ${shared}.`, means, hint };
  if (kind === "categorical")
    return {
      fact: `They agree on ${agreed.toLocaleString()} of ${shared}; by chance it would be about ${Math.round(
        expected ?? 0,
      ).toLocaleString()}.`,
      means,
      hint,
    };
  const gaps =
    typical_gap != null && random_gap != null
      ? `${apart(typical_gap, label.type, scale)} apart on average; two picked at random would be ${apart(
          random_gap,
          label.type,
          scale,
        )} apart.`
      : "";
  return {
    fact:
      label.type === "star"
        ? `They gave the same stars on ${agreed.toLocaleString()} of ${shared}.${
            gaps && ` Their answers are ${gaps}`
          }`
        : `Two or more people scored ${shared}.${
            gaps && ` Their answers are ${gaps}`
          }`,
    means,
    hint,
  };
}

/** How the differences between the reviewers stand: "The reviewers differ on
 * 23, 16 of them open: no answer has more than half." "" where they differ on
 * nothing. `tied` is the server's word for the open ones; `answered` are those
 * of them that have the reader's own answer. */
export function differText({ differ, tied: open }, answered = 0) {
  if (!differ) return "";
  const on = `The reviewers differ on ${differ.toLocaleString()}`;
  if (!open)
    return differ === 1
      ? `${on}, and more than half gave the same answer.`
      : `${on}. On each of them more than half gave the same answer.`;
  let which = `${open.toLocaleString()} of them open`;
  if (open === differ) which = differ === 1 ? "and it is open" : "all open";
  const own =
    answered === open
      ? ` You have answered ${open === 1 ? "it" : "all of them"}.`
      : ` You have answered ${answered.toLocaleString()} of them.`;
  return `${on}, ${which}: no answer has more than half.${answered ? own : ""}`;
}

/** The heading of the differences that are not open. `n` is null where not all
 * of them are listed. */
export function standingText(standing, n) {
  const count = n == null ? "" : n.toLocaleString();
  return standing === "opposed"
    ? capital(`${count} where the end user says otherwise`.trim())
    : capital(`${count} settled: more than half gave the same answer`.trim());
}

/** What reviewers and end users said of the same things: { fact, detail }. */
export function endUsersText(shared, { label, kind }, scale) {
  const { n, same, differ, opposed, reviewers_mean, end_users_mean } = shared;
  const both = countOf(n, shared.items);
  if (same === n)
    return {
      fact: `They gave the same answer on ${n === 1 ? both : `all ${both}`}.`,
      detail: "",
    };
  const fact = `They gave the same answer on ${same.toLocaleString()} of ${both}.`;
  if (kind !== "categorical")
    return {
      fact,
      detail:
        reviewers_mean == null || end_users_mean == null
          ? ""
          : `On average the reviewers gave ${average(
              reviewers_mean,
              label.type,
              scale,
            )}${label.type === "star" ? " stars" : ""}, the end users ${average(
              end_users_mean,
              label.type,
              scale,
            )}.`,
    };
  const say = (values) =>
    list(
      values.map((value) =>
        label.type === "thumbs_up_down"
          ? valueName(label.type, value).toLowerCase()
          : `“${value}”`,
      ),
    );
  const [first, second] = opposed;
  const parts = [];
  if (first)
    parts.push(
      `On ${first.n.toLocaleString()} the end user said ${say(
        first.end_user,
      )} and every reviewer ${say(first.reviewers)}`,
    );
  if (second) {
    const reverse =
      say(second.end_user) === say(first.reviewers) &&
      say(second.reviewers) === say(first.end_user);
    parts.push(
      `on ${second.n.toLocaleString()} ${
        reverse
          ? "it was the other way round"
          : `${say(second.end_user)} and ${say(second.reviewers)}`
      }`,
    );
  }
  const split = differ - opposed.reduce((sum, entry) => sum + entry.n, 0);
  const sentences = [
    parts.length && `${parts.join("; ")}.`,
    split > 0 &&
      `On ${split.toLocaleString()} the reviewers differ among themselves.`,
  ].filter(Boolean);
  return { fact, detail: sentences.join(" ") };
}

const spread = (values) => {
  const total = values.reduce((sum, value) => sum + value, 0);
  return { total, of: (index) => (total ? values[index] / total : 0) };
};

/** How often two scores would give the same value if one said nothing about
 * the other. */
export function matchesByChance(matrix) {
  const rows = spread(matrix.map((row) => row.reduce((a, b) => a + b, 0)));
  const columns = spread(
    matrix.map((_, j) => matrix.reduce((sum, row) => sum + row[j], 0)),
  );
  return matrix.reduce(
    (sum, _, i) => sum + rows.of(i) * columns.of(i) * rows.total,
    0,
  );
}

/** The answers each of two compared scores was given, in the server's order:
 * its table holds every answer of either in both directions. */
export function crossedAnswers({ labels, matrix }) {
  return {
    rows: labels.filter((_, i) => matrix[i].some(Boolean)),
    columns: labels.filter((_, j) => matrix.some((row) => row[j])),
  };
}

// What the server asks of every change (score_stats.CLEAR_Z) is asked of a link
// too: where there is none, chance gives one of about 1 / sqrt(n - 1).
const CLEAR_Z = 2.576;

/** How many things have both of two compared scores: "56 traces"; "12 items"
 * where some are spans, or not all are listed to tell. */
function sharedByBoth({ n, points = [], pairs = [], points_truncated: isCut }) {
  const listed = [...points, ...pairs];
  const spans = listed.filter((entry) => entry.span_id).length;
  return countOf(
    n,
    isCut ? {} : { traces: listed.length - spans, spans, sessions: 0 },
  );
}

/** What two scores of the same things have to do with each other. */
export function compareText(agreement, name) {
  const other = agreement.label.name;
  const { n } = agreement;
  const counted = sharedByBoth(agreement);
  if (agreement.kind === "numeric") {
    const link = agreement.spearman ?? agreement.pearson;
    const hint =
      link == null
        ? ""
        : `Spearman ${agreement.spearman?.toFixed(2) ?? "—"}, Pearson ${
            agreement.pearson?.toFixed(2) ?? "—"
          }: 1 is always together, 0 is unrelated, -1 is always opposite.`;
    const both = `${counted} have both scores.`;
    if (link == null)
      return {
        text: `${both} One of the two never changes, so they cannot be set against each other.`,
        hint,
      };
    const strength = Math.abs(link);
    if (strength * Math.sqrt(n - 1) < CLEAR_Z)
      return {
        text:
          n < ENOUGH_SHARED
            ? `${both} That is too few to tell whether ${name} and ${other} go together.`
            : `${both} ${name} and ${other} do not clearly go together.`,
        hint,
      };
    const how =
      strength >= 0.7
        ? "nearly always"
        : strength >= 0.4
          ? "often"
          : "sometimes";
    if (strength < 0.2)
      return {
        text: `${both} A high ${name} says little about ${other}.`,
        hint,
      };
    return {
      text: `${both} Where ${name} is high, ${other} is ${how} ${
        link > 0 ? "high" : "low"
      } too.`.replace("low too", "low"),
      hint,
    };
  }
  const { rows, columns } = crossedAnswers(agreement);
  if (!rows.some((value) => columns.includes(value)))
    return {
      text: `${counted} have both scores. The two use different answers: the table shows which go together.`,
      hint: "",
    };
  const same = agreement.matrix.reduce((sum, row, i) => sum + row[i], 0);
  const chance = Math.round(matchesByChance(agreement.matrix));
  return {
    text: `${counted} have both scores, and the two say the same on ${same.toLocaleString()}. By chance it would be about ${chance.toLocaleString()}.`,
    hint:
      agreement.kappa == null
        ? ""
        : `Cohen's kappa ${agreement.kappa.toFixed(
            2,
          )}: 1 is full agreement, 0 is what chance gives.`,
  };
}

/** "just now", "12 min ago", "3 h ago", "5 d ago", then the date. */
export function agoText(at, now = Date.now()) {
  const minutes = Math.floor((now - new Date(at)) / 60000);
  if (minutes < 1) return "just now";
  if (minutes < 60) return `${minutes} min ago`;
  if (minutes < 24 * 60) return `${Math.floor(minutes / 60)} h ago`;
  const days = Math.floor(minutes / (24 * 60));
  if (days < 30) return `${days} d ago`;
  const date = new Date(at);
  return date.toLocaleDateString("en-GB", {
    day: "numeric",
    month: "short",
    ...(date.getFullYear() !== new Date(now).getFullYear() && {
      year: "numeric",
    }),
  });
}
