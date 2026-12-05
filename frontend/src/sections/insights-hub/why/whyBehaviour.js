import { countWords } from "./whyApi";

// What runs do differently with the leading change: the pure readers that
// turn the snapshot's `behaviour` part, and its flip counts and example pair
// when it has them, into what the section draws. Every field may be missing
// or null; a part with nothing well formed in it is left out, never filled
// in with made-up numbers or a made-up conversation.

const isText = (value) => typeof value === "string" && value.trim() !== "";
const isNumber = (value) => typeof value === "number" && Number.isFinite(value);
const isObject = (value) =>
  Boolean(value) && typeof value === "object" && !Array.isArray(value);

/** Rows shown at rest; the rest sit behind "+n more". */
export const VISIBLE_ROWS = 3;
/** Words at rest in the rows, the path and the flip bar together. */
export const WORD_CAP = 35;
/** Words a row label or a step shows before it is cut. */
export const LABEL_WORDS = 3;
/** The words of the button that opens a path folded for the word cap. */
export const PATH_TOGGLE = "Top path";

// ---------------------------------------------------------------- section

const TITLE = Object.freeze({
  AGENT: "What the agent does differently",
  EVAL: "What the new eval does differently",
  REQUESTS: "How new requests differ",
  RUNS: "What runs do differently",
});

/**
 * The section's title, and whether it starts folded to its title row, from
 * what kind of change the verdict found: two changes at once, a new eval, a
 * new mix of requests (folded, it has the least room for words) or a change
 * to the agent. Null for normal ups and downs and for a verdict that names
 * no kind of change: the section is not drawn then.
 */
export function sectionOf(result) {
  const kind = result?.verdict?.kind;
  const family = result?.family;
  if (kind === "noise" || family === "noise") return null;
  if (kind === "overlap") return { title: TITLE.RUNS, folded: false };
  if (family === "measurement") return { title: TITLE.EVAL, folded: false };
  if (family === "users") return { title: TITLE.REQUESTS, folded: true };
  if (family === "agent") return { title: TITLE.AGENT, folded: false };
  return null;
}

/**
 * Whether the verdict is one the flip bar and the example pair belong to: a
 * single cause that is a change to the agent or a new eval.
 */
export const showsPairs = (result) =>
  result?.verdict?.kind === "cause" &&
  (result?.family === "agent" || result?.family === "measurement");

// ---------------------------------------------------------------- words

/**
 * At most `words` words of `text`, with "…" when it was cut: "Calls to the
 * refund lookup" reads "Calls to the…". The full text goes in a tooltip.
 */
export function shortText(text, words = LABEL_WORDS) {
  const parts = String(text ?? "")
    .trim()
    .split(/\s+/)
    .filter(Boolean);
  const kept = parts.slice(0, words).join(" ");
  return parts.length > words ? `${kept}…` : kept;
}

export const moreText = (hidden) => `+${hidden} more`;

// ---------------------------------------------------------------- rows

// The side labels when the snapshot names neither: the runs without the
// change and the runs with it, on the same days.
const SIDE_FALLBACK = { a: "Without it", b: "With it" };

// Why a run that tried has no rows and no path, in a few words.
const REASON_TEXT = {
  too_few_traces: "Too few runs on the same days",
  no_same_days: "No day had runs on both sides",
  not_found: "The changed version is no longer there",
  unavailable: "Traces could not be read",
};
const NOTHING_TO_COMPARE = "No runs to compare";

function rowOf(row) {
  if (!isObject(row) || !isText(row.label)) return null;
  const a = isNumber(row.a) ? row.a : null;
  const b = isNumber(row.b) ? row.b : null;
  if (a === null && b === null) return null;
  return {
    key: isText(row.key) ? row.key : row.label,
    label: row.label,
    a,
    b,
    // Shares are already in percent; per-run counts and tokens are plain
    // numbers named by their label, and a per-run count says so in its
    // tooltip.
    unit: row.unit === "%" ? "%" : "",
    per: row.unit === "per run",
    change: isNumber(row.change) ? row.change : null,
  };
}

/**
 * A row's full name for its tooltip: the label, with "calls per run" for a
 * tool and "per run" for any other per-run count.
 */
export function rowTitle(row) {
  if (!row.per) return row.label;
  return String(row.key).startsWith("tool:")
    ? `${row.label}, calls per run`
    : `${row.label} per run`;
}

const size = (row) => (row.change === null ? -1 : Math.abs(row.change));

/**
 * The rows, largest standardised change first (rows with none last, ties in
 * the snapshot's order). The first is the one coloured row (`hot`), so it is
 * always among the rows shown at rest; with no change anywhere no row is.
 */
export function rowsOf(rows) {
  const kept = (Array.isArray(rows) ? rows : [])
    .map(rowOf)
    .filter(Boolean)
    .map((row, index) => ({ row, index }))
    .sort((x, y) => size(y.row) - size(x.row) || x.index - y.index)
    .map(({ row }) => ({ ...row, hot: false }));
  if (kept.length && size(kept[0]) > 0) kept[0].hot = true;
  return kept;
}

// The most decimals a row's values get, so two values that differ can still
// read differently.
const MAX_DIGITS = 3;

// The decimals a value is written with on its own: a per-run count under 1
// keeps two, anything else under 10 one, the rest none.
function baseDigits(value, unit) {
  const size = Math.abs(value);
  if (unit !== "%" && size > 0 && size < 1) return 2;
  return size < 10 ? 1 : 0;
}

// The fewest of those decimals the value needs: 4 needs none, 9.1 one. A
// value too small to show at them keeps them all, so it reads "<0.01".
function neededDigits(value, unit) {
  const base = baseDigits(value, unit);
  const rounded = Number(value.toFixed(base));
  if (rounded === 0) return value === 0 ? 0 : base;
  let digits = 0;
  while (digits < base && Number(rounded.toFixed(digits)) !== rounded) {
    digits += 1;
  }
  return digits;
}

// One side at the row's decimals: "–" for none, "0" for an exact zero, and
// "<0.01" for a value above zero too small to show.
function written(value, unit, digits) {
  if (!isNumber(value)) return "–";
  const suffix = unit === "%" ? "%" : "";
  if (value === 0) return `0${suffix}`;
  if (Number(value.toFixed(digits)) === 0) {
    return `<${(10 ** -digits).toFixed(digits)}${suffix}`;
  }
  const text = value.toLocaleString("en-US", {
    minimumFractionDigits: digits,
    maximumFractionDigits: digits,
  });
  return `${text}${suffix}`;
}

/**
 * Both sides' values as the row writes them, with one number of decimals
 * for the row: the more of the two sides' ("9.1 → 12.4", "0.92 → 1.40").
 * Two values that differ never read the same: "12.2 → 12.4", not "12 → 12".
 */
export function rowValues(row) {
  const unit = row?.unit;
  const sides = [row?.a, row?.b];
  const known = sides.filter(isNumber);
  let digits = Math.max(0, ...known.map((v) => neededDigits(v, unit)));
  let [a, b] = sides.map((v) => written(v, unit, digits));
  const differ = known.length === 2 && row.a !== row.b;
  while (differ && a === b && digits < MAX_DIGITS) {
    digits += 1;
    [a, b] = sides.map((v) => written(v, unit, digits));
  }
  return { a, b };
}

/**
 * "0.92 → 0.04", "2.1% → 2.3%", "– → 121" for a side with no value. On a new
 * mix of requests (`groups`) the two sides are groups, not before and after:
 * "0.92 vs 0.04".
 */
export function pairText(row, groups = false) {
  const { a, b } = rowValues(row);
  return `${a}${groups ? " vs " : " → "}${b}`;
}

/**
 * Where a row's two dots sit on its own scale, in percent of the track:
 * shares on 0–100, anything else on 0 to a little past the larger side.
 * Null when a side has no value.
 */
export function dumbbellOf(row) {
  if (!isNumber(row?.a) || !isNumber(row?.b)) return null;
  const top =
    row.unit === "%" ? 100 : Math.max(Math.abs(row.a), Math.abs(row.b)) * 1.15;
  const at = (value) =>
    top > 0 ? Math.min(Math.max((value / top) * 100, 0), 100) : 0;
  return { from: at(row.a), to: at(row.b) };
}

/**
 * The colour of the one coloured row: the failure colour when the metric got
 * worse, the success colour when it got better, and no hue when the metric
 * has no better side.
 */
export const hotColor = (worse) =>
  worse === true
    ? "status.danger.solid"
    : worse === false
      ? "status.success.solid"
      : "text.primary";

// ---------------------------------------------------------------- path

function sideOf(side) {
  if (!isObject(side) || !Array.isArray(side.steps)) return null;
  const steps = side.steps.filter(isObject).map((step) => ({
    name: isText(step.name) ? step.name : "Unnamed step",
    ghost: step.ghost === true,
  }));
  if (!steps.some((step) => !step.ghost)) return null;
  return {
    steps,
    share: isNumber(side.share) ? Math.min(Math.max(side.share, 0), 1) : null,
    truncated: side.truncated === true,
  };
}

/** Both sides' most common path, or null unless both have steps. */
export function pathOf(path) {
  const a = sideOf(path?.a);
  const b = sideOf(path?.b);
  return a && b ? { a, b } : null;
}

/** A side's share of its runs (0–1) as "64%", or "" with none. */
export const shareText = (share) =>
  isNumber(share) ? `${Math.round(share * 100)}%` : "";

// ---------------------------------------------------------------- model

/**
 * The behaviour part as the section draws it: `{ sides: {a, b}, rows, path,
 * reason, groups }`, where `reason` is the few words shown when there are
 * neither rows nor a path, and `groups` is true on a new mix of requests,
 * whose two sides are groups rather than before and after. Null when the
 * snapshot has no behaviour part, or found no change to read it on: there is
 * nothing to say then.
 */
export function behaviourOf(result) {
  const behaviour = result?.behaviour;
  if (!isObject(behaviour) || behaviour.reason === "no_lead") return null;
  const summary = isObject(behaviour.summary) ? behaviour.summary : null;
  const sides = {
    a: isText(summary?.a?.label) ? summary.a.label : SIDE_FALLBACK.a,
    b: isText(summary?.b?.label) ? summary.b.label : SIDE_FALLBACK.b,
  };
  const rows = rowsOf(summary?.rows);
  const path = pathOf(summary?.path);
  const why =
    REASON_TEXT[summary?.reason] ??
    REASON_TEXT[behaviour.reason] ??
    NOTHING_TO_COMPARE;
  return {
    sides,
    rows,
    path,
    reason: rows.length || path ? null : why,
    groups: result?.family === "users",
  };
}

/** The words the rows and "+n more" show at rest. */
export function restingRowWords(rows, groups = false) {
  const shown = rows.slice(0, VISIBLE_ROWS);
  const hidden = rows.length - shown.length;
  const words = shown.reduce(
    (total, row) =>
      total +
      countWords(shortText(row.label)) +
      countWords(pairText(row, groups)),
    0,
  );
  return words + (hidden > 0 ? countWords(moreText(hidden)) : 0);
}

/** The words both path rows show. */
export function pathWords(path, sides) {
  if (!path) return 0;
  return ["a", "b"].reduce(
    (total, key) =>
      total +
      countWords(shortText(sides[key])) +
      countWords(shareText(path[key].share)) +
      path[key].steps.reduce(
        (sum, step) => sum + countWords(shortText(step.name)),
        0,
      ),
    0,
  );
}

/**
 * Whether the path starts folded behind PATH_TOGGLE, so the rows, the path
 * and `extra` (the flip bar's words, when it is drawn) stay within WORD_CAP
 * words at rest. The path is the part that folds: the rows alone stay well
 * under the cap (three labels of at most three words, three value pairs, "vs"
 * adding a word each on a new mix of requests, and "+n more"), and with the
 * flip bar and PATH_TOGGLE they still fit.
 */
export function foldPath(model, extra = 0) {
  if (!model?.path) return false;
  const rows = restingRowWords(model.rows, model.groups === true);
  return rows + pathWords(model.path, model.sides) + extra > WORD_CAP;
}

// ---------------------------------------------------------------- pairs

function count(value) {
  return Number.isInteger(value) && value >= 0 ? value : null;
}

/**
 * The flip counts of matched pairs, from `result.flips = { worse, better,
 * same, matched_on }`: `{ pairs, worse, better, same, matchedOn }`, with
 * `pairs` their sum. Null unless all three counts are whole and not all
 * zero.
 */
export function flipsOf(result) {
  const flips = result?.flips;
  if (!isObject(flips)) return null;
  const worse = count(flips.worse);
  const better = count(flips.better);
  const same = count(flips.same);
  if (worse === null || better === null || same === null) return null;
  const pairs = worse + better + same;
  if (pairs === 0) return null;
  return {
    pairs,
    worse,
    better,
    same,
    matchedOn: isText(flips.matched_on) ? flips.matched_on : "",
  };
}

/** The flip bar's parts in legend order, each with the word after its count. */
export const FLIP_PARTS = Object.freeze([
  { key: "worse", word: "worse" },
  { key: "better", word: "better" },
  { key: "same", word: "unchanged" },
]);

/** A whole count as the flip bar writes it: "1,200". */
export const countText = (n) => n.toLocaleString("en-US");

/**
 * The flip bar's heading: "200 matched pairs", or for a new eval, whose same
 * runs were scored twice, "200 runs re-scored with both versions".
 */
export const flipHeading = (flips, measurement = false) =>
  measurement
    ? `${countText(flips.pairs)} runs re-scored with both versions`
    : `${countText(flips.pairs)} matched pairs`;

/**
 * The words the flip bar shows at rest: its heading, and a count and a word
 * for each part above zero. 0 with no flip counts.
 */
export function flipWords(flips, measurement = false) {
  if (!flips) return 0;
  return FLIP_PARTS.filter((part) => flips[part.key] > 0).reduce(
    (total, part) =>
      total + countWords(`${countText(flips[part.key])} ${part.word}`),
    countWords(flipHeading(flips, measurement)),
  );
}

/** The role's word in a transcript; an unknown role shows no word. */
export const ROLE_WORD = {
  user: "User",
  assistant: "Agent",
  tool: "Tool reply",
};
// Turns shown per side of the example.
export const MAX_TURNS = 6;

function exampleSide(side) {
  if (!isObject(side) || !Array.isArray(side.turns)) return null;
  const turns = side.turns
    .filter((turn) => isObject(turn) && isText(turn.text))
    .slice(0, MAX_TURNS)
    .map((turn) => ({
      role: ROLE_WORD[turn.role] ?? "",
      text: turn.text,
      differs: turn.differs === true,
    }));
  if (!turns.length) return null;
  return { label: isText(side.label) ? side.label : "", turns };
}

/**
 * One matched pair, from `result.example_pair = { before: { label, turns:
 * [{ role, text, differs }] }, after: {…} }`: `{ before, after }`, or null
 * unless both sides have a turn with text.
 */
export function examplePairOf(result) {
  const pair = result?.example_pair;
  if (!isObject(pair)) return null;
  const before = exampleSide(pair.before);
  const after = exampleSide(pair.after);
  return before && after ? { before, after } : null;
}
