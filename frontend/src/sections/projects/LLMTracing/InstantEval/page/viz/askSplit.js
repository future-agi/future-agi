import { answeredSplit } from "../askFilter";

// What SplitBars draws: a run's answers in two, the rows of the prompt
// version or model that leads (or those from the change on) against the
// rest, from the summary's `split`. The server's two sides add up to the
// run, so their shares, weighted by the answers on each, average to the
// headline's.

/** The second side's name for a version or model split. */
export const OTHER_SIDE = {
  prompt_version: "Other versions",
  model: "Other models",
};

/** The card's title: "Split by prompt version", "Split at Nov 24". */
export function splitTitle(by, label) {
  if (by === "window") return `Split at ${label}`;
  return by === "model" ? "Split by model" : "Split by prompt version";
}

// The answer the bars show: Yes for a Yes/No question, else the answer
// given most across both sides.
function shownAnswer(question, sides) {
  if ((question?.labels || []).includes("Yes")) return "Yes";
  const totals = new Map();
  sides.forEach((side) =>
    side.labels.forEach((entry) =>
      totals.set(entry.label, (totals.get(entry.label) || 0) + entry.count),
    ),
  );
  let best = null;
  totals.forEach((count, label) => {
    if (count > 0 && (!best || count > totals.get(best))) best = label;
  });
  return best;
}

/**
 * What the card draws from the summary's `split` for one question:
 *   null                   nothing to show (no split, no answers yet)
 *   {state: "unavailable"} the split can't be read for this run
 *   {state: "empty"}       every row is on one side: nothing to compare
 *   {state: "bars", answer, with, without}, each side
 *     {n, answered, count, share}
 */
export function splitModel(split, question) {
  if (!split || typeof split !== "object") return null;
  if (split.available === false) return { state: "unavailable" };
  const sides = [split.with, split.without];
  const filled = sides.filter((side) => Number(side?.n) > 0).length;
  // No rows on either side yet: nothing to say until one lands.
  if (sides.every(Boolean) && filled === 0) return null;
  if (filled < 2) {
    return { state: "empty" };
  }
  const configId = question?.configId;
  const [onWith, onWithout] = sides.map((side) =>
    answeredSplit(question, side.answers?.[configId]),
  );
  if (!onWith.answered && !onWithout.answered) return null;
  const answer = shownAnswer(question, [onWith, onWithout]);
  if (!answer) return null;
  const side = (n, counted) => {
    const count =
      counted.labels.find((entry) => entry.label === answer)?.count ?? 0;
    return {
      n: Number(n),
      answered: counted.answered,
      count,
      share: counted.answered ? count / counted.answered : null,
    };
  };
  return {
    state: "bars",
    answer,
    with: side(split.with.n, onWith),
    without: side(split.without.n, onWithout),
  };
}

/**
 * Whether the first side reads worse: it has more of the bad answer, or,
 * on a Yes/No question whose bad answer is No, less of the Yes shown.
 * Without a bad answer nothing reads worse: which answer is worse depends
 * on the question.
 */
export function firstIsWorse(model, bad) {
  if (model?.state !== "bars" || !bad) return false;
  const { with: first, without: other } = model;
  if (first.share === null || other.share === null) return false;
  if (bad === model.answer) return first.share > other.share;
  if (model.answer === "Yes" && bad === "No") return first.share < other.share;
  return false;
}
