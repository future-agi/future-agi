import { format, isSameDay, isSameYear, startOfDay } from "date-fns";

// An ANNOTATION filter of type "score" names one score by all its parts at
// once: its answer, when it was given, what was scored, how it came in and by
// whom (tracer/utils/score_filter.py). The Annotation scores page links here
// with it, so a list holds exactly the rows behind a number.

export const SCORE_FILTER_TYPE = "score";

export const isScoreFilter = (filter) =>
  filter?.filter_config?.filter_type === SCORE_FILTER_TYPE;

/** The score a list is narrowed to by one of `filters`, by its id. */
export const scoredLabelId = (filters) =>
  filters?.find?.(isScoreFilter)?.column_id ?? null;

/** The columns of a list, with those of the score `id` it is narrowed to right
 * after the output: the answers one came for, beside what they are about. The
 * order the person keeps for the list is not changed by it. */
export function withScoredColumnsInView(definitions, id) {
  if (!id) return definitions;
  const isScored = ({ field }) => field === id || field?.startsWith(`${id}.`);
  const others = definitions.filter((definition) => !isScored(definition));
  const after = others.findIndex(({ field }) => field === "output") + 1;
  if (!after) return definitions;
  return [
    ...others.slice(0, after),
    ...definitions.filter(isScored),
    ...others.slice(after),
  ];
}

const GIVERS = {
  human: "by people",
  end_user: "by end users",
  api: "from the API",
  auto: "automatic",
  imported: "imported",
};
const COMPARE = {
  equals: "",
  not_equals: "not ",
  greater_than: "over ",
  greater_than_or_equal: "from ",
  less_than: "under ",
  less_than_or_equal: "up to ",
};

const trim = (number) => String(Number(Number(number).toFixed(4)));

/** The answer a score filter asks for: "thumbs down", "2 stars", "40 to 50";
 * "" where any will do. */
export function scoreAnswerText(answer, outputType) {
  if (!answer?.length || answer[0].filter_op === "is_not_null") return "";
  const [first, second] = answer;
  if (first.filter_type === "thumbs")
    return first.filter_value === "up" ? "thumbs up" : "thumbs down";
  if (first.filter_type !== "number") {
    const text = String(first.filter_value);
    if (first.filter_op === "contains") return `contains “${text}”`;
    // A written answer can be long; a category is a word or two.
    return first.filter_type === "text"
      ? `“${text.length > 60 ? `${text.slice(0, 59).trimEnd()}…` : text}”`
      : text;
  }
  if (
    second?.filter_type === "number" &&
    first.filter_op === "greater_than_or_equal"
  ) {
    const from = Number(first.filter_value);
    const to = Number(second.filter_value);
    // A star counts the ratings nearest to it.
    if (outputType === "star" && to - from === 1) {
      const star = from + 0.5;
      return `${trim(star)} ${star === 1 ? "star" : "stars"}`;
    }
    if (from === to) return trim(from);
    return second.filter_op === "less_than"
      ? `${trim(from)} to under ${trim(to)}`
      : `${trim(from)} to ${trim(to)}`;
  }
  return `${COMPARE[first.filter_op] ?? ""}${trim(first.filter_value)}`;
}

const isMidnight = (date) => date.getTime() === startOfDay(date).getTime();

/** "26 Nov to 26 Dec", "on 3 Dec", with the hour where a bound is not
 * midnight. The end is the first instant that is not included. */
export function scoredWhenText(from, to, now = new Date()) {
  const start = from ? new Date(from) : null;
  const end = to ? new Date(Math.min(new Date(to), now)) : null;
  if (!start && !end) return "";
  const word = (date, last) => {
    const shown = last && isMidnight(date) ? new Date(date - 1) : date;
    const day = isSameYear(shown, now) ? "d MMM" : "d MMM yyyy";
    return isMidnight(date) || (last && date.getTime() === now.getTime())
      ? format(shown, day)
      : format(shown, `${day}, HH:mm`);
  };
  if (!end) return `since ${word(start)}`;
  if (!start) return `until ${word(end, true)}`;
  if (isMidnight(start) && isSameDay(start, new Date(end - 1)))
    return `on ${word(start)}`;
  return `${word(start)} to ${word(end, true)}`;
}

/** The chip of a score filter: { field: "131 traces with Helpful", value:
 * "thumbs down, given 26 Nov to 26 Dec, by end users" }. A person is named in
 * the field, so how the score came in is not said again. */
export function scoreFilterChip(filter, now) {
  const value = filter?.filter_config?.filter_value || {};
  const when = scoredWhenText(value.scored_from, value.scored_to, now);
  const parts = [
    scoreAnswerText(value.answer, filter?.output_type),
    when && `given ${when}`,
    !value.annotator_id && GIVERS[value.score_source],
  ].filter(Boolean);
  return {
    field: filter?.display_name || "Annotation score",
    op: "",
    value: parts.join(", ") || "any answer",
  };
}
