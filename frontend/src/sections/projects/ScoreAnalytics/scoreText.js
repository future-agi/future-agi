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

/** A score or an average on the label's own scale. */
export function number(value, type, scale) {
  if (value == null || Number.isNaN(value)) return "—";
  if (Math.abs(value) >= 1e9) return value.toPrecision(3);
  const rounded = Number(value.toFixed(digitsFor(type, scale)));
  // -0 reads as 0.
  return (rounded || 0).toLocaleString(undefined, { maximumFractionDigits: 2 });
}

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

/** The number read first in the list of all scores: { figure, rest }. */
export function headline({ label, kind, headline: top, scale, latest }) {
  if (kind === "text")
    return { figure: null, rest: null, quote: latest || null };
  if (top.value == null) return { figure: "—", rest: "" };
  if (kind === "categorical")
    return {
      figure: percent(top.value),
      rest:
        label.type === "thumbs_up_down" ? "thumbs up" : String(top.category),
    };
  if (label.type === "star")
    return {
      figure: number(top.value, "star"),
      rest: `of ${scale?.max ?? 5} stars`,
    };
  const range = scaleText(scale);
  return {
    figure: number(top.value, label.type, scale),
    rest: range ? `on average, ${range}` : "on average",
  };
}

/** How long a range is, in the words that name it: "30 days", "day",
 * "6 hours". */
export function lengthText(window) {
  const ms = new Date(window.end) - new Date(window.start);
  const days = Math.round(ms / DAY_MS);
  if (days >= 2) return `${days} days`;
  if (ms > DAY_MS * 0.9) return "day";
  return plural(Math.max(1, Math.round(ms / 3600000)), "hour");
}

export const beforeText = (window) => `the ${lengthText(window)} before`;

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
    : number(before.value, label.type, scale);

/** The change against the period before, for a cell: { text, tone, hint }.
 * A tone is given only to a change larger than chance would explain, and is
 * good or bad only where the score says which way is better. */
export function changeCell(row, { beforeWindow, beforeCounted = true }) {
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
      hint: `Nobody gave this score in ${period}.`,
    };
  if (row.kind === "text")
    return {
      text: `${row.before.n.toLocaleString()} before`,
      tone: "quiet",
      hint: `${plural(row.before.n, "answer")} in ${period}.`,
    };
  if (!row.change) return { text: "—", tone: "quiet", hint: "" };
  const was = `${beforeValue(row, row.before)} of ${plural(
    row.before.n,
    "answer",
  )}`;
  const wasText =
    row.kind === "categorical"
      ? was
      : `${beforeValue(row, row.before)} from ${plural(
          row.before.n,
          "answer",
        )}`;
  const moved = distance(row, row.change.delta);
  if (!row.change.clear || !moved)
    return {
      text: "no clear change",
      tone: "quiet",
      hint: `${capital(period)}: ${wasText}. ${
        moved
          ? "A difference this small, from this many answers, could be chance."
          : "The same."
      }`,
    };
  const better = row.change.better;
  return {
    text: `${moved} ${row.change.delta > 0 ? "up" : "down"}`,
    tone: better == null ? "known" : better ? "good" : "bad",
    hint: `${capital(period)}: ${wasText}. More than chance would explain.`,
  };
}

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

/** The answer of one score in a sentence. */
export function answerSentence({ distribution, scale, details }) {
  const { label, kind, n, categories } = distribution;
  const top = details.headline;
  if (kind === "text") return plural(n, "written answer");
  if (n === 1) {
    if (kind === "categorical") {
      const given = categories.filter((entry) => entry.count);
      return `1 answer: ${list(
        given.map((entry) =>
          label.type === "thumbs_up_down"
            ? valueName(label.type, entry.value).toLowerCase()
            : `“${entry.value}”`,
        ),
      )}`;
    }
    const only = number(distribution.mean, label.type, scale);
    return label.type === "star"
      ? `1 rating: ${only} of ${scale?.max ?? 5} stars`
      : `1 score: ${only}`;
  }
  if (label.type === "thumbs_up_down")
    return `${capital(percent(top.value))} thumbs up, from ${plural(n, "answer")}`;
  if (label.type === "star")
    return `${number(top.value, "star")} of ${
      scale?.max ?? 5
    } stars on average, from ${plural(n, "rating")}`;
  if (kind === "numeric") {
    const range = scaleText(scale);
    return `${number(top.value, label.type, scale)} on average${
      range ? ` on a scale of ${range}` : ""
    }, from ${plural(n, "score")}`;
  }
  const most = Math.max(...categories.map((entry) => entry.count));
  const leaders = categories.filter((entry) => entry.count === most);
  if (leaders.length > 1)
    return `No answer leads: ${list(
      leaders.slice(0, 3).map((entry) => `“${entry.value}”`),
    )}${
      leaders.length > 3 ? " and others" : ""
    } were given ${most.toLocaleString()} ${most === 1 ? "time" : "times"} each`;
  return `“${top.category}” was given most: in ${percent(
    top.value,
  )} of ${plural(n, "answer")}`;
}

/** What the period before says about it, in a sentence; "" when unknown. */
export function changeSentence({ distribution, scale, details }) {
  const { label, kind } = distribution;
  const { before, change, before_window: window, before_too_many } = details;
  const period = beforeText(window);
  if (before_too_many)
    return `${capital(period)} hold too many scores to compare with.`;
  if (!before) return `Nobody gave this score in ${period}.`;
  if (kind === "text")
    return `${capital(period)} had ${plural(before.n, "answer")}.`;
  if (!change) return "";
  const row = { label, kind, scale };
  const was =
    kind === "categorical"
      ? `${beforeValue(row, before)} of ${before.n.toLocaleString()}`
      : `${beforeValue(row, before)}, from ${before.n.toLocaleString()}`;
  const moved = distance(row, change.delta);
  if (!moved) return `The same as in ${period} (${was}).`;
  if (!change.clear)
    return `In ${period} it was ${was}; the difference could be chance.`;
  return `That is ${moved} ${
    change.delta > 0 ? "higher" : "lower"
  } than in ${period} (${was}).`;
}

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
      text: `${plural(count, "answer")} ${
        count === 1 ? "was" : "were"
      } thumbs down, on`,
    };
  }
  if (label.type === "star") {
    const index = buckets.findIndex((entry) => entry.count);
    if (index < 0 || n === 1) return null;
    const bucket = buckets[index];
    // The lowest rating is no bad one when it is also the best there is.
    if (index === buckets.length - 1) return null;
    return {
      index,
      count: bucket.count,
      text: `The lowest, ${plural(bucket.lower, "star")}, was given ${
        bucket.count === 1 ? "once" : `${bucket.count.toLocaleString()} times`
      }, on`,
    };
  }
  return null;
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
      : number(value, label.type, scale);

/** How much the people agree, from the measure's usual bands. */
function agreementVerdict(alpha) {
  if (alpha >= 0.8) return "They nearly always agree.";
  if (alpha >= 0.6) return "They mostly agree.";
  if (alpha >= 0.3) return "They often differ.";
  if (alpha > 0.1) return "They agree little more than by chance.";
  return "They agree no more than by chance.";
}

/** Whether the people who scored the same things agree:
 * { verdict, text, hint }. */
export function agreementText(reviewers, { label, kind }, scale) {
  const { n, agreed, expected, alpha } = reviewers;
  const noun = itemNoun(reviewers.items);
  if (!n)
    return {
      verdict: "",
      text: "Nothing here was scored by two people, so there is no telling.",
      hint: "",
    };
  const same = `Two or more people scored the same ${
    n === 1 ? noun.replace(/s$/, "") : `${n.toLocaleString()} ${noun}`
  }`;
  if (n < reviewers.min_overlap)
    return {
      verdict: "",
      text: `${same}: too few to say whether they agree.`,
      hint: "",
    };
  const hint =
    alpha == null
      ? ""
      : `Krippendorff's alpha ${alpha.toFixed(
          2,
        )}: 1 is full agreement, 0 is what chance gives.`;
  if (agreed === n)
    return {
      verdict: "They all agree.",
      text: `${same}, and gave the same answer each time.`,
      hint,
    };
  const verdict = alpha == null ? "" : agreementVerdict(alpha);
  const chance = Math.round(expected ?? 0);
  if (kind === "categorical")
    return {
      verdict,
      text: `${same} and gave the same answer on ${agreed.toLocaleString()}. By chance it would be about ${chance.toLocaleString()}.`,
      hint,
    };
  const apart = (value) => {
    const text = number(value, label.type, scale);
    return label.type === "star"
      ? `${text} ${text === "1" ? "star" : "stars"}`
      : text;
  };
  const gaps =
    reviewers.typical_gap != null && reviewers.random_gap != null
      ? `Their answers are ${apart(
          reviewers.typical_gap,
        )} apart on average; two picked at random would be ${apart(
          reviewers.random_gap,
        )} apart.`
      : "";
  return {
    verdict,
    text:
      label.type === "star"
        ? `${same} and gave the same stars on ${agreed.toLocaleString()}. ${gaps}`
        : `${same}. ${gaps}`,
    hint,
  };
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

/** What two scores of the same things have to do with each other. */
export function compareText(agreement, name) {
  const other = agreement.label.name;
  const { n } = agreement;
  if (agreement.kind === "numeric") {
    const link = agreement.spearman ?? agreement.pearson;
    const hint =
      link == null
        ? ""
        : `Spearman ${agreement.spearman?.toFixed(2) ?? "—"}, Pearson ${
            agreement.pearson?.toFixed(2) ?? "—"
          }: 1 is always together, 0 is unrelated, -1 is always opposite.`;
    const both = `${n.toLocaleString()} have both scores.`;
    if (link == null)
      return {
        text: `${both} One of the two never changes, so they cannot be set against each other.`,
        hint,
      };
    const strength = Math.abs(link);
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
      text: `${n.toLocaleString()} have both scores. The two use different answers: the table shows which go together.`,
      hint: "",
    };
  const same = agreement.matrix.reduce((sum, row, i) => sum + row[i], 0);
  const chance = Math.round(matchesByChance(agreement.matrix));
  return {
    text: `${n.toLocaleString()} have both scores, and the two say the same on ${same.toLocaleString()}. By chance it would be about ${chance.toLocaleString()}.`,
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
