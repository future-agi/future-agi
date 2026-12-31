import axios from "src/utils/axios";
import { apiPath } from "src/api/contracts/api-surface";
import { errorStatus } from "src/sections/projects/requestErrors";
import { creditsAsUsd } from "src/sections/topics/explore/live/creditUnit";
import { eventById, formatAmount, formatValue, windowText } from "./whyApi";

// Re-scoring a change in how the number is measured: the same rows of the
// eval behind it, scored with the version before its change and the version
// after it. The server starts one Instant eval run over a sample from each
// side of the onset, and the explanation's detail reads back what the run
// found so far (`explanation.rescore`).

export const RESCORE_STATUS = Object.freeze({
  RUNNING: "running",
  COMPLETED: "completed",
  FAILED: "failed",
});

// The design's caption under the two rulers.
export const RULERS_CAPTION =
  "Same sessions, two rulers: the gap is the eval, not your agent.";

const isNumber = (value) => typeof value === "number" && Number.isFinite(value);
const isText = (value) => typeof value === "string" && value.trim() !== "";
const isRow = (value) =>
  value !== null && typeof value === "object" && !Array.isArray(value);

// The re-score's label for a change in how the number is measured that the
// eval itself caused, whose change names the version it made the default.
function offerLabel(explanation) {
  const result = explanation?.result;
  if (explanation?.status !== "completed") return null;
  if (result?.family !== "measurement") return null;
  const event = eventById(result, result?.cause_event_id);
  const diff = event?.diff;
  if (event?.kind !== "eval" || !isText(diff?.new_version_id)) return null;
  const version = Number(diff.version);
  const label =
    Number.isInteger(version) && version > 0
      ? `Re-score with v${version}`
      : "Re-score";
  return { label, newLabel: isText(event.label) ? event.label.trim() : "" };
}

/**
 * The re-score an explanation offers, `{ label, newLabel }` ("Re-score with
 * v4"), or null: only for the eval's own change (see `offerLabel`), and only
 * while the server allows a new one (`rescore_allowed`).
 */
export function rescoreOffer(explanation) {
  if (explanation?.rescore_allowed === false) return null;
  return offerLabel(explanation);
}

/**
 * The ⋯ menu's re-score once one has finished: a toggle between the
 * re-scored ruler and the original scores, as the design's "Re-score with
 * v4" toggles, under the same label ("Showing the original scores
 * again."). `{ label, checked, toast }` for the item while `showsOriginal`
 * is as given (`checked` while the re-score is drawn; `toast` says what a
 * pick then shows), or null while no finished re-score is saved.
 */
export function rescoreToggle(explanation, showsOriginal = false) {
  const offer = offerLabel(explanation);
  const model = rescoreModel(explanation);
  if (!offer || model?.status !== RESCORE_STATUS.COMPLETED) return null;
  return {
    label: offer.label,
    checked: !showsOriginal,
    toast: showsOriginal
      ? `Re-scored with ${model.new}: its ruler is drawn as the solid line.`
      : "Showing the original scores again.",
  };
}

/**
 * The explanation with its original scores shown: its re-score stays (its
 * check, findings and confidence still hold), but the new version's ruler
 * is drawn faint and dashed again, not as the re-scored line.
 */
export function withOriginalScores(explanation) {
  return explanation ? { ...explanation, originalScores: true } : explanation;
}

/**
 * Asks the server for a re-score. Without `confirmedRows` nothing starts:
 * `{ quote, old, new }` comes back, the estimate to confirm. With the
 * quote's rows (and `confirm` when the quote needs it), the run starts and
 * `{ rescore }` comes back. Any other refusal throws.
 */
export async function requestRescore(
  explanationId,
  { confirmedRows = null, confirm = false } = {},
) {
  try {
    const response = await axios.post(apiPath("/tracer/why/rescore/"), {
      explanation_id: explanationId,
      ...(confirmedRows ? { confirmed_rows: confirmedRows, confirm } : {}),
    });
    return { rescore: response?.data?.result ?? null };
  } catch (err) {
    const body = err?.response?.data ?? err;
    const result = body?.result;
    if (
      errorStatus(err) === 409 &&
      body?.code === "confirm_required" &&
      isRow(result?.quote)
    ) {
      return { quote: result.quote, old: result.old, new: result.new };
    }
    throw err;
  }
}

/** The quote's rows, both sides together. */
export function quoteRows(quote) {
  const rows = quote?.rows ?? {};
  return (Number(rows.before) || 0) + (Number(rows.after) || 0);
}

/**
 * The confirmation's sentence: what is scored, with which versions, and
 * what it costs. "Scores the same 400 sessions (200 before the change, 200
 * after) with Tone v3 and Tone v4. About $0.48, about 3 min."
 */
export function quoteText(asked) {
  const quote = asked?.quote;
  if (!isRow(quote)) return "";
  const rows = quoteRows(quote);
  const noun = isText(quote.unit) ? quote.unit : "rows";
  const sides = `${quote.rows?.before ?? 0} before the change, ${quote.rows?.after ?? 0} after`;
  const versions =
    isText(asked.old) && isText(asked.new)
      ? ` with ${asked.old} and ${asked.new}`
      : " with both versions";
  const parts = [`Scores the same ${rows} ${noun} (${sides})${versions}.`];
  const cost = [];
  if (isNumber(quote.credits)) {
    const text = creditsAsUsd(Math.max(0, quote.credits));
    cost.push(
      text.startsWith("<") ? `Under ${text.slice(1)}` : `About ${text}`,
    );
  }
  if (isNumber(quote.minutes)) cost.push(`about ${quote.minutes} min`);
  if (cost.length) parts.push(`${cost.join(", ")}.`);
  if (quote.allowed === false) {
    parts.push("Your credits don't cover it.");
  }
  return parts.join(" ");
}

// A side's row label: "Before Nov 22 – 24", with the days it read.
function sideLabel(word, rescore, side) {
  return [word, windowText(rescore?.windows?.[side])].filter(Boolean).join(" ");
}

// A ruler's day: both versions scored it.
const scoredDay = (day) =>
  isText(day?.t) && isNumber(day.old) && isNumber(day.new);

const rulerDay = (day) => ({
  t: day.t,
  old: day.old,
  new: day.new,
  n: day.n,
});

// A part of the change in points, without its sign: one decimal under 10.
function points(value) {
  const size = Math.abs(value);
  const digits = size < 10 ? 1 : 0;
  return String(Number(size.toFixed(digits)));
}

// The split in words: the new version's part of the change, on the days
// the re-score read (its own windows, which can differ from the headline's,
// so its points need not match the headline's change), then how the old
// version scores them on both sides. `noun` is what was re-scored, in the
// re-score's own word ("traces"), as its sign test and flip bar say it.
function splitSentence(split, before, after, labels, noun, days) {
  if (!isRow(split) || !isNumber(split.eval) || !isNumber(split.reported)) {
    return "";
  }
  const unit = "%";
  const part = points(split.eval);
  const whole = formatAmount(split.reported, unit);
  const read = days.before && days.after;
  const over = read ? `, re-scored ${days.before} and ${days.after}` : "";
  const lead = `${labels.new} took ${part} of the ${whole} on the same ${noun}${over}.`;
  if (!isNumber(before.old) || !isNumber(after.old)) return lead;
  const was = formatValue(before.old, unit);
  const now = formatValue(after.old, unit);
  const scored =
    was === now
      ? `${now} both before and after`
      : `${was} before, ${now} after`;
  return `${lead} Under ${labels.old} the ${noun} score ${scored}.`;
}

/**
 * What the explanation's re-score found, for the page: `{ status, error,
 * old, new, answered, rows, grid, rulers, split, sentence }`, or null
 * without one.
 *
 * - `grid`: a row per side of the onset ("Before (Nov 18 – 24)"), a column
 *   per version, each cell the side's score under that version, read over
 *   the rows both versions answered. Null until both sides have one.
 * - `rulers`: per UTC day of the rows, `{ t, old, new }`: the two rulers the
 *   chart draws over the explanation's days.
 * - `split`: the reported change in two parts that add up to it, the eval's
 *   own (the new version against the old on the same rows after the
 *   change) and the rows' (the old version after against before).
 * - `sentence`: the split in words.
 */
export function rescoreModel(explanation) {
  const rescore = explanation?.rescore;
  if (!isRow(rescore) || !isText(rescore.id)) return null;
  const oldLabel = rescore.old?.label || "Old version";
  const newLabel = rescore.new?.label || "New version";
  // What it scored, in its own word: "traces" for the project's number,
  // "sessions" for a topic's.
  const noun = isText(rescore.unit) ? rescore.unit.trim() : "sessions";
  const scores = rescore.scores ?? {};
  const before = scores.before ?? {};
  const after = scores.after ?? {};
  const cells = [before.old, before.new, after.old, after.new];
  const grid = cells.every(isNumber)
    ? {
        columns: [oldLabel, newLabel],
        rows: [
          {
            key: "before",
            label: sideLabel("Before", rescore, "before"),
            cells: [before.old, before.new],
          },
          {
            key: "after",
            label: sideLabel("After", rescore, "after"),
            cells: [after.old, after.new],
          },
        ],
      }
    : null;
  const days = Array.isArray(rescore.days) ? rescore.days : [];
  const rulers = days.filter(scoredDay).map(rulerDay);
  const split = isRow(rescore.split) ? rescore.split : null;
  const example =
    isRow(rescore.example) && isText(rescore.example.trace_id)
      ? { traceId: rescore.example.trace_id, side: rescore.example.side ?? "" }
      : null;
  return {
    id: rescore.id,
    status: rescore.status,
    // The original scores shown: the new version's ruler is not drawn as
    // the re-scored line.
    original: explanation?.originalScores === true,
    error: isText(rescore.error) ? rescore.error : "",
    old: oldLabel,
    new: newLabel,
    answered: Number(rescore.answered) || 0,
    rows: quoteRows(rescore),
    grid,
    rulers,
    split,
    noun,
    sentence: splitSentence(
      split,
      before,
      after,
      { old: oldLabel, new: newLabel },
      noun,
      {
        before: windowText(rescore.windows?.before),
        after: windowText(rescore.windows?.after),
      },
    ),
    // One trace the old version passed and the new one failed.
    example,
  };
}

// The most characters of a reply or a request the example shows.
const EXAMPLE_CHARS = 600;

// How deep wordsOf reads: JSON text, its object, its message list, a
// message and that message's content are five levels.
const WORDS_DEPTH = 6;

// The words of a span's input or output: text as it is, the content of the
// last message of a message list, or a text field of an object; JSON text is
// read as what it holds. "" with none.
function wordsOf(value, depth = 0) {
  if (depth > WORDS_DEPTH || value === null || value === undefined) return "";
  if (typeof value === "string") {
    const text = value.trim();
    if (/^[[{"]/.test(text)) {
      try {
        const words = wordsOf(JSON.parse(text), depth + 1);
        if (words) return words;
      } catch {
        // Not JSON: the text is the words.
      }
    }
    return text;
  }
  if (Array.isArray(value)) {
    for (let i = value.length - 1; i >= 0; i -= 1) {
      const words = wordsOf(value[i], depth + 1);
      if (words) return words;
    }
    return "";
  }
  if (isRow(value)) {
    for (const key of ["content", "text", "output", "message", "messages"]) {
      const words = wordsOf(value[key], depth + 1);
      if (words) return words;
    }
  }
  return "";
}

const cut = (text) =>
  text.length > EXAMPLE_CHARS ? `${text.slice(0, EXAMPLE_CHARS - 1)}…` : text;

/**
 * The example's conversation from its trace's detail: the root span's
 * request and the reply, `[{ role: "user" | "assistant", text }]`, the
 * reply last; empty when neither has words.
 */
export function exampleTurns(detail) {
  const root = detail?.observation_spans?.[0]?.observation_span;
  if (!isRow(root)) return [];
  const asked = wordsOf(root.input);
  const replied = wordsOf(root.output);
  return [
    asked && { role: "user", text: cut(asked) },
    replied && { role: "assistant", text: cut(replied) },
  ].filter(Boolean);
}

// The check the server saves as not run for an eval's own change.
const RESCORED_CHECK = "Re-scored old sessions";
// The share of the change the eval's own part must carry for the re-score
// to back the verdict.
const BACKED_SHARE = 0.5;
// Sessions each side must have scored by both versions before the re-score
// says anything about the verdict.
export const MIN_SIDE_SCORED = 30;

/**
 * The explanation's snapshot as the page shows it once its re-score is
 * done: the saved "Re-scored old sessions" check (saved as not run, since
 * a completed snapshot is final) takes what the re-score found, "Before
 * the change, sessions score 91% under Tone v3 and 79% under Tone v4.",
 * passed when the new version took at least half of the change on the
 * same sessions and failed otherwise; and "Only timing so far" becomes
 * "Likely" when it passed. The snapshot unchanged until then, and while a
 * side has fewer than MIN_SIDE_SCORED sessions scored by both versions.
 */
export function rescoredResult(explanation) {
  const result = explanation?.result;
  const model = rescoreModel(explanation);
  if (!result || model?.status !== RESCORE_STATUS.COMPLETED) return result;
  const split = model.split;
  const scores = explanation.rescore?.scores ?? {};
  const before = scores.before ?? {};
  if (!split || !isNumber(before.old) || !isNumber(before.new)) return result;
  // Too few sessions on a side say nothing either way.
  const thin = [before, scores.after ?? {}].some(
    (side) => !(Number(side.n) >= MIN_SIDE_SCORED),
  );
  if (thin) return result;
  const backed =
    isNumber(split.reported) &&
    split.reported !== 0 &&
    split.eval / split.reported >= BACKED_SHARE;
  const text =
    `Before the change, ${model.noun} score ${formatValue(before.old, "%")} ` +
    `under ${model.old} and ${formatValue(before.new, "%")} under ` +
    `${model.new}.`;
  const checks = (Array.isArray(result.checks) ? result.checks : []).map(
    (check) =>
      check?.id === "same_days" && check.label === RESCORED_CHECK
        ? { ...check, state: backed ? "pass" : "fail", text }
        : check,
  );
  const confidence =
    backed && result.confidence === "timing_only"
      ? "likely"
      : result.confidence;
  const odds = result.odds ?? signOdds(explanation.rescore, model.new);
  return { ...result, checks, confidence, odds };
}

/**
 * How sure a finished re-score of a pass/fail eval is, as the "how sure"
 * tiles read `result.odds`: the server's sign test on the runs that flipped
 * (`rescore.odds`), with the method in words for the tile's ⓘ, "Sign test:
 * 36 re-scored sessions got worse under Tone v4, 0 better.". Null without
 * one.
 */
export function signOdds(rescore, newLabel = "the new version") {
  const odds = rescore?.odds;
  const flips = rescore?.flips;
  if (!isRow(odds) || !isText(odds.bucket) || !isRow(flips)) return null;
  const worse = Number(flips.worse) || 0;
  const better = Number(flips.better) || 0;
  const rows = isText(rescore.unit) ? rescore.unit : "rows";
  return {
    p: isNumber(odds.p) ? odds.p : null,
    bucket: odds.bucket,
    range: isNumber(odds.range) ? odds.range : null,
    method: "sign",
    tip: `Sign test: ${worse} re-scored ${rows} got worse under ${newLabel}, ${better} better.`,
  };
}

// A grid's cells moving no more than this many points in all, one way,
// do not move it that way.
const STILL_POINTS = 2;

/**
 * The grid's note, as the design writes it: which way the score moves,
 * read from the cells. "The score moves along the columns, not down the
 * rows." when the versions part it and the sides do not; "The score moves
 * mostly along the columns, and some down the rows." when the sides move it
 * too, so the note never says a column holds that falls 7 points; the same
 * the other way round; "" without a grid.
 */
export function gridNote(grid) {
  if (!grid) return "";
  const [before, after] = grid.rows;
  const across =
    Math.abs(after.cells[1] - after.cells[0]) +
    Math.abs(before.cells[1] - before.cells[0]);
  const down =
    Math.abs(after.cells[0] - before.cells[0]) +
    Math.abs(after.cells[1] - before.cells[1]);
  if (across >= down) {
    return down <= STILL_POINTS
      ? "The score moves along the columns, not down the rows."
      : "The score moves mostly along the columns, and some down the rows.";
  }
  return across <= STILL_POINTS
    ? "The score moves down the rows, not along the columns."
    : "The score moves mostly down the rows, and some along the columns.";
}
